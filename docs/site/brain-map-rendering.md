# Graph rendering and recovery

Check preview features, layout budgets, neighborhoods and fallbacks.

## Lifecycle shapes and badges (source preview) { #lifecycle-shapes-and-badges-source-preview }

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

## Viewport level of detail (source preview) { #viewport-level-of-detail-source-preview }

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

## Graphical failure recovery (source preview) { #graphical-failure-recovery-source-preview }

A renderer or layout failure removes the graphical child and retains the already
validated type-filtered table and edge list. Search and keyboard inspection remain
available. **Use graph table** moves focus to that alternative. Only an explicit
fresh load resets a failed renderer; it rechecks authorization. An invalid or
oversized response instead removes both graphics and table because its content
was never admitted. Revocation removes both views.

## Cooperative layout deadline (source preview) { #cooperative-layout-deadline-source-preview }

The query layout checks a monotonic 32 ms allowance between bounded work units.
Expiration stops graphical layout and keeps the valid table. This cooperative
check cannot interrupt a single native call or an already blocked main thread.
No continuous force simulation or automatic neighborhood fetch runs afterward.

## Returned-neighborhood explorer (source preview) { #returned-neighborhood-explorer-source-preview }

Choose a current returned node as the anchor. Local expansion reveals already
loaded connected nodes in 24-node increments, capped at 120 nodes and 240 original
edges. It counts omitted connected nodes, nodes outside the component and edges
not drawn. The table retains the full admitted sample. Parallel relationships are
not merged and no adjacency is fabricated. Local anchors, filters and expansion
make no additional API request.

## Explicit metadata clusters { #explicit-metadata-clusters }

The query view can organize current admitted nodes by type or recorded lifecycle
metadata. Groups have exact counts and explicit member IDs, initially showing 12
members and expanding to 48. Missing metadata is **Not reported** within its node
type. These presentation groups neither merge memories nor establish semantic
equivalence. BSC representation nodes remain a separate type. The default sphere
provides the [metadata lens](brain-map-sphere.md#metadata-lens-and-bounded-sphere-rendering) while preserving BSC positions.

## Server-side bounded neighborhoods (API / MCP) { #server-side-bounded-neighborhoods-api-mcp }

`brain_map` and `memory_brain_map` accept `neighborhood_nodes` and an optional
`anchor_node`. Each call reruns current principal, scope, provenance and freshness
checks, then returns an explicitly bounded projection of the policy-admitted
query sample. It is not a server graph traversal over hidden records or exhaustive
store pagination. The result reports omitted nodes and edges and whether the
anchor is unavailable. An anchor alone, invalid bounds or neighborhood mode with
`include_activity: true` is refused.

## Browser server neighborhoods (source preview) { #browser-server-neighborhoods-source-preview }

The query view's server-neighborhood option requests a fresh authorized response
for each explicit expansion or anchor change. Its proxy caps results at ten
memory groups, 60 nodes, 100 edges and 12,000 result bytes. A server call and a
client-only local expansion are different actions; the UI labels the selected
mode. Obsolete responses cannot replace a newer query or selected scope.

## Visible-frame health fallback (source preview) { #visible-frame-health-fallback-source-preview }

A visible-tab observer keeps one animation callback and constant-size counters.
Three consecutive frame intervals over 50 ms latch a graphical failure and stop
illustrative flow. A healthy interval, nonfinite timestamp or hidden-tab transition
resets the observation streak. Other tab work and browser scheduling can trigger
the fallback: it measures observed cadence, not exclusive map execution time.
No graph history or telemetry is uploaded. Leaving the view cancels observation.

## Graph response byte budget (source preview) { #graph-response-byte-budget-source-preview }

The query graph reads into one fixed 256 KiB decoded-byte collector before JSON
parsing. Oversize refusal clears the response and offers an explicit narrower
query. The collector does not retain a per-chunk history. The current browser
network chunk and parsed object allocations are outside that buffer budget.
Authentication refusal still signs out even if the error body is empty or too
large. Other API operations keep their own response contracts.

## Cancelling obsolete graph loads (source preview) { #cancelling-obsolete-graph-loads-source-preview }

Query, mode, collection and navigation changes abort obsolete browser fetches and
invalidate their result generation. A late response cannot restore old evidence,
selection or activity. Already admitted server reads may still finish; browser
cancellation does not claim to undo a server operation. Unknown mutation outcomes
never authorize an automatic retry.

[← Memory atlas](brain-map.md) · [Next: Activity and verification →](brain-map-verification.md)