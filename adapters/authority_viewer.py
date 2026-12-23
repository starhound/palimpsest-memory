"""Read-only bridge from the standalone viewer to native OpenSearch MCP."""
import argparse
import hmac
import json
from pathlib import Path
import urllib.request

from adapters.local_ui import MAX_RESPONSE, NoRedirect, Viewer
from adapters.local_ui_oidc import OIDC, load_config


class AuthorityBackend:
    def __init__(self, call, *, source=None, credential_current=None, read_set=None):
        from palimpsest.cognition_bridge import Bridge

        self.call = call
        self._source = source
        self._credential_current = credential_current
        self._cognition_bridge = Bridge(read_set)

    def scoped_cognition(self, audience, action, args, admitted):
        def current():
            return admitted() and (action == 'status' or self._credential_current is None
                                   or self._credential_current())

        return self._cognition_bridge.call(self._source, audience, action, args, current)

    def read(self, operation, args):
        if operation == 'health':
            result = self.call('memory_health', {})
            if result.get('memory_backend') != 'opensearch' or result.get('authoritative') is not True:
                raise ValueError('native OpenSearch authority required')
            return result
        if operation == 'research_health':
            return {'configured_memory_backend': 'opensearch', 'components': {},
                    'health_semantics': 'Scoped OpenSearch authority; legacy research diagnostics are not available.'}
        if operation == 'lifecycle_summary':
            return {'counts': {}, 'limitations': ['Historical lifecycle aggregates are not available.']}
        if operation == 'maintenance_report':
            return {}
        if operation == 'inspect':
            return self.call('memory_inspect', {'id': args['id']})
        if operation == 'search_hybrid':
            return self.call('memory_search_hybrid', {**args, 'prefetch': False})
        if operation == 'list_facts':
            rows, offset = [], 0
            while offset < 1000:
                page = self.call('memory_browse', {'limit': 25, 'offset': offset})
                batch, next_offset = page['results'], page['next_offset']
                if not isinstance(batch, list) or len(batch) > 25:
                    raise ValueError('invalid inventory page')
                rows.extend(batch)
                if next_offset is None:
                    return {'results': rows, 'total': len(rows)}
                if next_offset != offset + 25:
                    raise ValueError('invalid inventory cursor')
                offset = next_offset
            raise ValueError('inventory exceeds bounded authority viewer capacity')
        raise ValueError('operation unavailable in read-only authority viewer')


MCP_ENDPOINT = 'http://127.0.0.1:15302/mcp'


def _read_token(token_file):
    with Path(token_file).open('r', encoding='utf-8') as stream:
        raw = stream.read(8193)
    token = raw.strip()
    if len(raw) > 8192 or not token or any(c.isspace() for c in token):
        raise ValueError('invalid read credential')
    return token


def mcp_read(token_file, *, token=None):
    token = _read_token(token_file) if token is None else token
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def call(tool, args):
        payload = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                   'params': {'name': tool, 'arguments': args}}
        request = urllib.request.Request(MCP_ENDPOINT, data=json.dumps(payload).encode(),
                                         headers={'Authorization': 'Bearer ' + token,
                                                  'Content-Type': 'application/json',
                                                  'Accept': 'application/json, text/event-stream'})
        with opener.open(request, timeout=10) as response:
            raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise ValueError('authority response too large')
        result = json.loads(raw)['result']
        if result.get('isError'):
            raise ValueError('authority operation unavailable')
        value = result.get('structuredContent')
        if value is None:
            parts = result['content']
            if len(parts) != 1 or parts[0].get('type') != 'text':
                raise ValueError('invalid authority response')
            value = json.loads(parts[0]['text'])
        if not isinstance(value, dict):
            raise ValueError('invalid authority response')
        return value

    return call


def require_workspace_owner(config):
    """This viewer reads one private workspace, not per-user partitions."""
    if len(config['allowed_subjects']) != 1:
        raise ValueError('private workspace viewer requires exactly one OIDC subject')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('listen', 'port', 'cert', 'key', 'oidc', 'code-file', 'read-token'):
        parser.add_argument('--' + name, required=True, type=int if name == 'port' else str)
    parser.add_argument('--read-only-cognition-set', type=Path,
                        help='Optional operator-owned private sidecar directory for read-only previews')
    parser.add_argument('--trusted-proxy', action='append')
    parser.add_argument('--client-ip-header', choices=('CF-Connecting-IP', 'X-Forwarded-For'))
    args = parser.parse_args()
    config = load_config(Path(args.oidc))
    require_workspace_owner(config)
    token = _read_token(args.read_token)
    call = mcp_read(args.read_token, token=token)
    backend = AuthorityBackend(call)
    health = backend.read('health', {})
    # Exactly one OIDC subject, one existing read credential and one fixed
    # scope. No automatic discovery I/O beyond the viewer's existing health
    # check. A different credential file invalidates this process's binding.
    from palimpsest.cognition import Authority

    if health.get('credential_role') == 'read' and all(
            isinstance(health.get(k), str) and health[k] for k in ('namespace', 'workspace')):
        source = Authority(MCP_ENDPOINT, health['namespace'], health['workspace'], token, exact_bridge=True)
        backend = AuthorityBackend(call, source=source, read_set=args.read_only_cognition_set,
                                   credential_current=lambda: hmac.compare_digest(token, _read_token(args.read_token)))
    oidc = OIDC(config)
    with Viewer(args.port, backend, args.code_file, listen=args.listen, cert=args.cert, key=args.key,
                public_origin=oidc.origin, public_oidc=oidc, oidc_only=True,
                trusted_proxies=args.trusted_proxy, client_ip_header=args.client_ip_header) as viewer:
        viewer.serve_forever()


if __name__ == '__main__':
    main()
