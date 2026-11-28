# Work with records and source evidence

The workspace brings stored memory, connected evidence, review, and retrieval
into one application. These are related states with separate permissions and
operations. An account can be connected before any content is selected, and an
indexed document can be searched before anyone saves a memory from it.

These steps apply to the full SQLite-backed workspace with the corresponding
capabilities. In the [OpenSearch authority viewer](local-ui.md), use Library,
Search and record inspection for current memory; do not expect the Review
inbox, source mutations, historical aggregates or full Atlas data to work just
because the shell renders a destination.

## Choose the right view

| View | What it describes | What it does not establish |
| --- | --- | --- |
| Overview | Last successful scoped inventory snapshot | A live ingestion rate or a historical growth curve |
| Library | Active stored records matching collection filters | Which records a recall query can retrieve |
| Search | Engine-ranked eligible evidence for the submitted query | The total number of stored records |
| Brain map | The current authorized sphere snapshot and chosen overlays | Complete coverage when pages or representation codes are missing |
| Integrations | Authorized accounts, attached sources, indexed passages, and proposals | That connecting an account has indexed its contents |
| Review inbox | Pending decisions and returned decision receipts | That a proposal is correct because it exists |
| Lifecycle | Snapshot counts and available lifecycle classifications | Independent truth verification or a reason to delete records |
| System | Runtime identity and separately checked capabilities | That configured optional code is an active service |

Use Quick find to navigate. The platform shortcut appears where supported.
Browser history restores a whole view; private record, query, draft, and citation
context is held in the current application session rather than encoded in the
ordinary workspace route. Signing out or losing authorization clears private
session context. A provider sign-in attempt has a separate short-lived opaque
resume handle; it contains no provider grant or document selection.

## Inspect a stored record, then explore its relationships

1. Open a Library or Search result with **Inspect record**. Copy its exact ID,
   statement, or available citation independently. Missing source fields and
   times are labelled rather than inferred from a filename or browser clock.
2. Use the inspector's previous/next controls within the returned result set.
   They do not navigate records outside that set or alter its ranking.
3. Choose the sphere action to select that exact memory ID in the authorized
   snapshot. A missing ID gets a missing-in-snapshot result; a similar statement
   is never substituted.
4. Inspect its stored connections, BSC neighbors, and current filters. Use
   **Return to inspected record** to recover the original inspection context.

The Library offers applied filter chips, page sizes, a two-record read-only
comparison, and full statements for long records. A lifecycle drilldown applies
an exact collection facet only when the engine reports the matching contract
and complete counts. Historical or unsupported aggregates instead open a clearly
labelled general Library. The origin count, filtered count, and current page
size have different meanings.

## Read the sphere

The default is **BSC memory space**. Native 8192-bit representations are projected
into the orbitable sphere. The display is an inspection aid; its coordinates are
not SQLite row locations or literal physical memory addresses. Read the
reported placement method and missing-code status before interpreting distance.
Exact pair or nearest-neighbor comparisons use the available engine codes;
visual proximity alone does not establish a stored relationship.

Open **Memory space** on desktop or **Atlas** on mobile. If a representation
or overlay is unavailable, keep inspecting the cited record rather than drawing
conclusions from a missing point or edge.

Stored connections and live recall activity can overlay this same sphere.
Stored edges describe returned relationships; moving signals describe observed
recall activity. Neither a pulse nor a spatial neighbor creates a connection or
approves a memory. Relation filters apply to the displayed edges and connection
list together. Scope, direction, bounded neighborhood depth, camera presets, and
active filter chips help reduce density. Missing or partial census data stays
unknown rather than becoming a zero.

Selection history contains bounded IDs for this session. Clearing a selection
also clears its dependent isolated-neighborhood filter; independent overlays,
filters, and the camera remain available. Mobile Map and Details controls expose
the same selected identity. See [the graph guide](brain-map.md) for projection
and graph limits and [activity receipts](graph-activity.md) for live signals.

## Connect documents and repositories

Follow [provider connection setup](source-connections.md). Google Drive and
OneDrive use the existing rclone client through the browser-computer pairing
helper by default. Users consent with the provider; they do not register an app
or paste provider credentials into the dashboard. GitHub and GitLab also report
their available browser/device authorization methods and requested permissions.
Provider consent remains separate from engine SSO administration.

After sign-in, review the returned account identity and requested access. Browse
only server-issued selections. Cloud-folder breadcrumbs use opaque IDs; names
are labels, not paths submitted as authority. Review selected scope, access, and
available eligibility metadata before indexing. A folder preview can be partial
and unknown file sizes remain unknown. A repository review reports available
host, owner, repository, ref, and revision metadata. If the reviewed ref changes,
re-browse and explicitly review its replacement.

Local uploads use a per-file queue. Review names and workspace sharing before
submission. Each file becomes a separate source; a batch is not atomic. A failed
file can be retried without repeating successful uploads. Unsupported formats,
unknown sizes, and limits have distinct recovery guidance.

## Review source settings

Open an indexed source and choose **Access** or **Indexing policy**. Access
controls the source gate; existing document permissions and reviewed-memory
visibility remain separate. The policy tab narrows the content eligible within
the selected provider account, folder, repository and ref. It cannot switch
those identities. Unsupported capabilities remain read-only.

Edit included path prefixes or exclusion patterns, then choose **Preview policy
change**. Review the current and proposed policy, readable indexed-document
counts and withdrawal samples, and the existing refresh schedule. Preview reads
the stored index and does not enumerate provider content, so additions may be
unknown. Confirm the exact review to save; if the source changed meanwhile,
reload and review again. Leaving with edits requires an explicit Stay or Discard.

Narrowing withdraws excluded evidence from active retrieval while preserving
reviewed memories. A broader or incomparable policy requires a full selected-source
listing at the next manual or already-authorized scheduled refresh. Unchanged
chunks and embeddings are reused. Preview and save do not start a provider fetch,
change the schedule, approve memories, or relax parser/security limits.

## Refresh, inspect citations, and form memories

Indexing progress reports only known request or engine state. Elapsed time is
not a completion percentage. A lost response does not prove completion. Check
the source before retrying; attachment and initial refresh have separate outcomes.

A failed document parse preserves the previous committed index and provider
cursor. Its receipt identifies a sanitized failure stage and available item
identity. Retry is explicit and covers the source, rather than pretending a
per-document job exists. Successful Git refreshes report available changed
paths, document changes, and chunk/embedding work separately. Unchanged content
can reuse its representations; refresh does not require re-embedding the corpus.
Provider modification, check, and successful-index times are separate fields.

Search authorized source passages, then open a citation. The link binds the
source, document, chunk, indexed revision UUID, and content hash. Those opaque
identities are read intents, checked again by the engine under current access;
they are not grants. A withdrawn passage, superseded revision, or invalid link
has an unavailable state. A raw provider delta cursor is not a citation ID.
Adjacent passages supply current document context and are not represented as
additional exact matches.

Only then choose **Propose memory for review** where authorized. Review the
proposed statement against the exact evidence and confirm the decision in the
Review inbox. Indexing, viewing a citation, checklist completion, and account
reconnection never approve memories automatically. Source access and revision
changes can invalidate a previously visible proposal.

## Recover without guessing

- A transient read failure can retain a successful result as explicitly stale;
  the displayed query and snapshot time continue to identify its origin.
- An authorization refusal withdraws protected results and diagnostic previews.
  Restore access, explicitly reload, then inspect again; writes are not replayed.
- A successful empty response describes only its stated scope. An unavailable
  capability or unreported count is not an empty corpus.
- Settings apply changed, validated numeric values with an expected version and
  readback. Review the draft before leaving, and use reset to restore the loaded
  values. Operator-only configuration remains separately described.
- Diagnostic JSON has an exact allowlisted preview and a separate download
  confirmation. It excludes document contents, account identities, credentials,
  provider tokens, paths, and raw errors. Losing access invalidates the preview.

These workflows explain behavior, not proof that a particular live account has
connected. Release checks use disposable accounts and document fixtures unless
actual provider consent and indexing are explicitly reported separately.
