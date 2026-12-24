"""Process-local, content-free engine settings; no environment or model edits."""
import hashlib
import json
import threading
import uuid

from contracts.operations import ContractError, IdempotencyConflict

from palimpsest.domains.vectors.embedding_provider import RemoteGPUEmbeddingProvider
from palimpsest.domains.storage.security import CredentialRegistry

# Only attributes actually consumed by this live provider are writable.
TUNING = {
    'embedding_timeout': ('timeout', 0.1, 60.0, False),
    'embedding_recovery_timeout': ('recovery_timeout', 1.0, 300.0, False),
}

# Reviewed authorization and privacy contract for every key accepted by
# ``EngineSettings.update``. The inventory test requires exact key parity with
# TUNING, so adding a writable field without classifying it fails CI.
CAPABILITIES = {
    'embedding_timeout': {
        'capability': 'engine_settings.update.embedding_timeout',
        'privacy': 'operational configuration; non-secret numeric value',
        'role': 'admin', 'validation': 'number in [0.1, 60.0]; booleans rejected',
        'cas': 'required expected_version must match current state version',
        'audit': 'engine_settings_update; before/after numeric values',
    },
    'embedding_recovery_timeout': {
        'capability': 'engine_settings.update.embedding_recovery_timeout',
        'privacy': 'operational configuration; non-secret numeric value',
        'role': 'admin', 'validation': 'number in [1.0, 300.0]; booleans rejected',
        'cas': 'required expected_version must match current state version',
        'audit': 'engine_settings_update; before/after numeric values',
    },
}


class SettingsConflict(IdempotencyConflict):
    status = 409


class EngineSettings:
    def __init__(self, service):
        self.service = service
        self.lock = threading.RLock()
        self.epoch = uuid.uuid4().hex
        self.revision = 0
        from palimpsest.domains.retrieval.freshness_impact import FreshnessPolicyChanges
        self.freshness = FreshnessPolicyChanges(self)
        from palimpsest.domains.retrieval.retrieval_policy_rollback import RetrievalPolicyRollback
        self.retrieval_policy_rollback = RetrievalPolicyRollback(self)

    def _provider(self):
        provider = getattr(self.service.research, 'vector_provider', None)
        return provider if type(provider) is RemoteGPUEmbeddingProvider else None

    def _state(self):
        research = self.service.research
        provider = self._provider()
        vector = getattr(research, 'vector_store', None)
        # Never serialize endpoint, model ID, database path, credentials or repr.
        vector_types = {'SQLiteVectorStore': 'sqlite', 'ExplicitSQLiteBackend': 'sqlite',
                        'NativeElasticsearchVectorStore': 'elasticsearch',
                        'NativeOpenSearchVectorStore': 'opensearch',
                        'MongoVectorStore': 'mongodb', 'WeaviateVectorBackend': 'weaviate'}
        rows = []
        for key, (attr, low, high, integer) in TUNING.items():
            rows.append({'key': key, 'effective': getattr(provider, attr) if provider else None,
                         'editable': provider is not None and not self.service.store.read_only,
                         'minimum': low, 'maximum': high,
                         'type': 'integer' if integer else 'number',
                         'restart_required': False, 'status': 'effective' if provider else 'unavailable'})
        inventory = {
            'embedding_provider': 'remote-gpu' if provider else 'unavailable',
            'embedding_model_configured': bool(provider and provider.model_id),
            'embedding_dimension': provider._dimension if provider else None,
            'embedding_endpoint': 'configured; hidden' if provider else 'unavailable',
            'vector_backend': vector_types.get(type(vector).__name__, 'unavailable' if vector is None else 'other'),
            'vector_dimension': getattr(vector, 'dimension', None) if type(vector).__name__ in vector_types else None,
            'vector_request_timeout': getattr(vector, 'timeout', None) if type(vector).__name__ in vector_types else None,
            'failure_threshold': provider.failure_threshold if provider else None,
            'embedding_batch_size': provider.batch_size if provider else None,
            'recovery_timeout': provider.recovery_timeout if provider else None,
            'query_cache_capacity': 256, 'embedding_cache_capacity': 10000,
            'query_cache_entries': len(getattr(research, '_query_embedding_cache', {})),
            'embedding_cache_entries': len(getattr(research, '_embedding_cache', {})),
        }
        fingerprint = hashlib.sha256(json.dumps([id(provider), rows, inventory['vector_backend']], sort_keys=True).encode()).hexdigest()
        return {'version': self.epoch + ':' + str(self.revision) + ':' + fingerprint,
                'settings': rows, 'inventory': inventory,
                'persistence': 'process-local; restart restores operator configuration',
                'staged': False,
                'operator_only': ['model', 'endpoint', 'credentials', 'vector selection/path/index/dimension',
                                  'batch size', 'circuit failure threshold'],
                'restart_required_settings': ['model', 'endpoint', 'credentials', 'vector configuration', 'batch size'],
                'fixed_settings': ['query cache capacity', 'embedding cache capacity'],
                'per_request_settings': ['retrieval limit', 'candidate limit', 'relationship/expansion/diversity policies']}

    def read(self, principal):
        CredentialRegistry.require(principal, 'agent', self.service.store.workspace)
        with self.lock:
            result = self._state()
            result['can_update'] = principal.role == 'admin' and any(r['editable'] for r in result['settings'])
            return result

    def update(self, principal, expected_version, changes):
        CredentialRegistry.require(principal, 'admin', self.service.store.workspace)
        if self.service.store.read_only:
            raise PermissionError('settings are read-only')
        if (not isinstance(expected_version, str) or len(expected_version) > 256
                or not isinstance(changes, dict) or not changes or set(changes) - TUNING.keys()):
            raise ContractError('invalid settings request')
        for key, value in changes.items():
            _, low, high, integer = TUNING[key]
            if (type(value) not in ((int,) if integer else (int, float))
                    or not low <= value <= high):
                raise ContractError('invalid settings value')
        with self.lock:
            before = self._state()
            if expected_version != before['version']:
                raise SettingsConflict('stale settings version; reload effective state')
            provider = self._provider()
            if provider is None:
                raise ContractError('live embedding provider unavailable; operator configuration required')
            # A caller-owned transaction could roll back after this returns.
            if getattr(self.service.store._transaction_state, 'connection', None) is not None:
                raise ContractError('settings require an independent service transaction')
            previous = {key: getattr(provider, TUNING[key][0]) for key in changes}
            actor = json.dumps([principal.principal_id, principal.agent, principal.deployment, principal.workspace])
            try:
                with self.service.store.transaction():
                    self.service.store.audit_event(None, actor, 'engine_settings_update', 'engine_settings', 'ok',
                        details={'before': previous, 'after': changes, 'version': before['version'],
                                 'persistence': 'process-local'})
                    for key, value in changes.items():
                        setattr(provider, TUNING[key][0], value)
            except BaseException:
                for key, value in previous.items():
                    setattr(provider, TUNING[key][0], value)
                raise
            self.revision += 1
            return dict(self.read(principal), outcome='applied', restart_required=False)
