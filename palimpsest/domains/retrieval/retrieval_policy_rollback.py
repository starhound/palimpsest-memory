"""Persistent, CAS-protected selection of an optional native result policy."""
import base64
import hashlib
import hmac
import json

from contracts.operations import ContractError, IdempotencyConflict

from . import result_diversity
from .retrieval_comparison import compare
from palimpsest.domains.storage.security import CredentialRegistry

VERSION = 'retrieval-policy-rollback-v1'
DEFAULT_VERSION = 'native-default-v1'
MAX_TOKEN_BYTES = 16384
MAX_OUTPUT_BYTES = 65536
UNSUPPORTED_OPTIONS = (
    'native_bsc_reranking', 'configured_embedding_provider',
    'relationship_policy', 'normalization_policy', 'typo_policy', 'expansion_policy',
    'interval_filters',
)
_DIVERSITY_CONSTANTS = ('LEGACY_VERSION', 'VERSION', 'MODIFIER_VERSION', 'INVENTORY_VERSION')


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, allow_nan=False).encode('utf-8')


def _hash(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _name(store):
    scope = _canonical([store.namespace, store.workspace])
    return '__palimpsest_retrieval_policy__:' + hashlib.sha256(scope).hexdigest()


def _implemented_versions():
    if not callable(getattr(result_diversity, 'validate_policy', None)) or not callable(
        getattr(result_diversity, 'select', None)
    ):
        return set()
    return {getattr(result_diversity, name) for name in _DIVERSITY_CONSTANTS
            if isinstance(getattr(result_diversity, name, None), str)}


def _validate_policy(policy, *, allow_default=True):
    if not isinstance(policy, dict) or len(policy) > 2 or set(policy) - {'version', 'relevance_floor'}:
        raise ContractError('unsupported retrieval policy')
    version = policy.get('version')
    if version == DEFAULT_VERSION and allow_default:
        if set(policy) != {'version'}:
            raise ContractError('native-default-v1 accepts only its version')
        return {'version': DEFAULT_VERSION}
    if not isinstance(version, str) or version not in _implemented_versions():
        raise ContractError('retrieval policy implementation is unavailable')
    if 'relevance_floor' in policy and (
        type(policy['relevance_floor']) not in (int, float)
        or not 0.5 <= policy['relevance_floor'] <= 1
    ):
        raise ContractError('invalid retrieval policy relevance floor')
    try:
        checked = result_diversity.validate_policy(
            dict(policy, candidate_limit=256), 20)
    except (TypeError, ValueError, OverflowError):
        raise ContractError('unsupported retrieval policy') from None
    return {'version': checked['version'], **(
        {'relevance_floor': checked['relevance_floor']} if 'relevance_floor' in policy else {})}


class RetrievalPolicyRollback:
    """Reviews and applies one scoped default result-policy selection.

    The current default is absent/native BSC+entity retrieval. Only an explicit
    admin apply can select a historical result-diversity implementation. The
    selection is stored in the existing `documents` table under a reserved,
    scope-hashed name; it never creates or changes facts or vector state.
    """

    def __init__(self, settings):
        self.settings = settings
        self.store = settings.service.store

    def _state(self, db):
        row = db.execute('SELECT revision,content,sha256 FROM documents WHERE name=?',
                         (_name(self.store),)).fetchone()
        if row is None:
            policy = {'version': DEFAULT_VERSION}
            document_revision = 0
            content_hash = None
        else:
            try:
                raw = row['content']
                value = json.loads(raw)
                if (not isinstance(value, dict) or set(value) != {
                    'version', 'namespace', 'workspace', 'policy'
                } or value['version'] != VERSION or value['namespace'] != self.store.namespace
                        or value['workspace'] != self.store.workspace
                        or _canonical(value).decode('utf-8') != raw
                        or hashlib.sha256(raw.encode('utf-8')).hexdigest() != row['sha256']):
                    raise ValueError
                policy = _validate_policy(value['policy'])
                document_revision = row['revision']
                content_hash = row['sha256']
            except (TypeError, ValueError, UnicodeError, ContractError):
                raise ContractError('retrieval policy state is invalid; administrator review required') from None
        revision = _hash([self.store.namespace, self.store.workspace, document_revision, content_hash])
        return {'policy': policy, 'document_revision': document_revision,
                'content_hash': content_hash, 'revision': revision}

    def read(self, principal):
        CredentialRegistry.require(principal, 'admin', self.store.workspace)
        with self.store._connection() as db:
            state = self._state(db)
        return {'version': VERSION, 'current_policy': state['policy'],
                'policy_revision': state['revision'],
                'scope': {'namespace': self.store.namespace, 'workspace': self.store.workspace},
                'persistence': 'database-scoped revisioned selection; absent means native default',
                'content_included': False}

    def active_policy(self):
        """Read the current selection inside the Service retrieval snapshot."""
        with self.store._connection() as db:
            state = self._state(db)
        return None if state['policy']['version'] == DEFAULT_VERSION else state['policy']

    def _credential_key(self, principal):
        credential_id = getattr(principal, 'credential_id', None)
        principal_id = getattr(principal, 'principal_id', None)
        if not isinstance(credential_id, str) or not isinstance(principal_id, str):
            raise ContractError('an active registered admin credential is required')
        with self.store._connection() as db:
            row = db.execute('''SELECT c.token_hash FROM credentials c
                JOIN principals p ON p.id=c.principal_id
                JOIN principal_workspaces pw ON pw.principal_id=p.id
                WHERE c.id=? AND c.principal_id=? AND c.revoked_at IS NULL
                  AND p.revoked_at IS NULL AND p.role='admin' AND pw.workspace=?''',
                (credential_id, principal_id, self.store.workspace)).fetchone()
        if row is None:
            raise ContractError('an active registered admin credential is required')
        try:
            key = bytes.fromhex(row['token_hash'])
        except (TypeError, ValueError):
            raise ContractError('admin credential state is invalid') from None
        if len(key) != 32:
            raise ContractError('admin credential state is invalid')
        return key

    def _sign(self, payload, principal):
        encoded = base64.urlsafe_b64encode(_canonical(payload)).decode('ascii')
        mac = hmac.new(self._credential_key(principal), encoded.encode('ascii'), hashlib.sha256).hexdigest()
        token = encoded + '.' + mac
        if len(token.encode('utf-8')) > MAX_TOKEN_BYTES:
            raise ContractError('retrieval policy review token exceeds byte limit; narrow the query')
        return token

    def _decode(self, token, principal):
        if not isinstance(token, str) or not 1 <= len(token.encode('utf-8')) <= MAX_TOKEN_BYTES:
            raise ContractError('complete retrieval policy review is required')
        encoded, separator, signature = token.partition('.')
        expected = hmac.new(self._credential_key(principal), encoded.encode('ascii', 'ignore'), hashlib.sha256).hexdigest()
        if not separator or not hmac.compare_digest(signature, expected):
            raise ContractError('invalid retrieval policy review; preview again')
        try:
            return json.loads(base64.b64decode(encoded, altchars=b'-_', validate=True))
        except (ValueError, UnicodeError):
            raise ContractError('invalid retrieval policy review; preview again') from None

    def _comparison(self, principal, query, target, limit, candidate_limit,
                    work_limit, sql_step_limit, as_of, prefetch):
        with self.store._connection() as db:
            state = self._state(db)
        current_policy = state['policy']
        left = ({'version': 'lexical-v1'} if current_policy['version'] == DEFAULT_VERSION
                else {key: value for key, value in current_policy.items()})
        right = ({'version': 'lexical-v1'} if target['version'] == DEFAULT_VERSION
                 else {key: value for key, value in target.items()})
        comparison = compare(
            self.store, query, left, right, limit=limit,
            candidate_limit=candidate_limit, work_limit=work_limit,
            sql_step_limit=sql_step_limit, as_of=as_of, prefetch=prefetch,
            principal=principal)
        with self.store._connection() as db:
            if self._state(db)['revision'] != state['revision']:
                comparison.update(complete=False, deltas=[],
                                 truncation_reasons=['policy_revision_changed'])
                for arm in comparison['arms'].values():
                    arm['results'] = []
        return state, comparison

    def preview(self, principal, target_policy, query, limit=5, candidate_limit=256,
                work_limit=32768, sql_step_limit=200000, as_of=None, prefetch=False):
        CredentialRegistry.require(principal, 'admin', self.store.workspace)
        target = _validate_policy(target_policy)
        state, comparison = self._comparison(
            principal, query, target, limit, candidate_limit, work_limit,
            sql_step_limit, as_of, prefetch)
        changed_ids = [delta['id'] for delta in comparison['deltas']
                       if delta['left_rank'] != delta['right_rank']]
        report = {
            'version': VERSION,
            'current_policy': state['policy'],
            'target_policy': target,
            'current_policy_revision': state['revision'],
            'comparison_version': comparison['version'],
            'comparison_complete': comparison['complete'],
            'compatibility': {
                'target_implementation_available': True,
                'same_namespace_workspace': True,
                'sample_comparison_complete': comparison['complete'],
                'coverage': comparison['coverage'],
            },
            'corpus_revision': comparison['corpus_revision'],
            'scope': comparison['scope'],
            'sample': {'limit': limit, 'candidate_limit': candidate_limit,
                       'work_limit': work_limit, 'sql_step_limit': sql_step_limit,
                       'coverage': comparison['coverage'],
                       'as_of': comparison['as_of']},
            'unsupported_options': list(UNSUPPORTED_OPTIONS),
            'changed_result_ids': changed_ids if comparison['complete'] else [],
            'changed_result_count': len(changed_ids) if comparison['complete'] else None,
            'policy_change_required': state['policy'] != target,
            'comparison': comparison,
            'content_included': False,
            'provider_called': False,
            'review_token': None,
        }
        if comparison['complete'] and report['policy_change_required']:
            report['review_token'] = self._sign({
                'version': VERSION,
                'actor': self._actor(principal),
                'scope': [self.store.namespace, self.store.workspace],
                'current_policy_revision': state['revision'],
                'target_policy': target,
                'query': query,
                'limit': limit,
                'candidate_limit': candidate_limit,
                'work_limit': work_limit,
                'sql_step_limit': sql_step_limit,
                'as_of': comparison['as_of'],
                'prefetch': prefetch,
                'corpus_revision': comparison['corpus_revision'],
            }, principal)
        if len(_canonical(report)) > MAX_OUTPUT_BYTES:
            raise ContractError('retrieval policy preview exceeds response byte limit')
        return report

    def _actor(self, principal):
        return [getattr(principal, key, None) for key in
                ('principal_id', 'credential_id', 'agent', 'deployment', 'workspace')]

    def apply(self, principal, expected_policy_revision, review_token):
        CredentialRegistry.require(principal, 'admin', self.store.workspace)
        if self.store.read_only:
            raise PermissionError('retrieval policy selection is read-only')
        if getattr(self.store._transaction_state, 'connection', None) is not None:
            raise ContractError('retrieval policy apply requires an independent transaction')
        receipt = self._decode(review_token, principal)
        required = {'version', 'actor', 'scope', 'current_policy_revision', 'target_policy',
                    'query', 'limit', 'candidate_limit', 'work_limit', 'sql_step_limit',
                    'as_of', 'prefetch', 'corpus_revision'}
        if (not isinstance(receipt, dict) or set(receipt) != required
                or receipt['version'] != VERSION or receipt['actor'] != self._actor(principal)
                or receipt['scope'] != [self.store.namespace, self.store.workspace]
                or receipt['current_policy_revision'] != expected_policy_revision):
            raise ContractError('retrieval policy review does not match this actor, scope or revision')
        target = _validate_policy(receipt['target_policy'])
        state, comparison = self._comparison(
            principal, receipt['query'], target, receipt['limit'], receipt['candidate_limit'],
            receipt['work_limit'], receipt['sql_step_limit'], receipt['as_of'], receipt['prefetch'])
        if (state['revision'] != expected_policy_revision or not comparison['complete']
                or comparison['corpus_revision'] != receipt['corpus_revision']):
            raise IdempotencyConflict('retrieval policy or sample changed; preview again')
        actor = json.dumps(self._actor(principal), separators=(',', ':'))
        body = {'version': VERSION, 'namespace': self.store.namespace,
                'workspace': self.store.workspace, 'policy': target}
        content = _canonical(body).decode('utf-8')
        sha = hashlib.sha256(content.encode('utf-8')).hexdigest()
        name = _name(self.store)
        with self.store.transaction() as db:
            # Authentication was checked before the bounded comparison; check
            # current credential state again after acquiring the writer fence.
            self._credential_key(principal)
            current = self._state(db)
            if current['revision'] != expected_policy_revision:
                raise IdempotencyConflict('retrieval policy changed; preview again')
            revision = current['document_revision'] + 1
            db.execute('INSERT INTO documents(name,content,revision,sha256) VALUES(?,?,?,?) '
                       'ON CONFLICT(name) DO UPDATE SET content=excluded.content, '
                       'revision=excluded.revision, sha256=excluded.sha256 '
                       'WHERE documents.revision=?',
                       (name, content, revision, sha, current['document_revision']))
            if db.execute('SELECT changes()').fetchone()[0] != 1:
                raise IdempotencyConflict('retrieval policy changed; preview again')
            self.store.audit_event(None, actor, 'retrieval_policy_rollback_apply', name,
                'ok', details={'prior_policy_version': current['policy']['version'],
                               'target_policy_version': target['version'],
                               'prior_revision': current['revision'],
                               'new_document_revision': revision,
                               'corpus_revision': receipt['corpus_revision'],
                               'provider_called': False, 'facts_or_vectors_changed': False})
            new_state = self._state(db)
        return {'version': VERSION, 'outcome': 'applied',
                'current_policy': new_state['policy'],
                'policy_revision': new_state['revision'],
                'scope': {'namespace': self.store.namespace, 'workspace': self.store.workspace},
                'provider_called': False, 'facts_or_vectors_changed': False}
