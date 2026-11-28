# Records, sphere, review and lifecycle acceptance

This covers source work for 47 issues. It is not a production deployment receipt
or evidence of live provider consent. `test-atlas-sphere-issues.cjs` uses a real
disposable engine plus an explicit partial-source fixture; record-workflow tests
use isolated controlled API fixtures. The native lifecycle/Library/sphere path
uses an actual disposable Service, Store, HTTP adapter and viewer.

| Issue | Implemented behavior |
| --- | --- |
| #531 | Exact source/document/revision grouping; incomplete bindings isolated; each proposal retains its own decision. |
| #535 | Bounded ID-only trail; exact back/forward, initiator focus on Clear, independent view state retained. |
| #536 | Exact 8192-bit pair Hamming/dot distance for verified returned codes only. |
| #537 | Bounded nearest list size/sort and exact returned-memory selection. |
| #538 | Per-node projected/organizational placement and returned status labels. |
| #539 | Read-only comparison of bounded returned recall results and their returned fields. |
| #540 | Bounded in-view recall snapshots with count/rank changes, no inferred trend. |
| #541 | Explicit encoded/source-limit/batch-limit/unavailable status filtering. |
| #542 | Union relationship filter applied to both neighbor list and sphere edges. |
| #543 | Recorded endpoints and traversal direction shown without asserting engine traversal. |
| #544 | Bounded two-hop stored-edge paths with visible omission count. |
| #545 | Neighbor sorts use loaded labels/types/relationship counts/degree. |
| #546 | Exact complete-snapshot census; incomplete source layer stays unknown. |
| #547 | Mobile Map/Details panes preserve camera, selection, and expiry behavior. |
| #548 | Named bounded camera presets preserve selection and overlays. |
| #549 | Named active visual filter chips and clear independent of camera/selection/recall. |
| #550 | Exact ID/full-statement clipboard actions with recoverable feedback. |
| #551 | Correction-event times show qualified local/UTC values; unknown time stays unknown. |
| #552 | Local event-type/text history filtering without engine calls. |
| #553 | Returned bounded field diffs retain before/after, basis, unavailable/truncation state. |
| #554 | Typed field groups retain unknown returned fields. |
| #555 | Local provenance field search without backend requests. |
| #556 | Record timestamps retain raw/UTC/local/timezone distinctions. |
| #557 | Exact requested-memory sphere intent and fresh-read return; native-engine workflow proof. |
| #558 | Returned HTTP(S) locator enumeration and deduplication. |
| #559 | Bounded caller-ID sequence, same-control focus, superseded-read cancellation. |
| #560 | Individually removable applied-filter chips. |
| #561 | Allowlisted 10/25/50/100 page sizes and page reset. |
| #562 | Exact active lifecycle facets with authoritative count/filter contract. |
| #563 | Two returned records compared without winner/ranking or mutation. |
| #564 | Explicit structured record citation copy, separate from full text. |
| #565 | Loading/empty/stale/unavailable states distinguish count certainty and disable stale actions. |
| #566 | Explicit long-statement expansion retains full text in current records. |
| #568 | Returned count/cap boundary separate from stored population. |
| #569 | Session-memory query picker, fill without submit, explicit clear and access/scope reset. |
| #570 | Keyboard movement through exact returned results and active-result feedback. |
| #572 | Separate general inventory and explicit phrase-transfer actions, with honest origin labels. |
| #573 | IME composition cannot submit a search accidentally. |
| #574 | Per-queue read-only counts and filters with independent source contexts. |
| #575 | Mixed timestamp ordering retains unknown values instead of invented dates. |
| #576 | Visible truncation/loaded bounds and supported pagination/loading states. |
| #577 | Selection reconciles by stable identity after queue refresh. |
| #580 | Exact support-change memory read and mounted notice return context. |
| #581 | Mounted mobile queue/detail panes, empty details route, focus/scroll restoration. |
| #582 | Native API/UI exact active facet membership and separate origin/current/page counts; general fallback is explicit. |
| #583 | Stable categories distinguish zero, partial, missing and invalid counts. |
| #584 | Same-overview timestamp with machine-readable local display, pending/failure retention and no invented time. |

Clear selection turns off selection-dependent neighborhood isolation. Camera,
metadata/depth/relationship filters, representation mode and recall overlays are
retained; no-selection isolation is not left enabled behind a disabled control.
Only the initiating Clear control receives return focus. Clearing from the canvas
does not move focus away from it.

The default remains the orbitable BSC memory sphere. Source/entity placements
are organizational, exact BSC comparisons use the verified 8192-bit codes, stored
edges are recorded links, and recall overlays use returned receipts. The 3D
projection is not a physical SQLite layout or an internal traversal trace.

Executable evidence from the repository root:

```bash
npm --prefix ui run build
npm --prefix ui run test:record-workflows
npm --prefix ui run test:review-inbox
npm --prefix ui run test:lifecycle-overview
npm --prefix ui run test:atlas:appearance
node ui/test-browser.cjs
node ui/test-brain-cancellation.cjs
python -m unittest tests.test_local_ui_dashboard tests.test_knowledge_sources tests.test_atlas_representations tests.test_correction_diff
python -m mkdocs build --strict
python scripts/check_docs.py
```

CI uses the pinned Python/browser runtimes; local disposable tests can set
`PALIMPSEST_TEST_PYTHON` to the intended interpreter. Generated UI assets are
rebuilt from these sources. The approved twelve lifecycle scene baselines are
retained, rather than replaced by newly generated source-evidence screenshots.

Hosted browser CI caught a missing successful-query label in the extracted
Search summary while a subsequent request was pending. The summary again names
its successful query alongside the count/cap; the existing search-retention
regression passed success, pending, 503, explicit retry, replacement, and 403
withdrawal. The full knowledge browser group also passed against the integrated
source, including the disposable real-engine indexing/review/disconnect flow.
