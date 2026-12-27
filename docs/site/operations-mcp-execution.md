# MCP execution and drain

Bound synchronous tools and stop an embedding host without accepting more work.

## Bounded synchronous MCP tool execution { #bounded-synchronous-mcp-tool-execution }

Canonical **stdio and HTTP MCP** registrations run synchronous tool functions in
AnyIO worker threads, retaining their original signatures, validation, output
conversion and Service authorization. Async functions remain on the event loop.
Each `StrictFastMCP` instance allows at most **32 admitted synchronous executions**,
shared across tools and principals, with **no application waiting-admission queue**.
Within that shared ceiling, canonical synchronous tools have independent
**16-read / 4-write** admission quotas. Classification comes from the canonical
operation registry (all constituents for compound tools), never a caller-facing
`readOnlyHint`. Aliases use their canonical operation; unknown custom synchronous
tools retain the shared-only ceiling and async tools retain their original path.
These are startup-only per-instance worker quotas, not reserved HTTP handler slots.
Configure the server environment **before starting either stdio or HTTP MCP**:

```bash
PALIMPSEST_MCP_EXECUTION_WORKERS=5 \
PALIMPSEST_MCP_EXECUTION_READS=3 \
PALIMPSEST_MCP_EXECUTION_WRITES=2 \
python -m adapters.palimpsest_mcp_http --db ./private/memory.sqlite3
```

Omitted values retain defaults **32 / 16 / 4** respectively. Every value must be
a canonical ASCII decimal integer **1–256**, without signs, spaces or leading
zeros; each lane must be at most the shared worker ceiling. Lowering the shared
ceiling can therefore require explicitly lowering both lane values. Invalid
configuration refuses during module startup, before directory/SQLite creation,
with a fixed message that does not echo the supplied value. Both transports use
the same constructor; quotas are frozen when that server is constructed. Changing
the environment later does not replace active reservations. Deploy using the
server process environment, not tool arguments; no live restart is implied here.
A full write lane does not consume read-lane capacity
and vice versa, but the shared HTTP/request boundary and SQLite still apply.
These worker ceilings are separate from HTTP `--max-requests`.

Optional FIFO waiters are independent of worker slots and disabled by default:

| Server environment (prefix `PALIMPSEST_MCP_EXECUTION_`) | Default | Accepted range |
| --- | --- | --- |
| `READ_QUEUE`, `WRITE_QUEUE` | `0` | `0`–`256` pending waiters per lane |
| `READ_QUEUE_TIMEOUT_MS`, `WRITE_QUEUE_TIMEOUT_MS` | `1000` | `1`–`30000` ms per wait |

These use the same strict ASCII decimal format. A waiting call holds no worker
slot but can occupy an HTTP request slot. A full queue, elapsed wait or terminal
fence can refuse before invocation; the wait deadline is not a worker execution
deadline. Queues do not add cross-lane fairness or retry policy. See
`adapters/mcp_execution.py` and `adapters/palimpsest_mcp.py`.

Canonical read saturation returns the fixed MCP tool error `read not admitted;
caller may retry; no tool invocation` before invoking the function. This advises
that a later read request is safe; the server does not retry automatically.
Write and unknown-tool refusals keep the fixed `execution not admitted;
no tool invocation` message. These are MCP error envelopes, not HTTP 503, and
disclose no other caller's arguments or queue contents.

AnyIO copies the request context into the worker, where the existing HTTP wrapper
re-authenticates and authorizes every dispatch. An authenticated disposable WAL
fixture demonstrates an unrelated health tool completing while a write tool is
held before mutation, followed by successful write and same-ID replay of one row;
401 and forged-scope 403 remain unchanged. Thread handoff does not replace SQLite
locking: rollback-journal contention, middleware credential reads, schema checks,
JSON validation and serialization can still delay the event loop or other work.
This is not a guarantee of independent read/write database progress.
Store transactions and SQLite TEMP triggers are thread-local: trusted-local
composition must open an outer transaction inside the dispatched worker, not
around an MCP call on the event-loop thread. MCP does not transport a caller
SQLite connection or provide a network-spanning transaction. Worker-owned
fixtures retain attribution-failure rollback, audit rollback and recovery checks.

Cancelling an active async waiter does **not** stop its synchronous worker or free
either its shared or lane slot early. Both are released only when that worker
actually finishes, including on exceptions. Cancellation before worker entry
releases both reservations and prevents a delayed invocation. Lane overflow also
returns its temporary shared reservation without invoking the tool. No operation is automatically
retried. A missing/cancelled mutation response remains **unknown**, not rolled back;
reconcile through supported request IDs and readback. A fully received fixed
execution-overload refusal proves only that this attempt did not invoke the tool.

This is a per-server submitted-work bound, not a hard process RSS, hard deadline,
graceful drain, fairness or nonzero-queue guarantee. Separate server instances
have separate quotas; AnyIO can retain idle threads. Async custom tools
are not counted by this synchronous boundary. These are finite per-server
request/worker/queue limits, not a process RSS or hard-deadline promise. Synthetic
concurrency/authority/replay evidence does not establish
production-load performance, relay latency, model-task benefit or deployment.
Hard process RSS remains outside the worker/request ceiling; bounded FIFO
read/write queues are opt-in and independently configured. Graceful
draining is covered separately by the MCP shutdown lifecycle. Startup quota
configuration does not add automatic retries. Nondefault authenticated
MCP read/write saturation, opposite-lane progress, replay, row counts, 401/403 and
recovery are exercised in isolated subprocesses; see
`tests/test_mcp_read_queue.py`, `tests/test_mcp_write_queue.py` and
`tests/test_mcp_queue_drain.py` for queue behavior.


## Bounded MCP embedding-host drain { #bounded-mcp-embedding-host-drain }

An embedding host can explicitly terminally fence canonical synchronous MCP
reads/writes and wait for their **real worker completion** without cancelling a
mutation or replaying it:

```python
finished = await server.drain_execution(timeout_ms=1000)
# True: all admitted canonical synchronous workers have finished.
# False: deadline exhausted; active mutations MAY still commit. Do not retry.
```

For the existing opt-in HTTP lifespan fence:

```python
app = server.streamable_http_app(drain_on_exit=True, drain_timeout_ms=1000)
```

The deadline must be a strict integer from 0 through 30000 milliseconds; invalid
configuration refuses before app creation or changing admission. Zero is an
immediate occupancy check. Opted-in lifespan exit now waits up to 1000 ms by
default and emits a fixed content-free warning on timeout. Cancellation shielding
is confined to this finite wait. Pending/new canonical synchronous calls refuse;
admitted-but-not-started calls retain occupancy until their cancellation/refusal
cleanup. A timeout leaves real worker occupancy intact and never means rollback,
confirmed failure, or permission to retry. Repeated drains remain terminal and can
observe later completion. The worker deadline itself is not changed.

Without `drain_on_exit=True`, lifecycle/registry reuse stays unchanged. Custom
and asynchronous tools are outside this canonical synchronous fence and wait.
This is embedding-host lifecycle support, separate from CLI signal
orchestration. It does not promise hard cancellation or rollback, cross-lane
fairness or a process-wide resource ceiling. The opted-in MCP HTTP CLI has its
own total process supervisor; see [MCP HTTP signal shutdown](mcp-http-shutdown.md).
Authenticated synthetic MCP tests demonstrate bounded timeout,
queued/new refusal and one actual active commit; they do not demonstrate
production activation or representative multi-session agent benefit.

[← Operations](operations.md) · [Next: PR test discovery →](operations-pr-discovery.md)
