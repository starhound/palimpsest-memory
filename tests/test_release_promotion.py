import hashlib
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts import verify_release_promotion as promotion
from scripts.verify_release_promotion import artifact_name, verify_files, verify_run

ROOT = Path(__file__).resolve().parents[1]


class PromotionTests(unittest.TestCase):
    def test_draft_retry_reuses_only_owned_release_and_only_missing_assets(self):
        sha = 'a' * 40
        tag = 'v0.14.8'
        marker = f'<!-- palimpsest-promotion:{sha} -->'
        release = {'id': 20, 'tag_name': tag, 'draft': True, 'prerelease': False,
                   'body': f'Release notes\n\n{marker}'}
        self.assertIsNone(promotion.select_release([], tag, sha))
        self.assertEqual(promotion.select_release([release], tag, sha), release)
        for candidates in ([release, dict(release, id=21)], [dict(release, body='another draft')],
                           [dict(release, prerelease=True)]):
            with self.assertRaises(ValueError):
                promotion.select_release(candidates, tag, sha)
        staged = {'SHA256SUMS', 'image.tar.gz'}
        attached = {'id': 30, 'name': 'SHA256SUMS', 'state': 'uploaded'}
        self.assertEqual(promotion.release_assets([attached], staged, draft=True), {'SHA256SUMS': 30})
        for assets in ([attached, dict(attached, id=31)], [dict(attached, name='unrelated')],
                       [dict(attached, state='starter')]):
            with self.assertRaises(ValueError):
                promotion.release_assets(assets, staged, draft=True)
        with self.assertRaises(ValueError):
            promotion.release_assets([attached], staged, draft=False)

    def test_publication_requires_reviewers_exact_main_policy_and_explicit_approval(self):
        policy = {'protected_branches': False, 'custom_branch_policies': True}
        rule = {'type': 'required_reviewers', 'reviewers': [{'type': 'User', 'reviewer': {'id': 123}}]}
        env = {'name': 'public-release', 'id': 7, 'protection_rules': [rule],
               'deployment_branch_policy': policy}
        main = {'type': 'branch', 'name': 'main'}
        approved = [{'state': 'approved', 'environments': [{'id': 7, 'name': 'public-release'}]}]
        self.assertEqual(promotion.verify_environment(env, [main]), 7)
        promotion.verify_approval(approved, 7)
        for candidate in (dict(env, protection_rules=[]), dict(env, protection_rules=[dict(rule, reviewers=[])]),
                          dict(env, deployment_branch_policy=dict(policy, protected_branches=True))):
            with self.assertRaises(ValueError):
                promotion.verify_environment(candidate, [main])
        for branches in ([], [{**main, 'type': 'tag'}], [main, dict(main, name='*')]):
            with self.assertRaises(ValueError):
                promotion.verify_environment(env, branches)
        for reviews in ([], [dict(approved[0], state='rejected')], [dict(approved[0], environments=[{'id': 99}])]):
            with self.assertRaises(ValueError):
                promotion.verify_approval(reviews, 7)

    def test_browser_requires_successful_main_dispatch_and_executed_steps_on_exact_attempt(self):
        sha = 'a' * 40
        run = {'id': 85, 'repository': {'id': 10}, 'head_repository': {'id': 10},
               'workflow_id': 13, 'head_sha': sha, 'head_branch': 'main',
               'status': 'completed', 'conclusion': 'success',
               'event': 'workflow_dispatch', 'run_attempt': 2}
        steps = [{'name': name, 'status': 'completed', 'conclusion': 'success'} for name in (
            'Prepare rootless browser runtime', 'Run node ui/test-browser-runtime-font.cjs',
            'Run npm test', 'Run node test-settings.cjs')]
        job = {'name': 'browser', 'run_id': 85, 'run_attempt': 2, 'head_sha': sha,
               'status': 'completed', 'conclusion': 'success', 'steps': steps}
        self.assertEqual(promotion.verify_browser_run(run, 85, 10, 13, sha), 2)
        promotion.verify_job([job], 'browser', 85, 2, sha)
        for key, value in [('workflow_id', 9), ('head_repository', None), ('head_branch', 'old'),
                           ('event', 'pull_request'), ('head_sha', 'b' * 40), ('conclusion', 'failure')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                promotion.verify_browser_run(dict(run, **{key: value}), 85, 10, 13, sha)
        for key, value in [('run_attempt', 1), ('name', 'release'), ('head_sha', 'b' * 40),
                           ('steps', steps[:-1]), ('steps', [*steps[:-1], dict(steps[-1], conclusion='skipped')])]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                promotion.verify_job([dict(job, **{key: value})], 'browser', 85, 2, sha)

    def test_only_the_same_repositories_tagged_run_for_the_exact_commit_is_eligible(self):
        sha = 'a' * 40
        run = {'id': 12, 'repository': {'id': 10}, 'head_repository': {'id': 10},
               'workflow_id': 9, 'head_sha': sha, 'head_branch': 'v0.14.8-rc.1',
               'status': 'completed', 'conclusion': 'success', 'event': 'push', 'run_attempt': 2}
        verify_run(run, 12, 10, 9, sha, '0.14.8')
        for key, value in [('id', 13), ('repository', {'id': 11}), ('head_repository', {'id': 11}),
                           ('workflow_id', 8), ('head_sha', 'b' * 40), ('head_branch', 'main'),
                           ('head_branch', 'v0.14.9-rc.1'), ('conclusion', 'failure'), ('event', 'workflow_dispatch')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                verify_run(dict(run, **{key: value}), 12, 10, 9, sha, '0.14.8')
        self.assertEqual(artifact_name(sha, 2), 'palimpsest-release-' + sha + '-2')

    def test_only_exact_regular_files_and_checksums_are_accepted(self):
        names = ('palimpsest_memory-0.14.8-py3-none-any.whl', 'palimpsest_memory-0.14.8.tar.gz',
                 'palimpsest-memory-linux-amd64.tar.gz')
        with TemporaryDirectory() as d:
            root = Path(d)
            for name in names:
                (root / name).write_text(name)
            sums = ''.join(f'{hashlib.sha256(n.encode()).hexdigest()}  {n}\n' for n in names)
            (root / 'SHA256SUMS').write_text(sums)
            self.assertEqual(verify_files(root, '0.14.8'), set(names))
            (root / names[0]).write_text('wrong bytes')
            with self.assertRaises(ValueError):
                verify_files(root, '0.14.8')
            (root / names[0]).write_text(names[0])
            (root / 'extra').touch()
            with self.assertRaises(ValueError):
                verify_files(root, '0.14.8')
            (root / 'extra').unlink()
            (root / 'SHA256SUMS').write_text(sums + sums.splitlines()[0] + '\n')
            with self.assertRaises(ValueError):
                verify_files(root, '0.14.8')


@unittest.skipUnless(shutil.which('bash') and shutil.which('jq'), 'Bash contract needs bash and jq')
class PromotionShellTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.sha = 'a' * 40
        self.version = '0.14.8'
        (self.root / 'pyproject.toml').write_text(f'[project]\nversion = "{self.version}"\n')
        (self.root / 'scripts').symlink_to(ROOT / 'scripts', target_is_directory=True)
        files = self.root / 'fixture-assets'
        files.mkdir()
        sums = []
        for name in sorted(promotion.payload_names(self.version)):
            (files / name).write_text(name)
            sums.append(f'{hashlib.sha256(name.encode()).hexdigest()}  {name}\n')
        (files / 'SHA256SUMS').write_text(''.join(sums))
        self.env = dict(os.environ, GH_TOKEN='fixture-token', RELEASE_RUN_ID='12', BROWSER_RUN_ID='13',
                        VERSION=self.version, GITHUB_SHA=self.sha, GITHUB_REPOSITORY='starhound/palimpsest-memory',
                        GITHUB_REPOSITORY_ID='10', GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REF='refs/heads/main',
                        RUNNER_TEMP=scratch.name, GITHUB_OUTPUT=str(self.root / 'output'),
                        BASH_ENV=str(self.root / 'transport.sh'), PUBLISH_REQUESTED='false',
                        GITHUB_RUN_ID='14', GITHUB_ACTOR='fixture-maintainer', FIXTURE_IMAGE='sha256:' + 'b' * 64)
        for run_id, workflow_id, job, event, ref in ((12, 9, 'release', 'push', 'v0.14.8-rc.1'),
                                                    (13, 8, 'browser', 'workflow_dispatch', 'main')):
            run = {'id': run_id, 'repository': {'id': 10}, 'head_repository': {'id': 10},
                   'workflow_id': workflow_id, 'head_sha': self.sha, 'head_branch': ref, 'event': event,
                   'status': 'completed', 'conclusion': 'success', 'run_attempt': 1}
            (self.root / f'run{run_id}.json').write_text(json.dumps(run))
            names = promotion.REQUIRED_STEPS[job] | ({'Run actions/upload-artifact@pinned'} if job == 'release' else set())
            job_data = {'name': job, 'run_id': run_id, 'run_attempt': 1, 'head_sha': self.sha,
                        'status': 'completed', 'conclusion': 'success',
                        'steps': [{'name': n, 'status': 'completed', 'conclusion': 'success'} for n in sorted(names)]}
            (self.root / f'jobs{run_id}.json').write_text(json.dumps(job_data))
        # Fake only external network/registry/git commands. BASH_ENV works on noexec temp filesystems.
        (self.root / 'transport.sh').write_text('''
git() {
  case "$1" in
    rev-parse) printf '%s\\n' "$GITHUB_SHA" ;;
    ls-remote) printf '%s\\t%s\\n' "$GITHUB_SHA" refs/heads/main "$GITHUB_SHA" "refs/tags/v$VERSION" ;;
    *) return 99 ;;
  esac
}
gh() {
  case "$*" in
    'api repos/starhound/palimpsest-memory') printf '%s\\n' '{"id":10,"full_name":"starhound/palimpsest-memory","private":false,"default_branch":"main"}' ;;
    *actions/workflows/release-gates.yml*) printf '%s\\n' 9 ;;
    *actions/workflows/local-ui.yml*) printf '%s\\n' 8 ;;
    *actions/runs/12/attempts/1/jobs*) cat jobs12.json ;;
    *actions/runs/13/attempts/1/jobs*) cat jobs13.json ;;
    *actions/runs/12/artifacts*) printf '{"name":"palimpsest-release-%s-1","id":40,"expired":false}\\n' "$GITHUB_SHA" ;;
    *actions/runs/14/approvals) printf '%s\\n' '[{"state":"approved","environments":[{"id":7,"name":"public-release"}]}]' ;;
    *actions/runs/12) cat run12.json ;;
    *actions/runs/13) cat run13.json ;;
    'run download '*) touch downloaded; cp fixture-assets/* "${@: -1}" ;;
    'api --paginate '*releases\\?per_page=100*) [[ ! -e release.json ]] || cat release.json ;;
    'release create '*) jq -n --rawfile body "${@: -1}" --arg tag "v$VERSION" '{id:51,tag_name:$tag,draft:true,prerelease:false,body:$body}' > release.json; printf 'create\\n' >> writes ;;
    'api --paginate '*releases/51/assets\\?*) for a in attached/*.json; do [[ ! -e "$a" ]] || cat "$a"; done ;;
    'api '*releases/assets/*)
      id=${2##*/}; name=$(jq -r .name "attached/$id.json"); cat "attached/$name"
      if [[ -f replace-draft && "$name" == palimpsest-memory-linux-amd64.tar.gz ]]; then
        jq '.body = "unowned draft"' release.json > edited.json; mv edited.json release.json
      fi ;;
    'api --silent --method POST '*)
      [[ " $* " == *" -H Content-Length: $(stat -c %s "${@: -1}") "* ]] || { printf 'missing upload Content-Length\\n' >&2; return 99; }
      name=${*: -3:1}; name=${name##*name=}; test ! -e "attached/$name" || return 99
      cp "${@: -1}" "attached/$name"; id=$(printf '%s\\n' attached/*.tar.gz attached/*.whl attached/SHA256SUMS | while read -r f; do [[ ! -f "$f" ]] || printf '.\\n'; done | wc -l)
      jq -n --arg name "$name" --argjson id "$id" '{name:$name,id:$id,state:"uploaded"}' > "attached/$id.json"
      printf 'upload %s\\n' "$name" >> writes ;;
    'api --silent --method PATCH '*) jq '.draft = false' release.json > edited.json; mv edited.json release.json; printf 'publish\\n' >> writes ;;
    *) printf 'unexpected gh: %s\\n' "$*" >&2; return 99 ;;
  esac
}
curl() {
  case "$*" in
    *environments/public-release/deployment-branch-policies*) printf '%s\\n' '{"total_count":1,"branch_policies":[{"name":"main","type":"branch"}]}' ;;
    *environments/public-release) printf '%s\\n' '{"id":7,"name":"public-release","protection_rules":[{"type":"required_reviewers","reviewers":[{"type":"User","reviewer":{"id":10}}]}],"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}' ;;
    *pull,push*ghcr.io/token) printf '%s\\n' 'authenticated' > active-scope; printf '%s\\n' '{"token":"authenticated"}' ;;
    *ghcr.io/token) [[ -f registry-public ]] || return 22; printf '%s\\n' 'anonymous' > active-scope; printf '%s\\n' '{"token":"anonymous"}' ;;
    *ghcr.io/v2/*/manifests/*)
      [[ "$*" == *application/vnd.oci.image.index.v1+json* && "$*" == *application/vnd.docker.distribution.manifest.list.v2+json* ]] || {
        printf '%s\\n' 'manifest query could miss an existing multi-platform tag' >&2; return 99;
      }
      local body_path="$3" header_ok=false expected="Authorization: Bearer $(<active-scope)"
      while (($# > 1)); do
        if [[ "$1" == -H && "$2" == "$expected" ]]; then header_ok=true; break; fi
        shift
      done
      [[ "$header_ok" == true ]] || { printf '%s\\n' 'manifest request did not use the issued scope token' >&2; return 99; }
      if [[ -f registry-denied ]]; then
        printf '%s\\n' '{"errors":[{"code":"DENIED"}]}' > "$body_path"; printf 403
      elif [[ -f registry-exists ]]; then
        digest=$FIXTURE_IMAGE; [[ ! -f other-image ]] || digest="sha256:$(printf '%064d' 1)"
        jq -n --arg digest "$digest" '{schemaVersion:2,config:{digest:$digest},layers:[]}' > "$body_path"
        printf 200
      else
        printf '%s\\n' '{"errors":[{"code":"NAME_UNKNOWN"}]}' > "$body_path"
        printf 404
      fi ;;
    *releases/tags/*) jq --slurpfile assets <(for f in attached/*.json; do cat "$f"; done) '.assets = $assets' release.json ;;
    *releases/download/*) name=${*: -1}; cat "attached/${name##*/}" ;;
    *) printf 'unexpected curl: %s\\n' "$*" >&2; return 99 ;;
  esac
}
docker() {
  case "$*" in
    'image load '*|'image tag '*|'image pull '*) ;;
    'image inspect '*'.Os'*'.Architecture'*) printf 'linux/amd64\\n' ;;
    'image inspect '*'.image.revision'*) printf '%s\\n' "$GITHUB_SHA" ;;
    'image inspect '*'.image.version'*) printf '%s\\n' "$VERSION" ;;
    'image inspect '*'.image.source'*) printf 'https://github.com/%s\\n' "$GITHUB_REPOSITORY" ;;
    'image inspect '*'.Id'*) printf '%s\\n' "$FIXTURE_IMAGE" ;;
    'login '*) read -r token; [[ "$token" == "$GH_TOKEN" ]] ;;
    'image push '*) touch registry-exists; printf 'push\\n' >> writes ;;
    *) printf 'unexpected docker: %s\\n' "$*" >&2; return 99 ;;
  esac
}
''')

    def invoke(self, mode='verify', **env):
        return subprocess.run(['bash', 'scripts/promote_release.sh', mode], cwd=self.root,
                              env={**self.env, **env}, capture_output=True, text=True, check=False)

    def test_recovery_verifies_artifacts_from_pinned_release_not_workflow_commit(self):
        reviewed = '14668237d17816b075e2706474c03493dffbe968'
        for filename in ('run12.json', 'run13.json', 'jobs12.json', 'jobs13.json'):
            path = self.root / filename
            path.write_text(path.read_text().replace(self.sha, reviewed))
        result = self.invoke(GITHUB_REF='refs/heads/release/ghcr-v0.14.8')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'downloaded').exists())

    def publish_env(self):
        verified = self.invoke()
        self.assertEqual(verified.returncode, 0, verified.stderr)
        bundle = (self.root / 'output').read_text().strip().removeprefix('bundle=')
        return {'PUBLISH_REQUESTED': 'true', 'APPROVED_BUNDLE': bundle}

    def test_first_private_registry_push_blocks_release_and_retry_resumes_draft_without_clobbering(self):
        (self.root / 'attached').mkdir()
        env = self.publish_env()
        first = self.invoke('publish', **env)
        self.assertNotEqual(first.returncode, 0)
        self.assertIn('not anonymously readable', first.stderr)
        self.assertEqual((self.root / 'writes').read_text().splitlines(), ['push'])
        self.assertFalse((self.root / 'release.json').exists())

        # Simulate a workflow-owned draft left with only its checksum attachment.
        (self.root / 'registry-public').touch()
        (self.root / 'release.json').write_text(json.dumps({
            'id': 51, 'tag_name': f'v{self.version}', 'draft': True, 'prerelease': False,
            'body': f'<!-- palimpsest-promotion:{self.sha} -->',
        }))
        (self.root / 'attached/1.json').write_text('{"id":1,"name":"SHA256SUMS","state":"uploaded"}')
        shutil.copyfile(self.root / 'fixture-assets/SHA256SUMS', self.root / 'attached/SHA256SUMS')
        retry = self.invoke('publish', **env)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        writes = (self.root / 'writes').read_text().splitlines()
        self.assertEqual((writes[0], writes[-1]), ('push', 'publish'))
        self.assertCountEqual(writes[1:-1], [f'upload {name}' for name in promotion.payload_names(self.version)])
        already_published = self.invoke('publish', **env)
        self.assertEqual(already_published.returncode, 0, already_published.stderr)
        self.assertEqual((self.root / 'writes').read_text().splitlines(), writes)

    def test_denied_or_conflicting_registry_version_is_not_overwritten(self):
        env = self.publish_env()
        (self.root / 'registry-denied').touch()
        result = self.invoke('publish', **env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('HTTP 403', result.stderr)
        (self.root / 'registry-denied').unlink()
        (self.root / 'registry-exists').touch()
        (self.root / 'other-image').touch()
        result = self.invoke('publish', **env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('different image', result.stderr)
        self.assertFalse((self.root / 'writes').exists())

    def test_draft_replaced_after_upload_is_not_published(self):
        for name in ('registry-exists', 'registry-public', 'replace-draft'):
            (self.root / name).touch()
        (self.root / 'attached').mkdir()
        result = self.invoke('publish', **self.publish_env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('existing release is not a promotion', result.stderr)
        self.assertNotIn('publish', (self.root / 'writes').read_text().splitlines())

    def test_read_only_verify_binds_browser_attempt_artifact_id_and_exact_checksum_bytes(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        digest = hashlib.sha256((self.root / 'fixture-assets/SHA256SUMS').read_bytes()).hexdigest()
        self.assertEqual((self.root / 'output').read_text(), f'bundle=40:1:{digest}\n')

    def test_successful_run_with_skipped_browser_step_fails_before_downloading_assets(self):
        path = self.root / 'jobs13.json'
        job = json.loads(path.read_text())
        next(step for step in job['steps'] if step['name'] == 'Run npm test')['conclusion'] = 'skipped'
        path.write_text(json.dumps(job))
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('browser job did not successfully complete: Run npm test', result.stderr)
        self.assertFalse((self.root / 'downloaded').exists())
