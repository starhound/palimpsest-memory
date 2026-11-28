"""Advertised-family contract acceptance. No production data or live vendor claim."""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time
import unittest

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
MATRIX={'durable-evidence': ['test_provenance_classification_contract', 'test_correction_provenance_binding', 'test_temporal_intervals'], 'reviewed-capture': ['test_candidate_capture', 'test_capture_provenance_binding', 'test_capture_consent_boundaries'], 'conflict-and-freshness': ['test_authority_conflicts', 'test_freshness_policy'], 'retention-and-forget': ['test_retention_completion_fences', 'test_retention_receipts'], 'working-context': ['test_typed_working_memory', 'test_session_scope_isolation', 'test_session_handoff_boundaries'], 'outcome-learning': ['test_p2_operations', 'test_rehearsal_http_idempotency'], 'code-intelligence': ['test_coding_tools', 'test_coding_transports', 'test_coding_installer'], 'public-adapter-contracts': ['test_mcp_lifecycle_contract', 'test_mcp_idempotency_replay', 'test_schema_cross_surface', 'test_context_full_loop'], 'recovery': ['test_recovery_drill', 'test_recovery_attribution_key', 'test_recovery_capture_key'], 'derived-backend-fixtures': ['test_mongo_native_backend', 'test_weaviate_native_backend', 'test_native_search_backends', 'test_backend_projection', 'test_native_vendor_safeguards']}


# These supplement the original ten families with the subsequently shipped
# source engine, native BSC representation and operational boundaries.
MATRIX.update({
    'repository-ingestion-bounds': ['test_repository_ingestion_deadline', 'test_parser_worker',
        'test_parser_adversarial', 'test_code_untracked_ingestion', 'test_exclusion_policy_receipts',
        'test_code_index_rename_reconciliation', 'test_self_index_cli'],
    'native-bsc-memory': ['test_native_hms_foundation', 'test_default_bsc_routing'],
    'source-indexing-and-access': ['test_knowledge_sources', 'test_knowledge_git',
        'test_source_refresh', 'test_source_policy', 'test_knowledge_scope', 'test_knowledge_boundary',
        'test_knowledge_access_adversarial', 'test_code_scope_preview',
        'test_repository_registration_core', 'test_repository_registration_http'],
    'source-account-connectors': ['test_knowledge_accounts', 'test_knowledge_connectors',
        'test_knowledge_public_api', 'test_github_device_http_integration', 'test_owned_process'],
    'sphere-representation-and-activity': ['test_atlas_representations',
        'test_graph_request_activity', 'test_graph_subscriptions'],
    'bounded-mcp-draining': ['test_mcp_http_drain_config', 'test_mcp_queue_drain',
        'test_mcp_drain_wait'],
    'deployment-planning': ['test_deployment_plan'],
    'ci-runner-boundaries': ['test_release_runner_boundaries', 'test_release_contract', 'test_ci_runner_routing'],
})

def inventory():
    rows=[];seen=set()
    loader=unittest.TestLoader()
    def flatten(suite):
        for test in suite:
            if isinstance(test,unittest.TestSuite):yield from flatten(test)
            else:yield test
    for family,modules in MATRIX.items():
        ids=[]
        for module in modules:
            assert (ROOT/'tests'/(module+'.py')).is_file(),module
            for test in flatten(loader.loadTestsFromName('tests.'+module)):
                ident=test.id()
                if ident in seen:raise ValueError('duplicate selected test '+ident)
                seen.add(ident);ids.append(ident)
        rows.append({'family':family,'modules':modules,'test_ids':sorted(ids)})
    if loader.errors:raise ValueError('test inventory failed')
    return rows

def run(output):
    if subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT, text=True).strip():
        raise ValueError('Commit tracked changes before binding acceptance to a source revision')
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    report={'version':'feature-acceptance-v2','commit':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
        'tree':subprocess.check_output(['git','rev-parse','HEAD^{tree}'],cwd=ROOT,text=True).strip(),
        'project_version':re.search(r'^version = "([^"]+)"', (ROOT/'pyproject.toml').read_text(), re.MULTILINE).group(1),
        'tracked_source_clean':True,
        'families_expected':list(MATRIX),
        'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'families':[],
        'limits':['contract regressions, not all possible operation inputs','vendor fixtures are not live acceptance','task gain and production activation are separate','skipped tests do not count as exercised']}
    env=dict(os.environ,PYTHONPATH=str(ROOT));env.pop('REMOTE_GPU_EMBEDDING_URL',None);env.pop('PALIMPSEST_EMBEDDING_ENABLED',None)
    env.setdefault('PALIMPSEST_HERMES_SOURCE', str(ROOT / '.ci-hermes-source'))
    for entry in inventory():
        command=[sys.executable,'-m','unittest',*['tests.'+m for m in entry['modules']],'-q']
        start=time.monotonic();log=output/(entry['family']+'.log')
        with log.open('w') as handle:
            try:
                result=subprocess.run(command,cwd=ROOT,env=env,stdout=handle,stderr=subprocess.STDOUT,timeout=240)
                exit_code=result.returncode
            except subprocess.TimeoutExpired:
                exit_code=124
                handle.write('\nFamily exceeded its 240-second execution deadline.\n')
        text=log.read_text()
        matches=re.findall(r'Ran (\d+) tests? in ([0-9.]+)s',text)
        last=matches[-1] if matches else None
        skips=re.findall(r'skipped=(\d+)',text)
        row={**entry,'command':command,'exit_code':exit_code,'tests_run':int(last[0]) if last else None,
            'skipped':int(skips[-1]) if skips else 0,'seconds':round(time.monotonic()-start,3),'resource_warning':'ResourceWarning' in text,
            'log':log.name,'log_sha256':hashlib.sha256(log.read_bytes()).hexdigest(),
            'passed':exit_code==0 and last is not None and int(last[0])==len(entry['test_ids']) and not skips and 'OK' in text}
        report['families'].append(row)
        report['passed']=len(report['families'])==len(MATRIX) and all(x['passed'] for x in report['families'])
        (output/'report.json').write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps({k:row[k] for k in ['family','tests_run','skipped','exit_code','passed']}),flush=True)
    assert sum(len(r['test_ids']) for r in report['families'])==len({i for r in report['families'] for i in r['test_ids']})
    report['source_unchanged_after_run'] = (
        subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip() == report['commit']
        and not subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=ROOT, text=True).strip()
    )
    if not report['source_unchanged_after_run']:
        report['tracked_source_clean'] = False
        report['passed'] = False
    (output/'report.json').write_text(json.dumps(report,indent=2)+'\n')
    return report

def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    result=run(args.output);return 0 if result['passed'] else 1

if __name__=='__main__':raise SystemExit(main())
