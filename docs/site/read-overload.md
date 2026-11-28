# Handle read admission overload

The dependency-free Python `RemoteClient` distinguishes the server's fixed
HTTP 503 admission refusal from an ordinary HTTP or transport failure for its
`search()`, `context_packet()` and `health()` methods. No call is automatically
retried. This is caller advice for these known read operations, not a new queue,
a fairness guarantee or exactly-once audit accounting.

```python
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.read_overload import RetryableReadOverload

# Use your already configured authenticated endpoint and server-bound identity.
client = RemoteClient(endpoint, token, Identity(agent, deployment, workspace))
try:
    rows = client.search("Cedar owner", limit=5)
except RetryableReadOverload as refusal:
    assert refusal.code == 503 and refusal.retry_safe
    # Return control to the caller. If still relevant, submit a fresh read later
    # within your own finite deadline/backoff budget; this example never retries.
    raise  # Do not present a refused read as a successful empty result.
```

`RetryableReadOverload` remains an `urllib.error.HTTPError` for compatibility,
but has the fixed string `read not admitted; caller may retry`. Its response is
already closed. Classification requires status 503 and this exact JSON object
(no duplicate keys or extra fields):

```json
{"error":{"code":"overloaded","message":"request not admitted"}}
```

The refusal reader requests at most 257 bytes, accepting at most 256, and closes
the 503 response on both accepted and rejected inspection. Malformed, oversized,
changed or unreadable responses retain the original `HTTPError` without retry
advice; their inspected response stream is closed/consumed. Other HTTP statuses
keep their existing error and caller-owned response; callers must close them.
This signal assumes a trusted configured server/transport. An arbitrary proxy
can forge a response; matching JSON is not independent origin authentication.

Mutations, unknown operations and transport failures are never classified as
retry-safe or replayed. In particular, missing mutation responses remain
**unknown outcomes**, not evidence that a write was rejected or rolled back.
Read calls can still create server audit/attribution records; safe read advice
is not a promise of exactly-once ancillary events. The HTTP helper does not wrap
MCP. Canonical MCP read admission refusals have a separate fixed tool error
(`read not admitted; caller may retry; no tool invocation`); write and unknown
tool refusals stay generic, with no automatic retry on either transport.

| What the client observes | What to conclude |
| --- | --- |
| Exact fixed JSON refusal from the trusted JSON HTTP origin | This attempt did not dispatch. Only the three documented `RemoteClient` methods classify it as a typed retry-safe read refusal. A later read is a new attempt. |
| Canonical SQLite MCP fixed read execution error | No tool invocation for that attempt. This is an MCP tool error, including eligible queue refusals, not the JSON HTTP helper's exception. |
| Other 503 (including `degraded_read_only`, proxy errors and server-level MCP limits), transport timeout, EOF, reset or lost response | Not the helper's positive non-admission signal. For a mutation, treat the outcome as unknown until operation-specific receipt or authoritative readback resolves it. |

## Verification and limits

Run the synthetic transport/client controls:

```bash
PYTHONPATH=. python -m unittest tests.test_remote_read_overload -v
```

The tests exercise authenticated read-lane saturation before Service invocation,
pre-handler health saturation, recovery, bounded/refused response inspection,
HTTP-error compatibility, and unchanged mutation/auth/unknown-outcome handling.
Fault-only response cases use synthetic streams; they are not vendor execution.
There is no new automatic retry, production activation, live performance claim,
queue configuration, aggregate resource ceiling or model task-benefit result.
See [Operations](operations.md) for admission boundaries and
[HTTP and Python API](api.md) for the ordinary client contract.

Source: `palimpsest/client.py`, `palimpsest/read_overload.py`, `adapters/http_admission.py`, `adapters/global_http.py`, `adapters/mcp_http_admission.py`, `adapters/mcp_execution.py`.
