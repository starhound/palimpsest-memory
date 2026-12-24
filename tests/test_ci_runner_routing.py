"""Required checks use portable runners and isolate privileged build work."""
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
class KubernetesWorkflowTests(unittest.TestCase):
 def test_required_jobs_use_pool_and_reject_foreign_fork_code(self):
  for name in ('pull-request.yml','docs.yml','local-ui.yml','lint.yml'):
   with self.subTest(workflow=name):
    text=(ROOT/'.github/workflows'/name).read_text()
    self.assertIn("runs-on: ${{ vars.PALIMPSEST_CI_RUNNER || 'ubuntu-24.04' }}",text)
    self.assertIn('github.event.pull_request.head.repo.full_name == github.repository',text)
    self.assertIn('persist-credentials: false',text)
 def test_ui_does_not_require_privileged_package_install(self):
  text=(ROOT/'.github/workflows/local-ui.yml').read_text()
  self.assertNotIn('--with-deps',text)
  self.assertIn('npx --no-install playwright install chromium',text)
  self.assertIn('TMPDIR: ${{ runner.temp }}',text)
  self.assertIn('test-settings.cjs',text)
  consumer=(ROOT/'scripts/use-browser-runtime-artifact.sh').read_text()
  self.assertIn('bash "$repo_root/scripts/prepare-browser-libs.sh"',consumer)
  script=(ROOT/'scripts/prepare-browser-libs.sh').read_text()
  self.assertIn('--download-only',script)
  self.assertIn('--reinstall',script)
  self.assertIn('dpkg-deb --extract',script)
  self.assertNotIn('sudo',script)
  self.assertNotIn('--allow-unauthenticated',script)
 def test_pinned_study_fetch_uses_ephemeral_read_token_without_persisting_checkout_credentials(self):
  text=(ROOT/'.github/workflows/local-ui.yml').read_text()
  self.assertIn('persist-credentials: false',text)
  if '      - name: Fetch the pinned repository study snapshot\n' not in text:
   # The public source-only snapshot deliberately omits the cross-history fetch
   # of the frozen brain-map study revision (that commit belongs to
   # pre-sanitization private ancestry), so this workflow contract only applies
   # to a downstream checkout that still fetches it.
   self.skipTest('public snapshot intentionally omits the pinned study snapshot fetch step')
  fetch=text.split('      - name: Fetch the pinned repository study snapshot\n',1)[1].split('      - uses: actions/setup-node@',1)[0]
  self.assertIn('timeout-minutes: 2',fetch)
  self.assertIn('GH_TOKEN: ${{ github.token }}',fetch)
  self.assertIn('from evaluation.repository_brainmap_study import SOURCE_REVISION',fetch)
  self.assertIn('git fetch --no-tags --depth=1 origin "$STUDY_SOURCE_REVISION"',fetch)
  self.assertIn('GIT_CONFIG_COUNT=1',fetch)
  self.assertIn('GIT_CONFIG_KEY_0=http.https://github.com/.extraheader',fetch)
  self.assertIn('GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $auth_header"',fetch)
  self.assertIn('GIT_TERMINAL_PROMPT=0',fetch)
  self.assertIn("printf 'x-access-token:%s' \"$GH_TOKEN\" | base64",fetch)
  self.assertIn('unset auth_header GH_TOKEN',fetch)
  self.assertNotIn('git config --global',fetch)
  self.assertNotIn('git remote set-url',fetch)
  self.assertNotIn('echo "$auth_header"',fetch)
  self.assertNotIn('set -x',fetch)
  # The access token is injected only into the bounded fetch step; checkout
  # remains unauthenticated and cannot leave an authorization header behind.
  self.assertNotIn('GH_TOKEN: ${{ github.token }}',text.split('      - name: Fetch the pinned repository study snapshot\n',1)[0])
  self.assertIn('STUDY_SOURCE_REVISION:evaluation/replay_harness.py',fetch)
 def test_single_python314_lane_and_existing_checks_are_preserved(self):
  text=(ROOT/'.github/workflows/pull-request.yml').read_text()
  self.assertIn("python: ['3.14']",text)
  self.assertNotIn('unittest discover -s tests',text)
  self.assertEqual(text.count('python scripts/run_discovery.py '),1)
  self.assertIn('--base-sha "$PR_BASE_SHA" --head-sha "$PR_HEAD_SHA"',text)
  self.assertIn('PR_BASE_SHA: ${{ github.event.pull_request.base.sha }}',text)
  self.assertIn('PR_HEAD_SHA: ${{ github.event.pull_request.head.sha }}',text)
  release=(ROOT/'.github/workflows/release-gates.yml').read_text()
  self.assertIn('unittest discover -s tests',release)
  self.assertIn('unittest discover -s evaluation',text)
  self.assertIn('scripts/evaluate.py',text)
  self.assertIn('Run complete test discovery\n        timeout-minutes: 15',text)
  self.assertIn('cancel-in-progress: true',text)
  self.assertIn('github.event.pull_request.number || github.run_id',text)
  self.assertNotIn('Run the complete test suite',text)
  self.assertIn('scripts/check_release_contract.py',text)
  self.assertNotIn('continue-on-error',text)

 def test_core_budget_leaves_time_for_checks_after_discovery_and_execution(self):
  import re
  text=(ROOT/'.github/workflows/pull-request.yml').read_text().split('\n  core:\n',1)[1]
  budget=re.search(r'^    timeout-minutes: (\d+)$',text,re.M)
  if budget is None:self.fail('core must have a job deadline')
  job=int(budget.group(1))
  limits=[]
  for step in ('Run complete test discovery',):
   timeout=re.search(rf'^      - name: {step}\n        timeout-minutes: (\d+)$',text,re.M)
   if timeout is None:self.fail(step+' must have its own deadline')
   limits.append(int(timeout.group(1)))
  self.assertGreaterEqual(job-sum(limits),5,'reserve time for setup and post-suite checks')
  self.assertLessEqual(job,30,'core must remain bounded')

 def test_superseded_pr_runs_are_cancelled_per_workflow_only(self):
  import yaml
  for name in ('pull-request','lint','docs','hermes-native','engine-smoke'):
   with self.subTest(name=name):
    workflow=yaml.safe_load((ROOT/f'.github/workflows/{name}.yml').read_text())
    self.assertEqual(workflow['concurrency'],{
      'group':{'pull-request':'acceptance-', 'hermes-native':'native-'}.get(name,'')+'${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}',
      'cancel-in-progress':True})

 def test_smoke_does_not_duplicate_topic_push_and_pr(self):
  import yaml
  workflow=yaml.load((ROOT/'.github/workflows/engine-smoke.yml').read_text(),Loader=yaml.BaseLoader)
  self.assertIn('pull_request',workflow['on'])
  self.assertIn('workflow_dispatch',workflow['on'])
  self.assertEqual(workflow['on']['push']['branches'],['main'])

 def test_disposable_sqlite_fixtures_respect_tempdir(self):
  import ast
  # These tests exercise logical contracts, not crash/power-loss durability.
  # The suite's configured temporary directory must not be bypassed.
  fixtures=('test_session_scope_isolation.py','test_rehearsal_audit.py',
            'test_rehearsal_http_idempotency.py','test_global_server.py',
            'test_conflict_maintenance.py','test_global_http.py',
            'test_hybrid_memory.py','test_lifecycle_summary.py',
            'test_unified_usefulness.py','test_hms_vector_fusion.py')
  for name in fixtures:
   with self.subTest(fixture=name):
    tree=ast.parse((ROOT/'tests'/name).read_text())
    for node in ast.walk(tree):
     if not isinstance(node,ast.Call):
      continue
     if not isinstance(node.func,ast.Attribute) or node.func.attr!='TemporaryDirectory':
      continue
     self.assertFalse(any(kw.arg=='dir' and isinstance(kw.value,ast.Constant)
                          and kw.value.value=='/tmp' for kw in node.keywords),
                      f'{name}:{node.lineno} bypasses configured temporary storage')

 def test_all_python_setup_steps_and_runtime_target_314(self):
  import re
  # Check every workflow so docs/lint/browser/adapters cannot drift silently.
  workflows=sorted((ROOT/'.github/workflows').glob('*.yml'))
  self.assertTrue(workflows)
  for workflow in workflows:
   text=workflow.read_text()
   for value in re.findall(r"python-version:\s*([^\n]+)",text):
    with self.subTest(workflow=workflow.name,value=value):
     self.assertIn(value.strip(),("'3.14'",'"3.14"','${{ matrix.python }}'))
   for values in re.findall(r"python:\s*(\[[^\n]+\])",text):
    with self.subTest(workflow=workflow.name,matrix=values):
     self.assertEqual(values,"['3.14']")
  stages=re.findall(r'^FROM ([^\n]+)',(ROOT/'Dockerfile').read_text(),re.MULTILINE)
  self.assertTrue(stages)
  # A separate compiled-CLI build stage may precede the Python runtime.
  self.assertEqual(stages[-1],'python:3.14-slim')
  self.assertEqual([stage for stage in stages if stage.startswith('python:')],
                   ['python:3.14-slim'])

 def test_benchmark_probe_matrix_honors_python314_only_policy(self):
  import re
  text=(ROOT/'.github/workflows/pull-request.yml').read_text()
  probe=text.split('  benchmark-reproducibility:',1)[1].split('  core:',1)[0]
  self.assertEqual(re.findall(r"python:\s*(\[[^\n]+\])",probe),["['3.14']"])
  self.assertIn('python -m unittest tests.test_benchmark_reproducibility -v',probe)
  self.assertNotIn('continue-on-error',probe)
