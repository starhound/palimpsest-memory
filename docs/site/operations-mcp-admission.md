# MCP request admission

Bound MCP connections, POST size and body read time.

## Bounded MCP HTTP request admission { #bounded-mcp-http-request-admission }

The separate `adapters.palimpsest_mcp_http` listener now admits at most **32
in-flight HTTP requests** per application by default. Configure `--max-requests`
or `create_app(service, max_requests=...)` with an integer from **1 through 256**.
Invalid configuration refuses before application construction; the CLI validates
before creating database directories or opening SQLite. For an already provisioned
disposable database (the MCP listener does not bootstrap credentials):

```bash
python -m adapters.palimpsest_mcp_http --db "$DEMO_DB" --host 127.0.0.1 --port 15300 \
  --max-requests 16
```

One shared **nonwaiting** admission gate covers all HTTP methods, including
initialization, tool listing, tool calls and streaming requests. It runs before
the inner authentication middleware, body consumption, MCP parsing or Service
dispatch. A saturated gate returns fixed, content-free HTTP **503**
`overloaded` / `request not admitted`, regardless of the presented credential;
no body is consumed and no refused request reaches the inner application. With
capacity available, ordinary invalid credentials still receive 401 and forged
scope headers 403. Authentication, per-dispatch live revocation, roles and
server-derived scope remain unchanged. No principal, queue contents, request text
or mutation counters are exposed by overload responses.

The CLI configures Uvicorn with `limit_concurrency=max_requests+2` and caps the
listener's owned HTTP protocol connections at `max_requests+1`. One extra
connection above the app request limit is allowed at the protocol layer;
Uvicorn's counter has another slot because it also observes the ASGI task.
The app gate still admits at most `max_requests` requests. Excess sockets may
close before HTTP parsing; a server-level 503 need not have the app JSON body.
With defaults, one SQLite MCP HTTP process
admits at most 32 requests, owns at most 33 HTTP connections, accumulates at most
32 MiB in encoded POST body buffers across those slots, and runs at most 32
canonical synchronous tool workers total (shared cap, with 16 reads and 4 writes
by default). Body replay makes one additional bounded bytes copy while each
request is parsed; JSON objects and ASGI/parser frame allocations have separate
size overhead. The worker and request counts are nested bounds, not additive.

A slot lasts until the **inner ASGI application returns**, including response
sends and long-lived streams; successful return, propagated exceptions and
cancellation release it in `finally`. A peer disconnect releases capacity only
when the inner application observes it and exits. A disconnect or cancellation
is **not** proof that a dispatched mutation rolled back. Non-HTTP ASGI lifecycle
messages bypass the gate, and separate application instances have separate limits.
This gate does not cancel operations, create an application waiting queue, retry
requests, or add stdio admission. Body-byte and read-duration limits are separate
controls. The configured figures above bound service requests, worker threads,
and HTTP connections for the single CLI listener; they do not establish a hard
process RSS or response-size ceiling. Kernel listen backlog/proxy buffers,
rejected-response writes and blocked event-loop work remain outside these
application counters. Multiple embedded server instances have separate limits
whose ceilings add. Slow admitted requests/streams can occupy all slots.

Source: `adapters/palimpsest_mcp_http.py`, `adapters/mcp_http_admission.py` and
`adapters/http_admission.py`. OpenSearch authority uses the same HTTP request/body
controls after its loopback guard, but `adapters/opensearch_authority_mcp.py` uses
its own AnyIO limiter sized by `max_requests`, not SQLite's canonical worker
lanes, queues or supervised drain.

A **completely received** overload response means this attempt did not enter the
inner application. Read callers may explicitly try later, but the server does
not retry. Never automatically replay writes or treat a missing response as
non-admission: use supported idempotency/readback reconciliation for unknown
mutation outcomes. Synthetic authenticated ASGI tests exercise initialize →
list → call, cancellation and auth/scope boundaries; a real loopback CLI/socket
control demonstrates held-body saturation, disconnect and recovery. These are
contract controls, not production-load, memory/RSS, relay-latency, model-task
benefit, runtime activation or deployment evidence.

## Bounded authenticated MCP POST bodies { #bounded-authenticated-mcp-post-bodies }

MCP HTTP now buffers at most **1 MiB of encoded POST body** by default before
passing the complete body to MCP/JSON parsing. Set `--max-body-bytes` or
`create_app(service, max_body_bytes=...)` to a strict integer **1..16777216**.
Configuration is validated before app construction; CLI validation happens before
creating directories or opening SQLite. For an already provisioned disposable DB:

```bash
python -m adapters.palimpsest_mcp_http --db "$DEMO_DB" --host 127.0.0.1 --port 15300 \
  --max-requests 16 --max-body-bytes 1048576
```

The shared request ceiling still runs first. With capacity available, credential
and forged-scope rejection run **before body consumption** (401/403 unchanged).
Then cumulative **bytes**, not characters or caller-declared Content-Length, are
checked across incoming ASGI chunks. Exact-boundary bodies reach the unchanged
MCP protocol; an oversized body receives fixed content-free HTTP **413**,
`body_too_large` / `request body exceeds limit`, before MCP parsing or any Service
call. The overflowing chunk is not appended; remaining chunks are not drained by
this middleware. It does not trust Content-Length to authorize a larger payload.
Framing and transport buffering remain the ASGI server/proxy's responsibility.

A disconnect or cancellation during this pre-parser buffer does not invoke the
inner MCP app and returns the outer shared slot on exit. The original receive
channel remains available after the single complete-body replay, preserving
stream disconnect handling. GET/DELETE and non-HTTP lifecycle messages bypass
this body buffer, not the existing authentication/shared admission boundaries.

This is an **encoded input-buffer bound**, not a process RSS, incoming ASGI-frame,
proxy/socket/header, decompression, JSON object, response, or elapsed-time bound.
The ASGI server can already have allocated an oversized chunk before delivering
it; accepted body replay also makes a bounded bytes copy. Slow admitted bodies
can still hold all shared slots. Synchronous canonical tool functions now use
a [separate worker pool](operations-mcp-execution.md), rather than running directly
on the event loop. See [execution limits](operations-mcp-execution.md) for read/write quotas, bounded queues and the measured aggregate ceiling. The body-read deadline is separate. These controls do not
promise a hard process RSS or response-size ceiling.

A completely received 413 proves this attempt did not enter MCP/Service. Missing
mutation responses remain unknown; neither this middleware nor the server blindly
retries writes. Synthetic tests exercise authenticated initialize → list → call,
UTF-8/chunk overflow with zero dispatch, exact-boundary write/replay/conflict,
auth-first refusal, disconnect/cancellation and real CLI/socket 200/413/200/401.
This is contract evidence, not production-load/RSS, relay-latency, comparative
model-task benefit, runtime activation or deployment proof.


## Total authenticated MCP body-read deadline { #total-authenticated-mcp-body-read-deadline }

The separate MCP HTTP listener allows **10 seconds** by default to finish reading
an authenticated POST body. Configure `--body-timeout` or
`create_app(service, body_timeout=...)` with finite numeric seconds from **0.05
through 300**. Booleans, nonnumbers, NaN, infinity and out-of-range values refuse
before app construction; CLI validation precedes directory/SQLite creation.
For an already provisioned disposable database:

```bash
python -m adapters.palimpsest_mcp_http --db "$DEMO_DB" --host 127.0.0.1 --port 15300 \
  --max-requests 16 --max-body-bytes 1048576 --body-timeout 5
```

The shared request ceiling remains first, followed by credential and forged-scope
checks: 401/403 still happen **without consuming the body** when capacity is
available. Immediately before the first body receive, one monotonic deadline is
created. Every chunk uses the remaining allowance, including a post-receive check
for already-buffered/non-yielding input; trickling cannot renew the total budget.
An idle, trickling or late completed body receives fixed, content-free HTTP **408**
`body_timeout` / `request body deadline exceeded`, before MCP parsing or any
Service call. The unfinished receive is cancelled on deadline expiry, no remainder
is drained by this middleware, and exit returns the outer request slot. The byte
limit still gives 413 for an oversized chunk received within the budget. External
request cancellation still propagates; a disconnect is not retried.

The deadline ends when the bounded body buffer is complete. MCP parsing, Service
dispatch, response sends, subsequent stream/disconnect receives, authentication,
headers and GET/DELETE/lifespan are **not** covered by this body-read budget.
Transport/proxy connection reuse and buffering remain server responsibilities.
Event-loop blocking, scheduling, receive cancellation and response-write progress
can delay timeout delivery/slot release: this is not a hard real-time or global
resource guarantee. A completely received 408 certifies this attempt did not reach
Service dispatch; **a missing response leaves mutation outcome unknown**. No
automatic write retries are introduced. Independent synchronous canonical MCP
worker lanes have [separate limits](operations-mcp-execution.md); configurable worker bounds, bounded read/write
queues and mixed-lane aggregate request/worker ceilings have focused tests.
These controls do not establish a hard process RSS or response-size ceiling.

Disposable authenticated ASGI and actual CLI/socket tests cover default/invalid
configuration, trickle and idle refusal, zero-dispatch/zero-row timeout, initialize
→ list → write/replay, auth/scope-first rejection and slot recovery. See
`tests/test_mcp_http_admission.py` and `tests/test_http_body_deadline.py`.

[← Operations](operations.md) · [Next: MCP execution and drain →](operations-mcp-execution.md)