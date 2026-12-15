import contextlib
import copy
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import installer
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.sqlite_authority_import import import_current_records
from palimpsest.store import Store
from tests.test_sqlite_opensearch_migration import source_db
from tests.test_sqlite_authority_import import Embeddings, ImportBackend, _PREFLIGHT


class Backend(ImportBackend):
    def _request(self, method, path, body=None, **kwargs):
        if path == _PREFLIGHT and body['size']:
            assert method == 'GET' and body['track_total_hits'] is True
            assert body['query'] == {'match_all': {}} and body['_source'] is False
            assert body['seq_no_primary_term'] is True
            docs = [dict((k, d[k]) for k in ('_index', '_id', '_seq_no', '_primary_term'))
                    for d in self.documents.values()]
            return {'timed_out': False, '_shards': {'total': 1, 'successful': 1, 'failed': 0, 'skipped': 0},
                    'hits': {'total': {'value': len(docs), 'relation': 'eq'}, 'hits': docs[:body['size']]}}
        result = super()._request(method, path, body, **kwargs)
        if method == 'GET' and path.startswith('/_doc/') and result.get('found'):
            result.setdefault('_version', 1)
        return result


@unittest.skipUnless(os.name == 'posix', 'requires POSIX directory sync and permissions')
class ReverseImport(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'PALIMPSEST_OPENSEARCH_AUTHORITY_CREDENTIAL_INDEX': ''})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name).resolve() / 'new.db'
        self.backend = Backend()
        self.source = OpenSearchAuthority(self.backend, Embeddings(), 'n', 'w')
        self.source.initialize()
        self.ident = self.source.remember('Copper Orchid', 'manual', 'fact', t_valid='2024-01-01T00:00:00Z')['id']
        self.row = self.backend.documents[self.ident]['_source']

    def cli(self, *flags, expected=0):
        out = io.StringIO()
        with patch.object(OpenSearchAuthority, 'from_environment', return_value=self.source), contextlib.redirect_stdout(out):
            result = installer.main(['migrate', 'opensearch-to-sqlite', '--namespace', 'n', '--workspace', 'w',
                                     '--target-db', str(self.target), *flags])
        self.assertNotIn('Copper Orchid', out.getvalue())
        self.assertEqual(result, expected, out.getvalue())
        return json.loads(out.getvalue())

    def test_review_then_publish(self):
        before = copy.deepcopy(self.backend.documents)
        plan = self.cli()
        self.assertEqual(plan['status'], 'dry_run')
        self.cli('--apply', plan['plan_id'], expected=1)
        self.cli('--apply', 'wrong', '--writers-stopped', expected=1)
        self.assertEqual(list(self.target.parent.iterdir()), [])
        applied = self.cli('--apply', plan['plan_id'], '--writers-stopped')
        self.assertEqual(applied['verified_count'], 1)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        store = Store(self.target, 'n', 'w', read_only=True)
        fact = store.inspect(self.ident)
        for key in ('content', 'category', 'source', 'namespace', 'workspace'):
            self.assertEqual(fact[key], self.row[key])
        self.assertEqual(fact['created_at'], self.row['updated_at'])
        self.assertEqual(fact['t_valid'], self.row['valid_from'])
        self.assertEqual(self.backend.documents, before)
        data = self.target.read_bytes()
        self.cli('--apply', plan['plan_id'], '--writers-stopped', expected=1)
        self.assertEqual(self.target.read_bytes(), data)

    def test_forward_round_trip_needs_complete_private_proof(self):
        self.backend.documents.clear()
        original = self.target.parent / 'original.db'
        proof = self.target.parent / 'forward.json'
        source_db(original, [('a', 'n', 'w', 'Copper Orchid', 'manual', 'fact', 'active', '2024-01-01T00:00:00Z'),
                             ('b', 'n', 'w', 'Delta', 'test', 'general', 'active', '2024-01-02T00:00:00Z')])
        with contextlib.closing(sqlite3.connect(original)) as db:
            db.execute("UPDATE memories SET t_valid='2024-02-01T00:00:00Z' WHERE id='a'")
            db.commit()
        import_current_records(original, self.source, checkpoint_path=proof)
        self.cli(expected=1)
        flags = ['--forward-checkpoint', str(proof)]
        plan = self.cli(*flags)
        saved = proof.read_bytes()
        state = json.loads(saved)
        for change in ({'pending': [{}]}, {'cursor': 1}, {'digests': state['digests'][:1]}, {'namespace': 'other'}):
            proof.write_text(json.dumps({**state, **change}))
            self.cli(*flags, expected=1)
        proof.write_bytes(saved)
        self.assertEqual(self.cli(*flags, '--apply', plan['plan_id'], '--writers-stopped')['verified_count'], 2)
        self.assertEqual(saved, proof.read_bytes())
        with contextlib.closing(sqlite3.connect(self.target)) as db, contextlib.closing(sqlite3.connect(original)) as src:
            sql = 'SELECT content,source,category,status,t_valid,t_invalid,created_at FROM memories ORDER BY content'
            self.assertEqual(db.execute(sql).fetchall(), src.execute(sql).fetchall())
            self.assertEqual({r[0] for r in db.execute('SELECT id FROM memories')}, set(self.backend.documents))
            self.assertEqual(db.execute("SELECT count(*) FROM memory_fts WHERE memory_fts MATCH 'Orchid'").fetchone()[0], 1)

    def test_reject_unsupported_or_incomplete_rows_without_filtering(self):
        self.source.remember('Other fact', 'manual')
        for key, value in [('namespace', 'elsewhere'), ('workspace', 'foreign'), ('state', 'forgotten'),
                           ('revision', 2), ('history', [{}]), ('temporal_history', [{}]), ('correction_events', []),
                           ('owner_agent', 'star'), ('owner_deployment', None), ('visibility', 'private'),
                           ('expires_at', '2030-01-01T00:00:00Z'), ('revision_retention', [{}]),
                           ('retention_receipt', {}), ('revision_expiry', ['2030-01-01T00:00:00Z']),
                           ('revision_retention_request', ['a' * 64]), ('conflict_events', []), ('other', False),
                           ('entity_keys', ['wrong']), ('vector', [1]), ('vector', [3, 4]),
                           ('valid_to', '2030-01-01T00:00:00Z'), ('valid_from', None), ('updated_at', 'unknown'),
                           ('creation_digest', 'a' * 64), ('content', 'changed')]:
            with self.subTest(key=key), patch.dict(self.row, {key: value}):
                self.cli(expected=1)
        for key in list(self.row):
            with self.subTest(missing=key), patch.dict(self.row):
                del self.row[key]
                self.cli(expected=1)
        self.assertFalse(self.target.exists())

    def test_no_hidden_metadata(self):
        with patch.dict(self.backend.mapping, {'_source': {'excludes': ['correction_events']}}):
            self.cli(expected=1)
        with patch.dict(self.backend.documents[self.ident], {'_version': 2}):
            self.cli(expected=1)
        with patch.dict(self.backend.documents[self.ident], {'fields': {'owner_agent': 'hidden'}}):
            self.cli(expected=1)

    def test_derived_request_and_noncurrent_states(self):
        for source, key in [('canary', None), ('document:MEMORY.md', None), ('candidate-review:123', None),
                            ('manual', 'request')]:
            with self.subTest(source=source), patch.dict(self.backend.documents):
                self.source.remember('Other', source, request_id=key)
                self.cli(expected=1)
        self.source.correct(self.ident, 'Correction', 'manual', 1)
        self.cli(expected=1)
        self.source.forget(self.ident, 2)
        self.cli(expected=1)
        self.backend.documents.clear()
        self.cli(expected=1)

    def test_incomplete_or_ambiguous_search(self):
        self.source.remember('Other', 'manual')
        request = self.backend._request
        for mutate in [lambda r: r.update(timed_out=True), lambda r: r.update(terminated_early=True),
                       lambda r: r['_shards'].update(failed=1), lambda r: r['_shards'].update(skipped=1),
                       lambda r: r['hits']['total'].update(relation='gte'), lambda r: r['hits']['hits'].pop(),
                       lambda r: r['hits']['hits'][0].update(_seq_no=999),
                       lambda r: r['hits']['hits'][0].update(_index='wrong'),
                       lambda r: r['hits']['hits'][0].update(r['hits']['hits'][1]),
                       lambda r: r['hits']['hits'][0].update(_source={'hidden': True})]:
            def bad(method, path, body=None, **kwargs):
                result = request(method, path, body, **kwargs)
                if path == _PREFLIGHT and body['size']:
                    mutate(result)
                return result
            with self.subTest(mutate=mutate), patch.object(self.backend, '_request', bad):
                self.cli(expected=1)

    def test_drift_before_or_during_apply(self):
        flags = ['--apply', self.cli()['plan_id'], '--writers-stopped']
        with patch.dict(self.row, {'vector': [0., 1.]}):
            self.cli(*flags, expected=1)
        with patch.dict(self.backend.documents[self.ident], {'_seq_no': 8}):
            self.cli(*flags, expected=1)
        with patch.object(self, 'target', self.target.with_name('other.db')):
            self.cli(*flags, expected=1)
        request = self.backend._request
        refreshes = 0
        def drift(method, path, body=None, **kwargs):
            nonlocal refreshes
            if path == '/_refresh':
                refreshes += 1
                if refreshes == 2:
                    self.row['vector'] = [0., 1.]
            return request(method, path, body, **kwargs)
        with patch.object(self.backend, '_request', drift):
            self.cli(*flags, expected=1)
        self.assertEqual(refreshes, 2)
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_refuse_sidecars_symlinks_and_concurrent_creation(self):
        flags = ['--apply', self.cli()['plan_id'], '--writers-stopped']
        for suffix in ('', '-wal', '-shm', '-journal'):
            other = Path(str(self.target) + suffix)
            other.symlink_to('missing')
            self.cli(*flags, expected=1)
            self.assertTrue(other.is_symlink())
            other.unlink()
        link = os.link
        def race(src, dest):
            self.target.write_bytes(b'keep me')
            link(src, dest)
        with patch('palimpsest.reverse_import.os.link', race):
            self.cli(*flags, expected=1)
        self.assertEqual(self.target.read_bytes(), b'keep me')
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_require_private_destination_and_unchanged_directory(self):
        flags = ['--apply', self.cli()['plan_id'], '--writers-stopped']
        self.target.parent.chmod(0o777)
        try:
            self.cli(*flags, expected=1)
        finally:
            self.target.parent.chmod(0o700)
        self.assertFalse(self.target.exists())
        moved = self.target.parent.with_name(self.target.parent.name + '.old')
        self.target.parent.rename(moved)
        try:
            self.target.parent.mkdir(mode=0o700)
            self.cli(*flags, expected=1)
            self.assertFalse(self.target.exists())
        finally:
            self.target.parent.rmdir()
            moved.rename(self.target.parent)

    def test_wrong_scope_and_known_sidecar_refused(self):
        with patch.dict(os.environ, {'PALIMPSEST_OPENSEARCH_AUTHORITY_CREDENTIAL_INDEX': 'credentials'}):
            self.cli(expected=1)
        with patch.object(self.source, 'namespace', 'wrong'):
            self.cli(expected=1)

    def test_stage_readback_includes_entities(self):
        flags = ['--apply', self.cli()['plan_id'], '--writers-stopped']
        with patch.object(Store, '_link_entities'):
            self.cli(*flags, expected=1)
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_missing_version_is_not_assumed_new(self):
        read = self.source._read
        def partial(ident):
            doc = read(ident)
            doc.pop('_version')
            return doc
        with patch.object(self.source, '_read', partial):
            self.cli(expected=1)

    def test_partial_refresh_and_remote_error_do_not_publish_or_leak(self):
        flags = ['--apply', self.cli()['plan_id'], '--writers-stopped']
        request = self.backend._request
        def incomplete(method, path, body=None, **kwargs):
            result = request(method, path, body, **kwargs)
            if path == '/_refresh':
                result['_shards']['failed'] = 1
            return result
        with patch.object(self.backend, '_request', incomplete):
            self.cli(*flags, expected=1)
        with patch.object(self.backend, '_request', side_effect=RuntimeError('Copper Orchid')):
            self.cli(*flags, expected=1)
        self.assertFalse(self.target.exists())
