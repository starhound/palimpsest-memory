# React dashboard development

The engine runtime remains Python. Node builds the committed React assets only;
no CDN, external font, analytics or Node service is needed in production.

```sh
cd ui
npm ci --ignore-scripts
npm run build
npx playwright install chromium
npm test
```

Commit source, lockfile and generated assets together. `npm test` uses real
Chromium with synthetic HTTP responses. It checks desktop/mobile navigation,
pagination, filters, escaped record text, detail keyboard closure, search,
provider errors, logout and reduced-motion mode. This is NOT live backend proof.
Live acceptance must independently enumerate all scoped IDs, compare counts,
check real details, verify auth/refusal and exercise the deployed bundle.

React and other third-party license notices are included in the JS bundle's
linked LEGAL file. npm is not installed by engine CI or the runtime image.

## Isolated insights handoff (no runtime asset writes)

The insights slice owns only `ui/`, so its committed minified handoff is under
`ui/dist/`, not the adapter's packaged runtime assets. Reproduce and exercise it:

```sh
cd ui
npm ci --ignore-scripts
UI_BUILD_DIR=dist npm run build
UI_SITE_DIR=dist npm test
```

Use `PLAYWRIGHT_CHROMIUM_EXECUTABLE` for an already installed Chromium if needed.
The browser test serves that exact build on an ephemeral loopback port with
synthetic data; it never contacts production. The ordinary build command still
targets `adapters/` for the separate authorized integration/package step. This
handoff does not replace those runtime assets or deploy anything.

Insights checks include SVG accessible names, exact table counts, keyboard table
disclosure, sparse months, empty state, long/untrusted labels, desktop/mobile
overflow and actual reduced-motion computed styles, in addition to login and
the existing browse/search regressions.


## Projects browser acceptance

The Projects tab is a read-only alias allowlist, not browser filesystem access.
After the frontend build, execute from the source repository root:

```bash
PYTHONPATH=. python ui/test-projects.py
```

This uses disposable Git/SQLite and two real loopback servers, the authenticated
HTTP engine and Python viewer, rather than mocked API routes. It covers fresh
browser login, alias selection, cited inventory, task snippets and resolved test suggestions, same-file stale withholding in overview/context,
path refusal, desktop/mobile width and logout revocation. Five prespecified warm
browser -> proxy -> HTTP timings include JSON body parsing; they do not measure
Cloud Hermes relay latency, provider/model overhead or stable p95 performance.
It never opens the production database or indexes a real operator repository.

Observed isolated two-file fixture (2026-10-30): 5 sequential warm
requests, 0 errors, p50 21.5 ms, maximum
23.9 ms; each serialized response was 1288 bytes.
No comparator, production corpus, model task outcome, relay measurement or
stable population-tail claim is implied. The executable test emits fresh values.

Task-context extension (2026-10-30): five prespecified sequential warm requests
through the real browser → viewer → authenticated HTTP fixture had 0 errors,
p50 32.5 ms and maximum 33.7 ms; response objects ranged from 1939 to 1941 bytes
(including variable timing metadata). These are disposable two-file fixture
measurements, not a comparator, Cloud relay result, population-tail guarantee or
model task gain. The runner emits `CONTEXT_BENCHMARK` separately from overview
measurements. Reproduce both with the command above. The Python proxy regression
also proves enabled legacy auto-refresh cannot implicitly index via authenticated
reads, while explicit authorized refresh still makes the changed symbol available:

```bash
PYTHONPATH=. python -m unittest tests.test_local_ui_context -v
```

## Brain-map design review prototype (#255)

This **fixture-only** interface study is separate from the authenticated dashboard.
It does not open SQLite, call an API, load credentials or display production data.
From the repository root, serve only its directory on loopback:

```sh
python -m http.server 8099 --bind 127.0.0.1 --directory ui/prototypes/brain-map
```

Open `http://127.0.0.1:8099/`. Stop the server with Ctrl-C when finished.
The [prototype guide](prototypes/brain-map/README.md) includes desktop/mobile
screenshots, controls, evidence boundaries and unmet real-data integration gates.
Run `npm run test:brain` from `ui/` after the ordinary dependency/browser setup;
`npm test` includes the same gate. No visual reference baseline is locked.

## Authenticated constellation experience

The Brain map tab now renders the bounded `brain-map-v1` read contract from the
real Service → authenticated HTTP → Python viewer. It is not the fixture-only
prototype above. Search explicitly; BSC computation remains opt-in. Typed shapes
and a legend distinguish memories, entity tags, provenance records, and computed
BSC representations. Coordinates, force layout, rings and grouping are decorative,
not similarity scores, ownership boundaries, evidence strength, or truth ratings.

- Drag empty map space / use focused-map arrow keys to pan; zoom buttons and
  Reset view are keyboard operable. Node hover/keyboard labels expose meaning.
- Type groups have exact returned counts and explicit hide/expand controls;
  hiding a type removes incident edges in both visual and nonvisual views. This
  is presentation grouping, **not** merged memories or semantic BSC bundling.
- Select a memory to reuse the authenticated inspector. No neighbor reads are
  triggered. Other nodes show only returned relation names/bases; selected BSCs
  expose the first 128 literal bits of the actual returned 8,192-bit encoding.
- The searchable node table and text edge list represent the same returned
  sample. Empty/error states never manufacture nodes. Partial samples are labeled.
- Optional **illustrative flow** is decorative, never recorded retrieval activity.
  It starts off for a fresh browser. Pause freezes SVG pulses and CSS breathing;
  layout is static between deliberate changes. Reduced-motion always overrides it.
  Speed choices are 0.5×/1×/2×. Only version/booleans/speed are persisted under
  `palimpsest.brain.motion.v1`; no query, IDs, content, cookie, token, or credential
  is stored. Storage refusal safely disables persistence, not graph access.
- The BSC lab is explicitly `xor-bind-demo-v1`, dimension 8: literal synthetic
  symbol/role operands demonstrate XOR reversibility. It accepts only eight bits,
  cannot resolve arbitrary memory IDs, and never executes live retrieval.

### Bounds and remaining contracts

The viewer already asks for at most 60 nodes / 100 edges / 12,000 serialized bytes
from ten admitted query matches. The client validates IDs/counts/endpoints and
accepts at most 200 nodes / 400 edges. Rendering is capped at 120 nodes / 240 edges,
64 deterministic relaxation iterations, and 48 decorative pulses. Above render
capacity the complete returned sample remains in a table; no graph is silently
called exhaustive. No per-frame force simulation runs. Layout sorting by stable
IDs makes refresh independent of server array ordering. Graph requests are bound
to the mounted scope, query/BSC settings and generation; stale replies are ignored.

Current graph nodes do not carry stale/conflict/provenance classification badges;
the inspector remains the source for those values (#262). Recorded activity and
historical replay require authorized telemetry #289 (#258/#263); no endpoint or
invented event stream is substituted. General metadata clustering and progressive
neighborhood/viewport LOD remain follow-ups (#261/#264); type grouping and hard
render limits are delivered foundations, not claims of satisfying every criterion.

### Reproduce and review

`npm test` includes model tests and both new Chromium gates. The experience test
uses a **disposable actual backend**, checks keyboard inspector restoration,
scoped counts, 320/390/1440px widths, motion persistence/pause/reduced-motion,
BSC bit display and invalid operands. The states test explicitly uses synthetic
route responses for capacity, malicious labels, provider errors and response
reordering, then returns to the actual fixture for deletion/selection checks.
Neither opens the production database.

Review screenshots: [desktop](reviews/neural-map/desktop.png),
[mobile](reviews/neural-map/mobile.png), [320px](reviews/neural-map/narrow.png).
These are disposable fixture screenshots, not production corpus evidence or a
claim of human visual approval. The maximum-size browser fixture writes five
warm synthetic settle measurements to `.palimpsest/evidence/brain-render-fixture.json`
with a prespecified 1,500ms per-load bound. That includes Playwright input/render
settling; it is not production retrieval latency, an FPS guarantee, a comparative
benchmark, or a stable population p95. CI reruns the measurement.
