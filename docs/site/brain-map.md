# Memory atlas and query snapshots

Use this reference to inspect the local SQLite viewer's authorized inventory, derived geometry, query snapshots, and observed activity without conflating those layers. For operational safety, distinguish what the viewer renders from what the authority admits or recalls.

<div class="pm-jumps" markdown>

- [Inspect the entire collection](brain-map-sphere.md#entire-collection-3d)
- [Understand BSC memory space](brain-map-sphere.md#bsc-memory-space)
- [Read a query snapshot](brain-map-snapshots.md#query-snapshot-contract)
- [Check viewer boundaries](brain-map-snapshots.md#contract-and-boundaries)
- [Acceptance and design](brain-map-verification.md#acceptance-commands-and-design)

</div>

The local atlas shows authorized stored records, derived geometry, returned
recall ranks, and observed event receipts as separate layers. It does not show
an agent's hidden reasoning or the engine's internal ranking traversal. See
[Holographic Memory and Binary Spatter Codes](holographic-memory.md) for the
encoding and [activity receipts](graph-activity.md) for event semantics.

The sphere and query snapshots below describe the local SQLite viewer. The
separate [OpenSearch authority](opensearch-memory-authority.md) viewer bridge
forwards recall to its own MCP search and does not expose SQLite's
`memory_representations` or `brain_map` routes.

## Choose a guide

- **[Explore the 3D collection](brain-map-sphere.md)** — Read geometry, compare views and inspect a record without inferring rank from distance.
- **[2D overview and snapshots](brain-map-snapshots.md)** — Connect to the viewer and distinguish the authorized inventory from one query result.
- **[Graph rendering and recovery](brain-map-rendering.md)** — Check preview features, layout budgets, neighborhoods and fallbacks.
- **[Activity and verification](brain-map-verification.md)** — Follow one observed search and reproduce the viewer checks.

[Open section: Entire collection · 3D →](brain-map-sphere.md#entire-collection-3d){ .pm-bookmark #entire-collection-3d }
[Open section: Metadata lens and bounded sphere rendering →](brain-map-sphere.md#metadata-lens-and-bounded-sphere-rendering){ .pm-bookmark #metadata-lens-and-bounded-sphere-rendering }
[Open section: BSC memory space →](brain-map-sphere.md#bsc-memory-space){ .pm-bookmark #bsc-memory-space }
[Open section: Compare, share and measure a view →](brain-map-sphere.md#compare-share-and-measure-a-view){ .pm-bookmark #compare-share-and-measure-a-view }
[Open section: Local sphere exploration →](brain-map-sphere.md#local-sphere-exploration){ .pm-bookmark #local-sphere-exploration }
[Open section: Memory overview (2D) and cross-client SSE →](brain-map-snapshots.md#memory-overview-2d-and-cross-client-sse){ .pm-bookmark #memory-overview-2d-and-cross-client-sse }
[Open section: Query snapshot contract →](brain-map-snapshots.md#query-snapshot-contract){ .pm-bookmark #query-snapshot-contract }
[Open section: Use an existing authenticated server →](brain-map-snapshots.md#use-an-existing-authenticated-server){ .pm-bookmark #use-an-existing-authenticated-server }
[Open section: Contract and boundaries →](brain-map-snapshots.md#contract-and-boundaries){ .pm-bookmark #contract-and-boundaries }
[Open section: Verification and maturity →](brain-map-snapshots.md#verification-and-maturity){ .pm-bookmark #verification-and-maturity }
[Open section: Viewer single sign-on →](brain-map-snapshots.md#viewer-single-sign-on){ .pm-bookmark #viewer-single-sign-on }
[Open section: Lifecycle shapes and badges (source preview) →](brain-map-rendering.md#lifecycle-shapes-and-badges-source-preview){ .pm-bookmark #lifecycle-shapes-and-badges-source-preview }
[Open section: Viewport level of detail (source preview) →](brain-map-rendering.md#viewport-level-of-detail-source-preview){ .pm-bookmark #viewport-level-of-detail-source-preview }
[Open section: Graphical failure recovery (source preview) →](brain-map-rendering.md#graphical-failure-recovery-source-preview){ .pm-bookmark #graphical-failure-recovery-source-preview }
[Open section: Cooperative layout deadline (source preview) →](brain-map-rendering.md#cooperative-layout-deadline-source-preview){ .pm-bookmark #cooperative-layout-deadline-source-preview }
[Open section: Returned-neighborhood explorer (source preview) →](brain-map-rendering.md#returned-neighborhood-explorer-source-preview){ .pm-bookmark #returned-neighborhood-explorer-source-preview }
[Open section: Explicit metadata clusters →](brain-map-rendering.md#explicit-metadata-clusters){ .pm-bookmark #explicit-metadata-clusters }
[Open section: Server-side bounded neighborhoods (API / MCP) →](brain-map-rendering.md#server-side-bounded-neighborhoods-api-mcp){ .pm-bookmark #server-side-bounded-neighborhoods-api-mcp }
[Open section: Browser server neighborhoods (source preview) →](brain-map-rendering.md#browser-server-neighborhoods-source-preview){ .pm-bookmark #browser-server-neighborhoods-source-preview }
[Open section: Visible-frame health fallback (source preview) →](brain-map-rendering.md#visible-frame-health-fallback-source-preview){ .pm-bookmark #visible-frame-health-fallback-source-preview }
[Open section: Graph response byte budget (source preview) →](brain-map-rendering.md#graph-response-byte-budget-source-preview){ .pm-bookmark #graph-response-byte-budget-source-preview }
[Open section: Cancelling obsolete graph loads (source preview) →](brain-map-rendering.md#cancelling-obsolete-graph-loads-source-preview){ .pm-bookmark #cancelling-obsolete-graph-loads-source-preview }
[Open section: Observe one search (source preview) →](brain-map-verification.md#observe-one-search-source-preview){ .pm-bookmark #observe-one-search-source-preview }
[Open section: Short recorded receipt timeline →](brain-map-verification.md#short-recorded-receipt-timeline){ .pm-bookmark #short-recorded-receipt-timeline }
[Open section: Acceptance commands and design →](brain-map-verification.md#acceptance-commands-and-design){ .pm-bookmark #acceptance-commands-and-design }
[Open section: Exact comparisons, paths and session views →](brain-map-verification.md#exact-comparisons-paths-and-session-views){ .pm-bookmark #exact-comparisons-paths-and-session-views }
