# Agent clients

For permissioned user, operational, project, agent, working and episodic scopes, see [opt-in layers](layers.md). A trusted host enforces allowlists; no profile is enrolled automatically.

Pick the authority first, then connect the client to a supported transport. A
client integration does not make SQLite and OpenSearch interchangeable.

| What your agent needs | Supported starting point |
| --- | --- |
| Full local workflow: sources, review, session tools and evidence | SQLite mode over local MCP stdio, or the documented authenticated SQLite service. |
| Scoped recall and current-record CRUD from an OpenSearch authority | The dedicated loopback MCP HTTP service with separate read and write credentials. There is no SQLite fallback, source-review parity, or automatic write grant. |

Use [deployment](deployment.md) for the transport and scope matrix,
[OpenSearch authority](opensearch-memory-authority.md) for its exact tool list,
and [Hermes credentials](hermes-credentials.md) for credential binding. The
Hermes experiments later on this page are not capabilities of every MCP server
or evidence that a particular installed agent automatically receives results.

## MCP clients

The reversible installer supports Claude Code, Codex, and OpenCode on the machine where the database is local.

```bash
palimpsest install codex --db /absolute/local/memory.sqlite3   --namespace team/default --workspace project
palimpsest doctor --client codex
palimpsest doctor --client codex --probe --timeout 15
palimpsest uninstall codex
```

Use `claude` or `opencode` in place of `codex` for those clients. Installation preserves unrelated settings, records ownership, and creates a backup. Uninstall removes owned configuration only. Doctor's explicit probe initializes MCP, lists tools, and checks health; it is not a coding-success benchmark.

## Local versus remote

MCP stdio inherits local filesystem trust. For shared remote use, configure an authenticated MCP HTTP or HTTP service and the client's supported credential transport. Do not put bearer tokens in a committed client configuration or URL. Check the current server entry point with `--help` before selecting bind address and port.

## Hermes provider

For a new Hermes profile, install the [community memory plugin](https://github.com/NousResearch/hermes-agent/blob/main/plugin-catalog/palimpsest.yaml) from the Hermes catalog:

```bash
hermes plugins install palimpsest
```

[Configure the profile and verify recall](hermes-credentials.md#catalog-install). The catalog uses a reviewed commit, not this branch. If you already use the managed installer, keep using it for upgrades.

The repository supplies `adapters/hermes.py`, a memory-provider adapter for scoped recall, explicit ingestion, document operations, and retrieval-to-outcome feedback. Install through the supported Hermes plugin/provider mechanism and select the intended scope and transport. Provider installation, remote health, and context delivery into the actual model prompt are three separate checks.

Verify the provider resolved by the live loader, restart/refresh through the client's supported mechanism, and test positive and negative recall from that client. A fresh subprocess does not refresh a provider cached by an existing conversation. Keep general-memory injection opt-in until unsupported claims, privacy, and negative transfer have been evaluated.

### Launch-profile credential binding

Hermes may leave its own launch-profile scope unstamped. The adapter requires both active and process homes to identify the default production profile before reading that bound mapping. A bound miss never falls back to ambient credentials or hydrates a different source. Transport reachability, credentials, fresh-provider health, and current-chat recall are separate acceptance gates.

## Native Hermes explicit episode recall

Current source adds the read-only `memory_bsc_sequence_recall` native provider
schema, including the isolated read-only evaluation allowlist. Call with
`{"episode":"Cedar","limit":8,"prefetch":false}` after separately reviewing
and approving eligible literal `Cedar | step:0 | VALUE` source candidates.
The server derives scope; callers cannot select a workspace or endpoint.
The response preserves source citations, content hashes, ordered positions,
competing alternatives and `complete_sequence=false`. This does not expose
rebuild/approval, infer steps from prose, or enable automatic capture promotion.

Run the real authenticated loopback MCP workflow and its negative controls:

```bash
PYTHONPATH=. python -m unittest tests.test_hermes_bsc_sequence -v
```

The synthetic fixture captures pending evidence, separately approves it, then
uses new native provider instances across sessions A/B/C to read cited evidence,
write/read a bounded task artifact, and verify forget suppression. Private,
foreign-namespace and expired sources remain excluded; invalid bounds, wrong
credentials, caller scope and evaluation writes refuse. Only the abstract
Hermes base class is fixture-stubbed; real provider serialization, bearer headers,
TCP HTTP, MCP initialize/list/call, authentication and canonical dispatch execute.
No installed-runtime reload, native prompt injection, model task gain, real
conversation benefit, relay/tail performance or production activation is proven.
One loopback observation excludes provider initialization and is descriptive only.
An existing Hermes session may cache its adapter and needs an adapter reload and
a fresh session to use new behavior.

## Native BSC results at the final request boundary

The opt-in native context hooks now include `memory_bsc_sequence_recall` and
`memory_bsc_association_recall` in the existing shared memory-context allocation.
Results bound to the actual Chat tool-call ID or Responses `call_id` are quoted
as untrusted data; the complete serialized output envelope, citations and policy
consume the same byte allowance as recalled frames. Oversized results are
omitted whole, preserving the protocol ID and an explicit omission marker.
Unrelated tools and unbound lookalike text are not charged or rewritten.

The shipped `patches/hermes-native-context-eb8421b.patch` also adds an explicit
`MiddlewareRefusalError` contract to the pinned Hermes execution chain. Impossible
omission envelopes and ambiguous memory-tool IDs stop **before** model transport;
ordinary middleware errors retain the upstream single-execution fallback.
This guarantee requires the reviewed patch: an unpatched Hermes chain catches
ordinary `ValueError` and can continue to transport. Direct hook embedders receive
`ValueError` and must propagate it themselves. Installing the adapter alone is
not sufficient. No active Hermes runtime is modified by the source change.

```bash
PYTHONPATH=. python -m unittest tests.test_hermes_bsc_handoff -v
```

Acceptance composes real authenticated loopback MCP sequence recall with the
patched, pinned native assembly/execution fixture and a **fake model network**.
It preserves a real fixture source citation at handoff. Synthetic small/large,
Unicode/citation, unrelated-tool, spoof, long-ID and duplicate-ID cases cover
both Chat and Responses. This is source-level prompt-boundary evidence, not
actual installed-loader/session reconnection, production activation, semantic
or comparative task benefit.


### Handoff safety after turn metadata expires

Recognized memory-tool outputs, including native BSC association and sequence
recall, retain quoted-data framing and the shared complete-envelope byte budget
even when ephemeral turn metadata has expired, was explicitly purged, or was
never prepared. Oversized results are omitted whole; impossible protocol
omission envelopes and ambiguous reviewed call IDs refuse before transport.
Unrelated tools and unbound lookalike text remain unchanged. An empty local
frame set does not recreate expired recall, rerun retrieval, retain a query,
extend metadata retention, or fabricate a delivery/feedback event.

Run `PYTHONPATH=. python -m unittest tests.test_hermes_expired_handoff -v`.
The fixture exercises the shipped patched pinned native Chat/Responses request
chain and real authenticated loopback MCP citations, ending at a fake model
network. This is turn-metadata lifetime safety, **not** revalidation of facts
already copied into conversation history after a source becomes stale, conflicted
or forgotten. Installed-loader/session reconnection, actual model task gain,
real-conversation usefulness and production activation remain unverified.
The opt-in hooks and explicit-refusal pinned Hermes patch are still required;
no active runtime is installed or restarted by this change.


## Opt-in authoritative BSC history recheck

A trusted composition root can now enable a current-source check for BSC tool
outputs already present in conversation history, immediately before final model
handoff. Bind the **same initialized, authenticated, scope-bound provider** used
for recall; never accept a provider, endpoint, callback or scope from tool args.

```python
from adapters.hermes_runtime_hooks import (
    RuntimeHooks, provider_retriever, provider_tool_revalidator,
)

hooks = RuntimeHooks(
    provider_retriever(provider), ledger,
    tool_revalidator=provider_tool_revalidator(provider),
)
# Install explicitly and LAST in execution middleware, using the reviewed
# pinned explicit-refusal Hermes patch; this does not install it for you.
```

For bound `memory_bsc_sequence_recall` and `memory_bsc_association_recall`
outputs, the opt-in rechecker repeats only that read using its original parsed
arguments through the provider's public validated tool dispatcher. It retains
an output only when the complete current JSON response exactly matches the
original (object key order/whitespace ignored; types and ordered lists retained).
This is conservative: changed diagnostics or newly available evidence can omit
otherwise still-valid old data. It never silently substitutes fresh text,
reconstructs provenance, retries mutations, or renews capture consent.
Current source exposes both sequence and role-bound association recall through
the native provider, including its isolated read-only evaluation allowlist.
The provider-bound rechecker can therefore preserve an unchanged association
response and omit it after forget. This requires installing/reloading the accepted
adapter; middleware recognition alone does not update a cached loader instance.

Missing/malformed/oversize arguments, non-text protocol output, a mismatch,
provider error or callback exception causes a whole-output omission with the
protocol call ID intact. Only literal `True` confirms a custom callback.
At most 20 checks per request; argument JSON is capped at 8192 UTF-8 bytes and
prior output at 32768 bytes before callback/parsing of that output. Remaining
BSC outputs are omitted, not accepted unchecked. Existing complete-envelope
budget/refusal rules still apply. Each provider call uses its own configured
transport deadline: **this is not a single overall request deadline or a
sub-second guarantee**, and repeated reads add transport cost. There is no
cross-request validity cache or distributed lock: a source can change after
the read and before model processing.

Expiry/purge/absence of turn metadata does not disable an explicitly configured
rechecker or recreate attribution. Attribution sink exceptions cannot send
Hermes back through its ordinary fail-open path with the original unsafe
request: the already sanitized request continues once, without an invented
receipt or a retry of an unknown sink outcome. Unrelated tools remain untouched.

Execute `PYTHONPATH=. python -m unittest tests.test_hermes_history_recheck -v`.
Real authenticated synthetic TCP MCP capture → separate fixture-only review →
provider recall → native pinned Chat/Responses handoff proves original citations
survive, then real forget, changed-evidence stale revalidation and retention
expiry suppress previously copied BSC outputs. The model terminal is fake;
the abstract provider base remains fixture-stubbed. This is source-level
opt-in integration, **not an installed-loader/active-session/model-task or
production-activation receipt**. Default hooks without a rechecker are not
current-source certified. Arbitrary copied prose, model summaries, initial
prefetch frames, memory tools other than hybrid search and broader conflict/task-benefit controls
remain outside this bounded slice. No production data or runtime was changed.


## Native Hermes role-bound association recall

Current source exposes read-only `memory_bsc_association_recall` using canonical
`subject`, `relation`, `limit` (1..32) and `prefetch` arguments. For a separately
reviewed eligible literal `Cedar | owner | Mira` source, call:

```json
{"subject":"Cedar","relation":"owner","limit":8,"prefetch":false}
```

Subject/relation roles and case are exact. This does not infer relationships from
prose, swap subject and value, select a tenant, approve memory, rebuild a
projection or call a model. Original citations, source hashes and current
scope/provenance/retention admission remain authoritative; competing values are
not resolved by recency. No completeness, learned semantics or task gain claim.

```bash
PALIMPSEST_HERMES_SOURCE=/path/to/reviewed/hermes-agent \
  PYTHONPATH=. python -m unittest tests.test_hermes_bsc_association -v
```

The synthetic authenticated loopback MCP fixture verifies pending capture →
separate fixture-only review → fresh provider cited role recall → actual task
JSON write/readback → cached/fresh forget suppression. It covers literal-role
counterexamples, private/foreign/expired/legacy/secret/prefetch exclusions,
wrong credentials, caller scope, bounds, read-only mutation refusal and current
association history recheck. A fresh-subprocess acceptance also uses the real
reviewed Hermes loader and abstract base, with byte-matched candidate adapter in
an isolated disposable home under a unique fixture plugin name; no active
profile is changed. Without the explicit Hermes source the loader-specific test
is skipped (the canonical full-suite environment supplies it).

That loader acceptance is separate from the remaining abstract-base-stubbed
transport tests, and does **not** certify the installed managed Cloud provider,
its cached conversations, native model prompt delivery or production activation.
A single loopback timing excludes initialization/relay/model and is not a tail
latency or comparative-usefulness result.


## Opt-in hybrid-search history freshness

The same explicit `provider_tool_revalidator(provider)` composition now also
rechecks bound `memory_search_hybrid` history using the original validated read
arguments and the SAME initialized authenticated scope-bound provider. It retains
unchanged cited JSON, and omits the complete old output after forget, changed-source
stale revalidation or expiry. No fresh content is substituted and no write retried.
Hybrid and BSC outputs share the existing 20-read, 8192-byte argument and 32768-byte
prior-output bounds, plus the final complete-envelope allowance. Non-text, invalid,
failed or non-True checks omit; unrelated tools are unchanged. Protocol IDs survive.
This is a point-in-time conservative equality check, not locking or a freshness
lease. Ranking/diagnostic drift can omit otherwise valid history; each additional
read incurs the provider transport deadline/cost, not an overall latency bound.
Packet, cursor and attribution tools are deliberately NOT redispatched: their
stateful semantics are not certified repeatable reads by this extension.

```bash
PYTHONPATH=. python -m unittest tests.test_hermes_hybrid_history -v
```

Acceptance uses actual authenticated synthetic MCP capture → separate fixture-only
review → eligible cited hybrid recall → shipped patched pinned native Chat and
Responses handoff → actual forget/stale/expiry → original history omission. The
model terminal is fake and the abstract provider base is fixture-stubbed. The
committed report records descriptive loopback rechecks, excluding initialization,
capture/review, relay and model time; not comparative/tail/task-gain evidence.
No active managed loader install/reload, prompt-delivery claim for a live model,
production data or runtime change. Opt-in composition and the explicit-refusal
Hermes patch are still required; default hooks, prefetch frames, arbitrary copied
prose/model summaries, other memory tools and broader conflict/task-benefit
acceptance remain outside this slice.


## Opt-in freshness for retained native recall frames

Trusted composition can separately enable `revalidate_recall=True`:

```python
hooks = RuntimeHooks(
    provider_retriever(provider), ledger,
    revalidate_recall=True,
    tool_revalidator=provider_tool_revalidator(provider),
)
```

Use the SAME initialized authenticated scope-bound provider, a trusted read-only
retriever, and the reviewed explicit-refusal Hermes patch; register the hooks
explicitly and LAST in execution middleware. This is source composition, not
an installation command. No endpoint, scope or callback comes from tool arguments.

Immediately before model handoff, original native-prefetch/middleware recall
frames still present in the request must match complete current row snapshots
from their original initial/followup queries. At most TWO additional reads per
handoff consume at most 21 candidates each. Removed frames incur no recheck.
Only original exact frames survive: changed/missing rows, errors (including an
iterator failing after returning a matching row), or missing snapshots omit the
original frame and citations without substituting fresh content. Mixed prompt
text and unrelated tools are preserved. Top-level system/instructions and both
Chat/Responses messages share the existing complete-envelope allocation and
omission/refusal rules. Metadata reports only actually surviving frame delivery.

Snapshot/query bindings remain ephemeral with the original turn; no new durable
query/corpus storage, consent, approval or retention extension is introduced.
**This guarantee requires retained original turn metadata.** It does not recover
bindings after expiry/purge/restart, recognize arbitrary copied prose or model
summaries, or certify another session's copied prefetch text. Existing bound-tool
history rechecking remains separate and works without turn metadata. Defaults
without this new opt-in remain unchanged and are not recall-freshness certified.
Whole-row equality can conservatively omit otherwise valid evidence on ranking
or metadata drift. Provider transport deadlines apply to each extra read; this
is NOT an overall deadline, lock, freshness lease or sub-second guarantee.

```bash
PYTHONPATH=. python -m unittest tests.test_hermes_frame_freshness -v
```

The authenticated synthetic MCP capture → separate fixture-only review → native
prefetch → shipped patched pinned Chat/Responses handoff preserves a current
original citation, then actual forget/changed-evidence stale revalidation/source
retention expiry suppress it. The model terminal is FAKE and abstract provider
base is fixture-stubbed. Descriptive loopback handoff observations exclude
initialization, capture/review, Cloud relay and actual model cost. They are NOT
comparative/tail/task-gain evidence. No active managed loader/runtime install,
cached-session reconnection, production ingestion/approval or deployment occurs.



## Explicit restart of a native Hermes lexical page

`memory_search_page` refuses invalidated cursors instead of silently changing the
snapshot. The repository's Hermes provider now retains the **original** successful
first-page `query`, `limit`, `as_of`, `prefetch` and `resolve` values in volatile
client memory. If that same provider later receives typed `cursor_invalid`, its
`error.restart` can contain:

```json
{"version":"cursor-restart-v1","action":"restart_search","operation":"search_page","parameters_source":"client_retained_original_request","snapshot_parameters_recovered":true,"discard_previous_results":true,"continuation":false,"automatic_retry":false,"args":{"query":"Cedar backup","limit":2,"as_of":null,"prefetch":false,"resolve":true}}
```

The client has retained the parameters associated with the exact returned cursor;
it has not recovered raw queries from server storage. Even if the caller changed
its query or filters, this guidance uses the original literal values. Explicitly
review the proposed search, discard all accumulated old results, then make a new
`memory_search_page` call with `restart.args` **without** `cursor`. Its
`snapshot_transition` must be `new_snapshot`; never append it as an old continuation.
The provider itself never executes that retry.

For an already configured provider, the actual caller boundary is:

```python
import json

page = json.loads(provider.handle_tool_call(
    "memory_search_page", {"query": "Cedar backup", "limit": 2}
))
# Save page["next_cursor"] only for an explicit identical-argument continuation.
# On cursor_invalid, inspect response["error"]["restart"]. Explicit user/client
# approval is required before calling again with restart["args"] and clearing
# the application's accumulated results. There is deliberately no retry loop.
```

Retention is lazy-expiring at 300 monotonic seconds from the initial successful
response, never extended by continuation. It holds at most 16 cursor hashes and
65,536 serialized UTF-8 bytes across all cache entries (sorted compact
`ensure_ascii=True` JSON); original args are capped at 32,768 serialized bytes.
Oversized literals are not truncated: the search still works but original-request
recovery is unavailable. Cache pressure may evict earlier entries. These are
retained-state limits, not HTTP/MCP input or whole-response allocation limits.
The cache contains public query/filter values, deadlines and hashed cursor/identity
bindings, **not** result rows, raw cursors, credentials or source content. It is
bound to provider endpoint, namespace, workspace, agent, client session, credential
and read-only mode; shutdown/reinitialization and transport 401/403 clear it.

Missing, expired, evicted, tampered or differently bound entries fall back to the
server's explicitly labeled **current validated request** guidance. Direct
HTTP/CLI callers retain that server-only behavior. There is no recovery across
provider instances/process restarts, persistent query storage, authority grant,
automatic authorization retry or installed-client/model-task benefit claim.
Install the compatible adapter and reload the Hermes process before relying on
this capability in a cached runtime.
