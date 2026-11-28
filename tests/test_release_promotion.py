import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts import verify_release_promotion as promotion
from scripts.verify_release_promotion import artifact_name, verify_files, verify_run

ROOT = Path(__file__).resolve().parents[1]
REPO = 'starhound/palimpsest-memory'
SOURCE = f'https://github.com/{REPO}'


def build_release_image_archive(path, version, sha, layer_count=2, *, architecture='amd64',
                                repo_tags=None, tamper_layer=False, extra_entry=False,
                                diff_ids=None, label_revision=None):
    """Build a realistic docker-save archive: content-addressed blobs/sha256,
    the legacy manifest.json the release gate asserts, and the OCI index and
    layout Docker 25+ writes alongside it."""
    labels = {
        'org.opencontainers.image.revision': label_revision or sha,
        'org.opencontainers.image.version': version,
        'org.opencontainers.image.source': SOURCE,
    }
    layers = []
    for index in range(layer_count):
        data = f'palimpsest layer {index} of {version}\n'.encode() * (index + 3)
        layers.append((hashlib.sha256(data).hexdigest(), data))
    root_diff_ids = diff_ids or [
        'sha256:' + hashlib.sha256(f'rootfs {index}'.encode()).hexdigest() for index in range(layer_count)]
    config = {
        'architecture': architecture, 'os': 'linux',
        'config': {'Labels': labels},
        'rootfs': {'type': 'layers', 'diff_ids': root_diff_ids},
    }
    config_bytes = json.dumps(config, separators=(',', ':')).encode()
    config_digest = hashlib.sha256(config_bytes).hexdigest()
    manifest = {
        'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
        'config': {'mediaType': 'application/vnd.oci.image.config.v1+json',
                   'digest': 'sha256:' + config_digest, 'size': len(config_bytes)},
        'layers': [{'mediaType': 'application/vnd.oci.image.rootfs.diff.tar.gzip',
                    'digest': 'sha256:' + digest, 'size': len(data)} for digest, data in layers],
    }
    manifest_bytes = json.dumps(manifest, separators=(',', ':')).encode()
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    entry = {'Config': f'blobs/sha256/{config_digest}',
             'RepoTags': repo_tags or [f'palimpsest-memory:{version}'],
             'Layers': [f'blobs/sha256/{digest}' for digest, _ in layers]}
    compat = [entry, dict(entry, RepoTags=['unrelated:1'])] if extra_entry else [entry]
    index = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json',
             'manifests': [{'mediaType': manifest['mediaType'], 'digest': 'sha256:' + manifest_digest,
                            'size': len(manifest_bytes), 'platform': {'architecture': 'amd64', 'os': 'linux'},
                            'annotations': {'org.opencontainers.image.ref.name': version}}]}
    with tarfile.open(path, 'w:gz') as tar:
        def add(name, data):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        add('oci-layout', b'{"imageLayoutVersion":"1.0.0"}')
        add('index.json', json.dumps(index).encode())
        add('manifest.json', json.dumps(compat).encode())
        add(f'blobs/sha256/{config_digest}', config_bytes)
        add(f'blobs/sha256/{manifest_digest}', manifest_bytes)
        for position, (digest, data) in enumerate(layers):
            if tamper_layer and position == len(layers) - 1:
                data += b'tampered bytes'
            add(f'blobs/sha256/{digest}', data)
    return {'config': config_digest, 'manifest': manifest_digest,
            'layers': [digest for digest, _ in layers],
            'diff_ids': root_diff_ids, 'config_bytes': config_bytes, 'manifest_bytes': manifest_bytes}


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
               'deployment_branch_policy': policy, 'can_admins_bypass': False}
        main = {'type': 'branch', 'name': 'main'}
        approved = [{'state': 'approved', 'environments': [{'id': 7, 'name': 'public-release'}]}]
        self.assertEqual(promotion.verify_environment(env, [main]), 7)
        promotion.verify_approval(approved, 7)
        for candidate in (dict(env, can_admins_bypass=True), dict(env, protection_rules=[]), dict(env, protection_rules=[dict(rule, reviewers=[])]),
                          dict(env, deployment_branch_policy=dict(policy, protected_branches=True))):
            with self.assertRaises(ValueError):
                promotion.verify_environment(candidate, [main])
        for branches in ([], [{**main, 'type': 'tag'}], [main, dict(main, name='*')]):
            with self.assertRaises(ValueError):
                promotion.verify_environment(env, branches)
        for reviews in ([], [dict(approved[0], state='rejected')],
                        [dict(approved[0], environments=[{'id': 99, 'name': 'public-release'}])],
                        [dict(approved[0], environments=[{'id': 7, 'name': 'release-v0-14-8'}])]):
            with self.subTest(reviews=reviews), self.assertRaises(ValueError):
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
            with self.subTest(key=key), self.assertRaises(ValueError):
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


class ArchiveIdentityTests(unittest.TestCase):
    """The staged archive's own bytes, not a Docker daemon image ID, are the identity."""

    sha = 'a' * 40
    version = '0.14.9'

    def test_archive_pins_content_addressed_blobs_and_release_metadata(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            archive = root / 'palimpsest-memory-linux-amd64.tar.gz'
            facts = build_release_image_archive(archive, self.version, self.sha)
            config_out = root / 'config-blob'
            result = promotion.verify_archive(archive, self.version, self.sha, SOURCE, config_out)
            self.assertEqual(result['config'], facts['config'])
            self.assertEqual(result['layers'], facts['layers'])
            self.assertEqual(result['diff_ids'], facts['diff_ids'])
            self.assertEqual(config_out.read_bytes(), facts['config_bytes'])
            self.assertEqual(hashlib.sha256(config_out.read_bytes()).hexdigest(), facts['config'])

    def test_archive_with_unpinned_or_foreign_content_fails_closed(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            archive = root / 'palimpsest-memory-linux-amd64.tar.gz'
            cases = {
                'tampered layer bytes': dict(tamper_layer=True),
                'foreign repository tag': dict(repo_tags=['other-image:0.14.9']),
                'wrong platform': dict(architecture='arm64'),
                'wrong revision label': dict(label_revision='b' * 40),
                'two image entries': dict(extra_entry=True),
                'layer and diff_id count mismatch': dict(diff_ids=['sha256:' + 'c' * 64]),
            }
            for label, kwargs in cases.items():
                with self.subTest(label=label):
                    build_release_image_archive(archive, self.version, self.sha, **kwargs)
                    with self.assertRaises(ValueError):
                        promotion.verify_archive(archive, self.version, self.sha, SOURCE, root / 'out')


class RegistryManifestTests(unittest.TestCase):
    """A registry tag must carry exactly the archive's config and layer digests."""

    def test_registry_manifest_must_carry_the_archive_content_digests(self):
        config = 'd' * 64
        layers = ['1' * 64, '2' * 64]
        manifest = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                    'config': {'mediaType': 'application/vnd.oci.image.config.v1+json',
                               'digest': f'sha256:{config}', 'size': 10980},
                    'layers': [{'mediaType': 'application/vnd.oci.image.rootfs.diff.tar.gzip',
                                'digest': f'sha256:{digest}', 'size': 64} for digest in layers]}
        promotion.verify_manifest(manifest, config, layers)
        for label, candidate in (
                ('foreign config digest',
                 dict(manifest, config=dict(manifest['config'], digest='sha256:' + 'e' * 64))),
                ('foreign layer digest',
                 dict(manifest, layers=[manifest['layers'][0],
                                        dict(manifest['layers'][1], digest='sha256:' + 'f' * 64)])),
                ('missing layer', dict(manifest, layers=manifest['layers'][:1])),
                ('reordered layers', dict(manifest, layers=manifest['layers'][::-1])),
                ('multi-manifest index', dict(manifest, manifests=[{'digest': 'sha256:' + '9' * 64}])),
                ('no config', {'schemaVersion': 2, 'layers': manifest['layers']}),
                ('not a manifest', {'schemaVersion': 1})):
            with self.subTest(label=label), self.assertRaises(ValueError):
                promotion.verify_manifest(candidate, config, layers)


@unittest.skipUnless(shutil.which('bash') and shutil.which('jq'), 'Bash contract needs bash and jq')
class PromotionShellTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.sha = 'a' * 40
        self.version = '0.14.9'
        (self.root / 'pyproject.toml').write_text(f'[project]\nversion = "{self.version}"\n')
        (self.root / 'scripts').symlink_to(ROOT / 'scripts', target_is_directory=True)
        files = self.root / 'fixture-assets'
        files.mkdir()
        archive = files / 'palimpsest-memory-linux-amd64.tar.gz'
        self.facts = build_release_image_archive(archive, self.version, self.sha, layer_count=2)
        sums = []
        for name in sorted(promotion.payload_names(self.version)):
            if name == 'palimpsest-memory-linux-amd64.tar.gz':
                digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            else:
                (files / name).write_text(name)
                digest = hashlib.sha256(name.encode()).hexdigest()
            sums.append(f'{digest}  {name}\n')
        (files / 'SHA256SUMS').write_text(''.join(sums))
        # The fake registry serves exactly the archive's own manifest and config
        # bytes, so any identity check must be derived from the staged archive.
        (self.root / 'registry-manifest.json').write_bytes(self.facts['manifest_bytes'])
        (self.root / 'registry-config-blob').write_bytes(self.facts['config_bytes'])
        (self.root / 'diff-ids.json').write_text(
            json.dumps(self.facts['diff_ids'], separators=(',', ':')))
        (self.root / 'approvals.json').write_text(json.dumps(
            [{'state': 'approved', 'user': {'id': 14285597, 'login': 'fixture-maintainer'},
              'environments': [{'id': 7, 'name': 'public-release'}]}]))
        (self.root / 'branch-policies.json').write_text(json.dumps(
            {'branch_policies': [{'id': 11, 'name': 'feat/x', 'type': 'branch'},
                                 {'id': 12, 'name': 'release/*', 'type': 'branch'}]}))
        self.env = dict(os.environ, GH_TOKEN='fixture-token', RELEASE_RUN_ID='12', BROWSER_RUN_ID='13',
                        VERSION=self.version, GITHUB_SHA=self.sha, GITHUB_REPOSITORY=REPO,
                        GITHUB_REPOSITORY_ID='10', GITHUB_EVENT_NAME='workflow_dispatch',
                        GITHUB_REF='refs/heads/main', RUNNER_TEMP=scratch.name,
                        GITHUB_OUTPUT=str(self.root / 'output'), BASH_ENV=str(self.root / 'transport.sh'),
                        PUBLISH_REQUESTED='false', GITHUB_RUN_ID='14', GITHUB_ACTOR='fixture-maintainer',
                        PUBLIC_RELEASE_ENV_ID='7')
        for run_id, workflow_id, job, event, ref in ((12, 9, 'release', 'push', 'v0.14.9-rc.1'),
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
        # The curl fake deliberately has no api.github.com settings handler: any
        # unauthenticated environment read would fail the run outright.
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
    'auth status'*) ;;
    'repo view '*) printf '%s\\n' 'starhound/palimpsest-memory' ;;
    'api user '*)
      case "$*" in
        *'--jq .login'*) printf '%s\\n' 'fixture-maintainer' ;;
        *'--jq .id'*) printf '%s\\n' '14285597' ;;
        *) printf '%s\\n' '{"login":"fixture-maintainer","id":14285597}' ;;
      esac ;;
    'api users/'*)
      case "$2" in
        users/second-maintainer) printf '%s\\n' '987654' ;;
        *) printf 'unknown reviewer login\\n' >&2; return 99 ;;
      esac ;;
    'api repos/starhound/palimpsest-memory') printf '%s\\n' '{"id":10,"full_name":"starhound/palimpsest-memory","private":false,"default_branch":"main"}' ;;
    *actions/workflows/release-gates.yml*) printf '%s\\n' 9 ;;
    *actions/workflows/local-ui.yml*) printf '%s\\n' 8 ;;
    *actions/runs/12/attempts/1/jobs*) cat jobs12.json ;;
    *actions/runs/13/attempts/1/jobs*) cat jobs13.json ;;
    *actions/runs/12/artifacts*) printf '{"name":"palimpsest-release-%s-1","id":40,"expired":false}\\n' "$GITHUB_SHA" ;;
    *actions/runs/14/approvals*) printf 'approvals\\n' >> approvals-calls; cat approvals.json ;;
    *actions/runs/12) cat run12.json ;;
    *actions/runs/13) cat run13.json ;;
    'api --silent --method PATCH '*actions/variables/*)
      value=$(printf '%s\\n' "$*" | grep -oE 'value=[0-9]+' | head -1)
      jq -n --arg v "${value#value=}" '{PUBLIC_RELEASE_ENVIRONMENT_ID: $v}' > variables.json ;;
    'api --silent --method POST '*actions/variables*)
      value=$(printf '%s\\n' "$*" | grep -oE 'value=[0-9]+' | head -1)
      jq -n --arg v "${value#value=}" '{PUBLIC_RELEASE_ENVIRONMENT_ID: $v}' > variables.json ;;
    *actions/variables/PUBLIC_RELEASE_ENVIRONMENT_ID*)
      if [[ -f variables.json ]]; then jq -r .PUBLIC_RELEASE_ENVIRONMENT_ID variables.json; else return 99; fi ;;
    'api --silent --method PUT '*environments/public-release*)
      input=
      while (($# > 1)); do
        if [[ "$1" == --input ]]; then input=$2; break; fi
        shift
      done
      if [[ -z "$input" || -f env-put-refused ]]; then printf '%s\\n' 'refused environment update' >&2; return 99; fi
      cat "$input" > env-put.json
      touch env-configured ;;
    *environments/public-release/deployment-branch-policies*)
      case "$*" in
        *'--method DELETE'*)
          id=$(printf '%s\\n' "$*" | grep -oE 'deployment-branch-policies/[0-9]+' | head -1)
          jq --argjson id "${id##*/}" 'del(.branch_policies[] | select(.id == $id))' branch-policies.json > bp.json.tmp
          mv bp.json.tmp branch-policies.json ;;
        *'--method POST'*)
          jq '.branch_policies += [{"id": 13, "name": "main", "type": "branch"}]' branch-policies.json > bp.json.tmp
          mv bp.json.tmp branch-policies.json ;;
        *) jq -c '.branch_policies[]' branch-policies.json ;;
      esac ;;
    *environments/public-release*)
      if [[ -f env-wont-converge ]]; then
        printf '%s\\n' '{"id":7,"name":"public-release","can_admins_bypass":false,"protection_rules":[{"type":"required_reviewers","reviewers":[{"type":"User","reviewer":{"id":10}}]}],"deployment_branch_policy":{"protected_branches":true,"custom_branch_policies":false}}'
      elif [[ -f env-configured ]]; then
        printf '%s\\n' '{"id":7,"name":"public-release","can_admins_bypass":false,"protection_rules":[{"type":"required_reviewers","reviewers":[{"type":"User","reviewer":{"id":10}}]}],"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}'
      else
        printf '%s\\n' 'environment not configured yet' >&2; return 99
      fi ;;
    'api '*releases/tags/*)
      jq -e '.draft == false' release.json >/dev/null || { printf 'tag read cannot see a draft\\n' >&2; return 1; }
      jq --slurpfile assets <(for f in attached/*.json; do cat "$f"; done) '.assets = $assets' release.json ;;
    'run download '*) touch downloaded; cp fixture-assets/* "${@: -1}" ;;
    'api --paginate '*releases\\?per_page=100*)
      if [[ ! -e release.json || -f hide-release-list ]]; then :; else cat release.json; fi ;;
    'api --method POST repos/starhound/palimpsest-memory/releases --input '*)
      mkdir -p attached
      jq -e --arg tag "v$VERSION" --arg sha "$GITHUB_SHA" 'select(.tag_name==$tag and .target_commitish==$sha and .draft==true and .prerelease==false) + {id:51}' "${@: -1}" > release.json || return 99
      printf 'create\\n' >> writes
      if [[ -f wrong-create-response ]]; then jq '.body = "unowned draft"' release.json; else cat release.json; fi ;;
    'release create '*) mkdir -p attached; jq -n --rawfile body "${@: -1}" --arg tag "v$VERSION" '{id:51,tag_name:$tag,draft:true,prerelease:false,body:$body}' > release.json; printf 'create\\n' >> writes ;;
    'api repos/starhound/palimpsest-memory/releases/51') printf '%s\\n' "$2" >> draft-reads; cat release.json ;;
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
    'api --silent --method PATCH repos/starhound/palimpsest-memory/releases/51 '*) jq '.draft = false' release.json > edited.json; mv edited.json release.json; printf 'publish\\n' >> writes ;;
    *) printf 'unexpected gh: %s\\n' "$*" >&2; return 99 ;;
  esac
}
curl() {
  case "$*" in
    *pull,push*ghcr.io/token) printf '%s\\n' 'authenticated' > active-scope; printf '%s\\n' '{"token":"authenticated"}' ;;
    *ghcr.io/token)
      if [[ -f registry-public ]]; then printf '%s\\n' 'anonymous' > active-scope; printf '%s\\n' '{"token":"anonymous"}';
      else return 22; fi ;;
    *ghcr.io/v2/*/manifests/*)
      [[ "$*" == *application/vnd.oci.image.index.v1+json* && "$*" == *application/vnd.docker.distribution.manifest.list.v2+json* ]] || {
        printf '%s\\n' 'manifest query could miss an existing multi-platform tag' >&2; return 99;
      }
      local body_path="$3" reference="${@: -1}" header_ok=false expected="Authorization: Bearer $(<active-scope)"
      while (($# > 1)); do
        if [[ "$1" == -H && "$2" == "$expected" ]]; then header_ok=true; break; fi
        shift
      done
      [[ "$header_ok" == true ]] || { printf '%s\\n' 'manifest request did not use the issued scope token' >&2; return 99; }
      printf '%s\\n' "$(<active-scope)" > last-bearer
      if [[ -f registry-denied ]]; then
        printf '%s\\n' '{"errors":[{"code":"DENIED"}]}' > "$body_path"; printf 403
      elif [[ "$reference" == *manifests/sha256:* ]]; then
        if [[ -f registry-index.json ]]; then cat registry-manifest.json > "$body_path"; printf 200
        else printf '%s\\n' '{"errors":[{"code":"MANIFEST_UNKNOWN"}]}' > "$body_path"; printf 404; fi
      elif [[ -f registry-index.json ]]; then
        cat registry-index.json > "$body_path"; printf 200
      elif [[ -f registry-other ]]; then
        cat registry-other.json > "$body_path"; printf 200
      elif [[ -f registry-exists ]]; then
        cat registry-manifest.json > "$body_path"; printf 200
      else
        printf '%s\\n' '{"errors":[{"code":"NAME_UNKNOWN"}]}' > "$body_path"; printf 404
      fi ;;
    *ghcr.io/v2/*/blobs/*)
      [[ " $* " == *' -fsSL --proto-redir =https '* ]] || return 99
      local blob_out= blob_ok=false expected="Authorization: Bearer $(<active-scope)"
      while (($# > 1)); do
        if [[ "$1" == --output ]]; then blob_out=$2; fi
        if [[ "$1" == -H && "$2" == "$expected" ]]; then blob_ok=true; fi
        shift
      done
      [[ -n "$blob_out" && "$blob_ok" == true && "$(<active-scope)" == anonymous ]] || { printf '%s\\n' 'blob request must use the anonymous token' >&2; return 99; }
      cat registry-config-blob > "$blob_out"
      printf '%s\\n' "$(<active-scope)" > last-bearer ;;
    *releases/download/*) name=${*: -1}; cat "attached/${name##*/}" ;;
    *) printf 'unexpected curl: %s\\n' "$*" >&2; return 99 ;;
  esac
}
docker() {
  case "$*" in
    'image load '*|'image tag '*) ;;
    'login '*) read -r token; [[ "$token" == "$GH_TOKEN" ]] ;;
    'image push '*) touch registry-exists; printf 'push\\n' >> writes ;;
    'image pull '*) printf '%s\\n' "${@: -1}" >> pulls ;;
    'image inspect '*'.Os'*'.Architecture'*) printf 'linux/amd64\\n' ;;
    'image inspect '*'.image.revision'*) printf '%s\\n' "$GITHUB_SHA" ;;
    'image inspect '*'.image.version'*) printf '%s\\n' "$VERSION" ;;
    'image inspect '*'.image.source'*) printf 'https://github.com/%s\\n' "$GITHUB_REPOSITORY" ;;
    'image inspect '*RootFS.Layers*) jq -c . diff-ids.json ;;
    'image inspect '*'.Id'*)
      printf '%s\\n' 'docker image inspect .Id must not be used for image identity' >&2; return 99 ;;
    *) printf 'unexpected docker: %s\\n' "$*" >&2; return 99 ;;
  esac
}
''')

    def invoke(self, mode='verify', *args, **env):
        return subprocess.run(['bash', 'scripts/promote_release.sh', mode, *args], cwd=self.root,
                              env={**self.env, **env}, capture_output=True, text=True, check=False)

    def publish_env(self):
        verified = self.invoke()
        self.assertEqual(verified.returncode, 0, verified.stderr)
        bundle = (self.root / 'output').read_text().strip().removeprefix('bundle=')
        return {'PUBLISH_REQUESTED': 'true', 'APPROVED_BUNDLE': bundle}

    def test_read_only_verify_binds_browser_attempt_artifact_id_and_exact_checksum_bytes(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        digest = hashlib.sha256((self.root / 'fixture-assets/SHA256SUMS').read_bytes()).hexdigest()
        self.assertEqual((self.root / 'output').read_text(), f'bundle=40:1:{digest}\n')

    def test_publish_binds_the_pinned_environment_approval_before_any_write(self):
        rehearsal = self.invoke('verify', PUBLISH_REQUESTED='true',
                                GITHUB_OUTPUT=str(self.root / 'rehearsal-output'))
        self.assertEqual(rehearsal.returncode, 0, rehearsal.stderr)
        self.assertFalse((self.root / 'approvals-calls').exists())
        (self.root / 'registry-public').touch()
        env = self.publish_env()
        result = self.invoke('publish', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual((self.root / 'approvals-calls').read_text().splitlines().count('approvals'), 1)
        for reviews in ([{'state': 'rejected', 'environments': [{'id': 7, 'name': 'public-release'}]}],
                        [{'state': 'approved', 'environments': [{'id': 99, 'name': 'public-release'}]}],
                        []):
            with self.subTest(reviews=reviews):
                (self.root / 'approvals.json').write_text(json.dumps(reviews))
                result = self.invoke('publish', **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('no explicit public-release environment approval', result.stderr)
        result = self.invoke('publish', **{**env, 'PUBLIC_RELEASE_ENV_ID': 'seven'})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('preflight', result.stderr)
        self.assertIn('PUBLIC_RELEASE_ENVIRONMENT_ID', result.stderr)
        result = self.invoke('publish', **{**env, 'PUBLIC_RELEASE_ENV_ID': ''})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('PUBLIC_RELEASE_ENVIRONMENT_ID', result.stderr)

    def test_new_draft_publishes_when_collection_does_not_show_it_yet(self):
        (self.root / 'registry-public').touch()
        (self.root / 'hide-release-list').touch()
        result = self.invoke('publish', **self.publish_env())
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads((self.root / 'release.json').read_text())['draft'], False)
        self.assertEqual((self.root / 'writes').read_text().splitlines().count('create'), 1)
        self.assertEqual((self.root / 'draft-reads').read_text().splitlines(),
                         [f'repos/{REPO}/releases/51'])

    def test_unowned_create_response_is_rejected_before_attaching_assets(self):
        (self.root / 'registry-public').touch()
        (self.root / 'wrong-create-response').touch()
        result = self.invoke('publish', **self.publish_env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('created draft identity did not match', result.stderr)
        self.assertEqual((self.root / 'writes').read_text().splitlines(), ['push', 'create'])

    def test_registry_identity_comes_from_archive_bytes_and_anonymous_pull(self):
        (self.root / 'registry-public').touch()
        env = self.publish_env()
        result = self.invoke('publish', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('push', (self.root / 'writes').read_text().splitlines())
        pulls = (self.root / 'pulls').read_text().splitlines()
        self.assertEqual(pulls, [f'ghcr.io/starhound/palimpsest-memory@sha256:{self.facts["manifest"]}'])
        self.assertEqual((self.root / 'last-bearer').read_text().strip(), 'anonymous')
        # The tag now matches the archive, so a rerun never pushes again.
        again = self.invoke('publish', **env)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual((self.root / 'pulls').read_text().splitlines(), pulls + pulls)
        # A pulled image whose layers differ from the archive cannot be published.
        (self.root / 'diff-ids.json').write_text(
            json.dumps([self.facts['diff_ids'][0], 'sha256:' + 'e' * 64], separators=(',', ':')))
        result = self.invoke('publish', **env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('pulled image layers differ from the verified archive', result.stderr)

    def test_existing_tag_with_different_content_is_refused_without_writes(self):
        env = self.publish_env()
        (self.root / 'registry-exists').touch()
        for label, mutation, message in (
                ('foreign config',
                 lambda m: m.update(config=dict(m['config'], digest='sha256:' + 'c' * 64)),
                 'different image'),
                ('foreign layers',
                 lambda m: m.update(layers=list(reversed(m['layers']))),
                 'layers differ from the verified archive')):
            with self.subTest(label=label):
                candidate = json.loads((self.root / 'registry-manifest.json').read_text())
                mutation(candidate)
                (self.root / 'registry-other.json').write_text(json.dumps(candidate))
                (self.root / 'registry-other').touch()
                result = self.invoke('publish', **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        self.assertFalse((self.root / 'writes').exists())

    def test_registry_index_tag_resolves_its_single_amd64_child(self):
        (self.root / 'registry-exists').touch()
        (self.root / 'registry-public').touch()
        index = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json',
                 'manifests': [{'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                                'digest': 'sha256:' + self.facts['manifest'],
                                'size': len(self.facts['manifest_bytes']),
                                'platform': {'architecture': 'amd64', 'os': 'linux'}}]}
        (self.root / 'registry-index.json').write_text(json.dumps(index))
        env = self.publish_env()
        result = self.invoke('publish', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('push', (self.root / 'writes').read_text().splitlines())
        self.assertEqual((self.root / 'pulls').read_text().splitlines(),
                         [f'ghcr.io/starhound/palimpsest-memory@sha256:{self.facts["manifest"]}'])
        # An index without exactly one linux/amd64 image fails closed.
        index['manifests'].append(dict(index['manifests'][0]))
        (self.root / 'registry-index.json').write_text(json.dumps(index))
        (self.root / 'pulls').unlink()
        result = self.invoke('publish', **env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('exactly one linux/amd64', result.stderr)
        self.assertFalse((self.root / 'pulls').exists())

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

    def test_denied_registry_version_is_not_overwritten(self):
        env = self.publish_env()
        (self.root / 'registry-denied').touch()
        result = self.invoke('publish', **env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('HTTP 403', result.stderr)
        self.assertFalse((self.root / 'writes').exists())

    def test_draft_replaced_after_upload_is_not_published(self):
        for name in ('registry-exists', 'registry-public', 'replace-draft'):
            (self.root / name).touch()
        (self.root / 'attached').mkdir()
        result = self.invoke('publish', **self.publish_env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('existing release is not a promotion', result.stderr)
        self.assertNotIn('publish', (self.root / 'writes').read_text().splitlines())

    def test_successful_run_with_skipped_browser_step_fails_before_downloading_assets(self):
        path = self.root / 'jobs13.json'
        job = json.loads(path.read_text())
        next(step for step in job['steps'] if step['name'] == 'Run npm test')['conclusion'] = 'skipped'
        path.write_text(json.dumps(job))
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('browser job did not successfully complete: Run npm test', result.stderr)
        self.assertFalse((self.root / 'downloaded').exists())

    def test_preflight_configures_reviewers_main_only_policy_and_pins_the_environment_id(self):
        result = self.invoke('preflight', 'second-maintainer')
        self.assertEqual(result.returncode, 0, result.stderr)
        requested = json.loads((self.root / 'env-put.json').read_text())
        self.assertEqual([reviewer['type'] for reviewer in requested['reviewers']], ['User', 'User'])
        self.assertEqual([reviewer['id'] for reviewer in requested['reviewers']], [14285597, 987654])
        self.assertFalse(requested['can_admins_bypass'])
        self.assertEqual(requested['deployment_branch_policy'],
                         {'protected_branches': False, 'custom_branch_policies': True})
        policies = json.loads((self.root / 'branch-policies.json').read_text())
        self.assertEqual([policy['name'] for policy in policies['branch_policies']], ['main'])
        self.assertEqual(json.loads((self.root / 'variables.json').read_text()),
                         {'PUBLIC_RELEASE_ENVIRONMENT_ID': '7'})
        self.assertIn('Pinned PUBLIC_RELEASE_ENVIRONMENT_ID=7', result.stdout)

        # An environment that does not converge to the contract fails the preflight.
        (self.root / 'env-wont-converge').touch()
        result = self.invoke('preflight')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('public-release must require reviewers and allow only main', result.stderr)

        # A refused environment write fails the preflight instead of pretending success.
        (self.root / 'env-wont-converge').unlink()
        (self.root / 'env-put-refused').touch()
        result = self.invoke('preflight')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cannot configure public-release', result.stderr)