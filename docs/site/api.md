# API and contracts

## Authenticated HTTP

The server exposes `GET /v1/health` and `POST /v1/dispatch`. HTTP dispatch returns a `result` object on success and a structured `error` on refusal. Scope and identity are derived from credentials; never send `namespace`, `workspace`, or `principal` as a way to select another tenant.

```json
{
  "operation": "search",
  "args": {"query": "integration tests", "limit": 5}
}
```

```bash
# PALIMPSEST_TOKEN must already be supplied by your secret manager.
curl --fail --silent --show-error   -H "Authorization: Bearer $PALIMPSEST_TOKEN"   -H 'Content-Type: application/json'   --data '{"operation":"search","args":{"query":"integration tests","limit":5}}'   http://127.0.0.1:15400/v1/dispatch
```

Avoid verbose HTTP logging and shell tracing around credentials. For shared process hosts, prefer a client library or protected header file over secrets exposed in command arguments.

## Python

```python
from palimpsest.store import Store
from palimpsest.service import Service

store = Store('/absolute/local/demo.sqlite3')
service = Service(store)
print(service.dispatch('health', {}))
```

This trusted-local example does not authenticate a remote principal. Remote adapters must authenticate and pass server-derived identity rather than trusting fields in a request.

## Discover before calling

[Operation reference](reference/operations.md) lists the current Service registry's required and optional arguments, permissions, and replay support. It is generated from `contracts.operations.REGISTRY`; transport-specific wrappers may expose a subset or use prefixed tool names. Use MCP `initialize → tools/list → tools/call` to discover the actual deployed tool schema. Unknown arguments are errors, not hints.

Typical refusal classes include invalid arguments, authentication/authorization refusal, request-ID conflict, schema incompatibility, and work-budget exhaustion. Do not retry a mutation blindly after an unknown transport outcome.
