# Opt-in cognition

Use `palimpsest-cognition` to work with **1–32 specific, currently readable memories**. For example, pin a release decision and a failed attempt, group them into an episode, then check whether a retry warning still has evidence. This is a private POSIX sidecar, not a new default index. It never runs commands from memory, captures conversations, synchronizes data or writes back to a source.

## Dashboard and Hermes access

The Palimpsest local dashboard has a **Cognition workspace** at `/cognition`. It
uses the existing login and scoped backend; a fresh dashboard can preview
sources and inspect them without provisioning a sidecar. A preview is capped
at eight sources and expires in two minutes. It is scoped to the validating
browser login, underlying credential, workspace, and exact ordered revisions.
Previewing or opening the workspace does not download anything. Set
`PALIMPSEST_COGNITION=0` in the relevant server or provider environment to turn
off the new host surfaces without changing ordinary recall or the explicit CLI.

The dashboard can show timeline facts, episodes, procedures, observed prior
outcomes, routing, explicit prefetch and contextual token results where the
required inputs exist. An unbound preview does not invent observations or
materialize episodes. The read API does not write feedback, transitions, a
binding or a token index. An existing SQLite binding must match the exact
selection before its derived state is read; unsafe, hot or oversized sidecars
are not repaired by a read. Independently reviewed proposal approval remains
on its own dashboard and cannot be granted by cognition access.

For **personal SQLite only**, the loopback local dashboard can open an existing
database with `--cognition-db /absolute/path/to/existing.db`, using the same
namespace/workspace environment as the engine. This enables management through
the dashboard's separate admin login and a matching source admin credential.
It is not an isolation boundary against peers with raw access to your account
or files. Use **Preview exact revisions → Review source text → Save this exact
working set**. The first successful save creates the private adjacent
`<database>.cognition` sidecar; no manual sidecar creation is required, and an
existing binding is not overwritten. If all sources remain readable but a
revision changed, make a new preview. A missing or revoked source makes the
entire selection unavailable. Feedback and transition observations require
explicit browser actions; prefetch is a read of same-login transition evidence,
not background retrieval or a push into model context. Use the CLI to populate
and maintain timeline, episode and procedure materializations.

The dashboard's Access and opt-ins section distinguishes fixed host scope from
user-selectable working-set content and labels unsupported audit/maintenance
surfaces as unavailable. It does not synthesize a decision or consolidation log
from timeline facts, episodes, feedback or outcomes. General maintenance is not
exposed by the cognition bridge. The local manager can review the pinned MiniLM
revision, download size and free-space estimate, then explicitly request a model
download and rebuild of the still-authorized bound records. No memory text is
sent with the model download. A verified matching index plus a successful
contextual query makes the encoder fingerprint visible; a hash index or verified
files alone do not. Without the runtime, model or index, contextual tokens need
configuration; ordinary recall remains independent.

A single-owner OpenSearch dashboard can perform a **read-only** preview when
the scoped read role verifies the concrete authority identity and advertises
`memory_select_retained_revision` (the authority's explicit exact-metadata
option). Missing or withdrawn metadata never falls back to inspect-only recall.
OpenSearch requests recheck current evidence, but do not provide a cross-record
transaction or remote durable bind. Hermes exposes `palimpsest_cognition_status`
and a status indicator. Upstream Hermes has no trusted owner/conversation
admission, so by default **no cognition sources, handles or writes are shared
with a native conversation**. A host prepared with the shipped, revision-pinned
admission patch lets a private signed-in Webapp turn call the read-only
`palimpsest_cognition_evidence` tool under an operator grant; see
`integrations/hermes/NATIVE_COGNITION.md` for the supported path, the relayed
path that stays refused, and opt-out. General Hermes recall is unchanged.

## Start from existing sources

Use a trusted local terminal and a dedicated directory under a parent you control. Supply `PALIMPSEST_COGNITION_TOKEN` via your secret manager, not on the command line. Use an existing native Store registry credential or a dedicated **read** credential for a loopback OpenSearch MCP authority. Do not pass raw OpenSearch credentials. Namespace and workspace are exact, with no workspace fallback.

```bash
# Bash: replace the source ID, database path and scopes with your own.
opts=(--native ./memory.db --namespace demo --workspace desk --sidecar ./my-set)
printf '%s\n' '{"ids":["existing-memory-id"]}' | palimpsest-cognition bind --confirm "${opts[@]}"
printf '%s\n' '{"query":"release"}' | palimpsest-cognition retrieve "${opts[@]}"
printf '%s\n' '{}' | palimpsest-cognition refs "${opts[@]}"
```

For OpenSearch, replace `--native ./memory.db` with `--authority http://127.0.0.1:PORT/mcp` using your actual port. The operator must already have enabled `--authority-exact-revision-metadata`. The client checks `memory_health` for role and scope, `memory_inspect` for the active scoped row and conflict decision, and `memory_select_retained_revision` for matching revision, content digest and present validity. It never uses inspect history to recover a missing record. A server without that tool cannot be used. Read credentials cannot inspect writer capture policy; use only with independent permission to store the selected derivatives locally. There is no automatic capture or consent change.

Native reads reauthenticate the registry credential in a fresh Store snapshot. Visibility, knowledge access, current validity, retention, prefetch exclusions, provenance, support, freshness, conflicts and existing actor capture restrictions apply. Raw `Store.remember` can create **legacy** rows: these are not eligible without separate evidence review. Cognition never repairs or promotes them.

`bind` returns opaque `{id, revision}` references. Copy whole references, not just IDs, into subsequent requests. Use one JSON object on stdin (at most 1 MiB). Add `--confirm` for each mutation marked **write** below. Exit 0 means success, 1 a structured refusal or missing result, 2 a request or execution error. Treat output as private, untrusted data. `python -m palimpsest.cognition` is equivalent.

## Python API

```python
from contextlib import closing
from palimpsest import cognition as cog


def release_set(store, credential, ids, directory):
    source = cog.Native(store, credential)
    # Or: cog.Authority(endpoint, namespace, workspace, read_token)
    with closing(cog.sidecar(directory)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        bound = cog.run(db, source, 'bind', {'ids': ids}, confirm=True)
        a = bound['refs'][0]
        cog.run(db, source, 'timeline.put', {
            'key': 'release', 'ref': a, 'valid_from': '2025-01-01T00:00:00Z'
        }, confirm=True)
        return cog.run(db, source, 'retrieve', {
            'query': 'latest release', 'valid_at': '2025-06-01T00:00:00Z'
        })
```

`run(db, source, op, payload, *, confirm=False, session=None)` returns a dict. Start an explicit transaction, check status before committing, and roll back the batch on any unwanted result. A failed call rolls back its own savepoint; it does not commit earlier calls. Only trusted application code chooses the adapter, directory, confirmation and session. Never forward untrusted confirmation, credential, provider, clock, scope, ranking or `records` fields. Low-level `cog_*` modules are implementation libraries, **not** authorization boundaries.

## Bounded read-only selection

An explicit, opt-in selector replaces manual 1–32 ID entry without adding a default index, automatic recall or a second authorization path:

```python
selection = source.select('release paper', {'max_ids': 8, 'max_bytes': 2048})
# selection["refs"] -> ordered [{id, revision, reason}] (at most 32, explicit budget)
# selection["digest"] -> deterministic selection digest over query/budget/scope/filters/refs
```

`select(query, budget, principal=None)` is read-only and never opens, creates or binds a sidecar. `principal` optionally supplies the bearer token for a Native adapter; an Authority adapter uses its bound read credential. The selector reuses the existing store search candidate path and the exact snapshot authorization and eligibility checks: `CredentialRegistry.authenticate` plus `authorize(read, workspace)`, `_candidate_scope_sql`, `_candidate_policy_stages`, active status, temporal validity, capture consent, stale/conflict gates, support and freshness. It never uses semantic discovery or a cached index.

Budget is a strict object: `max_ids` defaults to 32 (maximum 32); at least one of `max_bytes` (UTF-8 bytes of selected memory content) or `max_chars` (characters) is required. Ordering uses only visible candidate fields (`reason.lexical_match_score`, `reason.support_score`) and a stable `id` tie-break, so adding a hidden unauthorized record does not change returned IDs, order or digest. Each ref's `reason` includes a bounded `code`, rank, rank inputs and visible content sizes. The result also lists the query, applied scope and filters, and a digest reproducible from those fields. No hidden counts, timings or IDs are returned.

For a hook-facing caller pass `hook=True` (CLI `--hook`): the same selection is additionally bounded by an absolute 500 ms deadline with no retry and a 2,048-byte UTF-8 JSON envelope; failures return only `{"status":"unavailable"}`. Hook mode caps both content bytes and the serialized selection to the envelope.

Selection never binds state. Binding remains the explicit `bind` operation with its existing confirmation gate (`confirm=True`/`--confirm`), 1–32 distinct IDs and owner scope digest. A confirmed bind may include `selection` from the same source adapter:

```python
cog.run(db, source, 'bind', {'ids': [r['id'] for r in selection['refs']],
                            'selection': selection}, confirm=True)
```

The selection digest, scope, backend, namespace/workspace and exact revisions are revalidated against a fresh snapshot at the sidecar persistence boundary. A selected record that changed revision, was revoked, expired or became ineligible rejects the whole bind with the existing generic `{"status":"unavailable"}` response (or `PermissionError` for a different selection scope) before any sidecar table is written. The CLI prevalidates a selection-bound bind before creating a fresh sidecar directory; a stale refusal leaves no directory/database artifact. Existing IDs-only bind behavior is unchanged.

`revalidate_selection(source, selection)` classifies a previously selected set without returning refs, counts, digests or per-record comparisons: `{"status":"ok"}`, `{"status":"selection_changed"}` (every record still readable but at least one revision differs) or `{"status":"selection_unavailable"}` (any record is inaccessible/revoked or the selection is invalid). Non-ok outcomes require a new explicit `select` call and confirmation; selection never silently substitutes or re-selects. Pinned working-set operations keep the existing invalidation contract: subset operations rebuild from remaining readable pinned refs, aggregate operations stay invalidated.

## Operations

- **Bitemporal timeline.** `timeline.put` (**write**) stores a key and source `ref` over half-open `valid_from` / optional `valid_to`. Use timezone-aware ISO timestamps. Omit `expected_revision` initially; pass the last integer write revision for corrections. `timeline.query` takes `valid_at` and optional `known_at`; `timeline.range` takes `valid_from`, `valid_to`, `known_from`, `known_to`. `timeline.retract` (**write**, `key`) closes current knowledge. Historical queries cannot bypass present access.
- **Episode and project recall.** `episodes.event_append` (**write**) takes `events`, each with `ref`, `episode_key`, `project_key` and `occurred_at`. Call `episodes.rebuild` (**write**, `{}`) before `episodes.recall` (optional `levels`, `limit`, `project_limit`, `events_per_unit`). Summaries are bounded extracts with citations, not generated facts.
- **Pattern separation.** `episodes.separate` compares the working set, up to 64 pairs. Dates, versions, numbers, entities and polarity can distinguish similar text. `similarity_threshold` is optional. No automatic merge.
- **Procedural outcomes.** Supply `procedure_id` and `version` to all `practice.*` operations. `practice.put_procedure` (**write**) takes `procedure` with `refs`, `preconditions`, ordered `steps` and `alternatives`. `practice.record_outcome` (**write**) takes `observation` with `attempt_id`, `context`, `branch_id`, ordered `trace`, `outcome`, `refs` and a `failure_code` for failures. Use `practice.get_procedure`, `practice.get_outcome` (add `attempt_id`) or `practice.assess` (add exact `context`). Bind every contributing record. Only trusted observers should report outcomes.
- **Counterfactual warnings.** An alternative may specify `on_primary_failure` codes. Only unresolved observed failures in that context trigger suggestions. A success can explicitly link `resolves` to an attempt. Alternatives remain hypothetical; observed rates do not establish safety. For example, using references `a` and `b` from `bind`:

```python
plan = dict(procedure_id='label', version='v1')
procedure = dict(refs=[a], preconditions={}, steps=[dict(id='fold', text='Fold label')],
                 alternatives=[dict(id='tie', steps=[dict(id='loop', text='Tie label')],
                                    on_primary_failure=['torn'])])
observation = dict(attempt_id='first', context={}, branch_id='primary', trace=['fold'],
                   outcome='failure', failure_code='torn', refs=[b])
# Within an explicit transaction and after individual approval:
cog.run(db, source, 'practice.put_procedure', dict(**plan, procedure=procedure), confirm=True)
cog.run(db, source, 'practice.record_outcome', dict(**plan, observation=observation), confirm=True)
report = cog.run(db, source, 'practice.assess', dict(**plan, context={}))
```

- **Contextual token retrieval.** `token.index` (**write**, `{}`) stores wordpieces and quantized vectors. `token.search` takes `query`, optional `k`, `min_score` and `explain`. Install `onnxruntime`, `tokenizers` and optionally NumPy in a trusted environment. Set `COG_TOKEN_MODEL_DIR` to a directory containing `onnx/model.onnx` saved as `model.onnx` and `tokenizer.json` from `sentence-transformers/all-MiniLM-L6-v2` revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`. Both hashes are checked. No download or hash-encoder fallback. This is exact MaxSim over 384-dimensional contextual states (128 document and 64 query token limits), not ANN or a model trained for late interaction.
- **Adaptive routing.** `retrieve` runs selected providers, not supplied rankings. Lexical overlap and episode citations are available by default. Add `valid_at` (optional `known_at`) for timeline refs, `plan` containing `procedure_id`, `version`, `context` for applicable procedure and observation refs, or `semantic: true` after token indexing. Explicit time and plan select by interval and preconditions, not word overlap. `max_routes` defaults to 3; use 5 to include all. `max_candidates`, `limit` and `timeout_ms` bound fusion. Deadlines are cooperative and do not cover authority reads. Results include channel evidence and live items.
- **Reversible feedback.** `feedback` (**write**) takes the query and relevant provider options, `channel`, `ref`, boolean `helpful` and unique `event_id`. The provider must reproduce the result. `undo` (**write**) takes `event_id`. Votes adjust weights by query class with seven-day half-life. No implicit click tracking.
- **Predictive prefetch.** Pass a trusted, non-reused `session=` or `--session`. Record `transition` (**write**) with `source` and `target` refs and unique `event_id`. `prefetch` takes `source` and optional `limit`, `min_support` (minimum 2). It returns hydrated next items supported in that session over the last hour. No reusable content cache is served or populated.

The opt-in semantic route admits only individual scores above 0.6808. Other routes can still return matches. Direct `token.search` ranks without a default cutoff. Without explicit candidates, only authorized, current postings count toward term frequencies or the ten candidate slots. Each bounded pass returns at most five hits. These limits do not cap the full working-set authorization checks.

For separate experimental nonlexical discovery, the optional rejection rule, credential changes and rollback, see [Cognition operator checks](cognition-operations.md). Neither flag is enabled by indexing alone.

## Invalidation and erasure

The sidecar directory must be owner-only `0700`, its database `0600`. Do not share it or use an untrusted parent. The database is not encrypted. Bindings include backend and credential identity. Every evidence response rechecks the working set after preparation. These checks are not a distributed lock against later changes. Never reuse old output as current authorization.

`episodes.recall`, `episodes.separate`, `practice.assess` and `token.search` use only the remaining readable, exactly pinned revisions. If eligibility changes during preparation, they recompute once and check again. A blocked member suppresses its entire episode and project, even beyond the displayed event limit. Limits count deliverable units or hits. Recall returns only `units`; token search returns `results` with optional live matches, optional `semantic_cos` per hit and `abstained` only when requested. Optional `candidates` on `token.search` is a list of `{id, revision}` references that narrows the search, never grants access. Neither response includes hidden entries, reasons, candidate counts or timings. Other evidence operations require the whole set. Unstable reads and authority failures return `{"status":"unavailable"}`, not an empty success.

Confirming `token.index` creates a disposable local cache. On subsequent access, an authenticated snapshot that establishes deletion, loss of access or a changed revision retires the affected local token metadata, wordpieces and vectors. This maintenance can occur even on a read or a refused whole-set operation. It takes effect on commit; rolling back restores the rows, not permission to use them. The CLI commits structured refusals. No watcher runs between calls. Binding references and other derivatives remain until `forget`; rebind explicitly to index edited text.

**Remote limits:** an inspected revision change can invalidate the local cache. The current MCP server can instead return a generic tool refusal for a forgotten or expired record. That is not proof of deletion: the request fails closed and cached bytes can remain. Transport errors and failed authentication likewise cannot establish a complete snapshot. Cognition never issues remote cleanup commands or locates other sidecars.

Run `forget` (**write**, `{}`) to erase the entire local set, including timeline audit, votes, vectors and observations. This does not delete authoritative records. Include all affected sidecars in source deletion and credential rotation procedures. If credentials are lost or the authority is unreachable, the filesystem owner must retire the closed directory and any backups separately. SQLite row deletion is not a guarantee of physical erasure.
