# Connected sources and document knowledge

Palimpsest can index selected documents and repository files, retrieve cited
passages, and turn reviewed statements into durable memories. Source passages
remain evidence records until someone approves an exact proposal. Indexing a
file does not automatically make its contents trusted memories.

Use this workflow on the full SQLite-backed service. Native OpenSearch memory
authority does not expose connector, passage-search or proposal operations.
For symbols and static call evidence rather than text passages, use the
separate [Code intelligence](coding.md) index.

## Connect and index

Open **Integrations**. Engine sign-in, including existing SSO, controls access
to the dashboard. Connecting a provider is a separate authorization step that
grants the engine access to that provider's selected data.

Mutations use the separately provisioned dashboard management session. Sources
and provider credentials belong to the authenticated engine principal. The
configured SSO admin roles/groups can enable this management capability;
provider consent remains a separate step. The
dashboard's configured principal is its account boundary; SSO sign-in does not
silently create a provider account or grant another engine identity access.
Sources default to owner-only access. To share one, select the workspace-sharing
checkbox and confirm the displayed workspace name. An approved memory is also
private by default; choosing workspace visibility still requires its supporting
source evidence to be accessible to the requesting agent.

| Source | Authorization and selection |
| --- | --- |
| GitHub | Browser/device consent through the engine's installed `gh` CLI, then repository and branch selection. The UI displays the actual requested permissions. |
| GitLab | Sign in through the server's isolated glab device flow, review its broad `api` and `write_repository` consent scopes, then choose a project and branch. Palimpsest's GitLab API calls remain read-only. |
| Google Drive | The installed rclone browser helper opens provider consent on your computer and returns an authorized profile to the engine. Select approved files or folders afterward. |
| OneDrive | The installed rclone browser helper opens Microsoft consent on your computer, then lets you select approved files or folders. |
| Local documents | Choose files, preview extraction, then explicitly index. Sources are private by default; workspace sharing requires confirmation. The dashboard accepts files up to 700,000 bytes each. |
| Local Git | An operator-approved repository alias and tracked ref. Browser requests cannot supply filesystem paths. |

Provider logos are bundled with the application. The browser never receives
provider access tokens or vault references. GitHub's CLI OAuth `repo` scope
includes write permission even though indexing uses read operations; a configured
GitHub App can provide narrower repository read access. See the
[source connection guide](source-connections.md) for operator setup,
permission scopes and configuration locations.

For Drive and OneDrive, run the one-time helper command shown by the dashboard
on the computer with your browser and rclone installed. The helper uses rclone's
existing provider client; individual users do not register an application.
An operator can alternatively provision an approved profile or OAuth client.
Only authorization methods actually reported by the engine are offered.

Text, Markdown, CSV, JSON, HTML and DOCX can be parsed locally. PDF extraction
requires the `documents` Python extra, included in `all` and the default engine
image. PDF parsing has process, memory and time bounds. Scanned PDFs need an
external OCR step; the engine does not invent text for images or unsupported
files. Parser and byte-limit failures leave the prior published revision intact.

### Preview a local upload

In the upload queue, choose **Preview extraction** for each file before
**Index previewed files**. In an existing source's upload flow, the action is
**Review and index document** or **Review new revision**. The preview shows
up to 2,000 extracted characters, the extractor's reported character count, and
whether the preview was truncated. Page counts appear only when reported; an
unreported count is not zero. Empty, unavailable, refused and stale previews
cannot be indexed through this flow.

Previewing publishes no source revision, calls no embedding provider and saves
no memory. Indexing is a separate action bound to the source generation; a
changed source requires a fresh preview. Each file in a multi-file upload has
its own preview and outcome. Signing out stops further batch submissions.
Review and approve a proposal separately to form a durable memory.

## Inspect the indexed inventory

The source document list filters names and paths within its returned rows. It
does not search passage contents or fetch another provider page. The visible
count, returned count and response truncation are separate: no local match is
not proof that an unreturned document does not exist. Clear restores the returned
rows. Status choices use reported engine values; the current document endpoint
lists active documents only, so it cannot discover withdrawn revisions. Missing
status metadata stays unreported.

Group the returned rows by parent path or sort by name, revision or reported
state. Missing values appear explicitly and sort after reported values. These
controls organize the retained authorized response and do not trigger indexing.

A source's refresh history loads independently from its details. It records
actual completed, partial and failed refresh outcomes with bounded content-free
metrics and safe failure codes. Whole-source content metrics are returned only
to the exact source owner. Other source-authorized readers receive no content
metrics, even when their role is workspace administrator; missing metrics are
not zero and do not reveal whether any hidden document exists. A healthy
incremental Git update can complete
without enumerating every unchanged document. An unreported provider revision
stays unavailable rather than substituting a cloud delta cursor.

The engine retains at most the most recent 50 outcomes per source and returns a
window of up to 20; retained totals are not lifetime run counts. Runs before
history recording began and the count of dropped older outcomes are unavailable.
Retrying the history read does not start a refresh. Explicitly choose the source
refresh action to attempt indexing again. Access refusal withdraws the protected
history and source details.

## Retrieval and citations

For source-backed RAG, retrieve passages with the same authorized scope that
will use the answer. Cite the exact indexed passage, not an inventory listing
or a provider grant. If the passage is no longer available, reload or refresh
the source as authorized and use a newly verified citation; do not silently
reuse obsolete text.

Search source evidence in Integrations. Each result identifies the document,
indexed engine revision ID, passage and content hash. The engine revision ID is
an immutable identifier for the indexed revision; a provider revision or delta
cursor is not used as a citation identifier. Retrieval filters current
source/document access before selecting candidates. Lexical matching and native holographic/BSC
signals work without a model API. A BSC budget or availability refusal retains
lexical retrieval and reports its actual scoring status.

Choose **Open exact indexed passage** to fetch the source document under the
current authorization and verify the exact source, document, chunk, revision
UUID and chunk digest. The reader focuses and marks that returned passage, with
adjacent chunks from the same response as context. If the revision changed,
the document was withdrawn, or access was refused, the requested passage is
unavailable; Palimpsest does not search for similar text or substitute a newer
revision. Parser-reported page or line coordinates are shown only when the
parser supplied them. Copy passage copies the selected passage text; Copy
citation copies its human-readable source/document reference and a same-engine
link containing only the exact opaque IDs, engine revision ID and content
digest. The link grants no access and is rechecked when opened.

Completed no-match searches, never-indexed sources, indexing in progress,
inactive documents, unavailable sources, authorization refusals and temporary
search failures have separate status messages. A temporary failure can retain
the last successful result list, explicitly labeled with its original query;
an authorization refusal withdraws those passages from the current view.

Authenticated MCP clients can discover `memory_source_search`,
`memory_source_document`, `memory_source_documents`, `memory_source_list` and
`memory_source_graph`. These preserve the engine credential's identity and
scope. For example, call `memory_source_search` with tool arguments
`{"query":"backup procedure","limit":5}`. To inspect a returned document,
use `memory_source_document` with its exact `document_id` and check the cited
revision and hash against the returned passage. Principal-less stdio calls
cannot claim ownership of connected accounts.
The [HTTP contract reference](reference/operations.md) describes the canonical operations;
normalized connector ingestion is an internal interface rather than a public
way to assert cloud provenance.

### Source access settings

For an attached provider source, Integrations can preview and update the
source-level grant between the current owner and the current workspace. The
change is bound to the source generation returned by the engine; a stale
generation is refused. The reported active-document count is scoped to that
source and owner, and does not mean every listed document becomes visible to
workspace readers. Each document also has its own access grant. Widening a
source grant does not widen older document grants; use the separate Refresh
action to ask the connector to reconcile them. The access change does not start
a refresh, alter independently reviewed memory visibility, or change provider
OAuth scope.

The UI displays the attached selection label reported by the backend. Replacing
the provider account, folder, repository or ref remains read-only. For sources
that report policy-edit capability, the separate **Indexing policy** tab can
review included path prefixes and exclusion patterns within that selection.
Preview reports stored-index impact and the existing refresh schedule; explicit
confirmation applies a generation-bound review without starting a fetch. See
[Review source settings](workspace-workflows.md#review-source-settings) for the
complete workflow. The access preview makes no claim
about excluded or unenumerated provider content.

## Review before remembering

Choose an exact retrieved passage and propose the statement to remember. Open
the Review inbox, compare the statement with its revision-bound citations, and
approve or reject it. Approval checks the exact evidence hash, current revisions
and access again inside the publication transaction. Pending and rejected
proposals stay out of ordinary memory retrieval.

Approved source memories carry recorded support links. If that support changes,
the older memory stops contributing to current retrieval; authorized history
remains retained. Disconnecting a source withdraws its data and derived memory
access without silently deleting the historical rows. Reconnection requires
valid provider authorization rather than reusing a displayed success message.

A confirmed account disconnect clears its current selection before refreshing
the account list. The completed outcome remains visible after that readback; an
intentional disconnect is not relabelled as an unexpected loss of authorization.

The Review inbox also shows authorized, unresolved support-change candidates
for approved source memories. Each notice binds the prior revision and support
hashes to the newly published revision or a withdrawn state. Notices are
recomputed from committed source and memory state, so repeated reads show the
same identifier and a failed or incomplete refresh does not create a notice.
Only authorized source and memory metadata is shown; source passages and memory
statements are not copied into the notice. A notice is review-only: it does not
rewrite, reject, or delete the memory, send a message, or retry provider work.
Source access and memory visibility are checked again whenever the inbox loads.

## Freshness and Git changes

For a connected source with a refresh schedule, the default interval is 120
seconds. Scheduling needs a writable service and an authorized active job;
it is not a promise that every source refreshes on that cadence. An operator
can configure the interval or disable recurring refresh. Use **Refresh** to
request an explicit check when authorized. Compare the last successful index
commit with the latest attempt and indexed revision before trusting a citation.
A published revision is a snapshot, not proof no newer provider revision exists.

Repository refresh pins the selected ref to an immutable commit. It diffs that
commit against the indexed commit, reads changed blobs and records deletions and
renames. Unchanged inputs and compatible chunk/vector cache entries are reused;
a new commit does not request embeddings for the whole corpus. Cache identity
includes content, parser/chunker versions, model/dimension and access scope.
Missing bases and truncated provider responses require explicit reconciliation.

Refreshes use shared SQLite leases and generation checks, including when HTTP
and MCP workers share a database. A superseded job cannot publish its cursor or
source generation. Revoked job credentials stop scheduled work. Provider access
loss is distinct from a temporary network failure and must not produce a fresh
or successful status.

## The sphere

The default map remains an orbitable 3D sphere. Stable hues distinguish points;
depth translucency, bounded soft auras and selected-neighbor emphasis make
interior connections easier to follow. Appearance controls can change those
presentation choices without changing the data.

Repository diamonds and document squares join memory points through recorded
containment and reviewed support links. Keyboard selectors offer the same
inspection paths. The Integrations source graph names exact authorized source
and document IDs and displays engine revision IDs. Opening a graph document
reads that exact ID and revision. **Back to source graph** restores the exact
selected node only while that same node remains in the current graph response;
a missing or changed point is reported without selecting a similarly named
document. “Contains” and “supports” are recorded relationships, not semantic
similarity, proposals or an inferred traversal. Disconnected source metadata can remain visible as faded
history, while its document contents and derived evidence are withdrawn.
Colors, auras and spatial proximity do not assert truth or an inferred reasoning
path. Activity pulses still require actual returned-citation receipts.

## Operations

Source support tables add a compatibility barrier: older engine binaries must
refuse the database once this feature is initialized. Roll out HTTP and MCP
readers together, and keep a verified backup for restoring a pre-feature release.
Back up the separately protected account configuration and credential vault as
well as SQLite; a database backup does not contain provider tokens. See
[deployment operations](operations.md) and the [operation catalog](reference/operations.md).

### Review document identity and account status

A local upload preview checks the exact selected source and filename against the
current authorized revision. A reported match identifies the revision being
reviewed and whether the normalized extracted text matches; it does not compare
raw PDF/DOCX bytes to parsed text. An unresolved receipt does not establish that
no document exists. The explicit indexing action repeats the check. A changed
source generation or revision requires a fresh preview before indexing.

Google Drive reconnect compares the provider’s stable account identity. A
changed display address can remain the same account; two accounts with the same
label remain separate. Review a mismatch before connecting the other account.
Reconnecting does not migrate existing source bindings or start indexing.

The provider-authorization card is separate from evidence freshness. A reported
access-token expiry concerns that token; renewal may preserve account access.
It does not prove when authorization ends. Missing or invalid metadata stays
**Not reported**, and the reconnect action requires current management authority.
