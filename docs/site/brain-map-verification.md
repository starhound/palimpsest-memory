# Activity and verification

Follow one observed search and reproduce the viewer checks.

## Observe one search (source preview) { #observe-one-search-source-preview }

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

### Short recorded receipt timeline { #short-recorded-receipt-timeline }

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


## Acceptance commands and design { #acceptance-commands-and-design }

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

### Exact comparisons, paths and session views { #exact-comparisons-paths-and-session-views }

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

[← Memory atlas](brain-map.md)
