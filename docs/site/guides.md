# Use Palimpsest

Task-oriented guides for people and agents. You do not need to read the operation catalog or configure a vector backend to get started.

## Pick the task in front of you

| I want to… | Open | What you should finish with |
| --- | --- | --- |
| Browse and search stored memories | [Local viewer](local-ui.md) | A signed-in, read-only viewer with positive and negative search controls |
| Move between records, evidence, the sphere and connected sources | [Workspace workflows](workspace-workflows.md) | Exact identities, clear scope, and explicit reviewed actions |
| Save or review a claim | [Capture and review](memory.md) | An inspected source/candidate/fact, not an unreviewed sentence in context |
| Index documents or a repository | [Connected sources and RAG](sources.md) | Authorized, revision-bound passages and proposals that require explicit review |
| Connect an AI client | [Connect an agent](agents.md) | A tested deployed schema and scoped recall |
| Fix a Hermes credential problem | [Hermes credentials](hermes-credentials.md) | The active profile resolves its own credential without borrowing another |
| Resume work between conversations | [Sessions and handoffs](sessions.md) | A bounded handoff with explicit task state |
| Find grounded code context | [Code intelligence](coding.md) | Revision/path/line-grounded evidence, not a coverage claim |

## The daily loop

**Capture deliberately → inspect evidence → review if required → recall within scope → use citations → record an explicit outcome.**

When a search is empty, do not immediately lower thresholds. [Read the missing-recall checklist](retrieval.md#diagnosing-missing-recall) and distinguish provider failure from excluded or unsupported evidence.

!!! tip "New installation?"
    Begin with [the installation walkthrough](getting-started.md). The viewer needs an existing authenticated engine; it does not create another one.

## Disposable capture-to-retention lab

Run from the installed checkout with its Python environment active. This is a trusted local Service exercise, not a remote authorization example. It uses only synthetic text and a new temporary directory, prints the location for inspection, and never opens your default database. Save the block as `lifecycle_demo.py` outside the checkout and run `python /absolute/path/lifecycle_demo.py` from the checkout.

```python
import hashlib
import json
import tempfile
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

root = Path(tempfile.mkdtemp(prefix="palimpsest-lifecycle-"))
db = root / "memory.sqlite3"
service = Service(Store(db, namespace="docs/demo", workspace="lab"))

def call(operation, **args):
    return service.dispatch(operation, args)

# Capture: proposals are not yet facts, even when the caller supplies text.
statement = "The synthetic Quillbark team uses blue integration databases."
receipt = call("candidate_propose_batch", content=statement,
               source="synthetic-conversation:turn-1", facts=[statement])
pending = call("candidate_list", status="pending")["results"]
candidate = next(row for row in pending if row["content"] == statement)
assert statement not in json.dumps(call("search", query="Quillbark"))

# Review: in this lab you explicitly confirm the exact synthetic statement.
print("Review this synthetic statement:", candidate["content"])
approved = call("candidate_review_approve", id=candidate["id"],
                confirmed_content_sha256=hashlib.sha256(statement.encode()).hexdigest(),
                request_id="docs-review-1")
fact_id = approved["memory_id"]
assert statement in json.dumps(call("search", query="Quillbark"))
assert not call("search", query="xylophonic-neutrino-absent")["results"]

# Correction: retain lineage; do not overwrite the old sentence in storage.
replacement = "The synthetic Quillbark team uses green integration databases."
corrected = call("correct", id=fact_id, content=replacement,
                 source="synthetic-user-correction", request_id="docs-correct-1")
print("Correction receipt:", json.dumps(corrected, indent=2))
assert replacement in json.dumps(call("search", query="Quillbark"))
assert statement not in json.dumps(call("search", query="Quillbark"))
history = call("correction_history", id=fact_id)
print("Lineage:", json.dumps(history, indent=2))
print("Changed fields:", history["events"][0]["field_diff"]["fields"])

# Retention is a separate decision. A preview is not a purge receipt.
print("Retention preview:", json.dumps(call("retention_preview"), indent=2))
print("Disposable evidence directory:", root)
```

The hash binds review to the exact candidate; it is not proof that an arbitrary statement is true. Do not automate confirmation for real claims. Explicit-batch proposals use `candidate_review_approve`; canonical `ingest_turn` candidates use `candidate_approve`. Their evidence requirements differ. [Capture and review](memory.md) explains the boundary; [operation fields](reference/operations.md) are the exact schema.

### Review exactly what changed

`correction_history` (CLI command of the same name; MCP/Hermes tool
`memory_correction_history`) adds `field_diff` to each returned authorized event.
The `correction-field-diff-v1` contract separates literal `content` changes from
`category`, `visibility`, `t_valid` and `t_invalid` metadata changes. Content uses
one contiguous replacement after removing the longest common prefix and then
nonoverlapping suffix; offsets are Unicode code points. This is a deterministic
field comparison, **not semantic entailment or a minimal multi-hunk edit script**.

Each old/new string excerpt is at most 512 UTF-8 bytes, never a partial code point.
Content includes exact omitted-byte counts and a `truncated` flag; oversized
metadata uses the same bounds/indicators. A content replacement can therefore be
incomplete even when the history's separate event-list `truncated` flag is false.
Only requested events (limit 1–500) have diffs computed. The existing history
traversal still counts the accessible chain; this is not a new traversal deadline
or a complete serialized response cap.

Both revisions must be accessible before an event or diff is returned. A private
or missing predecessor stops that chain, without hidden event counts or excerpts.
Deleted, permanently excluded or retention-expired/malformed-retention revisions
return a fixed `status: unavailable` with empty `fields`, not a partial diff or a
payload-bearing reason. Existing authorized audit events and immutable content
hashes remain available under the prior history contract; this is not evidence
erasure. Revision text must still match **both immutable event content hashes**.
Later modified text cannot impersonate the correction's original content.

`basis: current-stored-revisions` is deliberate: category, visibility and validity
are compared as stored **now**, including the predecessor's correction-closed
validity interval. They are not immutable event-time metadata snapshots and can
change after the correction. No source receipt or correction event is rewritten.
This output is for explicit review, not automatic promotion or recall admission.

### Inspect the lab with the CLI

Use the printed directory and returned IDs, not placeholders against a live database:

```bash
palimpsest-cli --db /absolute/printed/directory/memory.sqlite3 \
  --namespace docs/demo --workspace lab search Quillbark
palimpsest-cli --db /absolute/printed/directory/memory.sqlite3 \
  --namespace docs/demo --workspace lab retrieval-diagnostics --query Quillbark --trusted-local-diagnostics
palimpsest-cli --db /absolute/printed/directory/memory.sqlite3 \
  --namespace docs/demo --workspace lab retention-preview
```

The first command should recall the corrected green statement, not the superseded blue statement. Diagnostics are bounded samples, not complete database censuses. Before forgetting a real fact, inspect its evidence and ID. `forget ID --request-id UNIQUE_ID` suppresses ordinary recall but does not erase immutable evidence, backups or already-delivered text. Retention execution requires the exact preview's `now`, policy version and preview hash, explicit confirmation and a stable request ID; inspect `retention-receipt` and unresolved cleanup obligations afterward. This lab deliberately stops at preview rather than teaching blind purge.

## Troubleshoot the daily loop

| Step that stopped | Inspect before retrying | Route |
| --- | --- | --- |
| Capture produced no candidate | Consent state, explicit directive support, receipt and source identity | [Capture](memory.md) |
| Candidate cannot be approved | Canonical versus explicit-batch path, exact statement, actor and evidence binding | [Operation catalog](reference/operations.md) |
| Saved fact is absent from recall | Scope, provenance, deletion, freshness and conflicts | [Missing recall](retrieval.md#diagnosing-missing-recall) |
| Correction timed out | Request receipt and correction history; outcome may already be committed | [Operations](operations.md#diagnose-before-changing-state) |
| Forget did not erase every copy | Immutable evidence, backup custody and destination cleanup receipts | [Recovery and deletion limits](recovery.md#deletion-limits) |

## Next

Understand the gates behind these tasks in [How the engine works](engine.md), or keep this page as your task index.

## Restart an invalidated lexical search snapshot explicitly

`search_page` / MCP and Hermes `memory_search_page` freeze a bounded lexical
ordering, not ongoing authorization. Mutation, elapsed retention/freshness,
revocation, expiry or an invalid token can refuse continuation. Never
concatenate a replacement search with previously returned snapshot pages.

A cursor refusal retains `code: cursor_invalid` (HTTP **409**, MCP error object,
CLI `search-page` **exit 1** with a JSON error on **stderr**, empty stdout). A
continuation refusal now includes `error.restart`, version `cursor-restart-v1`:

```json
{
  "version": "cursor-restart-v1",
  "action": "restart_search",
  "operation": "search_page",
  "args": {"query": "Cedar backup", "limit": 2, "as_of": null, "prefetch": false, "resolve": true},
  "parameters_source": "current_validated_request",
  "snapshot_parameters_recovered": false,
  "discard_previous_results": true,
  "continuation": false,
  "automatic_retry": false
}
```

After review, discard the old accumulated rows and explicitly call the indicated
operation with `args` **without a cursor**. Successful first pages identify
`snapshot_transition: new_snapshot`; valid later pages say `continuation`. A
new search can overlap old rows, but it is never a continuation or an automatic
server retry. Do not append its rows to the invalid snapshot or deduplicate two
snapshots and call that one complete result set. An initial search capacity/work
refusal has no restart guidance: narrow the query rather than loop blindly.

The guidance preserves the exact validated **current request** query, page size,
`as_of`, `prefetch` and `resolve`, including explicit defaults. It does not recover
the original parameters from a token. If the caller changed the query/filters,
those current parameters are the proposed *new* search, not a reconstruction of
the old binding. Unsupported policies remain refused before cursor processing.
No token, credential, principal/scope, stored content, old result IDs, snapshot
secret or offset is copied into guidance. The caller's own query is deliberately
returned; this is not a content-free diagnostic endpoint or durable query log.

The standalone guidance is capped at **65,536 UTF-8 bytes** with sorted compact
JSON keys and `ensure_ascii=True`. It is not a cap on HTTP/MCP/CLI envelopes or
preexisting input allocation. If preserving every literal argument would exceed
that cap (for example an unusually long valid fractional timestamp), `args` is
`null` and `action` is `resubmit_search_parameters`; nothing is truncated or
normalized into a different search. No machine-reusable cursor state is exposed.
Authorization failures, including revoked credentials, remain **401/403** with
no restart payload; obtain authorization separately, never automatically retry.

This is source functionality with synthetic authenticated MCP/HTTP/CLI evidence;
it is not installed-client activation, model-task gain or a new live release.

### Share lexical snapshot capacity without evicting other readers

Lexical `search_page` snapshots share **one database-wide aggregate cap of 16**,
not a per-process, namespace or workspace pool. The server setting
`PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT` now limits each principal to **4** occupied
snapshots by default; operators may explicitly choose an integer **1–16**.
Invalid values fail closed with a fixed configuration diagnostic. Set it in the
engine server's configuration, not in query/tool arguments. Managed Hermes
configuration belongs in hPanel Environment; changing a client setting does not
configure an independently deployed engine. All processes sharing a database
should use the same policy. This is a cap, not a reserved-slot or scheduling
fairness guarantee: enough distinct authorized principals can still fill the pool.
Raising a principal's quota to 16 deliberately permits that principal to use the
entire aggregate pool.

Only a result that needs another page occupies a snapshot slot. At either limit,
new materialization returns the same safe `cursor_invalid` capacity error
(HTTP 409 / MCP error object / CLI JSON stderr), with no caller identities,
occupancy counts or restart guidance. **No occupied snapshot is evicted to admit
a new one**, including the same caller's older snapshots. Valid continuations do
not allocate slots. Empty searches and results fitting one page still work at
capacity. Do not retry blindly: wait for expiry, narrow the search or request a
sufficient supported page size. Ordinary nonpaginated search is unchanged.

An authenticated principal keeps the same quota bucket across query, namespace,
workspace, role and credential rotation changes. Cursor tokens still bind the
exact original request and credential; quota identity does not relax those checks.
Trusted local identities use agent/deployment, and anonymous trusted-local calls
share one separate bucket. None of these are caller-selectable remote scope
arguments. Occupancy lives in SQLite, so process restart does not reset it; expiry
cleanup and admission run in serialized transactions across connections.

A versioned database-secret HMAC owner prefix is stored in the existing opaque
binding column, not a plaintext principal, credential or query. The table layout
is unchanged. Earlier unattributed snapshots conservatively count against the
aggregate until their original expiry; their old tokens may require an explicit
new search after upgrade. Invalidated/revoked snapshots also occupy capacity
until expiry rather than being silently reassigned. Existing **300-second TTL**,
10,000-result, 1-MiB per-snapshot *items* payload, query and work bounds remain;
the payload cap is not a whole-database or complete transport-envelope byte cap.

The source regression exercises separate authenticated readers over actual TCP
MCP and HTTP: an over-quota reader is refused, another is admitted, and the first
reader's original cursor still continues. Concurrent independent SQLite
connections must respect both caps. This is synthetic workflow and source
verification, not active-provider installation, a new production deployment or
measured model-task gain.

## Measure the direct Store BSC contribution

Run the frozen, synthetic, provider-free paired ablation from a source checkout:

```bash
PYTHONPATH=. python scripts/benchmark_bsc_ablation.py > bsc-ablation.json
```

This executes **`Store.search_hybrid`**, not the HTTP/MCP/vector reranker or a
model task. The native arm uses `native-hms-v1`; the evaluation-only control
removes just its BSC contribution while retaining lexical/entity/rehearsal
coefficients, candidate admission, support thresholds and final authorization
checks. It is **not** the unavailable-scorer fallback, a new production search
selector, or an assertion that every public request uses this route.

Both arms receive identical frozen queries and must see byte-equivalent
admitted candidate packets. The report retains all per-query rankings, literal
relevance labels by stable corpus IDs, reciprocal ranks, authored irrelevant
returns, wins/ties/losses, corpus/source hashes and execution locality. Inverse
roles and moved negation deliberately challenge a lexical/BSC representation;
these labels are not learned semantic judgments. Negative queries, foreign
scope, private, expired, forgotten and legacy-provenance evidence remain
excluded. Private/expiry/forget controls first demonstrate eligible recall.
Exit zero certifies this execution/admission/safety contract, **not ranking
uplift**; losses do not disappear or become deployment approval. An entirely
empty native cohort cannot certify scoring.

Every run creates and removes its own local SQLite database and synthetic
provenance confirmations; no production capture, approval, providers or data
are used. One baseline-first wall observation per query/arm is descriptive,
not cold/warm p95, a speedup, relay latency or measured agent usefulness.
A report generated before committing records its base head plus dirty state
and exact source hashes; source publication and release/deployment acceptance
remain separate gates.

Synthetic opaque fixture UUIDs are fixed by UUID5 and creation order before
scoring; relevance labels do not select tie-break IDs. This makes the small
ranking fixture repeatable, not representative of a production population.

## BSC bundle interference experiment

Run the synthetic, provider-free primitive characterization from a Git source checkout:

```bash
PYTHONPATH=. python scripts/benchmark_bsc_interference.py > interference.json
```

Member identification in top-k (k = membership; 32 known nonmembers compete)
is separate from threshold acceptance. Threshold 0.2 is frozen for this
experiment only, not calibrated confidence or a proposed retrieval setting.
Ranking ties use literal symbol order. Repeated-vote majority and explicitly
non-associative nested-bundle controls are included at every dimension.

The script generates local synthetic output for inspection. No operator-run
results are published here. This deterministic pseudorandom-symbol/majority
fixture studies primitive ranking and threshold behavior; it does not measure
semantic recall, engine retrieval, transport latency, or model-task improvement.
It creates no database, uses no optional provider, and changes no production
policy or stored memory. Source tests and publication remain separate from
release, deployment, and activation.

### Repository refresh work bounds

Native indexing reuses its admitted edge snapshot for test-file resolution and
caches exact configuration substring probes only within each already-read file.
This does not change ambiguity, alias, substring-match or scope semantics, add
schema indexes, or skip files. The complete self-index remains in the release
and PR gates with its unchanged deadline.

## Inspect search-policy compatibility before dispatch

`python -m palimpsest.cli search-capabilities` prints the versioned,
content-free `search-capabilities-v1` inventory **without opening the configured
SQLite database or initializing an embedding provider**. `search --help` and
`search-page --help` derive their compatibility notes from the same reviewed
metadata. This command is safe with an absent `--db` path; it does not create it.

Authenticated HTTP clients can POST `{"operation":"search_capabilities","args":{}}`
to `/v1/dispatch` (read the `result` envelope). MCP clients discover and call
`memory_search_capabilities` with `{}`. These source surfaces return the same
inventory; existing native Hermes installations are not automatically updated
or given a new provider tool by this addition.

The inventory enumerates the supported policy sets for `search`, `search_hybrid`
and lexical-only `search_page`, policy versions, open-ended interval support,
and existing refusal classes. Search/hybrid accept at most one optional policy;
intervals cannot combine with optional policies or `as_of`. Pagination refuses
optional policies and intervals. Passing structural preflight does **not**
validate policy values, timestamps, literal query requirements, authorization,
scope, provenance, provider availability or actual recall. Existing dispatch
remains authoritative, and no supported search algorithm is added or changed.

```python
from palimpsest.search_capabilities import check_combination

# Pass only the names of selected NON-NULL optional features, never query text.
assert check_combination("search_hybrid", ["as_of", "diversity_policy"])["structurally_supported"]
assert not check_combination("search_page", ["relationship_policy"])["structurally_supported"]
```

The client helper accepts bounded lists/tuples of at most eight feature names,
fails closed for unknown operations/features, and never opens SQLite or makes a
network request. Refusal codes describe canonical Service/HTTP classes, not an
identical MCP error-message format. The inventory contains no fact IDs, content,
credentials, principal, namespace or workspace. Source transport verification
is not deployment, cached-client reconnection, model task gain or production
activation evidence.
