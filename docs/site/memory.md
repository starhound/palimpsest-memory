# Capture, review and lifecycle

This is the write/review companion to [retrieval](retrieval.md). Start with the states, then use the concrete workflow below.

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

Later, in a fresh process using the same explicit database and local scope:

```bash
python -m palimpsest.cli --db "$DEMO_DB" bsc-sequence-recall Cedar
python -m palimpsest.cli --db "$DEMO_DB" bsc-sequence-recall Unknown
```

The first returns the reviewed position/value and original source citation; the
second abstains. Before approval, both return no eligible steps. These literal
steps are bounded and never certify an entire episode as complete. Forgetting the
returned memory ID suppresses later recall; retained source/audit evidence is not
physically erased by forgetting.

Run the entire **synthetic fixture-only** capture/review/resume artifact preflight
with `PYTHONPATH=. python scripts/benchmark_reviewed_cli.py`. It creates only a
new temporary database, independently checks the two fixture statements before
fixture approval, starts fresh CLI processes, writes/reads task JSON, verifies
citations and forget suppression, and compares a capable literal-file tool and a
lossless summary. All three arms can tie; this is not an actual model-session
study, semantic gain, relay timing or demonstrated superiority over good tools.

## Manual local example

```bash
palimpsest-cli --db /absolute/local/demo.sqlite3 inspect FACT_ID
palimpsest-cli --db /absolute/local/demo.sqlite3 provenance-inspect FACT_ID
palimpsest-cli --db /absolute/local/demo.sqlite3 provenance-repair FACT_ID   --user-confirmed --request-id confirmation-1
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

```bash
palimpsest-cli --db /absolute/local/demo.sqlite3 correction_history FACT_ID
PYTHONPATH=. python -m unittest tests.test_cli_review_read_only -v
```

These read-only commands do not append durable access-audit rows; use the
authenticated service when service-side access auditing is required. Mutation
commands, including `correct`, `forget` and explicit provenance repair, retain
their existing write and audit paths. Correction history still withholds field
diffs for forgotten/excluded evidence. The versioned synthetic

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

Conflicts preserve alternatives. Inspect the claims and resolve with explicit authority or confirmation; do not choose the newest timestamp by default. Historical/as-of and overlap filters are operation-specific.

## Retention

Forgetting suppresses ordinary recall. It is not a promise to erase immutable source evidence, audit records, backups, or already-delivered text. Retention execution is preview/hash/confirmation gated; inspect receipts and cleanup obligations before reporting completion. Unknown vector destinations must remain unresolved rather than certified deleted.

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
