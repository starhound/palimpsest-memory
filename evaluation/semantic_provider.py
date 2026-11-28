"""Semantic embedding provider adapter for the matched vector study (issue #35).

Discovers the authorized LAN embedding endpoint from existing deployment
environment variable names without printing or persisting secrets.

Supported env var names (checked in order, no fallbacks invented):
  Endpoint URL:  REMOTE_GPU_EMBEDDING_URL, LM_STUDIO_EMBEDDING_URL
  Model ID:      REMOTE_GPU_EMBEDDING_MODEL, LM_STUDIO_EMBEDDING_MODEL
  API key:       REMOTE_GPU_API_KEY, LM_STUDIO_API_KEY
  Allow remote:  PALIMPSEST_EMBEDDING_ALLOW_REMOTE, REMOTE_GPU_EMBEDDING_ALLOW_REMOTE

Only one endpoint is selected; no round-robin or fallback between providers.
The adapter adds a .calls counter matching the NumericFixtureProvider interface
so both providers can be used interchangeably in run_matched_semantic.

No secrets are printed, logged, or stored in report output.
"""
from __future__ import annotations

import os


def _env_first(environ, *names):
    """Return the first non-empty value from the given env var names."""
    for name in names:
        value = environ.get(name, '').strip()
        if value:
            return value
    return None


def discover_endpoint_config(environ=None):
    """Return a dict of endpoint configuration metadata (no secret values).

    Keys: url_configured, model_id, allow_remote.
    Raises ValueError with an exact required-config message if no URL is found.
    """
    env = os.environ if environ is None else environ
    url = _env_first(env,
                     'REMOTE_GPU_EMBEDDING_URL',
                     'LM_STUDIO_EMBEDDING_URL')
    if not url:
        raise ValueError(
            'No semantic embedding endpoint configured. '
            'Required: REMOTE_GPU_EMBEDDING_URL or LM_STUDIO_EMBEDDING_URL '
            '(e.g. http://100.x.x.x:1234/v1). '
            'Optional: REMOTE_GPU_EMBEDDING_MODEL or LM_STUDIO_EMBEDDING_MODEL, '
            'REMOTE_GPU_API_KEY or LM_STUDIO_API_KEY, '
            'PALIMPSEST_EMBEDDING_ALLOW_REMOTE=1.'
        )
    model = _env_first(env,
                       'REMOTE_GPU_EMBEDDING_MODEL',
                       'LM_STUDIO_EMBEDDING_MODEL')
    allow_remote_raw = _env_first(env,
                                  'PALIMPSEST_EMBEDDING_ALLOW_REMOTE',
                                  'REMOTE_GPU_EMBEDDING_ALLOW_REMOTE') or ''
    allow_remote = allow_remote_raw.lower() in {'1', 'true', 'yes'}
    from urllib.parse import urlparse
    parsed = urlparse(url)
    return {
        'url_configured': True,
        'scheme': parsed.scheme,
        'host': parsed.hostname,
        'port': parsed.port,
        'model_id': model or '(none configured)',
        'allow_remote': allow_remote,
    }


class SemanticProviderWrapper:
    """Wraps RemoteGPUEmbeddingProvider with a .calls counter.

    The underlying provider handles circuit-breaking, batching, and auth.
    This wrapper only adds the .calls attribute expected by run_matched_semantic.
    Dimension is None until the first embed call resolves it from the server.
    """

    def __init__(self, remote_provider):
        self._provider = remote_provider
        self.calls = 0
        self.failures = 0

    @property
    def model_id(self):
        return self._provider.model_id

    @property
    def dimension(self):
        # Populated by RemoteGPUEmbeddingProvider after the first successful embed.
        return self._provider._dimension

    def embed(self, texts):
        self.calls += 1
        try:
            return self._provider.embed(texts)
        except Exception:
            self.failures += 1
            raise


def build_semantic_provider(environ=None, timeout=30.0):
    """Construct a SemanticProviderWrapper from the configured environment.

    Raises ValueError with required-config details if no endpoint is found.
    Does not print, log, or return any secret values.
    Does not trigger backfill, model switch, or production DB writes.
    """
    env = os.environ if environ is None else environ
    # discover_endpoint_config raises ValueError if no URL is found.
    discover_endpoint_config(env)

    url = _env_first(env, 'REMOTE_GPU_EMBEDDING_URL', 'LM_STUDIO_EMBEDDING_URL')
    model = _env_first(env, 'REMOTE_GPU_EMBEDDING_MODEL', 'LM_STUDIO_EMBEDDING_MODEL')
    api_key = _env_first(env, 'REMOTE_GPU_API_KEY', 'LM_STUDIO_API_KEY')
    allow_remote_raw = _env_first(env,
                                  'PALIMPSEST_EMBEDDING_ALLOW_REMOTE',
                                  'REMOTE_GPU_EMBEDDING_ALLOW_REMOTE') or ''
    allow_remote = allow_remote_raw.lower() in {'1', 'true', 'yes'}

    from palimpsest.embedding_provider import RemoteGPUEmbeddingProvider
    provider = RemoteGPUEmbeddingProvider(
        url,
        model,
        api_key=api_key,
        timeout=timeout,
        batch_size=32,
        allow_remote=allow_remote,
        failure_threshold=3,
        recovery_timeout=30.0,
    )
    return SemanticProviderWrapper(provider)
