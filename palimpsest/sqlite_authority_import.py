"""Import the narrow SQLite current-fact subset into an existing authority.

This is not a full migration: histories and other unsupported state are refused.
The operator must fence source and destination writers for the entire import.
"""
import hashlib
from pathlib import Path

from .native_search_backends import WriteConflict
from .opensearch_authority import _CATEGORIES, OpenSearchAuthority, _string
from .sqlite_opensearch_migration import (
    MigrationRefused,
    _canonical,
    _source,
    deterministic_id,
    migrate_current_records,
)
from .temporal import instant_value


class _AuthorityTarget:
    def __init__(self, authority, source_path):
        if not isinstance(authority, OpenSearchAuthority):
            raise MigrationRefused('an OpenSearch authority is required')
        self.authority = authority
        self.rows = {}
        db, identity, rows, _ = _source(source_path, authority.namespace, authority.workspace)
        try:
            for item in rows:
                try:
                    _string(item['content'], 'content', 4096)
                    _string(item['source'], 'source', 256)
                    if item['category'] not in _CATEGORIES or instant_value(item['created_at']) is None:
                        raise ValueError('unsupported category or timestamp')
                except (ValueError, TypeError) as exc:
                    raise MigrationRefused('source record cannot be represented by authority') from exc
                ident = deterministic_id(identity['database_id'], authority.namespace, authority.workspace, item['id'])
                self.rows[ident] = {'source_record_id': item['id'], **item}
        finally:
            db.rollback()
            db.close()
        self.expected = {}

    def verify_destination(self, namespace, workspace):
        a = self.authority
        if (namespace, workspace) != (a.namespace, a.workspace):
            raise MigrationRefused('authority scope mismatch')
        a.verify()
        cluster, index_uuid = a._pin
        return {'cluster_uuid': cluster, 'index_uuid': index_uuid, 'index': a.backend.index,
                'namespace': namespace, 'workspace': workspace, 'model': a.model,
                'dimension': a.backend.dimension, 'contract': 'authority-current-fact-v1'}

    def _row(self, ident):
        if ident not in self.rows:
            raise MigrationRefused('source changed during import')
        if ident not in self.expected:
            item = self.rows[ident]
            digest = hashlib.sha256(_canonical(['sqlite-authority-import-v1', item]).encode()).hexdigest()
            a = self.authority
            row = a._active(item['content'], item['source'], item['category'], 1, digest)
            row['updated_at'] = item['created_at']
            row['valid_from'] = None
            self.expected[ident] = row
        return self.expected[ident]

    def get(self, ident):
        self.authority.verify()
        current = self.authority._read(ident)
        if current is None:
            return None
        return self.rows[ident] if current['_source'] == self._row(ident) else {}

    def create(self, ident, source):
        if self.rows.get(ident) != source:
            raise MigrationRefused('source changed during import')
        try:
            self.authority._write(ident, self._row(ident))
        except WriteConflict:
            pass  # A racing create is accepted only by the caller's exact readback.

    def count(self):
        self.authority.verify()
        response = self.authority.backend._request('GET', '/_count')
        if (not isinstance(response, dict) or type(response.get('count')) is not int
                or response.get('_shards', {}).get('failed') != 0):
            raise MigrationRefused('authority count was incomplete')
        self.authority.verify()
        return response['count']


def import_current_records(source_path, authority, *, checkpoint_path, dry_run=False, batch_size=100):
    """Import into a dedicated, pre-initialized authority; no history or cutover."""
    source = Path(source_path).resolve()
    checkpoint = Path(checkpoint_path).resolve()
    protected = [source, *(Path(str(source) + suffix) for suffix in ('-wal', '-shm', '-journal'))]
    if checkpoint in protected or any(p.exists() and checkpoint.exists() and checkpoint.samefile(p) for p in protected):
        raise MigrationRefused('checkpoint must not alias the source database or its sidecars')
    target = _AuthorityTarget(authority, source_path)
    return migrate_current_records(source_path, target, namespace=authority.namespace,
                                   workspace=authority.workspace, checkpoint_path=checkpoint_path,
                                   dry_run=dry_run, batch_size=batch_size)
