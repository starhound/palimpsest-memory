"""Synthetic loopback lifecycle acceptance; never contacts a vendor deployment."""
import copy

import os
import ssl
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.research import ResearchLayer
from palimpsest.store import Store
from tests.test_native_search_backends import SearchNode
from tests.test_vector_provenance import StubProvider


class LifecycleNode(SearchNode):
    def _segments(self):
        return [s for s in urlsplit(self.path).path.split('/') if s]

    def do_GET(self):
        if self.path == '/':
            self._record(None)
            self._send(200, {'cluster_uuid': self.server.cluster_uuid,
                            'version': {'distribution': 'opensearch', 'number': '3.9.0'}})
            return
        if getattr(self.server, 'shard_error', False) and '/_doc/' in self.path:
            key = self._segments()[-1]
            self._record(None)
            self._send(200, {'_index': 'palimpsest-fixture', '_id': key, 'found': True,
                             '_source': self.server.rows[key],
                             '_shards': {'total': 2, 'successful': 1, 'failed': 1}})
            return
        if self.server.readback_error and '/_doc/' in self.path:
            self._record(None)
            self._send(503, {'error': 'synthetic readback failure'})
            return
        super().do_GET()
        if getattr(self.server, 'replace_during_audit', False) and '/_doc/' in self.path:
            self.server.indexes['palimpsest-fixture']['settings']['index']['uuid'] = 'replaced-during-audit'

    def do_DELETE(self):
        if self.server.keep_deleted:
            key = self._segments()[-1]
            self._record(None)
            self._send(200, {'_index': 'palimpsest-fixture', '_id': key, 'result': 'deleted'})
            return
        super().do_DELETE()

    def _send(self, status, payload):
        if self.command in ('PUT', 'DELETE') and isinstance(payload, dict) and 'result' in payload:
            payload = {**payload, '_shards': {'total': 1, 'successful': 1, 'failed': 0},
                       '_seq_no': 1, '_primary_term': 1}
            if self.server.weak_ack:
                payload['_shards']['failed'] = 1
        super()._send(status, payload)


class OpenSearchLifecycleTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0',
                                     'PALIMPSEST_LANGFUSE_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), LifecycleNode)
        self.server.base = f'http://127.0.0.1:{self.server.server_port}'
        self.server.cluster_uuid = 'cluster-fixture'
        self.server.api_key = None
        self.server.mode = 'normal'
        self.server.vector_field = 'vector'
        self.server.rows = {}
        self.server.calls = []
        self.server.weak_ack = self.server.keep_deleted = self.server.readback_error = False
        self.server.shard_error = False
        self.server.replace_during_audit = False
        self.backend = NativeOpenSearchVectorStore(self.server.base, 'palimpsest-fixture', 2)
        self.server.indexes = {'palimpsest-fixture': {
            'aliases': {}, 'settings': {'index': {'uuid': 'index-fixture', 'knn': 'true'}},
            'mappings': {'properties': {'vector': self.backend._field_mapping(),
                                       'metadata': {'type': 'object', 'enabled': False}}}}}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.store = Store(Path(self.tmp.name) / 'source.db', namespace='synthetic', workspace='w')
        self.layer = ResearchLayer(self.store)
        self.layer.vector_store = self.backend
        self.layer.vector_provider = StubProvider()
        self.fact = self.store.remember('Synthetic Quenlax relay preference', 'test')

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def materialize(self):
        self.assertEqual(self.layer.embed_current_memories()['embedded'], 1)

    def verified(self):
        self.materialize()
        self.store.provenance_repair(self.fact['id'], user_confirmed=True)
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 0)
        self.materialize()
        self.fact = self.store.inspect(self.fact['id'])

    def writes(self, method):
        return [c for c in self.server.calls if c[0] == method]

    def test_materialize_rerank_correction_forget_cleanup(self):
        self.verified()
        meta = self.backend.get(self.fact['id'])[1]
        self.assertEqual((meta['namespace'], meta['workspace'], meta['model_id']),
                         ('synthetic', 'w', 'stub-v1'))
        self.assertEqual(meta['source_revision'], self.fact['vector_revision'])
        self.assertNotIn('content', meta)
        self.assertEqual(self.layer.embedding_search('Quenlax relay')[0]['retrieval_method'],
                         'deterministic+vector-rerank')
        corrected = self.store.correct(self.fact['id'], 'Synthetic Quenlax relay corrected', 'test')
        self.assertEqual(self.layer.embedding_search('Quenlax relay')[0]['retrieval_method'],
                         'deterministic-fallback')
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 0)
        self.assertIsNone(self.backend.get(self.fact['id']))
        self.materialize()
        self.store.forget(corrected['id'])
        self.assertEqual(self.layer.embedding_search('Quenlax relay'), [])
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 0)
        self.assertIsNone(self.backend.get(corrected['id']))

    def test_drift_audit_checks_bounded_exact_receipts_with_get_only(self):
        import hashlib
        from palimpsest.opensearch_drift import audit_materializations

        self.verified()
        before = hashlib.sha256(Path(self.store._path).read_bytes()).hexdigest()
        self.server.calls.clear()
        report = audit_materializations(self.store, self.backend, sample_limit=1, expected_model_id="stub-v1")
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(report["counts"], {"healthy": 1, "drift": 0, "unknown": 0})
        self.assertNotIn("stub-v1", str(report))
        self.assertEqual(report["read_budget"]["backend_requests"], 5)
        self.assertEqual(len(self.server.calls), 5)
        self.assertTrue(report["identity_stable_during_sample"])
        self.assertTrue(all(call[0] == "GET" for call in self.server.calls))
        self.assertFalse(report["automatic_mutation"])
        self.assertEqual(hashlib.sha256(Path(self.store._path).read_bytes()).hexdigest(), before)

        # A backend document cannot certify its own embedding model identity.
        metadata = self.server.rows[self.fact["id"]]["metadata"]
        metadata["model_id"] = "unexpected-model"
        report = audit_materializations(
            self.store, self.backend, sample_limit=1, expected_model_id="stub-v1"
        )
        self.assertEqual(report["status"], "drift")
        self.assertEqual(report["findings"][0]["reason"], "model_identity_mismatch")
        self.assertNotIn("unexpected-model", str(report))
        metadata["model_id"] = "stub-v1"

        report = audit_materializations(self.store, self.backend, sample_limit=1)
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["findings"][0]["reason"], "embedding_model_unavailable")
        self.server.replace_during_audit = True
        report = audit_materializations(self.store, self.backend, sample_limit=1, expected_model_id="stub-v1")
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["findings"][0]["reason"], "backend_identity_changed_during_audit")

    def test_cli_runs_the_scoped_audit_against_an_existing_read_only_database(self):
        import hashlib
        import io
        import json
        import sys
        from contextlib import redirect_stdout
        from palimpsest.cli import main

        self.verified()
        before = hashlib.sha256(Path(self.store._path).read_bytes()).hexdigest()
        self.server.calls.clear()
        env = {
            "REMOTE_GPU_EMBEDDING_URL": self.server.base,
            "REMOTE_GPU_EMBEDDING_MODEL": "stub-v1",
            "PALIMPSEST_NATIVE_VECTOR_BACKEND": "opensearch",
            "PALIMPSEST_NATIVE_VECTOR_URL": self.server.base,
            "PALIMPSEST_NATIVE_VECTOR_INDEX": "palimpsest-fixture",
            "PALIMPSEST_NATIVE_VECTOR_DIMENSION": "2",
            "PALIMPSEST_EMBEDDING_ENABLED": "1",
            "PALIMPSEST_LANGFUSE_ENABLED": "0",
        }
        output = io.StringIO()
        with patch.dict(os.environ, env, clear=False), patch.object(
            sys, "argv", ["palimpsest", "--db", str(self.store._path),
                           "--namespace", "synthetic", "--workspace", "w",
                           "opensearch-drift-audit", "--sample-limit", "1",
                           "--trusted-local-admin-consent"]
        ), redirect_stdout(output):
            main()
        self.assertEqual(json.loads(output.getvalue())["status"], "healthy")
        self.assertTrue(all(call[0] == "GET" for call in self.server.calls))
        self.assertEqual(hashlib.sha256(Path(self.store._path).read_bytes()).hexdigest(), before)
        self.assertTrue(self.server.calls)
        self.assertTrue(all(call[0] == "GET" for call in self.server.calls))

    def test_drift_audit_reports_missing_or_changed_source_fingerprint(self):
        from palimpsest.opensearch_drift import audit_materializations

        self.verified()
        key = self.fact["id"]
        original = self.server.rows[key]
        del self.server.rows[key]
        report = audit_materializations(self.store, self.backend, sample_limit=1, expected_model_id="stub-v1")
        self.assertEqual(report["findings"][0]["reason"], "materialization_missing")
        self.server.rows[key] = original
        self.server.rows[key]["metadata"]["content_sha256"] = "0" * 64
        report = audit_materializations(self.store, self.backend, sample_limit=1, expected_model_id="stub-v1")
        self.assertEqual(report["status"], "drift")
        self.assertEqual(report["findings"][0]["reason"], "source_fingerprint_mismatch")

    def test_replaced_index_alias_shard_error_and_unavailable_target_are_unknown(self):
        from palimpsest.opensearch_drift import audit_materializations

        self.verified()
        self.server.indexes["palimpsest-fixture"]["settings"]["index"]["uuid"] = "replaced-index"
        report = audit_materializations(self.store, self.backend, sample_limit=1, expected_model_id="stub-v1")
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["findings"][0]["reason"], "backend_identity_unavailable")

        self.server.indexes["palimpsest-fixture"]["settings"]["index"]["uuid"] = "index-fixture"
        self.server.indexes["palimpsest-fixture"]["aliases"] = {"fixture-alias": {}}
        report = audit_materializations(
            self.store, NativeOpenSearchVectorStore(self.server.base, "palimpsest-fixture", 2),
            sample_limit=1, expected_model_id="stub-v1",
        )
        self.assertEqual(report["findings"][0]["classification"], "unknown")
        self.server.indexes["palimpsest-fixture"]["aliases"] = {}
        field = self.server.indexes["palimpsest-fixture"]["mappings"]["properties"]["vector"]
        field["method"]["parameters"] = {"ef_construction": 999}
        report = audit_materializations(
            self.store, NativeOpenSearchVectorStore(self.server.base, "palimpsest-fixture", 2),
            sample_limit=1, expected_model_id="stub-v1",
        )
        self.assertEqual(report["schema_status"], "unknown")
        field["method"].pop("parameters")
        self.server.shard_error = True
        report = audit_materializations(
            self.store, NativeOpenSearchVectorStore(self.server.base, "palimpsest-fixture", 2),
            sample_limit=1, expected_model_id="stub-v1",
        )
        self.assertEqual(report["findings"][0]["reason"], "backend_read_unavailable")
        self.server.shard_error = False
        self.server.mode = "error"
        report = audit_materializations(
            self.store, NativeOpenSearchVectorStore(self.server.base, "palimpsest-fixture", 2),
            sample_limit=1, expected_model_id="stub-v1",
        )
        self.assertEqual(report["findings"][0]["classification"], "unknown")

    def test_drift_audit_rejects_unbounded_sample_limits_and_cli_requires_consent(self):
        from palimpsest.opensearch_drift import audit_materializations
        from palimpsest.cli import build_parser

        with self.assertRaises(ValueError):
            audit_materializations(self.store, self.backend, sample_limit=201)
        from palimpsest.opensearch_drift import configured_embedding_model_id
        self.assertIsNone(configured_embedding_model_id({
            "PALIMPSEST_EMBEDDING_ENABLED": "0",
            "REMOTE_GPU_EMBEDDING_URL": "http://127.0.0.1",
            "REMOTE_GPU_EMBEDDING_MODEL": "fixture-model",
        }))
        self.assertIsNone(configured_embedding_model_id({
            "REMOTE_GPU_EMBEDDING_URL": "http://127.0.0.1",
        }))
        self.assertEqual(configured_embedding_model_id({
            "REMOTE_GPU_EMBEDDING_URL": "http://127.0.0.1",
            "REMOTE_GPU_EMBEDDING_MODEL": "fixture-model",
        }), "fixture-model")
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["opensearch-drift-audit"])

    def test_drift_audit_obeys_authorized_memory_scope(self):
        from types import SimpleNamespace
        from palimpsest.opensearch_drift import audit_materializations

        private = self.store.remember(
            "private vector audit fixture", "test", visibility="private",
            owner_agent="owner", owner_deployment="deployment",
        )
        self.layer.embed_current_memories()
        reader = SimpleNamespace(agent="reader", deployment="deployment", workspace="w")
        owner = SimpleNamespace(agent="owner", deployment="deployment", workspace="w")
        self.assertEqual(audit_materializations(
            self.store, self.backend, sample_limit=5, principal=reader,
            expected_model_id="stub-v1")["sampled"], 1)
        owner_report = audit_materializations(
            self.store, self.backend, sample_limit=5, principal=owner,
            expected_model_id="stub-v1")
        self.assertEqual(owner_report["sampled"], 2)
        self.assertIn(private["id"], {item["memory_id"] for item in owner_report["findings"]})

    def test_empty_drift_sample_is_unknown_not_healthy(self):
        from palimpsest.opensearch_drift import audit_materializations

        self.server.calls.clear()
        report = audit_materializations(
            self.store, self.backend, sample_limit=5, expected_model_id="stub-v1"
        )
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["unknown_reason"], "no_materializations_in_scope")
        self.assertEqual(self.server.calls, [])

    def test_unconfigured_backend_keeps_existing_receipts_unknown(self):
        from palimpsest.opensearch_drift import audit_materializations

        self.verified()
        self.server.calls.clear()
        report = audit_materializations(self.store, None, sample_limit=1)
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["findings"][0]["reason"], "backend_not_configured")
        self.assertNotIn("required_schema_fingerprint", report)
        self.assertEqual(self.server.calls, [])

    def test_real_opensearch_empty_method_parameters_are_compatible(self):
        field=self.server.indexes['palimpsest-fixture']['mappings']['properties']['vector']
        field['method']['parameters']={}
        self.backend.initialize()
        self.assertIsNotNone(self.backend._lifecycle_identity())
        self.verified()
        self.assertEqual(self.layer.embedding_search('Quenlax relay')[0]['retrieval_method'], 'deterministic+vector-rerank')
        field['method']['parameters']={'ef_construction':999}
        self.assertIsNone(self.backend._lifecycle_identity())

    def test_initialize_disables_lossy_derived_vector_source(self):
        backend = self.backend
        backend.index = 'palimpsest-new-exact-source'
        backend.initialize()
        self.assertFalse(self.server.indexes[backend.index]['settings']['index.knn.derived_source.enabled'])

    def test_readback_compares_raw_source_not_renormalized_values(self):
        target=self.backend._lifecycle_identity()
        self.backend._lifecycle_upsert('unit-rounding', [1.0, 1.0], {}, target)
        self.assertIsNotNone(self.backend.get('unit-rounding'))

    def test_recreation_refuses_cleanup_and_materialization(self):
        self.materialize()
        self.store.forget(self.fact['id'])
        self.server.indexes['palimpsest-fixture']['settings']['index']['uuid'] = 'recreated'
        before = len(self.writes('DELETE'))
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 1)
        self.assertEqual(len(self.writes('DELETE')), before)
        self.assertIsNotNone(self.backend.get(self.fact['id']))
        fresh = NativeOpenSearchVectorStore(self.server.base, 'palimpsest-fixture', 2)
        self.layer.vector_store = fresh
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 1)
        self.assertEqual(len(self.writes('DELETE')), before)

    def test_wrong_cluster_identity_refuses_deletion(self):
        self.materialize()
        self.store.forget(self.fact['id'])
        self.server.cluster_uuid = 'other-cluster'
        self.layer.vector_store = NativeOpenSearchVectorStore(self.server.base, 'palimpsest-fixture', 2)
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 1)
        self.assertEqual(self.writes('DELETE'), [])

    def test_uncertain_write_never_retried_even_after_reopen(self):
        self.server.weak_ack = True
        with self.assertRaises(ValueError):
            self.layer.embed_current_memories()
        self.assertEqual(len(self.writes('PUT')), 1)
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)
        self.server.weak_ack = False
        self.layer = ResearchLayer(self.store)
        self.layer.vector_store = NativeOpenSearchVectorStore(self.server.base, 'palimpsest-fixture', 2)
        self.layer.vector_provider = StubProvider()
        self.assertEqual(self.layer.embed_current_memories()['status'], 'cleanup-pending')
        self.assertEqual(len(self.writes('PUT')), 1)
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 1)
        self.assertEqual(self.writes('DELETE'), [])
        self.store.forget(self.fact['id'])
        result = self.layer.forget_cleanup_process()
        self.assertEqual(result['pending'], 1)
        self.assertEqual(result['reason_code'], 'vector_remote_write_outcome_uncertain')

    def test_held_write_backlog_survives_fresh_cli_process_without_retry(self):
        import concurrent.futures
        import json
        import subprocess
        import sys

        from palimpsest.service import Service
        Service(self.store)  # Install the public adapter's ordinary extension schema first.
        entered, release = threading.Event(), threading.Event()
        original = LifecycleNode.do_PUT

        def held(handler):
            if '/_doc/' in handler.path:
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('held fixture write was not released')
            return original(handler)

        # A real admitted protocol request pauses after its durable in-flight
        # marker. A separate process can inspect it without retrying the write.
        self.backend.timeout = 8
        with patch.object(LifecycleNode, 'do_PUT', held):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.layer.embed_current_memories)
                try:
                    self.assertTrue(entered.wait(5))
                    calls_before = list(self.server.calls)
                    command = [sys.executable, '-m', 'palimpsest.cli', '--db', str(self.store._path),
                               '--namespace', 'synthetic', '--workspace', 'w', 'lifecycle-integrity']
                    result = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    backlog = json.loads(result.stdout)['cleanup_backlog']
                    self.assertEqual(backlog['counts_by_state']['pending'], 1)
                    self.assertEqual(backlog['pending_potentially_uncertain_outcome_count'], 1)
                    self.assertFalse(backlog['automatic_retry'])
                    self.assertEqual(self.server.calls, calls_before)
                    self.assertEqual(self.writes('DELETE'), [])
                finally:
                    release.set()
                self.assertEqual(future.result(timeout=10)['embedded'], 1)

    def test_delete_weak_ack_or_failed_readback_retains_pending(self):
        for mode in ('weak_ack', 'keep_deleted', 'readback_error'):
            with self.subTest(mode=mode):
                # Reuse a tracked active row; mutation queues the next generation.
                if self.backend.get(self.fact['id']) is None:
                    self.materialize()
                with self.store._connection(write=True) as db:
                    db.execute('UPDATE memories SET content=content || ? WHERE id=?',
                               (' x', self.fact['id']))
                setattr(self.server, mode, True)
                result = self.layer.forget_cleanup_process()
                self.assertEqual(result['pending'], 1)
                setattr(self.server, mode, False)
                self.assertEqual(self.layer.forget_cleanup_process()['pending'], 0)

    def test_cleanup_backlog_keeps_missing_index_outage_and_retry_outcomes_after_reopen(self):
        import hashlib

        self.materialize()
        self.store.forget(self.fact['id'])
        self.server.indexes.clear()
        before_deletes = len(self.writes('DELETE'))
        result = self.layer.forget_cleanup_process()
        self.assertEqual(result['pending'], 1)
        self.assertEqual(len(self.writes('DELETE')), before_deletes)
        before = hashlib.sha256(Path(self.store._path).read_bytes()).hexdigest()
        reopened = Store(self.store._path, namespace='synthetic', workspace='w',
                         read_only=True, initialize=False)
        report = reopened.lifecycle_integrity()
        backlog = report['cleanup_backlog']
        self.assertEqual(backlog['counts_by_state']['pending'], 1)
        self.assertEqual(backlog['pending_potentially_uncertain_outcome_count'], 1)
        self.assertEqual(backlog['pending_prior_failure_count'], 1)
        self.assertEqual(len(self.writes('DELETE')), before_deletes)
        self.assertEqual(hashlib.sha256(Path(self.store._path).read_bytes()).hexdigest(), before)

    def test_cleanup_backlog_reports_provider_outage_as_unknown_not_complete(self):
        self.materialize()
        self.store.forget(self.fact['id'])
        self.server.mode = 'error'
        before_deletes = len(self.writes('DELETE'))
        result = self.layer.forget_cleanup_process()
        self.assertEqual(result['pending'], 1)
        self.assertEqual(result['reason_code'], 'vector_backend_identity_unknown')
        self.assertEqual(len(self.writes('DELETE')), before_deletes)
        reopened = Store(self.store._path, namespace='synthetic', workspace='w',
                         read_only=True, initialize=False)
        backlog = reopened.lifecycle_integrity()['cleanup_backlog']
        self.assertEqual(backlog['counts_by_state']['pending'], 1)
        self.assertEqual(backlog['pending_potentially_uncertain_outcome_count'], 1)

    def test_alias_unsupported_mapping_and_arbitrary_backend_refused(self):
        from palimpsest.vector_lifecycle import lifecycle_for
        self.assertIsNone(lifecycle_for(Mock()))
        class Pretender(NativeOpenSearchVectorStore):
            pass
        self.assertIsNone(lifecycle_for(Pretender(self.server.base, 'palimpsest-fixture', 2)))
        original = copy.deepcopy(self.server.indexes)
        for change in ('alias', 'routing', 'mapping'):
            self.server.indexes = copy.deepcopy(original)
            info = self.server.indexes['palimpsest-fixture']
            if change == 'alias':
                info['aliases'] = {'other': {}}
            elif change == 'routing':
                info['mappings']['_routing'] = {'required': True}
            else:
                info['mappings']['properties']['vector']['dimension'] = 3
            self.assertEqual(self.layer.embed_current_memories()['status'], 'unsupported-destination')
        self.assertEqual(self.writes('PUT'), [])

    def test_unknown_historical_obligation_is_never_cleared(self):
        self.store.provenance_repair(self.fact['id'], user_confirmed=True)
        self.assertEqual(self.layer.embed_current_memories()['status'], 'cleanup-pending')
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 1)
        self.assertEqual(self.writes('DELETE'), [])

    def test_source_mutation_during_provider_reply_does_not_write(self):
        provider = self.layer.vector_provider
        original = provider.embed
        def late(texts):
            provider.hook = None
            self.store.forget(self.fact['id'])
            return original(texts)
        provider.hook = late
        self.assertEqual(self.layer.embed_current_memories()['embedded'], 0)
        self.assertEqual(self.writes('PUT'), [])
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)

    def test_schema_fingerprint_unchanged_by_remote_lifecycle(self):
        def schema():
            with self.store._connection() as db:
                return list(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
        before = [tuple(r) for r in schema()]
        self.materialize()
        self.store.forget(self.fact['id'])
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 0)
        self.assertEqual([tuple(r) for r in schema()], before)

    def test_generation_change_during_delete_never_acknowledges_new_job(self):
        self.materialize()
        self.store.forget(self.fact['id'])
        original = self.backend._lifecycle_delete
        def reentrant(key, target):
            result = original(key, target)
            with self.store._connection(write=True) as db:
                db.execute('UPDATE memories SET content=content || ? WHERE id=?', (' changed', key))
            return result
        with patch.object(self.backend, '_lifecycle_delete', side_effect=reentrant):
            self.assertEqual(self.layer.forget_cleanup_process()['pending'], 1)
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 0)

    def test_generation_change_during_upsert_retains_uncertain_hold(self):
        original = self.backend._lifecycle_upsert
        def reentrant(key, vector, metadata, target):
            original(key, vector, metadata, target)
            self.store.forget(key)
        with patch.object(self.backend, '_lifecycle_upsert', side_effect=reentrant):
            self.assertEqual(self.layer.embed_current_memories()['embedded'], 0)
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 1)
        self.assertEqual(self.layer.embedding_search('Quenlax'), [])

    def test_recreated_backend_cannot_rerank_copied_compatible_records(self):
        self.verified()
        before = len(self.writes('DELETE'))
        self.server.indexes['palimpsest-fixture']['settings']['index']['uuid'] = 'replacement'
        self.layer.vector_store = NativeOpenSearchVectorStore(self.server.base, 'palimpsest-fixture', 2)
        self.assertEqual(self.layer.embed_current_memories()['status'], 'unsupported-destination')
        self.assertEqual(self.layer.embedding_search('Quenlax relay')[0]['retrieval_method'],
                         'deterministic-fallback')
        self.assertEqual(len(self.writes('DELETE')), before)

    def test_custom_ca_uses_verified_context_and_environment_selection(self):
        from palimpsest.native_search_backends import native_vector_backend_from_environment
        context = ssl.create_default_context()
        with patch('palimpsest.native_search_backends.ssl.create_default_context', return_value=context) as create:
            backend = native_vector_backend_from_environment({
                'PALIMPSEST_NATIVE_VECTOR_BACKEND': 'opensearch',
                'PALIMPSEST_NATIVE_VECTOR_URL': 'https://127.0.0.1:9200',
                'PALIMPSEST_NATIVE_VECTOR_INDEX': 'palimpsest-fixture',
                'PALIMPSEST_NATIVE_VECTOR_DIMENSION': '2',
                'PALIMPSEST_NATIVE_VECTOR_CA_FILE': '/synthetic/ca.pem',
                'PALIMPSEST_NATIVE_VECTOR_AUTH_MODE': 'basic',
                'PALIMPSEST_NATIVE_VECTOR_USERNAME': 'synthetic',
                'PALIMPSEST_NATIVE_VECTOR_PASSWORD': 'fixture-password',
            })
        create.assert_called_once_with(cafile='/synthetic/ca.pem')
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertIsNotNone(backend._tls_opener)
        with self.assertRaises((OSError, ssl.SSLError)):
            NativeOpenSearchVectorStore('https://127.0.0.1:9200', 'palimpsest-fixture', 2,
                                        ca_file='/nonexistent/synthetic-ca.pem')


if __name__ == '__main__':
    unittest.main()
