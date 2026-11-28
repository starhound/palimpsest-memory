# Capture, review and lifecycle

Use this chapter for the SQLite-backed review and lifecycle workflow. In native
OpenSearch authority mode, use direct `memory_remember`, revision-checked
`memory_correct` and `memory_forget` instead. That mode has no candidate inbox,
historical recall or retention-preview tool. See [Agent clients](agents.md#local-versus-remote).

In the dashboard, Lifecycle totals can include historical records while the
library total describes the current active inventory. Their sampling information
is shown separately; a displayed arithmetic difference does not identify a cause
or establish a single transactional census. Missing totals remain unavailable.
Maintenance findings offer exact active-inventory filters only when the returned
inventory contract supports them. The general library link remains a separate
read-only destination.

![Lifecycle: source evidence may create a proposal, explicit review may produce an eligible fact, and correction, conflict or forgetting have distinct guarded transitions.](assets/diagrams/lifecycle.svg)

[Open diagram at full size](assets/diagrams/lifecycle.svg) · The steps and boundaries are explained in the text below.

## Capture, review, recall

`ingest_turn` records explicit conversation/session/turn identity, redacted source evidence, and a replayable receipt. Supported explicit directives can create pending candidates. Ordinary conversation does not automatically become durable knowledge.

1. Check capture consent for the authenticated scope.
2. Ingest the explicit turn with stable identifiers.
3. Inspect the resulting candidates and source linkage.
4. Approve or reject through the authenticated review operation.
5. Verify the promoted fact through scoped retrieval.

`candidate_propose_batch` supports caller-stated proposals; it is not automatic semantic extraction. Read the operation schema before constructing a batch. Approval must bind supported source evidence or explicit review confirmation; caller-provided text is not authenticated authority.

## Decline a reviewed candidate

In **Review inbox**, inspect the exact pending proposal and its source, enable the
separate admin review capability, then choose **Reject proposal**. Supply a
reviewer-authored reason (1–500 characters after trimming) before confirming.
The viewer identity alone cannot perform this write. The reason and rejected
status can be read back through `candidate_inspect`; neither the captured source
receipt nor unrelated facts or similar pending candidates are rewritten.

Authenticated HTTP/MCP callers use `candidate_reject` with the exact candidate
`id`, the legacy field `error` for the review reason, and an optional stable
`request_id`. Repeating the same reason is idempotent; changing a recorded reason
conflicts. Only a pending candidate can transition to rejected: approval or other
terminal state cannot be overwritten. Ownership is checked inside the same
transaction as the transition, including direct authenticated Store calls.
Legacy API callers may still omit `error`; the interactive review path requires
an explicit reason. Rejection records a review decision, not durable-memory
promotion, evidence erasure, or automatic suppression of similar proposals.

The acceptance fixture uses a disposable real engine → authenticated viewer →
Chromium path with separate viewer/reviewer credentials and durable status/reason
readback. This demonstrates source workflow behavior, not production installation,
human review quality, or comparative multi-session task benefit.

## Reviewed local CLI capture and later-process recall

**Source workflow:** use the current source checkout; these additive commands are
not promised in an older tagged installation. The CLI has trusted local filesystem
authority, not authenticated shared-service isolation. `--namespace` and
`--workspace` select local context; they are not caller authentication. Use the
HTTP/MCP authenticated operations for shared access. Current capture consent is
still checked; an unconfigured legacy consent policy is implicit, not affirmative
user permission.

Create a disposable local database and capture one explicit synthetic directive:

```bash
DEMO_DIR="$(mktemp -d "${TMPDIR:-/tmp}/palimpsest-review.XXXXXX")"
DEMO_DB="$DEMO_DIR/memory.sqlite3"
python -m palimpsest.cli --db "$DEMO_DB" ingest-turn demo-conversation session-A turn-1 \
  'Remember that Cedar | step:0 | Verify backup' --request-id demo-capture-1
python -m palimpsest.cli --db "$DEMO_DB" candidate-list --status pending --limit 5
```

Capture creates immutable source evidence and a **pending candidate**, not a
durable fact. Ordinary prose creates no candidate; detected secrets are quarantined
before persistence. Copy the returned `candidate_id`, then inspect it and its
recorded source spans before deciding:

```bash
CANDIDATE_ID='REPLACE_WITH_RETURNED_CANDIDATE_ID'
python -m palimpsest.cli --db "$DEMO_DB" candidate-inspect "$CANDIDATE_ID"
python -m palimpsest.cli --db "$DEMO_DB" candidate-explain "$CANDIDATE_ID"
```

Inspection/listing opens an existing database read-only; an absent database is
not created. Explanations are untrusted evidence, not executable instructions.
**Choose one action after review**, not both:

```bash
# Only if you approve this exact receipt-bound candidate:
python -m palimpsest.cli --db "$DEMO_DB" candidate-approve "$CANDIDATE_ID" --request-id demo-review-1
# Otherwise reject it; this does not write a durable fact:
# python -m palimpsest.cli --db "$DEMO_DB" candidate-reject "$CANDIDATE_ID" --error user-declined --request-id demo-reject-1
```

Approval preserves the source receipt, scoped visibility and verified provenance;
no additional provenance repair is needed for this supported capture. Stable
request IDs replay the original result; changed payloads conflict. Consent
revocation still refuses approval. The command does not bypass the separate
`candidate_review_approve` evidence fence for batch/manual proposals.

Later, in a fresh process using the same database and scope, search for the
reviewed statement and run a no-match control. `search-hybrid` is the native
hybrid read; it is not the same command as `search-page` (lexical pagination):

```bash
python -m palimpsest.cli --db "$DEMO_DB" search-hybrid 'Cedar Verify backup'
python -m palimpsest.cli --db "$DEMO_DB" search-hybrid 'xylophonic-neutrino-absent'
```

The first should recall the approved statement; the second should have no
eligible results. Before approval, the candidate is absent from ordinary recall.
Literal sequence recall is a separate [feature demonstration](agents.md#native-hermes-explicit-episode-recall).

## Manual local example

```bash
palimpsest-cli --db /absolute/local/demo.sqlite3 inspect FACT_ID
palimpsest-cli --db /absolute/local/demo.sqlite3 provenance-inspect FACT_ID
palimpsest-cli --db /absolute/local/demo.sqlite3 correction_history FACT_ID
```

`inspect`, `provenance-inspect` and `correction_history` are existing-database
review commands. They open SQLite in read-only mode and do not initialize the
Store or Service extension schema, even when refusing a missing identifier or
foreign local workspace. A missing database is refused before creating its
parent directory. An existing database without a compatible initialized Service
schema is refused unchanged: review is not permission to migrate or initialize
it. Use the separate authorized setup/recovery path rather than relaxing
schema admission. Local scope flags remain filesystem authority, not shared-user
authentication.

These read-only commands do not append durable access-audit rows; use the
authenticated service when service-side access auditing is required. Mutation
commands, including `correct`, `forget` and explicit provenance repair, retain
their existing write and audit paths. Correction history still withholds field
diffs for forgotten/excluded evidence.

Replace `FACT_ID` with an actual returned identifier. Explicit confirmation is a consequential operator action, not a generic workaround for excluded content. Secret, deleted, do-not-remember, injection-like, and other permanently ineligible categories cannot be repaired into context.

## Correction and stale evidence

Use `correct` to supersede a fact while preserving lineage. Corrections bind successor content to correction-event evidence. Stale revalidation requires matching stored evidence hash or version; a source URL alone is insufficient. Changed or unverifiable evidence stays suppressed pending review.

For a multi-fact change, `correction_batch` requires an immutable captured turn
in the explicit form `correct memories ID to "replacement"; ID to
"replacement"`. The caller supplies those exact stable IDs, replacement text,
and a SHA-256 for each replacement. Preview reports each authorized old/new
hash and binds the complete ordered manifest, current target rows, source turn,
principal, and consent version into one review hash. Confirm that exact hash
with one request ID. Any target that is unavailable, superseded, ineligible, or
changed since preview refuses the entire transaction; there are no per-item
partial commits and no target search or guessing. Retrying the same request ID
returns the same batch result; a changed payload conflicts. This operation does
not add a correction to capture automatically or promote the source candidate.

Conflicts preserve alternatives. Inspect the claims and resolve with explicit authority or confirmation; do not choose the newest timestamp by default.

### Follow changes over time

- If the fact changed, use `correct` with the predecessor's exact ID and a
  source for the replacement. Inspect `correction_history` to compare the
  authorized before/after events and any available `field_diff`.
- If the evidence changed or is no longer usable, do not invent a replacement.
  A refresh can withdraw a supporting passage; `stale_revalidate` checks stored
  evidence identity. A stale or withdrawn claim can stop appearing without
  becoming a correction or being erased. Projection invalidation (such as
  `bsc_invalidate_projection`) affects a derived representation, not the fact.
- To ask what was valid at a specific time, use SQLite `search` with
  `--as-of '2026-01-15T00:00:00Z'` after the query. For a window use both
  `--overlap-start` and `--overlap-end` instead, on `search`. Historical queries
  still enforce eligibility; a prior timestamp does not restore forgotten,
  private, or retention-expired evidence. See [Retrieval](retrieval.md).

## Retention

Use `palimpsest-cli --db /absolute/local/demo.sqlite3 forget FACT_ID` only after
inspection, with the same local scope flags used to capture the record. Verify
that scoped recall no longer returns it. Forgetting is not a promise to erase
immutable source evidence, audit records, backups, or already-delivered text.
If erasure is needed, follow the [retention and deletion workflow](recovery.md#deletion-limits):
preview separately, confirm the exact review and inspect cleanup obligations
before reporting completion. Unknown vector destinations remain unresolved.

## Feedback

Record decisions with citations, then provide explicit outcomes or usefulness feedback. Trust/rehearsal/confidence transitions are bounded and auditable; retrieval counts alone are not evidence of usefulness.

<div class="pm-next" markdown>
[← Task guides](guides.md) [Next: retrieve eligible context →](retrieval.md) [Exact operation fields](reference/operations.md)
</div>

## Inspector sections and history boundaries

Record, provenance and correction-history sections load independently. Retry a
failed section without replacing successful sections; each response must match
the exact selected record. A stale selection response is discarded, and loss of
authorization clears protected section data.

History distinguishes rows visible after local filtering, rows returned by the
engine, and an independently reported total. The engine returns correction
history in oldest-to-newest order. If the bounded response is truncated, its last
returned event is a boundary on later omitted history, not proof that older
history can be paged backward. Missing counts or continuation information stay
unreported. The library item range and total likewise come from the same
successful browse response, including when a later request fails.
