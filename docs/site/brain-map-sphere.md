# Explore the 3D collection

Read geometry, compare views and inspect a record without inferring rank from distance.

## Entire collection · 3D { #entire-collection-3d }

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

### Metadata lens and bounded sphere rendering { #metadata-lens-and-bounded-sphere-rendering }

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

### BSC memory space { #bsc-memory-space }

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

### Compare, share and measure a view { #compare-share-and-measure-a-view }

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

### Local sphere exploration { #local-sphere-exploration }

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
traversal. The best-effort channel makes no complete-history claim; see [local receipt replay](brain-map-verification.md).

The canvas has hard admission limits: 10,000 records, 20,000 nodes, 60,000 links
and 100 transport batches, with a 2 MiB decoded-response cap per inventory
request. Entity-rich collections may hit the node limit sooner. Whole-mode
receipt admission separately caps 10,000 records, 4 MB of metadata and a 500 ms
SQLite deadline. These are admission/work bounds, not a hard browser heap/frame
guarantee or support for arbitrarily large databases. A changed, cancelled or
oversized load must not claim completeness. Authentik remains the primary SSO
path where configured. **Memory overview (2D)** and **Query snapshot** retain
their separate bounded [evidence views](brain-map-snapshots.md).

[← Memory atlas](brain-map.md) · [Next: 2D overview and snapshots →](brain-map-snapshots.md)