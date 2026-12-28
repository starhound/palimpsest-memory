# Hierarchical episodic consolidation and pattern separation (`cog_episodes`)

`palimpsest.cog_episodes` is an **opt-in derived-state library** for bounded,
evidence-backed episodic consolidation. It stores *references only*: durable
events, episodes and projects point at the caller's live, already authorized
records by `{id, revision}`. Nothing in this layer copies memory text, so a
summary can never outlive, outrank or outdate the evidence it came from.

This module is wired into the product by the integration layer. It adds no CLI,
no default behavior, no background job and no consent grant of its own.

## Files

| Path | Role |
| --- | --- |
| `palimpsest/cog_episodes.py` | Schema, validation, consolidation and retrieval. |
| `tests/test_cog_episodes.py` | Adversarial, isolation and positive-control tests. |
| `docs/cog_episodes.md` | This document. |

## Contract

```python
from palimpsest.cog_episodes import CogEpisodesError, dispatch

result = dispatch(db, scope, op, payload)
```

* `db` — an existing `sqlite3.Connection` with the default tuple row factory.
  `dispatch` never commits, never calls `executescript`, never opens a
  transaction of its own and never rewrites `row_factory`. The caller owns the
  transaction: wrap each call (or a group of calls) in your own `BEGIN`/`COMMIT`
  or `ROLLBACK`. Because SQLite DDL is transactional, a rolled-back first call
  also rolls back table creation; the next call recreates the tables.
* `scope` — trusted `(namespace, workspace, principal)` tuple of non-empty,
  trimmed strings. It is not derived from payload data and cannot be widened by
  it. Every table row and every query is scope-bound: identical record ids,
  event ids, episode keys or project keys in another scope are separate rows and
  are invisible from this scope. `scope` is echoed in every response.
* `op` — one of the operations below. Unknown operations raise
  `CogEpisodesError` listing the supported names.
* `payload` — a JSON object (`None` is treated as `{}`). Unknown keys are
  ignored; wrong types, missing required keys and out-of-range bounds raise
  `CogEpisodesError`.
* Return value — a JSON-serializable `dict` with `version` (`cog-episodes-v1`),
  `op`, `scope`, and the operation fields described below.

Errors are always raised as `CogEpisodesError` (a `ValueError` subclass). The
caller decides whether to roll back.

### Live records: recheck, never trust stored text

For operations that consume or return content, the integration must pass the
already authorized live records it just loaded from the authoritative store:

```json
{"records": [
  {"id": "mem_123", "revision": "rev-7", "content": "Deploy window is 2026-03-01 at 02:00 UTC.",
   "metadata": {"expires_at": "2026-06-01T00:00:00Z"}},
  {"id": "mem_124", "revision": "rev-2", "content": "Release 1.2.0 approved by Mira."}
]}
```

* `id` and `revision` are trimmed non-empty strings; `content` is a string of at
  most 32768 UTF-8 bytes with no NUL; `metadata` is optional and may carry
  `expires_at` (ISO-8601).
* Passing records **is not authorization**. The module treats the list as the
  current snapshot supplied by a trusted caller, rechecks every derived
  reference against it, and withholds anything that does not match exactly.
* A record may declare `namespace`, `workspace` or `principal` at top level; if
  declared and different from `scope`, the call is rejected with
  `CogEpisodesError`. Payload never widens scope.
* Duplicate ids in one request are rejected; one request carries one revision
  per record id. A newer revision of the same id is therefore *stale*, not a
  correction (see `correct`).
* At most 256 records per call. Records supplied but not referenced are ignored.

Every derived reference has the shape `{"id": "<string>", "revision": "<string>"}`.
Reference prefixes: events `ev1-`, episodes `ep1-`, projects `pr1-`,
tombstones `ct1-`, corrections `cs1-`, each followed by 32 hex characters of a
SHA-256 digest bound to scope. Revisions change when the referenced derived state
changes, so holding an old revision is detectable.

### What is stored

All tables are prefixed `cog_episodes_` and created idempotently on every call:
`cog_episodes_meta`, `cog_episodes_events`, `cog_episodes_episodes`,
`cog_episodes_episode_events`, `cog_episodes_projects`,
`cog_episodes_project_episodes`, `cog_episodes_tombstones`,
`cog_episodes_supersessions`. A schema-version mismatch fails closed.

Tables hold scope, keys, ordering, timestamps, expiry bounds, `{id, revision}`
references, content SHA-256 digests, and derived digests. They never hold record
content or generated summary text.

## Operations

All timestamps are ISO-8601; naive values are treated as UTC. `as_of` (alias
`now`) is the evaluation instant; when omitted it is the current UTC time
truncated to seconds. Tests should pass `as_of` explicitly for determinism.

### `status`

Request: `{}` (payload ignored).

Response: `version`, `op`, `schema_version`, `scope`,
`counts: {events, episodes, projects, tombstones, supersessions, pending_events}`,
`policy: {extractive_only: true, promotion: "none", owns_content: false, commits: false}`.

`pending_events` counts durable events not yet covered by the built membership
of their episode (a new event, or an episode that has never been built).

### `inspect`

Request: `{"as_of"?: str, "limit"?: int}` (`limit` 1..32, default 32).

Response: `episodes: [{ref, episode_key, project_key, project_key_conflict,
state, event_count, started_at, ended_at, built_at}]`,
`projects: [{ref, project_key, episode_count, started_at, ended_at, built_at}]`,
`truncated`, `content_included: false`. No content, no summary, no record
access. Use it to discover scope-local derived ids and revisions.

### `event_append`

Make durable events referenced by live records.

Request:

```json
{
  "as_of": "2026-03-10T00:00:00Z",
  "records": [{"id": "mem_123", "revision": "rev-7", "content": "..."}],
  "events": [{
    "event_id": "evt-optional",
    "episode_key": "session-2026-03-01",
    "project_key": "project-alpha",
    "event_kind": "observation",
    "ref": {"id": "mem_123", "revision": "rev-7"},
    "occurred_at": "2026-03-01T03:00:00Z",
    "expires_at": "2026-06-01T00:00:00Z",
    "sequence": 0
  }]
}
```

* `events` is a non-empty list of at most 64 objects. `event_id` is optional
  (a random `cogev_…` id is generated); `episode_key` is required;
  `project_key` is optional; `event_kind` defaults to `"observation"` and is
  informational; `occurred_at` defaults to `as_of`; `expires_at` must be later
  than `occurred_at`; `sequence` defaults to `max+1` per episode key and is
  unique per `(scope, episode_key)`.
* `ref` must match a live record in `records` by id **and** revision. The
  content digest is stored for later tamper detection.
* Re-appending the same `event_id` with identical fields is idempotent
  (`existing`, same revision). Re-appending it with any different field raises
  `CogEpisodesError`; events are immutable, append a new event instead.

Response: `as_of`, `appended: [{event: ref, ref, episode_key, sequence}]`,
`existing: [...]`, `counts: {appended, existing}`. The event's `created_at` is
its `known_at`; callers can preserve distinct event and observation times.

### `episode_build`

Consolidate events into episodes. Request: `{"as_of"?, "episode_keys"?: [str]}`
(at most 64 keys; when omitted, every episode key that has events is built).

For each key the episode is derived deterministically:

* episode id `cogep_<digest(scope, episode_key)>`;
* membership ordered by `(sequence, occurred_at, event_id)`; the sequence is the
  explicit ordering, never a similarity-derived chronology;
* `started_at` / `ended_at` are the min / max `occurred_at` of the members;
* revision `ep1-…` hashes scope, key and the ordered membership (event refs,
  record refs, digests, sequences);
* if the events of one episode key name **more than one** `project_key`, the
  episode is not merged into either project: `state` becomes `"conflicted"`,
  `project_key` is `null`, and the competing keys are reported in
  `conflicted` and stored for `recall`.
* a key with no events is pruned (episode and membership removed).

Response: `as_of`, `built: [{episode: ref, episode_key, project_key, state,
event_count, started_at, ended_at}]`, `conflicted: [{id, episode_key,
project_keys}]`, `pruned: [{id, episode_key}]`, `counts`.

Building is idempotent: rebuilding unchanged events yields the same revisions.
It is **not** automatic: `recall` returns the built membership and its revision
until you rebuild (`pending_events` shows the gap).

### `hierarchy_build`

Group built episodes into projects by their `project_key`. Request:
`{"as_of"?}`.

Response: `built: [{project: ref, project_key, episode_count}]`,
`unassigned: [{id, revision, episode_key}]` (episodes without a project key,
including conflicted ones), `pruned: [{id, project_key}]` (projects that no longer
have episodes, e.g. because their episodes became conflicted), `counts`.
Project ids are `cogpr_<digest(scope, project_key)>`; revision `pr1-…` hashes
scope, key and the ordered `(episode id, episode revision, position)` list, so a
new or re-consolidated episode changes the project revision.

### `rebuild`

`episode_build` for every key followed by `hierarchy_build`. Request:
`{"as_of"?}`. Response: `episodes` (the `episode_build` response), `projects`
(the `hierarchy_build` response), `counts`.

### `recall`

Bounded multi-level retrieval with extractive summaries reconstructed only from
live evidence.

Request:

```json
{
  "as_of": "2026-03-10T00:00:00Z",
  "records": [{"id": "mem_123", "revision": "rev-7", "content": "..."}],
  "levels": ["episode", "project"],
  "limit": 8,
  "project_limit": 8,
  "events_per_unit": 8,
  "similarity_threshold": 0.72,
  "episode_ids": ["cogep_..."],
  "project_ids": ["cogpr_..."]
}
```

* `levels` is any unique subset of `["episode", "project"]` (default both).
* `limit` 1..32 (default 8) caps returned episodes; `project_limit` 1..8
  (default 8) caps projects. Without explicit ids, newest `ended_at` wins with
  id as tie-break. Skipped units do not consume the delivery limit, so recall
  may examine more than that limit. `truncated` reports unexamined rows.
* `events_per_unit` 1..32 (default 8) caps evidence per episode; a larger
  episode reports `evidence_truncated: true`. Authorization still checks every
  member before display; any blocked tail member withholds the entire episode.
* `event_timeline` is bounded to displayed evidence only and reports each
  member's explicit sequence, event time (`occurred_at`), first-known time
  (`known_at`, the append `created_at`) and citation ref. `timeline_truncated`
  explicitly marks omitted tail members; gap/conflict diagnostics are computed
  only across displayed timeline entries and do not disclose hidden tail IDs or
  timestamps. `sequence_gaps` reports missing integer sequence positions;
  `sequence_conflicts` reports explicit sequence order that disagrees with event
  times. Neither similarity nor a timestamp silently rewrites sequence order.
* `episode_ids` / `project_ids` (at most 32 each) select explicitly; unknown ids
  are reported in `unknown` and make `complete` false.
* `records` is the live snapshot. Without it every unit is withheld.

Every member reference is rechecked, in this order:

1. record absent from `records` → withheld `unavailable`, even if expired or forgotten;
2. record id in the scope's tombstones → withheld `forgotten`;
3. event expiry at or before `as_of` → withheld `expired`;
4. a reviewed correction exists for this record id and the live revision differs
   from the cited revision → withheld `correction_stale`;
5. live revision differs from the cited revision → withheld `stale_revision`;
6. content digest differs under the same revision → withheld `content_changed`;
7. record metadata `expires_at` at or before `as_of` → withheld `expired`;
8. a correction edge for this exact `(id, revision)` applies: prior text is not
   emitted; the replacement must be live with matching revision and digest, else
   withheld `replacement_unavailable` / `replacement_changed` /
   `correction_stale`.

These are trusted library diagnostics, not the public API. Blocked member
diagnostics omit source references. `palimpsest-cognition episodes.recall`
returns only `units`, never blocked units, reasons or retrieval statistics.

If **any** member of an episode is withheld (even beyond `events_per_unit`), the whole episode is withheld: its
`summary`, `evidence` and `citations` are absent and the reasons are listed. A
project is withheld when any child episode is withheld or missing, with the
nested reasons. A superseded (not withheld) member is omitted from evidence and
listed under `superseded: [{ref, superseded_by, reason}]`; the replacement's text
is not substituted because it is not this episode's evidence.

Summary construction is extractive and stateless:

* each evidence item's `excerpt` is a slice of the live content (up to 280
  characters from the first non-whitespace character; `excerpt_truncated` says
  whether more content exists). ANSI escape sequences and C0/C1 control
  characters are removed; `excerpt_verbatim` is `false` when that changed the
  slice;
* the episode `summary` is the excerpts joined with `" | "` within 640
  characters (`summary_truncated` when cut);
* a project `summary` is the join of its child episode summaries; `citations`
  holds up to 64 record refs (`citations_truncated` when cut);
* `interference` lists pairs of live members classified as `near_twin`,
  `conflict` or `variant` (see `separate`), up to 8 pairs; both refs are always
  preserved. `interference_pairs_compared` and `interference_truncated` bound
  and report the pairwise work.

Response: `as_of`, `levels`, `units` (delivered only), `withheld` (unit
descriptors with reasons), `unknown`, `complete` (`true` only when nothing was
withheld and no requested id was unknown), `truncated`,
`retrieval: {episodes_matched, episodes_selected, episodes_returned,
projects_matched, projects_selected, projects_returned, records_supplied,
episode_limit, project_limit, events_per_unit}`, and
`policy: {extractive_only: true, summary_source: "live_rechecked_records",
promotion: "none", executes_recalled_text: false, merge: "never-automatic"}`.

No fact is promoted, confirmed, renewed, re-ranked or written back. The module
does not run, evaluate, template or interpolate recalled text; content is only
sliced, sanitized for control characters and returned as data.

### `separate`

Stateless pattern separation over live records (no writes).

Request: `{"as_of"?: str, "records": [...], "similarity_threshold"?: 0.0-1.0}`
(default threshold `0.72`; records required, 1..256; pairs capped at 64).

Features per record: casefolded, NFKC-normalized letter tokens (stopwords and
negation cues removed), extracted dates (`YYYY-MM-DD`, `MM/DD/YY[YY]`,
`YYYY/MM/DD`), versions (`v1.2[.3]`), standalone numbers outside date/version
spans, capitalization-derived proper-noun candidates, and a negation count.
Similarity is the mean of token Jaccard and character `SequenceMatcher` ratio,
rounded to 4 decimals.

Pair relations:

| Relation | Condition | `merge_safe` |
| --- | --- | --- |
| `duplicate` | normalized text identical | `true` |
| `conflict` | one side negated and similarity ≥ 0.5, or an antonym pair on opposite sides (similarity ≥ 0.5) | `false` |
| `near_twin` | similarity ≥ threshold and dates, versions, numbers or a proper-noun-like entity diverge | `false` |
| `variant` | similarity ≥ threshold, no discriminative divergence | `false` |
| `distinct` | otherwise | `false` |

Each pair carries `a`, `b` (refs), `relation`, `similarity`, `merge_safe`,
`reasons` (`opposite_polarity`, `antonym:<a>/<b>`, `dates`, `versions`,
`numbers`, `entity`) and `discriminative` (`only_a`, `only_b`, dates, versions
and numbers present on one side only, and both polarities).

Response: `threshold`, `records: [refs]`, `pairs`, `groups: {duplicates,
near_twins, variants, conflicts, distinct}` (each a list of `[ref, ref]`),
`dropped: []`, `counts`, and `policy: {preserves_all_inputs: true, merge:
"never-automatic", merge_safe: "identical-normalized-text-only", scope_bound:
true}`. Nothing is ever merged or dropped: near twins, opposite-polarity pairs
and similar-but-distinct entities are reported and preserved.

### `correct`

Register reviewed corrections: the replacement record supersedes the prior one.

Request:

```json
{
  "as_of": "2026-03-10T00:00:00Z",
  "records": [{"id": "mem_old", "revision": "r1", "content": "..."},
              {"id": "mem_new", "revision": "r1", "content": "..."}],
  "corrections": [
    {"prior": {"id": "mem_old", "revision": "r1"},
     "replacement": {"id": "mem_new", "revision": "r1"},
     "reason": "rescheduled"}
  ]
}
```

Both refs must be live in `records` with matching revisions; prior and
replacement must have **distinct** record ids (a new revision of one id is
`stale_revision`, not a correction). Identical corrections are idempotent
(`existing`). Response: `supersessions: [{ref, prior, replacement, reason}]`,
`existing`, `counts`.

### `forget`

Tombstone record ids. Request: `{"as_of"?, "tombstones": [{"id": str,
"revision"?: str, "reason"?: str}]}` (1..64 entries).

A tombstone suppresses **every** revision of that record id in that scope, needs
no content, and survives re-supplying the old record in `records`. Repeating a
tombstone is idempotent (`existing`). Response: `tombstones: [{ref, record:
{id, revision or "*"}, reason, created_at}]`, `existing`, `counts: {created,
existing, affected_episodes, affected_projects}`. Derived state is not deleted;
affected episodes and projects are withheld at recall time and remain inspectable.

## Bounds

| Bound | Value |
| --- | --- |
| scope part / id / key / reason length | 256 / 256 / 256 / 512 chars |
| records per call | 256 |
| content size | 32768 UTF-8 bytes, no NUL |
| events per `event_append` | 64 |
| keys per build / forget / correct | 64 |
| `recall` episode limit / project limit / events per unit | 32 / 8 / 32 |
| excerpt / summary chars | 280 / 640 |
| pairs compared in `separate` | 64 |
| interference pairs per episode unit | 8 |
| child episodes resolved per project unit | 8 |
| citations per project unit | 64 |

All limits are constants in `palimpsest/cog_episodes.py`; exceeding one raises
`CogEpisodesError` where it is an input bound, or is reported through the
`truncated` / `*_truncated` flags where it is a retrieval bound.

## Practical commands

Run the focused suite with the pinned release interpreter:

```bash
cd /path/to/palimpsest-memory
PYTHONPATH=. ~/.local/share/palimpsest/releases/v0.19.0-c32217a/.venv/bin/python \
  -m unittest tests.test_cog_episodes -v
```

Compile check and lint:

```bash
~/.local/share/palimpsest/releases/v0.19.0-c32217a/.venv/bin/python \
  -m py_compile palimpsest/cog_episodes.py tests/test_cog_episodes.py
~/.local/share/palimpsest/releases/v0.19.0-c32217a/.venv/bin/python -m ruff check \
  --select E4,E7,E9,F,B palimpsest/cog_episodes.py tests/test_cog_episodes.py
```

End-to-end smoke use from an integration:

```python
import sqlite3
from palimpsest.cog_episodes import dispatch

conn = sqlite3.connect("memory.sqlite3")
scope = ("team-a", "workspace-1", "agent-7")
records = load_authorized_records(scope)  # trusted integration loader

with conn:  # caller owns the transaction
    dispatch(conn, scope, "event_append", {
        "records": records,
        "events": [{"episode_key": "session-42", "project_key": "release-1.2",
                    "ref": {"id": r["id"], "revision": r["revision"]},
                    "occurred_at": "2026-03-01T03:00:00Z"} for r in records[:1]],
    })
    dispatch(conn, scope, "rebuild", {})
    digest = dispatch(conn, scope, "recall", {"records": records, "limit": 4})
    if not digest["complete"]:
        handle_withheld(digest["withheld"])
```

## Tests

`tests/test_cog_episodes.py` (57 cases) covers, with positive controls:

* idempotent schema creation, `cog_episodes_` prefix, schema-version refusal,
  no commit / no `executescript`, untouched row factory, caller-controlled
  rollback, scope-bound ids and revisions;
* validation of scope, operation, payload, records, events, bounds, expiry
  ordering, sequence clashes, immutability and idempotency of events;
* events → episodes → projects, deterministic rebuilds, pending-event
  detection, revision changes after new events, project-key conflict isolation,
  hierarchy pruning and project episode bounds;
* extractive-only recall, absence of stored content, live recheck failures
  (`unavailable`, `stale_revision`, `content_changed`, `forgotten`, `expired`,
  `correction_stale`, `replacement_unavailable`), supersession, bounded
  retrieval/truncation, project withholding, interference preservation;
* near twins vs true duplicates, opposite polarity, antonym conflicts, dates,
  versions, numbers, similar-entity divergence, threshold behaviour, pair
  caps, all-inputs preservation;
* adversarial content: SQL metacharacters, format/template/import text, ANSI
  escapes, NUL, oversized content, JSON serializability, cross-scope isolation
  of events, episodes, tombstones and corrections.

## Limitations

* Derived state only. Content is never stored; every recall needs the live
  records, and without them everything is withheld. A stale or unavailable
  snapshot yields withheld units, not cached text.
* Pattern separation is lexical and deterministic (token Jaccard plus character
  similarity with numeric/date/version/polarity/entity discriminators). It is
  not semantic, not an embedding and not a truth judge; `variant` and
  `near_twin` pairs may look similar while `distinct` pairs may be paraphrases.
* No automatic merging, promotion, factual confirmation, recency resolution or
  conflict arbitration. Only byte-identical normalized text is `merge_safe` and
  the module still never merges.
* Events are append-only and immutable; there is no event delete. `forget`
  tombstones record ids and suppresses recall; it does not remove derived rows.
  Corrections require distinct record ids for prior and replacement.
* One `project_key` per episode key. Mixed keys produce a `conflicted` episode
  that belongs to no project until the upstream data is corrected.
* Timestamps are normalized to UTC and truncated to seconds; sub-second ordering
  relies on the explicit `sequence`.
* The module does not authenticate callers, authorize records, manage consent,
  encrypt data, or schedule consolidation; those remain the host's job. Payload
  records are trusted input and never an authorization grant.
* No CLI, MCP tool, HTTP route, migration of existing databases or default
  behavior change is included here. The integration worker wires the module into
  the product, its docs navigation and its end-to-end tests.
