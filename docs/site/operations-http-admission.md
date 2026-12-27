# JSON HTTP admission

Set connection, dispatch and body limits for the JSON adapter.

## Bounded JSON HTTP admission { #bounded-json-http-admission }

Use this comparison when sizing a single listener. Worker limits are not a
database workload budget or reserved capacity for a tenant.

| Boundary | SQLite JSON HTTP | SQLite MCP HTTP | OpenSearch authority MCP |
| --- | --- | --- | --- |
| Shared admission | `--max-workers` (32 handlers) | `--max-requests` (32 ASGI requests) | Same MCP request cap, plus loopback check |
| Canonical dispatch | `--max-read-workers` / `--max-write-workers` (16/4, no wait) | Shared 32 synchronous workers, read/write 16/4, opt-in waiters | Separate AnyIO limiter keyed to `--max-requests`; no SQLite lane/queue contract |
| Encoded POST body | `--max-body-bytes` (1 MiB), fixed-length framing; stricter route caps | `--max-body-bytes` (1 MiB), cumulative ASGI chunks | Same MCP byte policy |
| Body-read allowance | `--body-timeout` (10 s) | `--body-timeout` (10 s) | Same MCP allowance |
| CLI shutdown | [Signal drain on by default](global-http-shutdown.md) | [Opt-in supervised drain](mcp-http-shutdown.md) | No supervised drain |

Source: `adapters/global_http.py`, `adapters/http_admission.py`,
`adapters/palimpsest_mcp_http.py`, `adapters/mcp_http_admission.py`,
`adapters/mcp_execution.py`, `adapters/opensearch_authority_mcp.py`.

The `adapters.global_http` listener admits at most **32 simultaneous handler slots**
by default. Operators can set `--max-workers 1` through `--max-workers 256`, or pass
`max_workers=...` to `serve`. Invalid limits refuse before database creation.
For example, using a disposable local database and a server-side `PALIMPSEST_TOKEN`:

```bash
python -m adapters.global_http --db "$DEMO_DB" --host 127.0.0.1 --port 15400 --max-workers 16
```

There is **no application waiting queue**, and admission happens before constructing
an HTTP handler, authenticating a caller, reading a body or dispatching an operation.
Overflow gets a fixed, content-free HTTP 503 `overloaded` / `request not admitted`
response and a closed connection; a nonreading overflow peer gets at most a 100 ms
response-write budget. The kernel listen backlog is separate, not an application
queue. Handler completion, idle-peer disconnect and thread-start failure return
the slot. This bounds simultaneous admitted handlers, **not** SQLite work, total
process threads/memory or the duration of admitted requests. Request body bytes
have a separate bound described below.

A completely received overload response certifies that this attempt was not
dispatched. Read callers may explicitly try later; the server does not retry any
operation. Do not automatically retry writes, and never interpret a missing response,
timeout or connection reset as non-admission: an admitted mutation's outcome can be
unknown and needs readback/idempotency reconciliation. Overload responses expose no
principal, queued content or request details; unauthenticated overflow can receive
the same 503 before ordinary credential checks resume with available capacity.

### Independent authenticated dispatch limits { #independent-authenticated-dispatch-limits }

Within the shared handler ceiling, JSON HTTP now independently bounds active
canonical read dispatches (**16** by default) and mutation dispatches (**4** by
default). Set `--max-read-workers` and `--max-write-workers`, or matching
`serve(..., max_read_workers=..., max_write_workers=...)` keyword arguments; each
accepts an integer from 1 through 256 and refuses invalid values before SQLite
creation. For example:

```bash
python -m adapters.global_http --db "$DEMO_DB" --host 127.0.0.1 --port 15400 \
  --max-workers 32 --max-read-workers 16 --max-write-workers 4
```

GET health and POST canonical dispatch share these limits. Classification uses the
canonical operation registry's `mutating` flag, including aliases—not HTTP method,
caller arguments or a duplicated operation allowlist. Reads may still produce
canonical audit/derived state; a read slot is not a claim of read-only SQLite access.
After authentication, identity/body checks and before Service dispatch, a saturated
lane returns the same fixed content-free 503 with **zero waiting queue**. Ordinary
unauthenticated requests still get 401 when a shared handler slot is available.
An available opposite lane can continue; successful return, contract refusal and
exceptions release the dispatch slot. No refused call is dispatched or retried.
The earlier missing-response/unknown-mutation-outcome warning still applies.

### Global HTTP signal shutdown { #global-http-signal-shutdown }

`adapters.global_http` handles SIGINT and SIGTERM by fencing new handler
admissions, stopping the listener, and waiting up to five seconds for handlers
already admitted. Set `--shutdown-timeout` from 0 through 300 seconds to change
that request-drain allowance. The signal callback only sets a lock-free flag;
normal main-thread control flow stops the listener and waits. The listener runs
on a separate thread so `BaseServer.shutdown()` never waits on itself. See the
[global HTTP shutdown contract](global-http-shutdown.md) for timeout,
resource and unknown-mutation details. MCP HTTP has a separate opt-in signal
path; see [MCP HTTP signal shutdown](mcp-http-shutdown.md) for its grace period,
worker cleanup and response semantics.

For the single default CLI listener, these nested limits provide a measured
service boundary of at most **32 active handler threads**, including up to 16
read and 4 write dispatches, and at most **32 MiB of encoded request bodies**
buffered across those handlers (1 MiB each). The dispatch lanes do not add worker
threads beyond the handler cap. This is an input/concurrency envelope, not a hard
RSS limit: JSON decoding, response size, SQLite pages, idle sockets, and other
process-owned threads have separate costs.

Concurrent idempotency checks must explicitly configure enough mutation slots for
their entire admitted cohort; six contenders against the default four slots can
correctly receive 503 rather than six replay results. The retry regression admits
all six together before entering the real transaction path and verifies identical
results, one mutation and one request receipt, without changing service defaults
or automatically resubmitting an overloaded write.

These are **dispatch concurrency limits, not dedicated thread pools or reserved
handler capacity**: the shared handler ceiling can still refuse either class;
authentication, body parsing, subscription endpoints, telemetry and response writes
remain outside the per-lane dispatch bound. The dedicated source OAuth secret routes
use the write lane after their own admin/body checks (`adapters/source_auth_transport.py`).
Dispatch slots release before response
serialization, while the shared handler slot lasts until connection handling ends.
These lanes do not add an admitted-operation deadline or a hard aggregate process
RSS ceiling. The listener's handler, dispatch, body and queue bounds compose at
the service boundary; MCP uses [separate controls](operations-mcp-admission.md). Disposable
authenticated real-socket tests
cover same-lane saturation, opposite-lane progress, alias refusal and recovery;
these are contract controls, not production-load, latency, model-task-benefit,
new release or deployment claims.

### Bounded request bodies and unambiguous framing { #bounded-request-bodies-and-unambiguous-framing }

JSON HTTP POST routes have a **1,048,576-byte (1 MiB)** default body ceiling.
Set `--max-body-bytes` or `serve(..., max_body_bytes=...)` to an integer from
1 through 16,777,216; invalid limits refuse before SQLite creation. For example:

```bash
python -m adapters.global_http --db "$DEMO_DB" --host 127.0.0.1 --port 15400 \
  --max-body-bytes 262144
```

After authentication and identity-header checks, the listener requires exactly
one positive `Content-Length` consisting of one through eight ASCII decimal
digits (surrounding space/tab allowed). Missing, signed, zero, duplicated,
comma-joined, nondecimal or longer length fields and **any** `Transfer-Encoding`
are refused before a body read. Chunked requests are not supported. The fixed
HTTP 400 response is `invalid_body` / `invalid request body framing`; an incomplete
body detected at EOF gets the same refusal before JSON parsing or dispatch.
Valid declared lengths above the configured ceiling receive a fixed HTTP 413
`body_too_large` / `request body exceeds limit`, before reading the body. Both
subscription routes retain their stricter 16,384-byte ceiling, or the configured
ceiling if lower; their oversize status is now 413, not the prior generic 400.
Source OAuth secret routes have their own initial 16,384-byte length check,
then use the common bounded reader (which still enforces a lower configured limit).
These framing refusals close the connection, expose no request/identity content,
make no Service call, and do not retry. Wrong credentials still receive 401 before
body inspection when handler capacity is available. Valid JSON at the exact
byte boundary remains accepted; normal Service validation and scope gates follow.

The byte ceiling applies to bounded incremental buffered reads and encoded request
bytes, **not** decoded JSON-object size, request headers, kernel/TLS/proxy buffers,
whole-process memory or total bytes sent by a peer. HTTP admission ceilings remain
in force. MCP HTTP has a separate authenticated request, connection, body and
[worker boundary](operations-mcp-execution.md).

### Total admitted-body read deadline { #total-admitted-body-read-deadline }

JSON HTTP POST routes allow **10 seconds** by default to finish an admitted body
read. Configure `--body-timeout` or `serve(..., body_timeout=...)` with finite
numeric seconds from **0.05 through 300**; booleans, nonnumbers, NaN, infinity and
out-of-range values refuse before SQLite creation. For example:

```bash
python -m adapters.global_http --db "$DEMO_DB" --host 127.0.0.1 --port 15400 \
  --max-body-bytes 262144 --body-timeout 5
```

The monotonic deadline starts **after authentication, identity and framing/byte
admission**, immediately before reading body bytes. Each bounded `read1` receives
only the remaining allowance; partial/trickling input cannot renew the total
budget. Already buffered bytes are also checked against that deadline. An idle
or trickling admitted body receives fixed HTTP **408** `body_timeout` /
`request body deadline exceeded`, with no request/identity content, no Service
call and a closed connection. EOF-short bodies still receive 400 `invalid_body`;
oversize framing still receives 413 before reads; wrong credentials still receive
401 before body inspection when handler capacity is available. Both subscription
POST routes use this same body-read deadline and retain their stricter byte caps.
The prior socket timeout is restored on success, timeout and incomplete input.
Connection handling completion releases the shared handler slot, permitting a
subsequent valid authenticated request.

This bounds the **body-reading phase**, not headers, authentication, JSON decoding,
Service dispatch, response writes or the entire request. Timeout refusal delivery
and slot cleanup are subject to OS scheduling and response-write progress; this is
not a global process-memory/thread bound, hard real-time guarantee, graceful drain,
MCP deadline, fairness policy or nonzero queue. A completely received 408 means
this attempt did not reach Service dispatch; **a missing response still leaves a
possible mutation outcome unknown**. Never automatically retry a write on a
socket timeout. Real disposable socket/CLI controls demonstrate idle/trickle
refusal, unchanged valid/auth/framing paths and recovery. Versioned observations
are synthetic contract evidence, not production-load, comparative model-task or
end-to-end relay latency benefit.

[← Operations](operations.md) · [Next: MCP request admission →](operations-mcp-admission.md)