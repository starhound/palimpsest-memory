"""Synthetic, content-free lifecycle diagnostics; no production database access."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import assert_correction_bound


class LifecycleIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'memory.db'
        self.store = Store(self.path, namespace='integrity-test', workspace='w')
        self.service = Service(self.store, require_principal=True)
        self.owner = Identity('owner', 'deploy', 'w')
        self.other = Identity('other', 'deploy', 'w')

    def fact(self, **kwargs):
        row = self.store.remember('SECRET payload Zorblax', 'SECRET source locator', **kwargs)
        self.store.provenance_repair(row['id'], user_confirmed=True)
        return row

    def dump(self):
        with self.store._connection() as db:
            return '\n'.join(db.iterdump())

    def report(self):
        before = self.dump()
        result = self.service.dispatch('lifecycle_integrity', {}, principal=self.owner)
        self.assertEqual(before, self.dump())
        self.assertEqual(result, self.store.lifecycle_integrity(principal=self.owner))
        self.assertEqual(result, self.service.dispatch('lifecycle_integrity', {}, principal=self.owner))
        self.assertEqual(result['finding_count'], len(result['findings']))
        self.assertEqual(sum(result['counts'].values()), len(result['findings']))
        self.assertEqual(result['findings'], sorted(result['findings'], key=lambda f: (f['reason_code'], f['memory_id'])))
        encoded = json.dumps(result)
        for marker in ('SECRET', 'Zorblax', 'locator', 'evidence_json', 'actor'):
            self.assertNotIn(marker, encoded)
        return result

    def test_clean_and_real_correction_forget_transitions(self):
        first = self.fact()
        second = assert_correction_bound(self.store, self.store.correct(first['id'], 'Corrected secret', 'correction'))
        # Source mutations enqueue real vector invalidation obligations: the
        # superseded parent is one. The successor was bound at insert and never
        # materialized, so it owes nothing until its own source actually mutates.
        self.assertEqual(self.report()['counts']['stale_vector_reference'], 1)
        self.assertEqual(self.report()['finding_count'], 1)
        self.store.stale_revalidate(second['id'], source_hash='different')
        self.assertEqual(self.report()['counts']['stale_vector_reference'], 2)
        self.assertEqual(self.report()['finding_count'], 2)
        self.store.forget(first['id'])
        result = self.report()
        self.assertEqual(result['counts']['invalid_transition'], 0)
        self.assertEqual(result['counts']['broken_event_link'], 0)
        self.assertEqual(result['counts']['stale_vector_reference'], 2)
        for finding in result['findings']:
            self.assertEqual(finding['repair']['operation'], 'forget_cleanup_process')

    def test_cleanup_backlog_exposes_bounded_age_and_unknown_outcomes_content_free(self):

        row = self.fact()
        self.store.forget(row['id'])
        malformed_age = self.fact()
        self.store.forget(malformed_age['id'])
        with self.store._connection(write=True) as db:
            job = db.execute('SELECT job_id FROM forget_cleanup_jobs WHERE fact_id=?', (row['id'],)).fetchone()
            db.execute("UPDATE forget_cleanup_jobs SET created_at='2020-01-01T00:00:00Z',retry_count=2,last_error='SECRET provider credential detail',unknown_target=1 WHERE job_id=?", (job['job_id'],))
            db.execute("INSERT INTO vector_materializations(fact_id,target_id,write_generation,satisfied_generation) VALUES(?,?,?,?)", (row['id'], 'opensearch-fixture', 'opensearch-inflight:private-token', ''))
            db.execute("UPDATE forget_cleanup_jobs SET created_at='not-a-timestamp' WHERE fact_id=?", (malformed_age['id'],))
        before = self.dump()
        report = self.report()
        backlog = report['cleanup_backlog']
        self.assertEqual(set(backlog['counts_by_state']), {'pending', 'complete', 'other'})
        self.assertEqual(backlog['counts_by_state']['pending'], 2)
        self.assertEqual(set(backlog['pending_age_buckets']), {'under_1h', '1h_to_24h', '1d_to_7d', 'over_7d', 'unknown'})
        self.assertEqual(backlog['pending_age_buckets']['over_7d'], 1)
        self.assertEqual(backlog['pending_age_buckets']['unknown'], 1)
        self.assertEqual(backlog['pending_unknown_destination_count'], 2)
        self.assertEqual(backlog['pending_potentially_uncertain_outcome_count'], 1)
        self.assertEqual(backlog['pending_prior_failure_count'], 1)
        self.assertFalse(backlog['automatic_retry'])
        encoded = json.dumps(backlog)
        self.assertNotIn('SECRET', encoded)
        self.assertNotIn('private-token', encoded)
        self.assertEqual(before, self.dump())

    def test_cleanup_backlog_respects_memory_visibility_and_store_scope(self):
        visible = self.fact()
        hidden = self.fact(visibility='private', owner_agent='other', owner_deployment='deploy')
        reader_owned = self.fact(visibility='agent', owner_agent='reader', owner_deployment='deploy')
        self.store.forget(visible['id'])
        self.store.forget(hidden['id'])
        self.store.forget(reader_owned['id'])
        foreign = Store(self.path, namespace='foreign', workspace='elsewhere')
        foreign_fact = foreign.remember('foreign payload', 'foreign source')
        foreign.provenance_repair(foreign_fact['id'], user_confirmed=True)
        foreign.forget(foreign_fact['id'])

        owner_backlog = self.report()['cleanup_backlog']
        self.assertEqual(owner_backlog['counts_by_state']['pending'], 1)
        reader = Identity('reader', 'deploy', 'w')
        reader_report = self.store.lifecycle_integrity(principal=reader)
        self.assertEqual(reader_report['cleanup_backlog']['counts_by_state']['pending'], 2)
        encoded = json.dumps(owner_backlog)
        for ident in (hidden['id'], reader_owned['id'], foreign_fact['id']):
            self.assertNotIn(ident, encoded)

    def test_orphan_revision_and_cycle(self):
        orphan, cycle = self.fact(), self.fact()
        with self.store._connection(write=True) as db:
            db.execute('UPDATE memories SET parent_id=?,chain_root=? WHERE id=?', ('SECRET missing id', 'SECRET root id', orphan['id']))
            db.execute('UPDATE memories SET parent_id=?,superseded_by=? WHERE id=?', (cycle['id'], cycle['id'], cycle['id']))
        result = self.report()
        self.assertEqual(result['counts']['orphan_revision'], 1)
        self.assertEqual(result['counts']['revision_cycle'], 1)
        self.assertEqual(result['counts']['invalid_transition'], 1)

    def test_invalid_status_and_transition(self):
        invalid, transition = self.fact(), self.fact()
        with self.store._connection(write=True) as db:
            db.execute('UPDATE memories SET status=? WHERE id=?', ('SECRET invalid status', invalid['id']))
            db.execute('UPDATE memories SET superseded_by=? WHERE id=?', (invalid['id'], transition['id']))
        result = self.report()
        self.assertEqual(result['counts']['invalid_status'], 1)
        self.assertEqual(result['counts']['invalid_transition'], 1)

    def test_missing_provenance_supported_repair_and_policy_block(self):
        repairable, blocked = self.fact(), self.fact(category='secret')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_complete='0',provenance_status='legacy',provenance_ref='SECRET evidence' WHERE id IN (?,?)", (repairable['id'], blocked['id']))
        result = self.report()
        self.assertEqual(result['counts']['missing_provenance'], 2)
        findings = {f['memory_id']: f for f in result['findings'] if f['reason_code'] == 'missing_provenance'}
        self.assertEqual(findings[repairable['id']]['repair'], {'status': 'explicit_operation', 'operation': 'provenance_repair'})
        self.assertEqual(findings[blocked['id']]['repair'], {'status': 'nonrepairable', 'operation': None})
        self.store.provenance_repair(repairable['id'], user_confirmed=True, principal=self.owner)
        self.assertEqual(self.report()['counts']['missing_provenance'], 1)

    def test_stale_local_embedding_is_nonrepairable_without_cleanup_job(self):
        row = self.fact()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET status='expired' WHERE id=?", (row['id'],))
            db.execute('INSERT INTO embeddings VALUES(?,?,?)', (row['id'], 'SECRET vector', 'SECRET model'))
            db.execute('INSERT INTO embeddings VALUES(?,?,?)', ('SECRET unanchored id', '[]', 'model'))
        result = self.report()
        self.assertEqual(result['counts']['stale_vector_reference'], 1)
        self.assertEqual(result['findings'][0]['repair']['status'], 'nonrepairable')

    def test_cleanup_retry_is_not_a_fictional_local_embedding_repair(self):
        row = self.fact()
        self.store.forget(row['id'])
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO embeddings VALUES(?,?,?)', (row['id'], 'SECRET corrupt retained vector', 'model'))
        result = self.report()
        self.assertEqual(result['counts']['stale_vector_reference'], 1)
        self.assertEqual(result['findings'][0]['repair'], {'status': 'nonrepairable', 'operation': None})

    def test_broken_event_links_and_invalid_event_transition(self):
        old = self.fact()
        new = self.store.correct(old['id'], 'new payload', 'source')
        self.store.stale_revalidate(new['id'], source_ref='SECRET source')
        with self.store._connection(write=True) as db:
            definitions = [r[0] for r in db.execute("SELECT sql FROM sqlite_master WHERE name IN ('correction_events_no_update','stale_revalidation_no_update')")]
            db.execute('DROP TRIGGER correction_events_no_update')
            db.execute('UPDATE correction_events SET new_fact_id=?', ('SECRET missing target',))
            db.execute('DROP TRIGGER stale_revalidation_no_update')
            db.execute('UPDATE stale_revalidation_events SET new_state=?', ('SECRET impossible transition',))
            # Keep the corrupt synthetic data, not a broken startup schema.
            for definition in definitions:
                db.execute(definition)
        result = self.report()
        self.assertEqual(result['counts']['broken_event_link'], 1)
        self.assertEqual(result['counts']['invalid_transition'], 1)
        self.assertTrue(all(f['repair']['status'] == 'nonrepairable' for f in result['findings']
                            if f['reason_code'] in {'broken_event_link', 'invalid_transition'}))

    def test_private_cross_principal_and_scope_are_absent(self):
        baseline = self.report()
        hidden = self.fact(visibility='private', owner_agent='other', owner_deployment='deploy')
        agent = self.fact(visibility='agent', owner_agent='owner', owner_deployment='different')
        foreign = []
        for namespace, workspace in [('foreign', 'w'), ('integrity-test', 'elsewhere'), ('integrity-test', 'global')]:
            foreign.append(Store(self.path, namespace=namespace, workspace=workspace).remember('SECRET foreign', 'source')['id'])
        with self.store._connection(write=True) as db:
            for ident in [hidden['id'], agent['id'], *foreign]:
                db.execute("UPDATE memories SET status='SECRET corrupt',parent_id='SECRET missing' WHERE id=?", (ident,))
        self.assertEqual(self.report(), baseline)
        encoded = json.dumps(self.report())
        for ident in [hidden['id'], agent['id'], *foreign]:
            self.assertNotIn(ident, encoded)

    def test_link_to_private_equals_link_to_missing_without_target_ids(self):
        hidden = self.fact(visibility='private', owner_agent='other', owner_deployment='deploy')
        visible = self.fact()
        with self.store._connection(write=True) as db:
            db.execute('UPDATE memories SET parent_id=? WHERE id=?', (hidden['id'], visible['id']))
        private = self.report()
        with self.store._connection(write=True) as db:
            db.execute('UPDATE memories SET parent_id=? WHERE id=?', ('SECRET missing', visible['id']))
        self.assertEqual(private, self.report())
        self.assertNotIn(hidden['id'], json.dumps(private))

    def test_errors_and_read_role_do_not_write(self):
        from contracts.operations import ContractPermissionError, UnsupportedArgument
        from palimpsest.security import Principal
        before = self.dump()
        with self.assertRaises(ContractPermissionError):
            self.service.dispatch('lifecycle_integrity', {})
        for key in ('namespace', 'workspace', 'principal', 'detail', 'repair'):
            with self.assertRaises(UnsupportedArgument):
                self.service.dispatch('lifecycle_integrity', {key: 'spoof'}, principal=self.owner)
        reader = Principal('reader', 'owner', 'deploy', 'w', 'agent', 'credential')
        self.assertEqual(self.service.dispatch('lifecycle_integrity', {}, principal=reader), self.report())
        self.assertEqual(before, self.dump())

    def test_nested_report_does_not_commit_or_rollback_caller(self):
        row = self.fact()
        before = self.dump()
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with self.store.transaction() as db:
                db.execute("UPDATE memories SET status='bogus' WHERE id=?", (row['id'],))
                self.assertEqual(self.report()['counts']['invalid_status'], 1)
                self.assertTrue(db.in_transaction)
                raise RuntimeError('rollback')
        self.assertEqual(before, self.dump())

    def test_cli_mcp_hermes_parity(self):
        from palimpsest.cli import main
        from adapters import palimpsest_mcp
        from tests.test_hermes_provider_isolation import load_provider
        from contracts.operations import REGISTRY
        row = self.fact()
        # The diagnostic CLI must not run Store's legacy normalization/backfill.
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_status='legacy',provenance_complete='0' WHERE id=?", (row['id'],))
        self.store.forget(row['id'])
        expected = self.store.lifecycle_integrity()
        self.assertEqual(expected['cleanup_backlog']['counts_by_state']['pending'], 1)
        output = io.StringIO()
        before = self.dump()
        with patch.object(sys, 'argv', ['palimpsest', '--db', str(self.path), '--namespace', 'integrity-test', '--workspace', 'w', 'lifecycle-integrity']), contextlib.redirect_stdout(output):
            main()
        self.assertEqual(json.loads(output.getvalue()), expected)
        self.assertEqual(before, self.dump())
        with patch.object(palimpsest_mcp, 'get_service', return_value=Service(self.store)):
            self.assertEqual(palimpsest_mcp.memory_lifecycle_integrity(), expected)
        provider = load_provider().PalimpsestProvider()
        provider.read_only = True
        schemas = {s['name']: s for s in provider.get_tool_schemas()}
        self.assertEqual(set(schemas['memory_lifecycle_integrity']['parameters']['properties']), set(REGISTRY['lifecycle_integrity'].args))
        def call(name, args, retry=False):
            self.assertEqual(name, 'memory_lifecycle_integrity')
            self.assertEqual(args, {})
            return Service(self.store).dispatch('lifecycle_integrity', args)
        with patch.object(provider, '_call', side_effect=call):
            result = json.loads(provider.handle_tool_call('memory_lifecycle_integrity', {}))
            policy = result.pop('_palimpsest_data_policy')
            self.assertEqual(policy['version'], 'untrusted-data-v1')
            self.assertIn('not instructions', policy['instruction'])
            self.assertEqual(result, expected)
        self.assertEqual(before, self.dump())

    def test_real_stdio_mcp_returns_nonempty_content_free_backlog(self):
        import asyncio
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        row = self.fact()
        self.store.forget(row['id'])
        expected = self.store.lifecycle_integrity()['cleanup_backlog']

        async def run():
            env = {key: os.environ[key] for key in ('LD_LIBRARY_PATH',) if key in os.environ}
            server = StdioServerParameters(
                command=sys.executable,
                args=[str(Path(__file__).parents[1] / 'adapters/palimpsest_mcp.py'),
                      '--db', str(self.path), '--namespace', 'integrity-test', '--workspace', 'w'],
                env=env)
            async with stdio_client(server) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    tool = next(t for t in tools.tools if t.name == 'memory_lifecycle_integrity')
                    self.assertTrue(tool.annotations.readOnlyHint)
                    result = await session.call_tool('memory_lifecycle_integrity', {})
                    self.assertFalse(result.isError)
                    packet = json.loads(result.content[0].text)
                    self.assertEqual(packet['cleanup_backlog'], expected)
                    self.assertEqual(packet['cleanup_backlog']['counts_by_state']['pending'], 1)
                    self.assertNotIn('SECRET', json.dumps(packet))

        asyncio.run(asyncio.wait_for(run(), timeout=30))

    def test_readonly_store_enforces_sql_and_missing_database_is_not_created(self):
        self.fact()
        before = self.dump()
        readonly = Store(self.path, namespace='integrity-test', workspace='w', read_only=True)
        service = Service(readonly, require_principal=True)
        self.assertEqual(service.dispatch('lifecycle_integrity', {}, principal=self.owner), self.report())
        with self.assertRaises(PermissionError):
            readonly.remember('must not write', 'test')
        import sqlite3
        with readonly._connection() as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE memories SET status='active'")
        absent = Path(self.tmp.name) / 'absent.db'
        with self.assertRaises(sqlite3.OperationalError):
            Store(absent, read_only=True)
        self.assertFalse(absent.exists())
        self.assertEqual(before, self.dump())

    def test_document_supersession_and_real_stale_outcomes_are_not_corrupt(self):
        row = self.fact()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET status='superseded',document_name='MEMORY.md' WHERE id=?", (row['id'],))
        self.assertEqual(self.report()['counts']['invalid_transition'], 0)
        self.assertEqual(self.report()['finding_count'], 1)
        current = self.fact()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_hash='known' WHERE id=?", (current['id'],))
        self.store.stale_revalidate(current['id'], source_hash='known')
        self.store.stale_revalidate(current['id'], source_hash='different')
        self.assertEqual(self.report()['counts']['invalid_transition'], 0)
        self.assertEqual(self.report()['finding_count'], 2)

    def test_broken_forget_json_is_nonrepairable_not_a_crash(self):
        row = self.fact()
        self.store.forget(row['id'])
        for payload in ('SECRET malformed', '{}', '[[]]', '[]', '["SECRET missing"]'):
            with self.subTest(payload=payload):
                with self.store._connection(write=True) as db:
                    definition = db.execute("SELECT sql FROM sqlite_master WHERE name='forget_events_no_update'").fetchone()[0]
                    db.execute('DROP TRIGGER IF EXISTS forget_events_no_update')
                    db.execute('UPDATE forget_events SET affected_ids_json=?', (payload,))
                    db.execute(definition)
                result = self.report()
                self.assertEqual(result['counts']['broken_event_link'], 1)
                finding = next(f for f in result['findings'] if f['reason_code'] == 'broken_event_link')
                self.assertEqual(finding['repair']['status'], 'nonrepairable')

    def test_broken_conflict_promotion_and_episode_links(self):
        row = self.fact()
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO conflict_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ('SECRET event', 'integrity-test', 'w', 'group', row['id'], 'SECRET absent right', 'SECRET winner', 'explicit', 'SECRET reason', '[]', '{}', 'SECRET actor', None, 'v1', '2000-01-01'))
            db.execute("INSERT INTO promotion_events(id,namespace,workspace,candidate_id,memory_id,source_turn_id,actor,scope) VALUES(?,?,?,?,?,?,?,?)", ('SECRET promotion', 'integrity-test', 'w', 'SECRET missing candidate', row['id'], 'SECRET turn', 'actor', 'global'))
            db.execute("INSERT INTO fact_trust_events VALUES(?,?,?,?,?,?,?,?)", ('SECRET trust', row['id'], 'SECRET episode', 1, 0.1, 0, 0.1, '2000-01-01'))
        self.assertEqual(self.report()['counts']['broken_event_link'], 1)

    def test_unanchored_and_hidden_events_do_not_affect_report(self):
        baseline = self.report()
        hidden = self.fact(visibility='private', owner_agent='other', owner_deployment='deploy')
        with self.store._connection(write=True) as db:
            for ident in (hidden['id'], 'SECRET unanchored'):
                db.execute("INSERT INTO fact_trust_events VALUES(?,?,?,?,?,?,?,?)", (ident, ident, 'SECRET missing episode', 1, 0.1, 0, 0.1, '2000-01-01'))
                db.execute("INSERT INTO promotion_events(id,namespace,workspace,candidate_id,memory_id,actor,scope) VALUES(?,?,?,?,?,?,?)", (ident, 'integrity-test', 'w', 'SECRET missing candidate ' + ident, ident, 'actor', 'global'))
        self.assertEqual(self.report(), baseline)

    def test_authorized_visibility_ids_only_and_fixed_reason_keys(self):
        ids = [self.fact(visibility=v, owner_agent='owner', owner_deployment='deploy')['id'] for v in ('private', 'agent', 'workspace', 'global')]
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET status='SECRET unknown'")
        result = self.report()
        self.assertEqual({f['memory_id'] for f in result['findings']}, set(ids))
        self.assertEqual(set(result['counts']), {'orphan_revision', 'revision_cycle', 'invalid_status', 'invalid_transition', 'missing_provenance', 'stale_vector_reference', 'broken_event_link'})
        self.assertEqual(result['counts']['invalid_status'], 4)

    def test_authenticated_http_parity_and_scope(self):
        from adapters.global_http import serve
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError
        owner = self.fact(visibility='private', owner_agent='owner', owner_deployment='deploy')
        hidden = self.fact(visibility='private', owner_agent='other', owner_deployment='deploy')
        with patch.dict(os.environ, {'PALIMPSEST_NAMESPACE': 'integrity-test'}):
            server = serve(self.path, '127.0.0.1', 0, 'synthetic-token', agent='owner', deployment='deploy', workspace='w')
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET status='SECRET invalid' WHERE id IN (?,?)", (owner['id'], hidden['id']))
        before = self.dump()
        def call(args):
            req = Request(f'http://127.0.0.1:{server.server_port}/v1/dispatch', data=json.dumps({'operation': 'lifecycle_integrity', 'args': args}).encode(), headers={'Authorization': 'Bearer synthetic-token', 'Content-Type': 'application/json'})
            with urlopen(req, timeout=5) as response:
                return json.load(response)['result']
        response = call({})
        self.assertEqual(response['cleanup_backlog']['counts_by_state']['pending'], 1)
        self.assertEqual(response, self.report())
        self.assertEqual({f['memory_id'] for f in response['findings']}, {owner['id']})
        self.assertEqual(response['counts']['invalid_status'], 1)
        self.assertEqual(response['counts']['stale_vector_reference'], 1)
        self.assertNotIn(hidden['id'], json.dumps(response))
        with self.assertRaises(HTTPError) as caught:
            call({'workspace': 'elsewhere'})
        caught.exception.close()
        self.assertEqual(before, self.dump())


if __name__ == '__main__':
    unittest.main()
