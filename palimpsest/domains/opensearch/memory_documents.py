"""OpenSearch-native storage for Hermes MEMORY.md and USER.md snapshots.

The caller supplies a dedicated concrete index client. No SQLite access or
fallback is performed here; authorization is bound to the authenticated owner.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re

from palimpsest.document_entries import split_document_content

_NAMES = frozenset({'MEMORY.md', 'USER.md'})
_HEX = re.compile(r'[0-9a-f]{64}\Z')
_COMPATIBILITY_MODES = frozenset({'sqlite-global-v1'})


class OpenSearchMemoryDocuments:
    def __init__(self, backend, namespace: str, workspace: str, *,
                 recall_authority=None, compatibility_mode=None):
        if any(not isinstance(value, str) or not value or '\x00' in value for value in (namespace, workspace)):
            raise ValueError('invalid memory document scope')
        if compatibility_mode is not None and compatibility_mode not in _COMPATIBILITY_MODES:
            raise ValueError('unsupported memory document compatibility mode')
        if compatibility_mode is not None and recall_authority is None:
            raise ValueError('memory document compatibility mode requires a recall authority')
        if recall_authority is not None:
            get = (lambda key: recall_authority.get(key)) if isinstance(recall_authority, dict) else (
                lambda key: getattr(recall_authority, key, None))
            if (get('namespace'), get('workspace')) != (namespace, workspace):
                raise ValueError('memory document recall authority scope mismatch')
            if getattr(recall_authority, 'backend', None) is backend:
                raise ValueError('memory document recall requires a distinct authority index')
        self.backend, self.namespace, self.workspace = backend, namespace, workspace
        self.recall_authority = recall_authority
        self.compatibility_mode = compatibility_mode
        self._identity = None

    def _mapping(self):
        return {'dynamic': 'strict', '_meta': {'schema': 'hermes-memory-documents-v1',
                'namespace': self.namespace, 'workspace': self.workspace}, 'properties': {
            'namespace': {'type': 'keyword'}, 'workspace': {'type': 'keyword'},
            'owner_agent': {'type': 'keyword'}, 'owner_deployment': {'type': 'keyword'},
            'name': {'type': 'keyword'}, 'content': {'type': 'text'},
            'revision': {'type': 'long'}, 'sha256': {'type': 'keyword'}}}

    def initialize(self):
        """Explicitly create the dedicated index, then pin its identity."""
        current = self.backend._request('GET', '', allow_not_found=True)
        if isinstance(current, dict) and current.get('status') == 404:
            self.backend._request('PUT', '', {'settings': {'index': {'number_of_replicas': 0}},
                                    'mappings': self._mapping()}, allow_already_exists=True)
        self.verify()

    def verify(self):
        """Read-only exact-index, schema, cluster and UUID verification."""
        current = self.backend._request('GET', '', allow_not_found=True)
        if isinstance(current, dict) and current.get('status') == 404:
            raise ValueError('memory document index missing; explicit initialization required')
        if not isinstance(current, dict) or set(current) != {self.backend.index}:
            raise ValueError('memory documents require exact concrete index')
        index = current[self.backend.index]
        index_settings = index.get('settings') if isinstance(index, dict) else None
        settings = index_settings.get('index', {}) if isinstance(index_settings, dict) else {}
        root = self.backend._request('GET', '/', root=True)
        cluster = root.get('cluster_uuid') if isinstance(root, dict) else None
        version = root.get('version') if isinstance(root, dict) else None
        translog = settings.get('translog', {}) if isinstance(settings, dict) else None
        if (not isinstance(index, dict) or index.get('mappings') != self._mapping()
                or index.get('aliases') != {}
                or not isinstance(translog, dict) or translog.get('durability', 'request') != 'request'
                or not isinstance(settings, dict)
                or not isinstance(settings.get('uuid'), str) or not settings['uuid']
                or not isinstance(cluster, str) or not cluster or cluster == '_na_'
                or not isinstance(version, dict) or version.get('distribution') != 'opensearch'):
            raise ValueError('memory document authority schema or identity mismatch')
        identity = (cluster, settings['uuid'])
        if self._identity is not None and self._identity != identity:
            raise RuntimeError('memory document authority identity changed')
        self._identity = identity

    def _owner(self, principal, *, write=False):
        if principal is None:
            raise PermissionError('authenticated owner required')
        def get(key):
            return principal.get(key) if isinstance(principal, dict) else getattr(principal, key, None)
        owner = (get('agent'), get('deployment'), get('workspace'))
        if (any(not isinstance(value, str) or not value or '\x00' in value or len(value) > 256 for value in owner)
                or owner[2] != self.workspace):
            raise PermissionError('memory document owner scope denied')
        role = get('role')
        if write and role not in ('admin', 'read-write'):
            raise PermissionError('write credential required')
        return owner

    def _id(self, owner, name):
        data = chr(0).join((self.namespace, self.workspace, *owner, name)).encode('utf-8')
        return hashlib.sha256(data).hexdigest()

    def _read(self, ident):
        doc = self.backend._request('GET', f'/_doc/{ident}', allow_not_found=True)
        if (isinstance(doc, dict) and doc.get('found') is False
                and doc.get('_id') == ident and doc.get('_index') == self.backend.index
                and not {'_source', 'fields', 'error'}.intersection(doc)):
            return None
        row = doc.get('_source') if isinstance(doc, dict) else None
        if (not isinstance(doc, dict) or doc.get('found') is not True
                or doc.get('_id') != ident or doc.get('_index') != self.backend.index
                or not isinstance(row, dict) or type(row.get('revision')) is not int
                or row['revision'] < 1 or not isinstance(row.get('content'), str)
                or not isinstance(row.get('sha256'), str) or not _HEX.fullmatch(row['sha256'])
                or hashlib.sha256(row['content'].encode('utf-8')).hexdigest() != row['sha256']
                or type(doc.get('_seq_no')) is not int or doc['_seq_no'] < 0
                or type(doc.get('_primary_term')) is not int or doc['_primary_term'] < 1):
            raise RuntimeError('invalid memory document readback')
        return doc

    def document(self, name, *, principal):
        if name not in _NAMES:
            raise ValueError('invalid memory document name')
        owner = self._owner(principal)
        self.verify()
        ident = self._id(owner, name)
        doc = self._read(ident)
        self.verify()
        if doc is None:
            return None
        row = doc['_source']
        expected = {'namespace': self.namespace, 'workspace': self.workspace,
                    'owner_agent': owner[0], 'owner_deployment': owner[1], 'name': name}
        if any(row.get(k) != v for k, v in expected.items()):
            raise RuntimeError('memory document scope mismatch')
        entries = split_document_content(row['content'])
        return {'name': name, 'content': row['content'], 'revision': row['revision'],
                'sha256': row['sha256'], 'entries': entries, 'entry_count': len(entries)}

    def _entry_keys(self, owner, name, content):
        """Deterministic entry identities, scoped to one owner and document.

        The owner is part of the key so that two owners writing the same
        paragraph in one workspace hold distinct derived entries; one owner's
        withdrawal can therefore never withdraw another owner's entry.
        """
        keys, seen = [], {}
        for entry in split_document_content(content):
            occurrence = seen.get(entry, 0)
            seen[entry] = occurrence + 1
            digest = hashlib.sha256(json.dumps(
                [self.namespace, self.workspace, owner[0], owner[1], name, entry, occurrence],
                ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
            keys.append(('document-recall:' + digest, entry))
        return keys

    def _sync_recall(self, owner, name, previous_content, content):
        """Reconcile SQLite-global compatibility entries; default is a no-op.

        Returns the applied plan so a failed document write can be rolled back
        to the exact previous recall snapshot.
        """
        if self.compatibility_mode != 'sqlite-global-v1':
            return None
        old = self._entry_keys(owner, name, previous_content)
        new = self._entry_keys(owner, name, content)
        category = 'user_pref' if name == 'USER.md' else 'general'
        source = 'document:' + name
        old_keys = {key for key, _ in old}
        new_keys = {key for key, _ in new}
        # Create or revive every current entry before withdrawing removed ones,
        # so a failed reconciliation never destroys the previous snapshot.
        for key, entry in new:
            self.recall_authority.remember_derived(entry, source, category, key)
        removed = []
        for key, entry in old:
            if key in new_keys:
                continue
            if self.recall_authority.withdraw_request(key).get('status') == 'withdrawn':
                removed.append((key, entry))
        return {'source': source, 'category': category,
                'added': [(key, entry) for key, entry in new if key not in old_keys],
                'removed': removed}

    def _rollback_recall(self, plan):
        """Restore the pre-sync recall snapshot after a refused document write."""
        if plan is None:
            return
        for key, _ in plan['added']:
            self.recall_authority.withdraw_request(key)
        for key, entry in plan['removed']:
            self.recall_authority.remember_derived(entry, plan['source'], plan['category'], key)

    def sync(self, name, content_b64, sha256, expected_revision, *, principal):
        if name not in _NAMES:
            raise ValueError('invalid memory document name')
        owner = self._owner(principal, write=True)
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('expected_revision must be a non-negative integer')
        if not isinstance(content_b64, str) or len(content_b64) > 4_000_000:
            raise ValueError('invalid bounded base64 content')
        if not isinstance(sha256, str) or not _HEX.fullmatch(sha256):
            raise ValueError('invalid sha256')
        try:
            raw = base64.b64decode(content_b64, validate=True)
            content = raw.decode('utf-8', errors='strict')
        except (ValueError, UnicodeDecodeError):
            raise ValueError('invalid base64 UTF-8 content') from None
        digest = hashlib.sha256(raw).hexdigest()
        if digest != sha256:
            raise ValueError('SHA256 mismatch')
        self.verify()
        ident = self._id(owner, name)
        previous = self._read(ident)
        self.verify()
        old = previous['_source'] if previous else None
        if old:
            expected = {'namespace': self.namespace, 'workspace': self.workspace,
                        'owner_agent': owner[0], 'owner_deployment': owner[1], 'name': name}
            if any(old.get(k) != v for k, v in expected.items()):
                raise RuntimeError('memory document scope mismatch')
            if old['sha256'] == digest:
                self._sync_recall(owner, name, old['content'], old['content'])
                return {'name': name, 'revision': old['revision'], 'sha256': digest,
                        'entry_count': len(split_document_content(old['content']))}
        current = old['revision'] if old else 0
        if current != expected_revision:
            raise ValueError(f'revision conflict: expected {expected_revision}, current revision is {current}')
        row = {'namespace': self.namespace, 'workspace': self.workspace,
               'owner_agent': owner[0], 'owner_deployment': owner[1], 'name': name,
               'content': content, 'revision': current + 1, 'sha256': digest}
        # Reconcile the compatibility recall view before advancing the document
        # revision. A reconciliation error leaves the old snapshot readable and
        # the same request can be replayed. A refused document write rolls the
        # recall view back to the exact previous snapshot.
        plan = self._sync_recall(owner, name, old['content'] if old else '', content)
        if previous is None:
            path = f'/_create/{ident}?refresh=wait_for&wait_for_active_shards=all'
        else:
            path = (f'/_doc/{ident}?refresh=wait_for&wait_for_active_shards=all'
                    f'&if_seq_no={previous["_seq_no"]}&if_primary_term={previous["_primary_term"]}')
        try:
            result = self.backend._request('PUT', path, row, allow_conflict=True)
            self.backend._lifecycle_ack(result, ident, ('created',) if previous is None else ('updated',))
        except BaseException:
            try:
                landed = self._read(ident)
                if landed is None or landed['_source'].get('sha256') != digest:
                    self._rollback_recall(plan)
            except Exception as rollback:
                raise RuntimeError('document write failed and derived recall rollback failed') from rollback
            raise
        saved = self._read(ident)
        self.verify()
        if (saved is None or saved['_source'] != row or saved['_seq_no'] != result.get('_seq_no')
                or saved['_primary_term'] != result.get('_primary_term')):
            raise RuntimeError('memory document write was not confirmed by readback')
        return {'name': name, 'revision': row['revision'], 'sha256': digest,
                'entry_count': len(split_document_content(saved['_source']['content']))}
