"""Typed in-process client for the opt-in native JSON adapter."""
import re
from typing import Literal, TypedDict, cast

import httpx

from adapters.opensearch_json import (
    _BEARER,
    _BROWSE_DEFAULT_LIMIT,
    _BROWSE_MAX_OFFSET,
    _reject_constant,
    _unique_object,
    _valid_browse_window,
    create_app,
)
from palimpsest.authority_client import AuthorityClientError
from palimpsest.opensearch_authority import _ID, _MAX_TEXT
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from palimpsest.opensearch_service import OpenSearchService

_BROWSE_MAX_REVISION = 2**31 - 1  # The authority maps revision as an OpenSearch integer.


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


class BrowseRow(TypedDict):
    id: str
    namespace: str
    workspace: str
    revision: int
    updated_at: str
    content: str
    source: str
    category: str
    entities: list[str]
    status: Literal['active']


class BrowsePage(TypedDict):
    results: list[BrowseRow]
    next_offset: int | None


class OpenSearchJsonClient:
    """Bind directly to one native service and its matching credential registry."""

    def __init__(self, service: OpenSearchService, registry: OpenSearchCredentialRegistry, token: str, *,
                 enable_browse: bool = False):
        if not isinstance(token, str) or len(token) > 4089 or not _BEARER.fullmatch('Bearer ' + token):
            raise AuthorityClientError('A valid native JSON bearer credential is required.')
        app = create_app(service, registry, enable_browse=enable_browse)
        self._scope = service.scope
        self._browse_categories = service._authority._categories
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url='http://opensearch-authority.invalid', trust_env=False, follow_redirects=False,
            headers={'Authorization': 'Bearer ' + token},
        )

    async def __aenter__(self):
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self._client.__aexit__(*exc)

    async def _post_result(self, operation: str, args: dict):
        try:
            response = await self._client.post('/v1/dispatch', json={'operation': operation, 'args': args})
            if (response.status_code == 200
                    and response.headers.get_list('content-type') == ['application/json']):
                envelope = response.json(object_pairs_hook=_unique_object, parse_constant=_reject_constant)
                if isinstance(envelope, dict) and envelope.keys() == {'result'}:
                    return envelope['result']
        except (httpx.HTTPError, ValueError, TypeError, RuntimeError):
            pass
        return None

    async def browse(self, *, limit: int = _BROWSE_DEFAULT_LIMIT, offset: int = 0) -> BrowsePage:
        """Read a scoped page of active records when enabled; offsets are not snapshots."""
        if not _valid_browse_window(limit, offset):
            raise AuthorityClientError('Invalid native JSON browse window.')
        result = await self._post_result('browse', {'limit': limit, 'offset': offset})
        if self._valid_browse_page(result, limit, offset):
            return cast(BrowsePage, result)
        raise AuthorityClientError('Native JSON browse refused or unconfirmed.')

    def _valid_browse_page(self, page, limit, offset):
        if not isinstance(page, dict) or page.keys() != BrowsePage.__required_keys__:
            return False
        rows, next_offset = page['results'], page['next_offset']
        if not isinstance(rows, list) or len(rows) > limit:
            return False
        if next_offset is not None and (type(next_offset) is not int or next_offset != offset + limit
                                        or next_offset > _BROWSE_MAX_OFFSET):
            return False
        seen = set()
        for row in rows:
            if (not isinstance(row, dict) or row.keys() != BrowseRow.__required_keys__
                    or not isinstance(row['id'], str) or not _ID.fullmatch(row['id'])
                    or not all(isinstance(row[key], str) and 0 < len(row[key]) <= maximum
                               for key, maximum in (('content', _MAX_TEXT), ('source', 256), ('updated_at', 64)))
                    or not isinstance(row['category'], str) or row['category'] not in self._browse_categories
                    or (row['namespace'], row['workspace']) != self._scope
                    or type(row['revision']) is not int or not 1 <= row['revision'] <= _BROWSE_MAX_REVISION
                    or row['status'] != 'active' or not isinstance(row['entities'], list)
                    or len(row['entities']) > 16 or not all(isinstance(entity, str) for entity in row['entities'])
                    or row['id'] in seen):
                return False
            seen.add(row['id'])
        return True

    async def select_retained_revision(self, ident: str, *, revision: int) -> RetainedRevision:
        """Read verified, body-free metadata; never substitute another revision."""
        result = await self._post_result('select_retained_revision', {'id': ident, 'revision': revision})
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
        raise AuthorityClientError('Native JSON exact revision read refused or unconfirmed.')
