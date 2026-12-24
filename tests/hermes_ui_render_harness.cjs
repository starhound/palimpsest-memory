'use strict';
// Renders the Hermes dashboard bundle with real React in headless Chrome against a
// stand-in for the dashboard SDK (React + fetchJSON). Synthetic data only; prints
// one JSON object of observations for the Python test to assert on.
const fs = require('fs');
const path = require('path');
const {REACT_ROOT, PLAYWRIGHT_CORE, CHROME, BUNDLE, DESKTOP} = process.env;
const {chromium} = require(PLAYWRIGHT_CORE);
const read = rel => fs.readFileSync(path.join(REACT_ROOT, rel), 'utf8');
const libs = {
  react: read('react/cjs/react.development.js'),
  scheduler: read('scheduler/cjs/scheduler.development.js'),
  'react-dom': read('react-dom/cjs/react-dom.development.js'),
  'react-dom/client': read('react-dom/cjs/react-dom-client.development.js'),
};
const loader = `window.process={env:{NODE_ENV:'development'}};window.__defs={};window.__mods={};
function __req(n){ if(n==='react-dom/client'||n in window.__defs){ if(!window.__mods[n]){const m={exports:{}};window.__mods[n]=m;window.__defs[n](__req,m,m.exports);} return window.__mods[n].exports;} throw new Error('missing '+n); }
`;
const defs = Object.entries(libs).map(([n, src]) => `window.__defs[${JSON.stringify(n)}]=function(require,module,exports){${src}\n};`).join('\n');
const bundle = fs.readFileSync(BUNDLE, 'utf8');
const desktop = fs.readFileSync(DESKTOP, 'utf8')
  .replace(/import \{ROUTES_AREA,SIDEBAR_NAV_AREA\} from '@hermes\/plugin-sdk';/, "const ROUTES_AREA='routes',SIDEBAR_NAV_AREA='nav';")
  .replace(/import \{createElement as h,useEffect,useState,useRef\} from 'react';/, "const {createElement:h,useEffect,useState,useRef}=__req('react');")
  .replace('export default', 'window.__desktop=');
if (/\bimport\b.*from|export default/.test(desktop)) throw new Error('desktop transform incomplete');
const day = n => `2026-12-${String(n).padStart(2, '0')}T10:00:00+00:00`;
const rows = Array.from({length: 20}, (_, i) => ({id: String(i + 10).padStart(2, '0').repeat(16), content: `Synthetic memory ${i + 1}`, category: 'preference',
  source: 'hermes-native', revision: i + 1, updated_at: day(1 + (i % 9)), entities: i === 0 ? ['tea'] : []}));
const searchRow = {...rows[0], lexical_rank: 1, semantic_rank: 2, embedding_score: 0.5, bsc_similarity: 0.25, entity_score: 1, retrieval_method: 'synthetic-method-v1'};
const health = {status: 'ok', embedding_dimension: 768};
const cognition = {state: 'needs_configuration'};
const usage = {schema: 'palimpsest-usage-v1', started_at: '2026-12-15T00:00:00+00:00', bucket_seconds: 300,
  windows: {last_hour: {search: {calls: 3, ok: 2, empty: 1, errors: 0, mean_ms: 11}}, last_24h: {}, since_start: {}}};
const history = [{revision: 1, updated_at: '2026-12-01T10:00:00+00:00'}, {revision: 2, updated_at: '2026-12-02T10:00:00Z'}];

const scenarios = {
  browse: {routes: {'/library': {results: rows, next_offset: 20}, '/health': health, '/usage': usage,
    '/inspect': {...rows[2], revisions: history, conflict: 'Conflict resolved'}}},
  search: {routes: {'/library': {results: rows, next_offset: 20}, '/health': health, '/usage': usage,
    '/search': {results: [searchRow], retrieval_status: 'supported', evidence: {records: {[rows[0].id]: [{revision: 1, stale_status: 'current', review_status: 'unreviewed'}]}, truncated: false}},
    '/inspect': {...rows[0], revisions: history}}},
  search_empty: {routes: {'/library': {results: rows, next_offset: null}, '/health': health, '/usage': usage,
    '/search': {results: [], retrieval_status: 'insufficient_evidence', abstention_reason: 'no_eligible_evidence'}}},
  library_empty: {routes: {'/library': {results: [], next_offset: null}, '/health': health, '/usage': usage}},
  unavailable: {routes: {'/library': 'FAIL_ONCE', '/health': health, '/usage': usage}, okLibrary: {results: rows.slice(0, 2), next_offset: null}},
  partial: {routes: {'/library': {results: rows.slice(0, 2), next_offset: null}, '/health': 'FAIL', '/usage': 'FAIL'}},
  partial_search: {routes: {'/library': {results: rows, next_offset: null}, '/health': health, '/usage': usage,
    '/search': {results: [searchRow], retrieval_status: 'insufficient_evidence', evidence: {records: {}, truncated: true}}}},
  xss: {routes: {'/library': {results: [{...rows[0], content: '<img src=x onerror=window.__pwned=1>'}], next_offset: null}, '/health': health, '/usage': usage}},
};

async function run(browser, name, mode = 'dashboard') {
  const scenario = scenarios[name];
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.setContent('<!doctype html><html><body><div id="root"></div></body></html>');
  await page.evaluate(({scenario, cognition}) => {
    window.__calls = []; window.__failed = {};
    window.__HERMES_PLUGIN_SDK__ = {fetchJSON: async (url, init) => {
      const clean = url.replace('/api/plugins/palimpsest', ''), key = clean.split('?')[0];
      let answer = scenario.routes[key];
      if (key === '/cognition/status') answer = cognition;
      window.__calls.push({path: clean, method: (init && init.method) || 'GET'});
      if (key === '/cognition/preview') {
        const body = JSON.parse(init.body);
        if (init.method !== 'POST' || Object.keys(body).join() !== 'query') throw new Error('bad request');
        if (body.query === 'paper' && window.paperSeen) throw new Error('private details');
        if (body.query === 'paper') window.paperSeen = true;
        if (body.query === 'delay') await new Promise((resolve, reject) => { window.gate = {resolve, reject}; });
        return {refs: [{id: 'ab'.repeat(16), revision: 'cd'.repeat(32)}]};
      }
      if (answer === 'FAIL') throw new Error('unavailable');
      if (answer === 'FAIL_ONCE') { if (!window.__failed[key]) { window.__failed[key] = true; throw new Error('unavailable'); } answer = scenario.okLibrary; }
      if (answer === undefined) throw new Error('unrouted ' + clean);
      return JSON.parse(JSON.stringify(answer));
    }};
    window.__HERMES_PLUGINS__ = {register: (n, c) => { window.__component = c; }};
  }, {scenario, cognition});
  await page.addScriptTag({content: loader + defs});
  await page.evaluate(() => { window.__HERMES_PLUGIN_SDK__.React = __req('react'); });
  if (mode === 'desktop') {
    await page.addScriptTag({content: desktop});
    await page.evaluate(() => {
      const pages = [];
      window.__desktop.register({rest: (p, o) => window.__HERMES_PLUGIN_SDK__.fetchJSON('/api/plugins/palimpsest' + p, o && o.body ? {...o, body: JSON.stringify(o.body)} : o),
        registerMany: list => pages.push(...list)});
      window.__registered = pages.map(x => ({id: x.id, area: x.area, path: x.data.path}));
      const R = window.__HERMES_PLUGIN_SDK__.React, Page = pages.find(x => x.id === 'page');
      __req('react-dom/client').createRoot(document.getElementById('root')).render(R.createElement(Page.render));
    });
  } else {
    await page.addScriptTag({content: bundle});
    await page.evaluate(() => {
      const root = __req('react-dom/client').createRoot(document.getElementById('root'));
      window.dashboardRoot = root;
      root.render(window.__HERMES_PLUGIN_SDK__.React.createElement(window.__component));
    });
  }
  const settle = () => page.waitForFunction(() => { const s = document.querySelector('[data-state]'); return s && s.dataset.state !== 'loading'; });
  await settle();
  const snap = () => page.evaluate(() => ({
    state: document.querySelector('[data-state]')?.dataset.state, status: document.querySelector('[data-state]')?.textContent,
    nextSteps: [...document.querySelectorAll('[data-testid=next-step]')].map(n => n.textContent),
    searched: document.querySelector('[data-testid=searched]')?.textContent || null,
    freshness: document.querySelector('[data-testid=freshness]')?.textContent || null,
    why: [...document.querySelectorAll('.pm-why,[data-testid=why]')].map(n => n.textContent),
    revisions: document.querySelector('[data-testid=revisions]')?.textContent || null,
    badge: document.querySelector('.pm-badge')?.textContent, rowCount: document.querySelectorAll('details:not(.pm-usage)').length,

    body: document.body.textContent, images: document.querySelectorAll('img').length,
    calls: window.__calls.map(c => `${c.method} ${c.path}`)}));
  const out = {name, initial: await snap()};
  const clickButton = async (label, scope = 'document') => {
    await page.evaluate(([text]) => { const b = [...document.querySelectorAll('button')].find(x => x.textContent === text && !x.disabled); if (!b) throw new Error('no button ' + text); b.click(); }, [label]);
  };
  const stable = () => page.waitForTimeout(150);
  if (name === 'browse' && mode === 'dashboard') {
    await page.evaluate(() => { const d = [...document.querySelectorAll('.pm-grid > details')][2]; d.open = true; });
    await page.evaluate(() => [...document.querySelectorAll('button')].filter(x => x.textContent === 'Inspect revisions')[2].click());
    await stable(); out.afterFirstInspect = await snap();
    const input = page.getByLabel('Cognition preview query');
    const box = page.getByRole('region', {name: 'Cognition preview'});
    const startDelayed = async () => {
      await page.evaluate(() => { window.gate = null; });
      await input.fill('delay'); await clickButton('Preview');
      await page.waitForFunction(() => !!window.gate);
    };
    const flush = () => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
    await input.fill('paper'); await clickButton('Preview');
    await box.locator('li').waitFor(); out.preview = await snap();
    // Retry without editing: clearing on edit must not mask a failed retry.
    await clickButton('Preview'); await box.getByRole('status').waitFor(); out.denial = await snap();
    await clickButton('Browse all'); await box.getByRole('status').waitFor({state:'detached'});
    await startDelayed(); await input.fill('different'); await page.evaluate(() => window.gate.resolve());
    await flush(); out.late = await snap();
    await startDelayed(); await clickButton('Browse all'); await settle();
    await page.evaluate(() => window.gate.resolve()); await flush(); out.reload = await snap();
    await startDelayed(); await input.fill('edited'); await page.evaluate(() => window.gate.reject(new Error('late')));
    await flush(); out.lateError = await snap();
    await startDelayed(); await page.evaluate(() => { window.dashboardRoot.unmount(); window.gate.resolve(); });
    await flush(); out.unmounted = await page.locator('#root').innerHTML();
  }
  if (name === 'search') {
    await page.fill('input[aria-label="Search memories"]', 'tea');
    await clickButton('Search'); await settle(); await stable();
    out.afterSearch = await snap();
    await clickButton('Inspect top result'); await stable();
    out.afterInspectTop = await snap();
  }
  if (name === 'search_empty') {
    await page.fill('input[aria-label="Search memories"]', 'nothing');
    await clickButton('Search'); await settle(); await stable();
    out.afterSearch = await snap();
    await clickButton('Browse all'); await settle(); await stable();
    out.afterBrowse = await snap();
  }
  if (name === 'unavailable') {
    await clickButton('Retry'); await settle(); await stable();
    out.afterRetry = await snap();
  }
  if (name === 'partial_search') {
    await page.fill('input[aria-label="Search memories"]', 'tea');
    await clickButton('Search'); await settle(); await stable();
    out.afterSearch = await snap();
  }
  if (mode === 'desktop' && name === 'browse') {
    await page.evaluate(() => [...document.querySelectorAll('button')].filter(x => x.textContent === 'Inspect revisions')[2].click());
    await stable(); out.afterFirstInspect = await snap();
  }
  await stable();
  out.registered = await page.evaluate(() => window.__registered || null);
  out.final = await snap(); out.errors = errors;
  await page.close();
  return out;
}

(async () => {
  const browser = await chromium.launch({executablePath: CHROME, args: ['--no-sandbox']});
  const results = {};
  try {
    for (const name of Object.keys(scenarios)) results[name] = await run(browser, name);
    for (const name of ['browse', 'search', 'search_empty', 'unavailable', 'partial_search', 'xss']) results['desktop_' + name] = await run(browser, name, 'desktop');
  }
  finally { await browser.close(); }
  process.stdout.write(JSON.stringify(results));
})().catch(e => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
