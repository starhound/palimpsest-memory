# Lifecycle count and navigation evidence

Issues #582–584 share the overview snapshot; active inventory is a separate
population from historical lifecycle/maintenance aggregates and eligible recall.

- `test-lifecycle-overview.mjs` checks stable categories, explicit zero versus
  omitted/invalid counts, partial/unavailable coverage, exact-filter contract
  admission, count-consistent facets, and valid/missing/refreshing timestamps.
- `test-lifecycle-overview-browser.cjs` checks those rendered distinctions, all
  four supported active facet navigation intents (including a zero count),
  honest general-library fallback, machine-readable snapshot time, pending-time
  retention, a later successful sample, no network writes, and reflow at
  1280/768/360/320 CSS pixels. This is a synthetic component fixture.
- `tests.test_local_ui_dashboard` checks the authoritative active snapshot's
  `active-inventory-exact-v1` marker, normalized filter names and counts, exact
  facet membership, unsupported-state empty results, and historical separation.
- `tests.lifecycle_ui_fixture` supplies a disposable real Service/HTTP/viewer
  containing active and historical facts for the forthcoming combined Library
  intent test. No production content, provider grant or indexing is involved.

`test-lifecycle-library-browser.cjs` now proves the combined destination against a
real disposable Service/HTTP/viewer: all four exact facet counts match returned
membership, historical rows are excluded, unrelated saved filters are cleared,
the origin count stays distinct from returned totals/page size, failed refresh
retains the overview timestamp, and successful refresh updates it. It also opens
the exact inspected record in the completed default BSC sphere, verifies the
stored-edge overlay, and returns to that inspector and its original Library text
filter without a content write.

```bash
npm --prefix ui run build
npm --prefix ui run test:lifecycle-overview
python -m unittest tests.test_local_ui_dashboard
```
