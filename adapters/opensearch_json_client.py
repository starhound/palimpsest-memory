"""Typed in-process client for the opt-in native JSON adapter."""
import re
from typing import Literal, TypedDict, cast

import httpx

from adapters.opensearch_json import (
    _BEARER,
    _reject_constant,
    _unique_object,
    create_app,
)
from palimpsest.authority_client import AuthorityClientError
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from palimpsest.opensearch_service import OpenSearchService


class RetainedRevision(TypedDict):
    id: str
    revision: int
    updated_at: str
    source: str
    category: str
    status: Literal['active', 'superseded']
    t_valid: str | None
    t_invalid: str | None
    content_sha256: str


class OpenSearchJsonClient:
    """Bind directly to one native service and its matching credential registry."""

    def __init__(self, service: OpenSearchService, registry: OpenSearchCredentialRegistry, token: str):
        if not isinstance(token, str) or len(token) > 4089 or not _BEARER.fullmatch('Bearer ' + token):
            raise AuthorityClientError('A valid native JSON bearer credential is required.')
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(service, registry)),
            base_url='http://opensearch-authority.invalid', trust_env=False, follow_redirects=False,
            headers={'Authorization': 'Bearer ' + token},
        )

    async def __aenter__(self):
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self._client.__aexit__(*exc)

    async def select_retained_revision(self, ident: str, *, revision: int) -> RetainedRevision:
        """Read verified, body-free metadata; never substitute another revision."""
        try:
            response = await self._client.post('/v1/dispatch', json={
                'operation': 'select_retained_revision', 'args': {'id': ident, 'revision': revision},
            })
            if (response.status_code == 200
                    and response.headers.get_list('content-type') == ['application/json']):
                envelope = response.json(object_pairs_hook=_unique_object, parse_constant=_reject_constant)
                result = envelope['result'] if isinstance(envelope, dict) and envelope.keys() == {'result'} else None
                if (isinstance(result, dict) and result.keys() == RetainedRevision.__required_keys__
                        and isinstance(result['id'], str) and result['id'] == ident
                        and type(result['revision']) is int and result['revision'] >= 1
                        and result['revision'] == revision
                        and all(isinstance(result[key], str) for key in ('updated_at', 'source', 'category'))
                        and result['status'] in ('active', 'superseded')
                        and all(result[key] is None or isinstance(result[key], str) for key in ('t_valid', 't_invalid'))
                        and isinstance(result['content_sha256'], str)
                        and re.fullmatch(r'[0-9a-f]{64}', result['content_sha256'])):
                    return cast(RetainedRevision, result)
        except (httpx.HTTPError, ValueError, TypeError, RuntimeError):
            pass
        raise AuthorityClientError('Native JSON exact revision read refused or unconfirmed.')
