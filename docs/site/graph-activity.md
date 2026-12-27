# Graph activity receipts and HTTP pull subscriptions

## Read the layers separately

The [memory atlas](brain-map.md) overlays several kinds of data on the same
canvas. Do not read the animation as a replay of an agent's thoughts, model
state, or the engine's internal ranking traversal.

| What you see | What produced it |
| --- | --- |
| Sphere positions and violet dashed comparisons | A bounded [Binary Spatter Code](holographic-memory.md) display projection and exact code comparisons within the loaded set. No recall, relationship write, or observed event. |
| Stored links and blue illustrative flow | Recorded graph relationships and optional decorative motion. Neither a return receipt nor validation of a claim. |
| Gold recall ranks | An explicit hybrid request's returned order over eligible evidence, not an order inferred from sphere geometry. |
| Mint returned-citation signals | Short-lived receipts for observed returned memory-to-citation relationships when those endpoints still pass admission. Not a trace of which ranker ran or how it reached a result. |
| Graph selection, accepted request, or commit receipts | Distinct observations of the named API boundary. A selection or request attempt is not a committed mutation; even a commit receipt does not prove network delivery. |

The local viewer's [live collection stream and short replay](brain-map.md#short-recorded-receipt-timeline)
are separate from the response-only and HTTP pull contracts below. The viewer
replays only a bounded buffer of received, unexpired receipts; it does not rerun
retrieval or expose durable history. A missing pulse can mean no compatible
receipt was emitted, delivery was lost, or the path is no longer visible.

## Response-only graph selection

This source preview adds **opt-in response-only selection receipts** to the
existing authenticated HTTP `brain_map` and MCP `memory_brain_map` operations.
The source also includes the accepted bounded HTTP pull contract below. The viewer now has a separately explicit [Observe one search](brain-map.md#observe-one-search-source-preview) workflow for one-shot returned-citation pulses. This is not continuous monitoring or production activation.

## Request and meaning

Use the existing authenticated server and credential transport described in the
[graph contract](brain-map.md), with this JSON dispatch body:

```json
{"operation":"brain_map","args":{"query":"your reviewed project","include_activity":true,"max_bytes":12000}}
```

For MCP call `memory_brain_map` with the same arguments. `include_activity` is a
strict boolean, defaults to false, and refuses null, numbers and strings. The
default graph response is unchanged. No standalone CLI, viewer-proxy flag or
cached Hermes-provider exposure is added by this slice.

The additional `activity` envelope has version `graph-activity-v1`,
`retention=response_only`, `stream=false` and at most one event. The event has:

- A new random hexadecimal `id` per call (not a durable replay/idempotency key).
- Fixed `operation_class=graph_read` and `phase=selected_for_response` labels.
- `node_ids` exactly matching the already authorized, returned projection.
- Unix-second `occurred_at` and `expires_at=occurred_at+10` timestamps.
- Explicit `mutation_committed=false` and `retrieval_path=false`.

This observes selection for a graph response. It is **not** proof the network
response reached a client, an accepted/committed write, a BSC retrieval traversal,
an evidence propagation path, learned neural activity, or a streaming event.
Opt-in computed BSC nodes are representation data, not proof BSC ranked recall.
The original graph `live_activity=false` remains unchanged. No event is emitted
for an empty authorized graph, including after forget or unrelated queries.

## Privacy, bounds and failure behavior

Receipts contain no query/memory text, raw memory IDs, entity names, provenance
URLs, credentials or principal labels. Scoped hashed node IDs still reveal
correlation within an authorized graph: **do not publish them as public metrics**.
All usual principal/scope/visibility/provenance/lifecycle filtering happens first.
Receipt ID lists and metadata count toward the graph's complete serialized
`json.dumps(result)` UTF-8 byte limit, alongside nodes, edges and counters. Whole
groups are omitted to fit, with no dangling event IDs. HTTP/MCP/model envelopes
remain outside that existing cap. Existing 20-survivor/200-node ceilings apply.
An observation failure produces an empty event list rather than failing or
retrying the successful graph read. Receipts introduce no durable persistence or background task; the optional HTTP
subscription sink below retains bounded process-local copies only. No audit rows
are repurposed as visual paths.

Ten seconds is a **consumer display-expiry instruction**, not secure remote
revocation or physical erasure of delivered data. Consumers must ignore expired
receipts and clear their own display on logout/refusal. Every new request uses
the existing authentication boundary; revoked credentials are refused, but
already-delivered text cannot be recalled. MCP retains this response-only behavior. HTTP pull leases add server-held buffers
as described below, including separately opted-in correction commits. There is
no durable reconnect/replay or retrieval traversal. The original #289 source criteria are accepted; broader browser #258 behavior is separate. Do not attach a fake stream or imply continuous activation.

## Reproduce contract acceptance

```bash
PYTHONPATH=. python -m unittest tests.test_brain_activity tests.test_brain_map -v
```

This uses disposable local SQLite, real loopback authenticated HTTP, and MCP
ASGI `initialize → tools/list → tools/call`. It checks explicit opt-in, exact
visible-node binding, complete-result budgets, observation failure isolation,
private/forgotten/unrelated exclusion, type/scope refusals and credential
revocation. It does not certify production deployment, retained-stream semantics,
actual browser display, comparative agent usefulness or Cloud Hermes latency.

## Source-only HTTP pull subscriptions

This **HTTP transport session API** is deliberately not a canonical memory
operation or discoverable MCP tool. The explicit one-search viewer workflow uses it transiently; it is not a continuous browser subscription, SSE/WebSocket transport or cached Hermes provider tool. It requires the same registry
bearer as `/v1/dispatch` and the same server-derived namespace/workspace.
No production activation or user visual acceptance is implied.

Send the following bodies to `POST /v1/graph-activity` using the existing
authenticated HTTP client (never put a bearer in a URL or browser storage):

1. Open: `{"action":"open","graph_args":{"query":"your reviewed project"}}`.
   Read `result.subscription_id`; the lease lasts at most 60 monotonic seconds.
   Opening performs an authorized graph read but does **not** enqueue an event.
2. Produce: use ordinary `/v1/dispatch` with
   `{"operation":"brain_map","args":{"query":"your reviewed project","include_activity":true}}`.
   Only this listener's successful opt-in graph reads feed its subscriptions.
3. Poll: `{"action":"poll","subscription_id":"<returned ID>","graph_args":{"query":"your reviewed project"}}`.
   Supply exactly the same argument values as open, omitting `include_activity`.
   Graph options (including `include_bsc`) must match producer and subscriber;
   omitted versus explicit defaults are conservatively different bindings.
4. Close one lease: `{"action":"close","subscription_id":"<returned ID>","graph_args":{"query":"your reviewed project"}}`. This reauthenticates and requires the exact owning principal/credential and query fingerprint, then closes only that lease. Unknown/foreign IDs refuse; other leases stay intact.
5. Logout: `{"action":"logout"}`. This discards **all leases for that exact
   credential**, including pending opens. It does not revoke the credential;
   a separately authenticated client may deliberately open a new lease.

The server retains only a graph-argument SHA-256 fingerprint, token fingerprint,
principal binding, times and content-free receipt copies, never the bearer or
query/memory text. Fingerprints remain correlation metadata, not anonymization.
Subscriptions bind the exact principal **and credential**; another credential for
the same account cannot consume a lease. There is no cross-principal fan-out.
Each poll authenticates before and after a fresh `brain_map` read and drops whole
queued receipts unless every referenced node is still in that authorized graph.
Forgetting, changed evidence or changed result selection therefore suppress old
IDs conservatively; no hidden-neighbor reads are used. This is request-snapshot
admission, not distributed locking against changes after the final check.

Limits are fixed server-side: 64 leases/listener, 4/credential (pending opens count),
16 receipts and 32768 serialized `json.dumps(event)` UTF-8 bytes/lease. Requests
are limited to 16384 bytes. Existing graph query/work limits still apply. The
oldest receipts are dropped first under backpressure. A receipt is withheld after
its original wall-clock display expiry or 10 monotonic seconds in the queue,
whichever comes first. Logical expiry is checked on access; idle buffers are
reclaimed on the next listener activity, not by a background erasure task.
Revoked access clears that credential's buffers at its next authenticated access;
a revocation racing a poll is rechecked before the batch is returned. This is not
an immediate push notification to idle clients or recall of delivered data.

Poll returns `version=graph-subscription-v1`, `events`, `gap`, `dropped_events`
and fixed `gap_reasons` (`buffer_overflow`, `expired`, `visibility_changed`).
Counters reset after each poll. `history_complete=false`, `replay_supported=false`
and `delivery_semantics=consume_before_send` are always explicit: disconnect after
consumption can lose a batch. Restart or lease expiry returns 404; open a fresh
lease and reload the current graph rather than pretending a replay is complete.
Default leases have no mutation events (`mutation_events=false`). The optional
correction-only mode below reports its operation allowlist. Accepted-request node observations require the separate opt-in below; no
retrieval traversal (`retrieval_paths=false`) is supplied. Graph reads still report
`live_activity=false`. This slice does **not** unblock #258/#263 by itself.

Missing/wrong/revoked bearer: 401; spoofed identity headers: 403; unknown/expired/
foreign subscription: 404; invalid body/options/query binding or capacity: 400.
Subscription validation/internal errors use a fixed content-free diagnostic;
other operations retain their existing error classification. Optional publishing
failure cannot fail or retry a successful graph read. Delivery remains incomplete,
not a promise that every observation reached the queue or client.

### Executable acceptance

```bash
PYTHONPATH=. python -m unittest tests.test_graph_subscriptions -v
```

The disposable authenticated loopback HTTP tests execute open → opt-in graph read
→ poll → logout, late revocation, in-flight-open cancellation, forgotten-node
suppression, query/credential/namespace fences, independent listeners, queue-byte/
count/lease ceilings, explicit reconnect gaps and failure isolation. These are
source contract tests, not browser rendering, production deployment, a relay
latency guarantee or comparative agent/task gain. Measurements and locality are

## Response-local lifecycle receipts

The source HTTP `/v1/dispatch` adapter accepts the exact optional header
`X-Palimpsest-Activity: lifecycle-v1`. Ordinary requests remain unchanged. On
`remember`, `correct`, `forget` and `retention_execute`, the **HTTP response
wrapper** (not the stored operation result) can include `activity`:

```json
{"version":"lifecycle-activity-v1","operation":"remember","request_accepted":true,"outcome":"returned","commit_status":"committed_new","mutation_committed":true,"node_events":false,"retrieval_path":false,"stream":false}
```

`request_accepted` means canonical argument validation and Service-level role
admission succeeded. It does **not** certify later ownership, consent, evidence,
policy checks or successful execution. Authentication, role and contract refusals
before that boundary have no receipt. Unsupported operations have no lifecycle
receipt; an unsupported header mode is refused before dispatch with fixed
`invalid_activity_mode`, without echoing its value.

Commit labels use the existing Service transaction/replay observation, not a
successful HTTP status or counter difference:

| `commit_status` | Meaning for this call |
| --- | --- |
| `committed_new` | The observed local authoritative transaction returned from commit; not a per-record count or external-backend erasure proof |
| `replayed` | An existing idempotent result was returned; no new mutation certified |
| `pending_outer_transaction` | An internal caller still owns the transaction; neither outer commit nor rollback is certified |
| `not_observed` | No successful commit boundary was observed; **not** proof of rollback or permission to retry |

`mutation_committed=true` only denotes a newly observed commit. It is false for
replay even though the historical call committed. `outcome=returned` means the
operation returned; `outcome=failed` preserves the original HTTP error/status.
A failure **after** the commit boundary can truthfully have `outcome=failed` and
`mutation_committed=true`. Audit/replay-ledger rollback must not be labeled a
commit. Failed receipt collection/formatting is omitted and must not turn a
committed write into a retryable failure or replace an original refusal.

The receipt contains fixed allowlisted labels only: no node IDs, memory text,
query, source, request ID, identity, credentials, timestamps or exception text.
It is bounded response metadata, process/context-local with no persisted event
ledger, fan-out or reconnect history. Receipt absence is unknown evidence, not
proof that a mutation failed. **Do not retry an uncertain write**: use existing
identity-bound readback/reconciliation. Idempotency remains the operation's
existing contract, not a new guarantee supplied by telemetry.

Example using the existing server-side HTTP credential setup (authorization
must be supplied through your protected client configuration, never in a URL):

```http
POST /v1/dispatch
Content-Type: application/json
X-Palimpsest-Activity: lifecycle-v1

{"operation":"remember","args":{"content":"Reviewed synthetic demonstration","source":"explicit-user","request_id":"demo-lifecycle-v1"}}
```

This is a deliberately **HTTP-only transport opt-in**. The canonical registry,
CLI, MCP tool schemas, Hermes provider and viewer are unchanged. Response-local
labels do not themselves feed subscriptions; the separately opted-in correction
mode below uses the authoritative commit observation. No retrieval traversal is
supplied, and #258/#263 remain gated.
The internal Python capture helper exists for adapter testing, not as a second
mutation implementation. No production ingestion or automatic promotion occurs.
The original provenance/consent/retention rules remain authoritative.

```bash
PYTHONPATH=. python -m unittest tests.test_lifecycle_activity tests.test_service_observability tests.test_graph_subscriptions -v
```

These tests exercise actual authenticated disposable loopback HTTP, readback,
new/replayed/corrected/forgotten/empty-retention outcomes, strict-audit rollback,
known-commit late failure, pending caller rollback, disabled metrics, isolated
concurrent retries, privacy/refusals and formatter failure. They do not certify
production deployment, browser rendering, reliable latency tails or agent benefit.

## Opt-in committed correction node receipts

Open a lease with a strict boolean `include_mutations=true`:

```json
{"action":"open","graph_args":{"query":"your reviewed project"},"include_mutations":true}
```

Use the returned ID with the **ordinary poll body above**; the mutation mode is
fixed for the lease and cannot be changed by polling. Default/false leases keep
their graph-only contract. Null, numbers and strings are refused before a lease
is reserved. The returned poll adds `mutation_events=true` and the explicit
`mutation_operations=["correct"]` allowlist. This does not enable other writes.

An ordinary authenticated `/v1/dispatch` **correct** request made by the exact
same principal/credential on this listener can enqueue one content-free event:
`operation_class=correct`, `phase=committed_new`, `mutation_committed=true`,
`retrieval_path=false`, one scope-hashed successor memory-node ID, random event ID
and ten-second display expiry. No header is required on the correction producer;
the subscription is the explicit opt-in. Ordinary correction responses stay
unchanged; the existing lifecycle header still independently requests its receipt.
There is no raw memory ID, content, query, source, actor, bearer or request ID in
the event. Do not publish correlation-bearing node IDs as public metrics.

Only a **new authoritative local commit** qualifies, not accepted admission,
idempotent replay, rolled-back audit or pending caller-owned transaction. A
successor must be eligible through the unassisted correction workflow; telemetry
does not repair provenance or change consent/retention admission. Delivery is
conservative: the queue initially holds a provisional scope-hashed successor ID,
then every poll recomputes the exact same-query authorized graph and rechecks the
credential. Only currently returned IDs survive. Unrelated queries, changed
selection, deletion, supersession, expiry and revoked access suppress old IDs.
No query is retained or re-run on the mutation producer. This can conservatively
queue then drop an owned successor that is not in that query; it does not broadcast
between credentials or reveal a foreign principal's writes.

Correction events share the same 16-event/32768-byte bounded queue, ten-second
expiry, logout/revocation cleanup and explicit loss/reconnect gaps as graph-read
receipts. A chain of corrections may leave only the current successor visible;
superseded predecessors are dropped with `visibility_changed`, never drawn as a
retrieval path. Queue/publisher failure cannot fail or retry a committed write or
replace an original refusal. Missing observations and post-commit failures without
a returned successor are **unknown/incomplete**, not proof that nothing happened.
There is no replay history or exactly-once delivery guarantee.

This is source-only HTTP pull support for **correction successors**, not generic
mutation-node telemetry, remember/approval/forget/retention visualization, accepted
request events by itself, internal retrieval traversal, MCP/SSE/WebSocket, browser
activation or production release. A node receipt is not a directed path; it does
not satisfy #258 pulses or #263 replay. Binary Spatter Codes remain deterministic
representations, not a trained neural network.

```bash
PYTHONPATH=. python -m unittest tests.test_graph_mutations tests.test_graph_subscriptions tests.test_lifecycle_activity -v
```

The new authenticated loopback tests compare receipt IDs with an actual current
graph, verify persisted correction state and append-then-failed success-audit
rollback, one-commit concurrent retries, replay/conflict, default/credential/query
isolation, pending outer rollback, deletion/revocation, exact queue loss and sink
failure. Existing correction error auditing is separate from the rolled-back
success audit; no exactly-one-total-audit claim is made. Synthetic timings and

## Actual search → returned citation paths (opt-in source preview)

```json
{"action":"open","graph_args":{"query":"your reviewed project"},"include_evidence":true}
```

Then make an **ordinary authenticated** `/v1/dispatch` request:

```json
{"operation":"search","args":{"query":"your reviewed project"}}
```

Poll using the original `graph_args` and returned subscription ID, then logout as
above. This mode accepts **query-only** graph arguments and observes **query-only
`search`** calls on the exact same HTTP listener/principal/credential. Explicit
limits, prefetch, temporal and optional-policy arguments do not participate in
this v1 path contract (their ordinary search behavior is unchanged); other
queries and transports do not produce this receipt. Null/string/numeric mode
values are refused before reserving a lease. Default/false leases stay unchanged.
Opening/polling a lease does not itself record an observed search event.

Each actual returned `citation-v1` fact/revision yields one bounded edge receipt:
`operation_class=search`, `phase=returned_evidence`,
`path_kind=returned_citation_not_traversal`, two scoped hashed memory/citation
node IDs, a recorded `provenance` edge, random event ID and ten-second expiry.
`evidence_binding` hashes the exact selected revision/content/provenance/citation;
it is a **change detector**, not origin authentication, source truth or entailment.
No content, query, raw ID, source label, bearer or actor is retained in the queue.
Hashes and node IDs are still correlatable scoped identifiers, not public metrics.
This bounded v1 view admits at most twenty selected rows per search, subject to the
shared sixteen-event/32768-byte queue; every dropped receipt contributes to gaps.

Before delivery, polling reauthenticates, rebuilds the same-query authorized graph
and reruns the same default search, compares the binding, requires both node IDs
and the exact recorded edge still be present, then rechecks credentials. A changed
selection/content/provenance, forgotten/superseded/ineligible memory or missing
graph group drops the whole receipt with `visibility_changed`. This is a fresh
readback, **not** a distributed lock, promise of future visibility or erasure of
already-delivered data. Revalidation errors refuse polling without certifying a
path. Logout/revocation, lease expiry, loss and consume-before-send semantics are
shared with the existing subscription contract; there is no durable replay.

Polls in this mode add `evidence_paths=true`, `evidence_operations=["search"]`,
`evidence_semantics=returned_citation_not_traversal`. `retrieval_paths` remains
**false**: a returned memory→citation association is not an instrumented internal
ranking traversal, query→neuron path, entity hop, trained neural activity or BSC
invocation. Existing correction and graph-selection receipts remain distinct.
<span id="258-browser-pulses-and-263-retained-history-replay-are-not-completed-here"></span>This HTTP contract does not activate SSE, MCP, WebSocket, CLI, Hermes or viewer integrations.
It covers only part of #289. Browser pulses (#258) and retained-history replay (#263) are separate features.

No interested lease means no result formatting/hashing. Optional publisher
failure preserves the original successful search and refusal; it cannot retry
business operations. The focused authenticated HTTP regression command is:

```bash
PYTHONPATH=. python -m unittest tests.test_search_evidence_activity tests.test_graph_subscriptions tests.test_graph_mutations -v
```

Versioned synthetic observations and explicit limits:

## Accepted request-node observations (source-only HTTP opt-in)

```json
{"action":"open","graph_args":{"query":"your reviewed project"},"include_requests":true,"include_mutations":true}
```

Use the ordinary `correct` or `forget` HTTP dispatch, then the same-query poll and
logout bodies above. `include_requests` is a strict boolean fixed at open;
false/omitted preserves the existing contract. Poll adds `request_events=true`
and `request_operations=["correct","forget"]` only to an opted-in lease.
No new canonical, MCP, CLI, Hermes or viewer operation is advertised.

An admitted request can yield a scope-hashed **target** node observation with
`phase=request_accepted`, fixed operation/outcome/commit-observation labels,
`observed_after_dispatch=true`, random ID and ten-second expiry. `occurred_at`
is the **observation after dispatch**, not a fabricated admission or commit time.
Admission means canonical argument validation and Service role checks passed,
not later ownership, consent, provenance, execution or success. Contract/role/auth
refusals before admission produce no event. Queue publication is attempted once
per HTTP dispatch; response-formatting/network failure does not retry the sink.
No query, content, raw memory/request ID, source, actor, credential or exception
text is retained. Node fingerprints remain scoped correlation data, not public
metrics. There is no history or delivery guarantee.

**Request attempts are not committed mutations.** Request events always have
`mutation_committed=false` and `retrieval_path=false`. `commit_observation` uses
the response-local allowlist above: it reports what the observer learned about
that dispatch, not a second commit. Idempotent replay is another request attempt,
never another `committed_new` mutation event. `not_observed` is unknown commit
evidence, not proof of rollback or permission to retry an uncertain write.

Target IDs are provisional until fresh same-query graph admission and credential
rechecks on poll. An audit-rolled-back correction can leave its original eligible
target visible: the request observation says failed/not_observed, not committed.
A successful correction suppresses the superseded target with a visibility gap;
only its independently opted-in current successor commit can remain. Successful
forget and forget replay do **not** resurrect deleted nodes to animate deletion.
Foreign, private, unverified, stale, forgotten, changed-selection or other-query
targets are withheld by the same graph admission. There is no privileged neighbor
read or provenance repair to make a pulse visible. This is request-snapshot
readback, not locking against later changes. Original graph admission stays the
authority; absence of a pulse cannot certify absence of a mutation.

The shared 16-event/32768-byte queue, original display expiry/monotonic ceiling,
lease capacity, exact loss counters, logout/revocation cleanup and incomplete
consume-before-send reconnect contract all apply. Optional observation failure
preserves the original committed response or refusal; no business call is retried.
No interested lease skips node hashing/ID allocation. Broader #289 remains partial:
generic mutation expansion, browser #258 activation and durable #263 replay are
not delivered here. BSC is Binary Spatter Codes, not trained neural activity.

```bash
PYTHONPATH=. python -m unittest tests.test_graph_request_activity tests.test_graph_mutations tests.test_graph_subscriptions tests.test_lifecycle_activity tests.test_search_evidence_activity -v
```

These actual authenticated disposable HTTP tests cover failed-audit rollback,
response failure/no duplicated attempt, replay/deleted-target suppression,
role/contract/scope/ownership/query/credential isolation, all concurrent futures,
exact overflow/expiry, pending outer rollback, revocation and sink isolation.

## Current viewer use and source boundaries

The explicit [one-search observation](brain-map.md#observe-one-search-source-preview)
opens `include_evidence=true`, runs actual query-only `search`, reads a bounded
graph, polls once, then uses exact-ID **close** even on read failure. It never
uses credential-wide logout for this cleanup. Unknown mutation outcomes are not
retried; an uncertain open remains bounded by its original 60-second lease.
Earlier section-specific statements that a particular backend slice did not wire
the viewer describe those slices, not a promise of continuous browser support.
Only returned-citation search edges animate in this one-shot workflow;
graph-selection, request and mutation nodes do not become inferred paths. The
separate [collection stream](brain-map.md#memory-overview-2d-and-cross-client-sse)
is best-effort, not a complete activity feed or durable replay service. Source
support does not certify which behavior is enabled in a deployment.
