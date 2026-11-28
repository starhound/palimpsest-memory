# Memory atlas and query snapshots

The local atlas shows authorized stored records, derived geometry, returned
recall ranks, and observed event receipts as separate layers. It does not show
an agent's hidden reasoning or the engine's internal ranking traversal. See
[Holographic Memory and Binary Spatter Codes](holographic-memory.md) for the
encoding and [activity receipts](graph-activity.md) for event semantics.

The sphere and query snapshots below describe the local SQLite viewer. The
separate [OpenSearch authority](opensearch-memory-authority.md) viewer bridge
forwards recall to its own MCP search and does not expose SQLite's
`memory_representations` or `brain_map` routes.

## Entire collection · 3D

The default **Brain map** opens one orbitable canvas of the complete authorized
active inventory. Drag to orbit, Shift-drag or Pan mode to pan, and scroll or
use the buttons to zoom. Flat view and the accessible memory selector provide
other ways to inspect a record. Stored inventory can include unreviewed records;
inclusion is separate from retrieval eligibility or approval.

The default **Sphere view** is **BSC memory space**. **Stored connections**
and **Live activity** are enabled on that same sphere; **Recall results** can
overlay actual returned ranks without changing the layout. Toggle these layers
independently without resetting the camera, selection, query results or loaded
BSC codes. **Live activity** hides or shows current receipt signals without
closing the live connection. **Live updates** separately controls the subscription
that refreshes inventory and receives new receipts. Hidden receipts retain their
original expiry and cannot reappear after it. Layer toggles do not run a search. **Connections** starts at
**Overview · fewer lines**, drawing a
representative set of stored links so the full collection stays legible; the
loaded inventory and stored-link counts remain complete within the stated
admission limits. **All stored links** selects all eligible stored links for the
current view, while the viewport renderer still applies its documented per-frame
draw cap.
Hovering or selecting a point emphasizes its recorded incident connections.
Use **Find a point** to match a memory, entity or source by its displayed name
without running a retrieval query. Pin a selection to enable **Isolate selected neighborhood**. The connection
panel reports the selected point's recorded neighbor and relation counts and
lets you follow neighbors; it starts with eight and can expand to at most 64.
Its initial entity list is ordered by actual stored-link count. Those counts
describe graph structure only, not entity importance, evidence strength, or
truth.

The **Depth slice** control shows the whole sphere, the camera-relative near
half, or the far half. These slices follow the current camera and do not denote
semantic or temporal groups. **Frame selection** turns the selected point
toward the viewer without changing its layout coordinates. Point colors retain the
stable hue spectrum; recorded category is an option. Shaded markers communicate
depth, while legacy or unreviewed records remain hollow. In the optional **Stored layout**,
positions are stable visual placement, not similarity, semantic clusters, confidence,
or authority. Lines in that view represent stored relationships; its layout infers
no links.

### Metadata lens and bounded sphere rendering

The metadata lens works on the same default BSC sphere. **Group loaded records
by** uses only exact fields already carried by the authorized inventory: record
type, category, provenance, source provider, project (when present), and lifecycle
or source state. Missing values appear as **Not reported** under their own node
type; the lens does not derive a project from a label or infer ownership. Counts
are exact for the currently loaded snapshot, and say so while progressive loading
is incomplete.

Each group opens to show up to 12 member records. **Show up to 12 more** increases
the visible membership in bounded steps to 48 at a time; previous/next member
pages let you inspect the full counted group. The group filter can emphasize a
selection or restrict drawn points to it. **Clear lens** restores the full current
view. Lens actions do not change the camera, selected node, BSC codes, stored,
recall or live overlay controls, and they make no recall, search or provider call.
They never move points or draw group centroids: every point retains its actual
BSC projection or stored position. A filtered sphere may clip overlay paths whose
endpoints are outside the filtered members; the independent overlay settings and
underlying results remain available when the lens is cleared.

The 3D canvas caps each base and display surface at **1,048,576 pixels**. A render
sample draws at most **1,500 viewport nodes**, scans at most **8,000 candidate
edges**, and draws at most **4,000 edges** per repaint; selected/hovered points are
prioritized and **Next bounded render sample** advances the deterministic sample
without changing point positions. The complete currently authorized inventory
remains loaded within the separate 10,000-memory / 20,000-node / 60,000-edge
admission limits, with the accessible record selector. These bounds limit canvas
and per-frame drawing work, not the browser's total JavaScript heap or synchronous
preemption. Reduced-motion settings still stop decorative traces and receipt
animation.

### BSC memory space

**BSC memory space** is the default content-derived projection of the current
authorized sphere. For each inspected record it asks the engine for a code of the
complete stored text as an 8,192-bit Binary Spatter Code using
`bsc-encode-text-v1`. It does not train or call a learned semantic model, and
it does not change the stored record. The local SQLite viewer's
`/api/atlas-representations` calls `memory_representations`; codes are read
from a validated existing projection or computed on request. This route
reports `retrieval_used=false` and never persists them. At most 512 records are
selected in deterministic opaque-ID order for display, in eight-record batches.
A record can report `source_limit`, `empty`, `batch_limit` or `unavailable`
instead of a code. Text is never silently truncated; native limits are 4,096
characters per record and 32,768 per batch.
Unauthorized or invalid IDs fail the request, and the engine rechecks source
identity and eligibility after encoding before returning any codes.
Authorized active records excluded from retrieval can remain inspectable, but
representation availability does not grant retrieval eligibility.

A deterministic three-axis FastMap projection uses normalized Hamming distances,
shared centering and one global scale to fit the memory core into the sphere.
It can distort distance and can move existing points when the loaded corpus
changes. Identical codes can overlap. Entities, sources and records without
a displayed code keep organizational positions outside this projected core.
Violet dashed links are computed comparisons, separate from stored edges and
mint receipt signals. The view reports exact Hamming distances and nearest
neighbors among codes it has loaded. Similarity here is
a property of this encoding and this bounded set. It is not learned meaning,
truth, confidence, evidence strength, or a guarantee of useful recall. Exact
neighbors and scores are measurements, not judgments. Loading this view is
read-only and does not run retrieval. Enter **Recall query** in the side panel
and choose **Run recall** to submit `/api/search`. The local SQLite proxy calls
`search_hybrid` with `limit=20` and `prefetch=true`: the server ranks eligible
evidence independently of the codes and positions loaded in the browser. Gold
rings place returned ranks on matching nodes; the panel shows returned lexical,
BSC, entity, rehearsal and final scores when present, with `not reported` for
missing values. Scores are shown to four decimal places. Native scoring status
can distinguish `scored`, `budget-exceeded`, and `unavailable` when reported.
A `deterministic-fallback` route label alone does not say whether BSC ran. The
viewer displays returned rows, not the full Service abstention envelope.

The **Recall results** toggle hides or restores ranks and scores without rerunning
the query. **Stored connections** controls recorded links and illustrative blue
flow; mint receipt paths remain visible when stored links are hidden. Violet
comparisons, recorded links, gold ranks and mint receipts can coexist on BSC
positions. None of these overlays changes the projection or turns a computed
comparison into a stored relationship. Isolation includes both BSC neighbors
and recorded neighbors while stored connections are enabled. Editing the recall
query leaves the last successful result snapshot available under its original
query label while you edit or retry. **Refresh collection**
forces a fresh authorized inventory before requesting hash-bound representations.
Correction, source changes, scope invalidation and sign-out withdraw old codes;
loading a replacement snapshot cannot reuse a code for a different content hash.

### Compare, share and measure a view

Pin two exact loaded BSC records to keep their comparison while selecting other
points. Pins belong to the current authorized snapshot and clear when their
records disappear or the session ends. The distance distribution compares the
selected code with other available codes in the bounded display set; five
explicit Hamming-distance bins and a table report the same retained members.
Missing codes and the 512-record representation bound remain visible limits.
The distribution does not describe every memory or infer semantic clusters.

A filter recipe is a copyable list of supported visual settings. Importing a
recipe validates it as a whole before changing the view. A separate **Share view**
preview includes the bounded camera and supported visual filters in a URL
fragment. Neither format contains memory IDs, statement text, scope, selections
or metadata-group members. Opening a shared view applies those settings to the
recipient's own authorized snapshot; it grants no access to the sender's data.
Previewing or copying does not run retrieval or call a provider.

Parallel recorded connections can be bundled only when their exact endpoints
and direction class agree. Reverse, unknown and computed connections remain
separate. Bundling changes drawing, not stored-edge counts or graph evidence.
Arrowheads and receipt traces follow the displayed connection geometry.

The optional local frame diagnostic samples browser animation-frame intervals
for at most five seconds or 2,000 intervals. Its p50/p95 values and currently drawn
point/edge counts describe this browser session. They are not engine health,
backend latency or a cross-device performance comparison. Starting or stopping a
sample makes no request; leaving the view or signing out cancels it.

### Local sphere exploration

The selected-point panel keeps a bounded, in-memory trail of up to 20 point IDs.
**Previous point** and **Next point** revisit exact selected records while
preserving the current camera, depth, metadata lens and overlays. The trail is
cleared with the selection and never stores record text or labels.

For a selected encoded memory, **Find a memory in this loaded collection** and
**Compare with selected loaded memory** calculate exact pairwise Hamming distance
from the codes already admitted to the current view. The selector does not
request more codes. An unavailable or unrequested code reports its returned
status when available; stored positions are never used as a substitute. The
nearest list can show 8, 16 or 32 of the bounded encoded candidates and sort by
exact similarity or stable label. Both controls preserve the selected pair.

Selected points identify an exact BSC projection, organizational placement, or
the engine's enumerated unavailable status. **Filter by recorded relationship**
uses a union when multiple relationship types are selected and filters both the
neighbor rows and visible stored edges; eligible graph counts remain unfiltered.
Neighbor rows retain their original stored endpoints and report outgoing,
incoming, or direction not reported only for recognized directional relations.
Two-hop mode is an explicit local enumeration, capped at 100 paths, made only
from edges in the loaded snapshot. It is not semantic proof or retrieval
traversal. The four neighbor sorts use local graph data and stable tie-breaks.

The **Recorded graph structure** census reports isolated points and small
components only for a complete, non-truncated loaded snapshot; otherwise counts
are marked unknown and filters are disabled. Its result follows the currently
shown provenance setting. Disconnected means no visible recorded edge in this
loaded graph, not that no real-world relationship exists. On narrow screens,
**Map** and **Details** switch between panes without unloading the graph or
changing the camera and selection.

**Home**, **Front**, **Side**, and **Top** apply fixed camera orientation tuples.
The **Active visual filters** summary lists the current lens, depth, isolation,
relationship, component, and render-sample filters. Removing a chip or choosing
**Clear visual filters** changes only filtering; it preserves camera, selection,
sphere view, overlays, and recall snapshots.

| Preset | Yaw | Pitch | Zoom | Pan X / Y |
| --- | ---: | ---: | ---: | ---: |
| Home | 0.3 | -0.2 | 1 | 0 / 0 |
| Front | 0 | 0 | 1 | 0 / 0 |
| Side | π/2 | 0 | 1 | 0 / 0 |
| Top | 0 | π/2 | 1 | 0 / 0 |

Highlight a query without losing the surrounding collection: matching evidence
stays colored and other context turns gray. Bright mint signals show actual
returned citation receipts on their exact paths, independently of whether
ordinary provenance links are shown. Depth slices and isolation also constrain
receipt paths: unrelated or excluded endpoints are not painted back into the view.
Stored links and provenance records are
not truth verification.

**Illustrative trace flow** sends short blue trails along a distributed sample of
visible stored connections. These trails illustrate topology; they are not
activity or inference. The flow switch controls this separately from actual
mint receipt highlights. Pause pulses, reduced motion and hidden tabs stop
movement.

The inventory loads in internal 100-record batches, admitting 24-record groups
and yielding between them. The chart can appear progressively with an explicit
**partial** label; only final count, scope and snapshot checks mark it complete.
In **Stored layout**, stable ID-derived positions preserve existing
geometry and the camera when records are added. That spatial arrangement is
a navigational aid; it does not create clusters or encode similarity. BSC mode
has its separately labeled, approximate content-derived geometry described above.

**Live recorded activity** uses authenticated whole-collection receipt and
invalidation frames. Actual returned-citation events can pulse visible links,
including observed cross-client search evidence. Changes schedule a fresh
snapshot; an invalidated chart discards old text/identifiers while retaining
geometry ghosts during reload. Partial drafts cannot serve queries or pulses.
The chart stays visible during a query. Pause and reduced motion suppress
animation. An optional 15-second snapshot timer is separate from this live
channel. Frames do not expose raw memory text/identifiers or internal ranking
traversal. The best-effort channel makes no complete-history claim; the viewer's short local receipt replay is described below.

The canvas has hard admission limits: 10,000 records, 20,000 nodes, 60,000 links
and 100 transport batches, with a 2 MiB decoded-response cap per inventory
request. Entity-rich collections may hit the node limit sooner. Whole-mode
receipt admission separately caps 10,000 records, 4 MB of metadata and a 500 ms
SQLite deadline. These are admission/work bounds, not a hard browser heap/frame
guarantee or support for arbitrarily large databases. A changed, cancelled or
oversized load must not claim completeness. Authentik remains the primary SSO
path where configured. **Memory overview (2D)** and **Query snapshot** retain
their separate bounded evidence views described below.

## Memory overview (2D) and cross-client SSE

Select **Memory overview (2D)** for the earlier paged evidence projection.
It browses current eligible authorized memories without a query, including
disconnected records. The limits in this section apply to that 2D view.
Enter an optional **Highlight a query**: returned evidence stays colored while
other displayed nodes remain gray and keep their positions. The complete text
alternative stays available; gray does not mean false or unimportant.

**Live snapshot updates** refreshes the current visible-tab window every five
seconds. New stored links can appear, but this is **not** a continuous cross-client
event stream. **Observe one search** overlays actual recorded citation receipts
without replacing the atlas. Reduced motion disables its one-shot pulses.

**Cross-client live stream** is a separate opt-in authenticated SSE channel, not
snapshot polling. With server-side `PALIMPSEST_ACTIVITY_STREAM=1` on HTTP/MCP
processes sharing the same local database, returned search evidence from another
Service client can pulse the currently authorized memory-to-citation edge. Newly
stored or removed links refresh the window. The viewer rechecks authorization,
source binding, expiry and forgetting before each frame. Private/hidden activity
is not broadcast across scopes. Query text, actor, content and bearer never enter
receipts. Reduced motion disables pulses.

The derived hash-only local journal keeps at most1,024 short-lived receipts;
leases last60seconds (four per bearer,32 per engine process). Viewer SSE sessions
rotate after45seconds, close on hiding/navigation/logout, disclose gaps and never
claim complete history or replay. Failed writes or replays are not new commits.
This is real cross-process event receipt delivery with bounded journal-tail waits
and periodic lifecycle reauthorization, not zero-latency kernel push or internal
neural traversal. Enable the checkbox to select SSE; snapshot polling is then
suspended. A refused stream clears its graph and requires an explicit retry.

This is a bounded collection, not a claim of an exhaustive single canvas: the
viewer reads at most twenty source records plus lookahead and displays at most
120 nodes / 240 edges / 50,000 serialized bytes per window. Follow
`overview.next_page` exactly; `overview_page` is a scoped source position rather
than a page number. Complete groups continue when display limits fill. Individually
oversized groups have a direct authorized inspection action. Concurrent writes
can shift live windows; this is not stable snapshot pagination. Scope, retention,
provenance and revision eligibility still apply before graph admission.

The API/MCP form is `brain_map(query="", overview_page=1)`. Nonempty queries retain
the query-bound behavior below. All previous query-specific controls and their
original keyboard/inspector/failure protections are available under the explicit
**Query snapshot** view. The remainder of this page documents those accumulated
query-snapshot milestones; their query-entry instructions are not the default
atlas entry experience anymore.

The real disposable browser gate is `cd ui && node test-brain-polish.cjs`.
It covers disconnected overview, gray relevance with unchanged geometry, newly
stored links and immediate authorized inspection after its authorized graph response invalidates the stale inventory cache,
actual recorded receipts, forget/revoke, reduced motion and desktop/mobile widths.
This source change still requires exact-head hosted checks and guarded production
release acceptance; it does not claim that the new overview is already deployed.

## Query snapshot contract

`brain_map` is a read-only, authenticated source-level API preview. It returns only
current lexical survivors of the authoritative Store's scope, visibility,
provenance, retention, conflict and freshness rules. It does not inventory every
memory or include excluded nodes for lifecycle inspection. Counts describe only
the returned graph, never hidden inventory. `exhaustive` is always false.

## Use an existing authenticated server

With the server's supported `PALIMPSEST_TOKEN` available only in your shell:

```bash
curl --fail-with-body http://127.0.0.1:15400/v1/dispatch \
  -H "Authorization: Bearer $PALIMPSEST_TOKEN" \
  -H 'Content-Type: application/json' \
  --data '{"operation":"brain_map","args":{"query":"your reviewed project","limit":10,"max_nodes":100,"max_edges":200,"max_bytes":12000}}'
```

The MCP HTTP tool is `memory_brain_map` with the same arguments. Authenticate
through the credential registry; loopback grants no authority. Principal-free
stdio calls deliberately refuse this operation. It is not yet exposed by a
standalone CLI command, the cached Hermes provider or an implicit source-ingestion action.

## Contract and boundaries

- Node types emitted now: `memory` (authorized ID and 160-character preview),
  `entity` (recorded tag, not inferred identity), `citation` (the recorded
  provenance content hash, not an independently authenticated source document).
- IDs hash the server namespace, record workspace, node type and recorded
  identifier. Stable IDs do not authorize access; every query is filtered anew.
- Ordinary edges are `basis=recorded`: memory-to-tag or memory-to-provenance.
  No similarity edges or live paths are synthesized. The optional computed BSC
  attachment below is a separate edge type.
- Default `representations.experimental_bsc=unavailable` means no BSC nodes are
  requested/emitted. Opt in with `include_bsc=true` to compute an
  `experimental_bsc` node from each surviving memory's **complete** content.
  This uses the existing deterministic `holographic.encode_text` (8192 bits,
  `encoding=bsc-encode-text-v1`), returning fixed-width lowercase `vector_hex`
  and the admitted content hash. This is a Binary Spatter Code, not a learned
  embedding, confidence score, stored vector or proof retrieval used BSC.
  Its memory edge is `relation=experimental_encoding`,
  `basis=computed_on_request`; `retrieval_used=false` and `live_activity=false`.
  The representation ID binds scope, memory ID, encoding policy and content hash.
- Opt-in source work is capped at 1024 UTF-8 bytes per survivor, at most 20
  survivors. Longer content remains visible as ordinary admitted memory with
  `bsc_status=source_limit`, without encoding a misleading truncated prefix.
  Returned metadata declares `source_max_bytes=1024`. Node/edge/byte caps also
  charge the complete representation; an oversized whole group is omitted.
  Default queries never invoke the BSC encoder. The bool flag refuses null,
  integer and string coercions. Vectors remain sensitive derived recall data,
  not privacy-safe telemetry. There is no persistence, backfill or provider call.
- Hard accepted ranges: `limit` 1–20, `max_nodes` 2–200, `max_edges` 1–400,
  `max_bytes` 1800–50000. Booleans/non-integers refuse. Query is nonempty and at
  most 8192 UTF-8 bytes. Defaults are 10/100/200/12000.
- A whole memory plus its citation/tag associations is omitted when it cannot
  fit; `truncated=true` reports such omissions. This is not exhaustive paging.
  At most `limit` survivor groups and `max_edges+1` tag rows per group are read.
  These are graph-projection bounds, not a new total SQL/recall latency budget.
- The byte cap covers UTF-8 `json.dumps(result)` with its default ASCII escaping,
  including graph metadata/counts. It does **not** cover HTTP/MCP envelopes,
  final model prompts, upstream caller allocation or the cost of Store search.
- No provider calls, backfill, new consent, promotion or production ingestion.
  Current eligible graph data can still be sensitive: handle the authenticated
  result like ordinary scoped recall, not public telemetry.

## Verification and maturity

The sphere is an inspection of authorized engine evidence. SQLite stores the
memory records and provenance. The sphere projects the BSC representation and
adds recorded links, actual recall ranks, and observed activity as independent
layers. It does not show the physical database layout or every step of retrieval.
See [Architecture](architecture.md) for the storage and retrieval path.

The current source includes the metadata lens, bounded renderer, and short viewer
replay described here. Source acceptance, a green PR, a tagged release, and
deployment are separate states. Check the running dashboard's version and
commit against the release notes when comparing it with the design.

## Lifecycle shapes and badges (source preview)

Lifecycle labels are read after the ordinary eligibility checks. Each memory can
carry independent status, provenance, freshness and conflict fields. Other node
types do not inherit those labels. Unknown or missing labels stay explicit.

| Mark | Meaning | Limit |
| --- | --- | --- |
| ◇ Evidence bound | Recorded provenance binding | Does not independently verify truth |
| ○ Current policy label | Current stored freshness state | Does not prove the statement is current |
| △ Unverified provenance | Provenance is unverified | Does not authorize retrieval |
| ◷ Freshness unverified | Freshness is unknown | Does not imply the source changed |
| ! Unresolved conflict | Recorded conflict state | No automatic winner is selected |
| ? Unknown | Unsupported or unavailable label | Never replaced by a favorable default |

Equivalent text is available in the table and inspector, including forced-color
and reduced-motion modes. An inventory badge does not grant recall eligibility.
Authorized active records excluded from recall can be inspected in the inventory;
foreign private records remain excluded before rendering.

## Viewport level of detail (source preview)

The sphere bounds drawing separately from inventory admission. Each render sample
prioritizes selected and hovered nodes, then chooses a deterministic sample. Use
**Next bounded render sample** to inspect another sample without moving points.
The query graph culls labels and edges outside its visible viewport while keeping
the complete admitted text alternative. Neither view labels a sample exhaustive.

| Boundary | Declared limit |
| --- | --- |
| Sphere inventory | 10,000 memories / 20,000 nodes / 60,000 edges / 100 batches |
| Sphere inventory response | 2 MiB decoded bytes per request |
| BSC representation display | 512 records, eight per request |
| Sphere canvas | 1,048,576 pixels per base/display surface |
| Sphere repaint | 1,500 drawn points, 8,000 candidate edges, 4,000 drawn edges |
| Query graph input | 200 nodes / 400 edges, subject to server result caps |
| Query graph response collector | 256 KiB retained decoded bytes |
| Local query neighborhood | 24-node steps, at most 120 nodes / 240 original edges |
| Server neighborhood | 60 nodes / 100 edges / 12,000 result bytes |
| Query layout | 64 iterations and cooperative 32 ms deadline |
| Visible-frame fallback | Three consecutive intervals strictly over 50 ms |
| Viewer receipt replay | 64 events / 32 KiB, original expiry at most ten seconds |

These are admission, retained-buffer, canvas and work budgets. They do not reserve
or cap the browser's entire heap, interrupt a blocked JavaScript task, or guarantee
a frame time on all hardware. JSON objects, network chunks, DOM, native drawing
and garbage collection also consume memory. A failed load does not become a
complete graph merely because it fits a drawing budget.

## Graphical failure recovery (source preview)

A renderer or layout failure removes the graphical child and retains the already
validated type-filtered table and edge list. Search and keyboard inspection remain
available. **Use graph table** moves focus to that alternative. Only an explicit
fresh load resets a failed renderer; it rechecks authorization. An invalid or
oversized response instead removes both graphics and table because its content
was never admitted. Revocation removes both views.

## Cooperative layout deadline (source preview)

The query layout checks a monotonic 32 ms allowance between bounded work units.
Expiration stops graphical layout and keeps the valid table. This cooperative
check cannot interrupt a single native call or an already blocked main thread.
No continuous force simulation or automatic neighborhood fetch runs afterward.

## Returned-neighborhood explorer (source preview)

Choose a current returned node as the anchor. Local expansion reveals already
loaded connected nodes in 24-node increments, capped at 120 nodes and 240 original
edges. It counts omitted connected nodes, nodes outside the component and edges
not drawn. The table retains the full admitted sample. Parallel relationships are
not merged and no adjacency is fabricated. Local anchors, filters and expansion
make no additional API request.

## Explicit metadata clusters

The query view can organize current admitted nodes by type or recorded lifecycle
metadata. Groups have exact counts and explicit member IDs, initially showing 12
members and expanding to 48. Missing metadata is **Not reported** within its node
type. These presentation groups neither merge memories nor establish semantic
equivalence. BSC representation nodes remain a separate type. The default sphere
provides the richer metadata lens described above while preserving BSC positions.

## Server-side bounded neighborhoods (API / MCP)

`brain_map` and `memory_brain_map` accept `neighborhood_nodes` and an optional
`anchor_node`. Each call reruns current principal, scope, provenance and freshness
checks, then returns an explicitly bounded projection of the policy-admitted
query sample. It is not a server graph traversal over hidden records or exhaustive
store pagination. The result reports omitted nodes and edges and whether the
anchor is unavailable. An anchor alone, invalid bounds or neighborhood mode with
`include_activity: true` is refused.

## Browser server neighborhoods (source preview)

The query view's server-neighborhood option requests a fresh authorized response
for each explicit expansion or anchor change. Its proxy caps results at ten
memory groups, 60 nodes, 100 edges and 12,000 result bytes. A server call and a
client-only local expansion are different actions; the UI labels the selected
mode. Obsolete responses cannot replace a newer query or selected scope.

## Visible-frame health fallback (source preview)

A visible-tab observer keeps one animation callback and constant-size counters.
Three consecutive frame intervals over 50 ms latch a graphical failure and stop
illustrative flow. A healthy interval, nonfinite timestamp or hidden-tab transition
resets the observation streak. Other tab work and browser scheduling can trigger
the fallback: it measures observed cadence, not exclusive map execution time.
No graph history or telemetry is uploaded. Leaving the view cancels observation.

## Graph response byte budget (source preview)

The query graph reads into one fixed 256 KiB decoded-byte collector before JSON
parsing. Oversize refusal clears the response and offers an explicit narrower
query. The collector does not retain a per-chunk history. The current browser
network chunk and parsed object allocations are outside that buffer budget.
Authentication refusal still signs out even if the error body is empty or too
large. Other API operations keep their own response contracts.

## Cancelling obsolete graph loads (source preview)

Query, mode, collection and navigation changes abort obsolete browser fetches and
invalidate their result generation. A late response cannot restore old evidence,
selection or activity. Already admitted server reads may still finish; browser
cancellation does not claim to undo a server operation. Unknown mutation outcomes
never authorize an automatic retry.

## Observe one search (source preview)

The query snapshot's **Observe one search** explicitly performs an authenticated
canonical search and admits a fresh bounded graph. Its short-lived lease is closed
by exact ID. Only unexpired directed recorded memory-to-returned-citation receipts
can pulse. Computed BSC comparisons, unrelated queries, selection, mutation events
and reverse edges do not become recall paths. The event list contains timestamps
and scoped opaque IDs, not query or memory text. Missing telemetry is explicit;
no events does not establish that no search occurred.

The CSRF-protected viewer endpoint is `POST /api/brain-observe` with only
`{"query":"your reviewed project"}` (1–200 characters). Scope and budgets are
server-owned. Unknown open/close outcomes are not retried. Its actual HTTP search
may admit other same-credential same-query receipts during the lease window;
that window does not establish one-call attribution. Reduced motion preserves
the text alternative and stops movement. Loading an ordinary graph does not
implicitly run this observation.

### Short recorded receipt timeline

The default sphere keeps only already received, currently authorized receipts in
component memory: at most **64 events / 32 KiB**, removed at their original expiry
(at most ten seconds). Choose a 1, 3, 5 or 10-second window. **Live**, **Paused** and
**Historical replay** are visibly distinct; replay samples at most 16 valid events
and reports omissions and delivery gaps. Its scrubber inspects the buffered sample;
**Play replay** advances at 3× to fit the original receipt lifetime. New arrivals do
not change an open replay snapshot.

Out-of-order events are sorted by recorded timestamp. Future, expired, duplicate,
wrong-scope or no-longer-visible paths are discarded. Collection or scope changes,
permission revocation, navigation and logout clear the buffer. Replay makes no
query, retrieval or provider call. There is no durable or server-side history API,
global history claim, inferred internal traversal, or fabricated earlier activity.
LOD and metadata filters may withhold a path without inventing a replacement.

## Viewer single sign-on

Where configured, the viewer offers Authentik OIDC code+PKCE login and keeps local
recovery login in a disclosure. Sessions use opaque HttpOnly cookies and a fixed
lifetime of at most eight hours. Administration requires separate elevation.
Sign-out is local rather than global IdP logout; disabling an IdP user does not
revoke an existing local session before expiry. See the repository guide
`docs/viewer-authentik.md` for setup. Engine login and third-party source
connection authorization are separate.

## Acceptance commands and design

After building the UI in a disposable development environment:

```bash
npm --prefix ui run build
(cd ui && node --test test-atlas-metadata-lens.mjs test-atlas-render-budget.mjs test-whole-atlas-replay.mjs test-brain-clusters.mjs)
(cd ui && node test-atlas-metadata-lens.cjs && node test-atlas-receipt-replay.cjs)
(cd ui && node test-brain-observed-search.cjs && node test-lifecycle-browser.cjs)
```

The metadata/replay browser tests use a real disposable authenticated engine and
HTTP viewer. Dense 1,600-memory responses are explicit synthetic render stress
fixtures, not evidence of production recall quality. They cover privacy exclusion,
exact group membership, mobile/reduced motion, preserved BSC/overlay controls,
no extra retrieval calls, revocation and navigation cleanup. Render timing is
observational; it does not establish human task benefit or universal frame limits.

The reference design uses synthetic geometry and counts, not live engine data.
Reference screenshots require human visual approval before they become locked
pixel baselines; passing tests alone do not grant that approval.

### Exact comparisons, paths and session views

For a selected BSC pair, the comparison panel pages through the exact differing
bit positions already loaded for that pair. Positions are zero-based and
MSB-first within each byte. They describe this encoding and carry no natural
language meaning. Missing codes remain unavailable; identical codes have no
differing positions. The projection disclosure reports its current bounded
membership: adding a vector can move normalized positions without changing the
existing vectors themselves.

Choose exact start and end points to search direct or two-hop **recorded** paths
within the returned graph and current relationship filter. A no-path outcome is
limited to that loaded graph and search bound. Static arrowheads show recognized
recorded directions from source to target, with an accessible text alternative.
Computed BSC comparisons and live recall traces keep their separate meanings.

Session view bookmarks retain up to eight named camera/filter configurations in
browser memory. They do not contain record IDs, labels, text or vectors and do
not trigger engine requests. Restoring a bookmark preserves the current data and
selection. A workspace change or session end clears them. Source controls and
inspectors separately disclose whether their returned source layer was complete,
truncated, unavailable or unreported; visible point counts cannot establish an
omitted source total.
