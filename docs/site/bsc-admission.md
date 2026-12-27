# Read budgets and MCP queues

Distinguish overload and admission deadlines from a genuine empty answer.

## Native BSC read admission and recovery { #native-bsc-read-admission-and-recovery }

A later-session association or episode read can encounter a saturated HTTP read
lane even when its evidence is eligible. Both Python `RemoteClient` methods now
recognize only the existing exact bounded `503` / `overloaded` / `request not
admitted` response. This does not infer retry safety from any arbitrary 503 or
from a transport failure, expose queue contents, retry reads automatically, or
retry projection writes. Authentication failures remain original 401/403 errors.
Successful responses—including source citations and ambiguity metadata—are unchanged.

```python
from palimpsest.read_overload import RetryableReadOverload

try:
    packet = client.bsc_association_recall("Cedar", "next action")
except RetryableReadOverload:
    # No request was admitted. Surface busy status; a later read is a caller choice.
    packet = None
```

## Bounded literal-association ambiguity { #bounded-literal-association-ambiguity }

`bsc_association_recall` (including the Python clients and MCP
`memory_bsc_association_recall`) reports `observed_value_count` and
`value_ambiguity`: `observed_multiple` or `not_observed`. Counts use distinct,
case-sensitive literal **values** among fully admitted candidates after the
final lifecycle readback, **before** applying the requested result limit.
Thus a one-row response can still report multiple observed values. A consumer
must review competing evidence rather than select an action from that first
row. These fields do not resolve a conflict or claim that multiple values are
necessarily incompatible. Repeated evidence for one identical value counts once.

For example, two explicitly reviewed facts `Cedar | next action | Review backup`
and `Cedar | next action | Review restore` produce
`observed_value_count: 2` and `value_ambiguity: observed_multiple` even with
`client.bsc_association_recall("Cedar", "next action", limit=1)`.
Both facts must first pass the existing capture/review and scoped evidence gates.

## Episode agreement after explicit correction { #episode-agreement-after-explicit-correction }

Two reviewed source rows at `Cedar | step:1` can agree after an explicit
correction. `ambiguous_positions` now observes distinct literal values, not row
count: two cited `Review backup` rows produce `[]`, while `Review backup` and
`Review restore` produce `[1]`, even with a one-row display limit. No source row
is collapsed and no winner is selected. `[]` means no competing values were
observed in the admitted window, **not uniqueness or sequence completeness**.
Current scope/provenance/lifecycle and final exact-content readback still apply.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_sequence_ambiguity -v
```

## Lossless native tool-result JSON { #lossless-native-tool-result-json }

The Hermes provider omits optional JSON separator whitespace in framed tool
results, including literal association and episode recall. It preserves **every
decoded field**, source citation, revision/content hash, literal space inside
strings, ambiguity/non-exhaustiveness flag and untrusted-data policy. Existing
Unicode/control and `<>&` escaping remains intact. This is serialization
compaction, not a lossy summary, a new recall policy or learned compression.
Prefetch string framing is unchanged. The separately byte-budgeted
`memory_context_packet` response retains its server-owned serializer and bypass;
this change does not redefine that budget or bound outer protocol envelopes.
No runtime installation or restart is implied by source availability.

```bash
PYTHONPATH=. python -m unittest tests.test_hermes_compact_results -v
```

The executable disposable test initializes authenticated MCP, lists tools,
captures a pending source, explicitly reviews it, then uses fresh provider
sessions to read cited evidence, an explicit correction and forget suppression.
Each response is compared with the complete canonical payload before checking
compact bytes. Neighboring regressions retain scope/auth/private/expired-source
and native Chat/Responses handoff boundaries. No production approval occurs.

## Native MCP read overload is not empty recall { #native-mcp-read-overload-is-not-empty-recall }

For tools in the generated native provider's explicit read-only evaluation
allowlist (including hybrid search, health, role-bound BSC association and
sequence recall), an **exact HTTP 503 admission refusal** now returns:

```json
{"error":{"code":"overloaded","message":"read not admitted; caller may retry","retry_safe":true}}
```

The caller can decide whether to try a new read later; the provider does not
automatically retry this refusal. It preserves its connection readiness and
never substitutes an empty memory result. After capacity is released, the same
read returns its complete cited evidence unchanged. This advice certifies only
the recognized pre-dispatch admission refusal, not generic HTTP 503, a tool-level
error, semantic absence or service health. Unknown/malformed/duplicate-key,
oversize or error-body-read failures retain conservative unavailable handling.
The body inspection is capped at 257 bytes (256 plus one overflow byte), and
all inspected HTTP errors close. Writes, initialization, unknown operations,
authentication failures and tools outside that explicit allowlist (including
`memory_context_packet`) do not receive this new advice. No write is replayed.

```bash
PYTHONPATH=. python -m unittest tests.test_hermes_read_overload -v
```

## Opt-in bounded FIFO MCP read waiting { #opt-in-bounded-fifo-mcp-read-waiting }

Both stdio and authenticated MCP HTTP support a startup-only read queue:

```bash
PALIMPSEST_MCP_EXECUTION_READ_QUEUE=8 \
PALIMPSEST_MCP_EXECUTION_READ_QUEUE_TIMEOUT_MS=1000 \
python -m adapters.palimpsest_mcp --db ./memory.sqlite3
```

`READ_QUEUE` defaults to **0** (the existing immediate refusal), accepts strict
integers 0–256, and counts **waiting** canonical synchronous reads across tools,
not active workers. `READ_QUEUE_TIMEOUT_MS` defaults to 1000 and accepts 1–30000;
it is one total admission-wait budget, not a tool-execution timeout. Invalid
settings fail before opening a database and never echo supplied values. Values
are snapshotted at server construction; changing environment does not resize a
running server. The same variables apply to `adapters.palimpsest_mcp_http`.

When enabled, eligible reads—including literal BSC association/sequence recall—
wait FIFO within this server's read lane. Waiting uses asynchronous events, not
additional waiting worker threads or reserved shared/read worker slots. The
existing shared/read quotas still bound actual workers; opposite-lane writes can
progress when shared capacity remains. Overflow, wait expiry or a shutdown
fence returns the content-free `read not admitted; caller may retry; no tool
invocation` refusal before the canonical read starts. This MCP tool error advises
that a later read is safe; it is distinct from the HTTP-503 retry-advice envelope.
The caller chooses any later request; the server performs no automatic retry.
Cancelled or expired waiting reads never invoke later. Cancelling an active
synchronous call still holds its occupancy until that worker actually finishes.
Writes and unknown tools retain the generic `execution not admitted; no tool
invocation` refusal.

Writes remain nonqueued unless the separate write queue below is enabled.
Unknown custom tools and asynchronous tools retain nonqueued behavior; read-only annotations cannot relabel a canonical mutation.
HTTP admission/body limits remain outer ceilings and may refuse before this
queue. FIFO is read-admission order, not completion order with multiple workers,
per-principal fairness, fairness against writes, an aggregate process-wide limit,
or graceful drain. Authentication/authorization is rechecked in the operation
worker; credentials do not gain authority by waiting. No queue contents are
exposed. A failed shutdown notification cannot change a completed tool result;
a stranded waiter remains bounded by its original deadline.

```bash
PYTHONPATH=. python -m unittest tests.test_mcp_read_queue -v
```

## Opt-in bounded FIFO MCP write waiting { #opt-in-bounded-fifo-mcp-write-waiting }

Both MCP transports also accept startup-only
`PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE=0..256` (default **0**) and
`PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE_TIMEOUT_MS=1..30000` (default **1000**).
For example, prefix the stdio command above with
`PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE=4`. Invalid settings refuse before SQLite
creation without echoing values; the server snapshots settings at construction.

Only canonical synchronous mutations can join this separate FIFO queue.
Caller-facing read-only annotations do not change classification. Waiting
occupies no worker thread or shared/write slot. Overflow and wait expiry return
`execution not admitted; no tool invocation`; they never schedule a late write.
Cancellation before invocation removes the pending write; cancelling an active
worker does **not** prove rollback and retains occupancy until actual completion.
No automatic retry occurs. Preserve request IDs and the existing uncertain-write
contract rather than interpreting a missing response as nonexecution.

Read and write completions notify both queues because shared capacity can free
in either lane. Opposite-lane reads can progress with spare shared capacity.
Authentication and authorization remain operation-time checks; no queue contents
are exposed. FIFO is admission order within one lane, **not** per-principal or
cross-lane fairness, completion order, aggregate process limits or graceful drain.
Outer HTTP admission limits can still refuse before a tool reaches either queue.

```bash
PYTHONPATH=. python -m unittest tests.test_mcp_write_queue -v
```

## Terminal MCP queue admission fence (embedding hosts) { #terminal-mcp-queue-admission-fence-embedding-hosts }

An embedding host owning a `StrictFastMCP` instance can call
`server.begin_execution_drain()` before retiring that instance. This is terminal
and idempotent: pending and new **canonical synchronous** reads receive
`read not admitted; caller may retry; no tool invocation`; writes receive
`execution not admitted; no tool invocation`. All pending waiters are notified,
not just the lane head. An admitted call that has not passed the worker
invocation fence is also refused. Waiting consumes no extra worker thread.

Already-started workers retain occupancy until their actual completion and may
still commit. Drain is **not** rollback, forced worker termination, a safe-write
retry signal for an earlier active call, or a complete bounded graceful-shutdown
protocol. Do not reopen a drained instance; construct a fresh server. Unknown
custom and asynchronous tools keep their existing behavior and are outside this
canonical synchronous fence. This adds no network-accessible admin operation.

Embedding hosts can opt into the same fence on HTTP lifespan exit:

```python
from adapters.palimpsest_mcp import StrictFastMCP

server = StrictFastMCP("owned-memory-server")
# Register the host's tools and retain its existing authentication middleware.
app = server.streamable_http_app(drain_on_exit=True)
# Or, before retiring a running instance:
# server.begin_execution_drain()
```

The default factory and standard CLI transports do **not** enable terminal drain
on ordinary app teardown: embedded callers may reuse the tool registry, while
FastMCP's individual HTTP session manager still has its own one-use lifecycle.
The example does not replace required credential middleware. This slice does not
add CLI shutdown orchestration, an active-worker wait deadline, process-wide
ceilings or principal/cross-lane fairness.

```bash
PYTHONPATH=. python -m unittest tests.test_mcp_queue_drain -v
```

[← Techniques](engine-techniques.md) · [Next: Execution and result limits →](bsc-execution.md)
