# Memory constellation · review prototype

**Synthetic fixture only. Not deployed or connected to the engine.**

![Desktop prototype](desktop.png)

[Full mobile screenshot](mobile.png)

Serve from the repository root:

```sh
python -m http.server 8099 --bind 127.0.0.1 --directory ui/prototypes/brain-map
```

Open http://127.0.0.1:8099/. No build, external font, CDN, network API or
production credential is required. This is intentionally not a dashboard tab
until the scoped API and real-data integration have passed their own gates.

## Explore

- Zoom with +/- or the wheel; drag background to pan, or use the arrow buttons.
- Select a node by click, keyboard Enter/Space, or the equivalent node-list button.
- Hover for its complete synthetic label and lifecycle state.
- Reset restores the decorative force layout viewport.
- Pulses start paused. Play/pause and speed affect illustration only. OS reduced
  motion disables pulses, including when the preference changes mid-session.

Ten nodes have explicit memory/entity/citation/experimental-BSC types. Eight
links are authored in `fixture()` and are **not observed real relationships**.
The dashed BSC link is an educational association, not a materialized vector.
Seed 29 and 160 bounded force-relaxation steps give repeatable coordinates;
distance, brightness and edge length indicate neither truth nor evidence strength.
Stale/conflicted/unverified are authored labels, not computed policy decisions.
BSC means **Binary Spatter Codes**, not trained neural embeddings. No BSC scoring,
vector computation or current retrieval routing is measured here.

## Verification and boundaries

```sh
cd ui
npm ci --ignore-scripts
npx playwright install chromium
npm run test:brain
```

Node tests cover fixture identity/endpoints and deterministic finite layout
without evidence mutation. Real Chromium opens a disposable loopback static
server, checks the rendered ten/eight population, selection, keyboard, zoom,
pan controls, animation controls, reduced motion, 1440/390px overflow, and no
external requests; it writes the screenshots above. These are review artifacts,
not pixel-locked acceptance baselines. Existing dashboard/browser regressions
run independently in `npm test`. Screenshots do not certify production UI/auth.

Next: user visual review/polish; scoped graph API #254, real node inspection #256,
full motion/nonvisual accessibility acceptance #259/#260 and rendering ceilings
#264. Real pulses #258 require opt-in trusted event telemetry #289. Do not infer
that these broader tickets are completed by this small fixture.
