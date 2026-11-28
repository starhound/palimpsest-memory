const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { chromium } = require('playwright');

const ui = __dirname;
const buildDir = fs.mkdtempSync(path.join(os.tmpdir(), 'palimpsest-search-retention-'));
const overview = {
  health: { status: 'ok', namespace: 'fixture', workspace: 'search-test', version: 'fixture' },
  inventory: { total_active: 0, by_category: {}, by_provenance: {}, by_visibility: {} },
  lifecycle: { counts: {}, provenance: {}, stale: {}, conflicts: {}, evidence: {}, candidates: {} },
  maintenance: { actions: [] },
  backend: { configured_memory_backend: 'fixture', components: { vector: 'disabled' } },
  limitations: [],
};
let secondResponse;
let secondStartedResolve;
const secondStarted = new Promise(resolve => { secondStartedResolve = resolve; });
let librarySecondResponse;
let librarySecondStartedResolve;
const librarySecondStarted = new Promise(resolve => { librarySecondStartedResolve = resolve; });
let searchCount = 0;
const sourceQueries = [];
let librarySearchCount = 0;
const libraryQueries = [];
let loggedIn = false;

function send(res, status, payload) {
  res.writeHead(status, { 'content-type': 'application/json' });
  res.end(JSON.stringify(payload));
}

const server = http.createServer((req, res) => {
  const pathname = new URL(req.url, 'http://localhost').pathname;
  if (req.method === 'POST' && pathname.startsWith('/api/')) {
    let body = '';
    req.on('data', chunk => { body += chunk; });
    req.on('end', () => {
      let input = {};
      try { input = JSON.parse(body || '{}'); } catch {}
      if (pathname === '/api/login') { loggedIn = true; return send(res, 200, { ok: true }); }
      if (pathname === '/api/overview') return loggedIn ? send(res, 200, overview) : send(res, 401, { error: 'login required' });
      if (pathname === '/api/knowledge') {
        switch (input.operation) {
          case 'knowledge_status':
            return send(res, 200, { status: 'ready', can_manage: true, admin_provisioned: true, capabilities: { can_propose: true } });
          case 'source_accounts':
            return send(res, 200, { accounts: [], providers: [] });
          case 'source_list':
            return send(res, 200, { sources: [] });
          case 'source_graph':
            return send(res, 200, { nodes: [], edges: [] });
          case 'source_memory_list':
            return send(res, 200, { proposals: [] });
          case 'source_search':
            searchCount += 1;
            sourceQueries.push(input.args.query);
            if (input.args.query === 'revoked source query') return send(res, 403, { error: 'source access revoked' });
            if (searchCount === 1) {
              return send(res, 200, { results: [{
                chunk_id: 'first-result',
                source_kind: 'repository',
                revision: 'rev-first',
                content: 'Evidence returned for the first search only.',
                citation: { path: 'guide.md', revision: 'rev-first', line_start: 4, line_end: 6 },
              }] });
            }
            if (searchCount === 2) {
              secondResponse = res;
              secondStartedResolve();
              return;
            }
            return send(res, 200, { results: [{
              source_id: '10000000-0000-4000-8000-000000000001',
              document_id: '20000000-0000-4000-8000-000000000001',
              chunk_id: '30000000-0000-4000-8000-000000000001',
              revision_id: '40000000-0000-4000-8000-000000000001',
              content_hash: 'a'.repeat(64),
              source_kind: 'repository',
              revision: 'opaque-provider-cursor',
              content: 'Evidence returned after retry.',
              citation: { path: 'retry-guide.md', revision: 'opaque-provider-cursor', line_start: 12, line_end: 14 },
            }] });
          default:
            return send(res, 200, {});
        }
      }
      if (pathname === '/api/search') {
        librarySearchCount += 1;
        const query = input.query;
        libraryQueries.push(query);
        if (query === 'library revoked query') return send(res, 403, { error: 'library access revoked' });
        if (librarySearchCount === 2) {
          librarySecondResponse = res;
          librarySecondStartedResolve();
          return;
        }
        const retried = librarySearchCount === 3;
        return send(res, 200, {
          query,
          retrieval_method: 'fixture-search',
          results: [{
            id: retried ? 'library-retry' : 'library-first',
            category: 'general',
            content: retried ? 'Library evidence returned after retry.' : 'Library evidence for the first query.',
            source: retried ? 'library-retry.md' : 'library-first.md',
            location: retried ? 'lines 21–23' : 'lines 2–3',
            revision: retried ? 'rev-library-retry' : 'rev-library-first',
            rank: 1,
          }],
        });
      }
      return send(res, 200, {});
    });
    return;
  }
  if (pathname === '/auth/config') return send(res, 200, { sso: false });
  const relative = pathname === '/' ? 'local_ui.html' : pathname.replace(/^\//, '');
  const file = path.resolve(buildDir, relative);
  if (!file.startsWith(`${buildDir}${path.sep}`) || !fs.existsSync(file) || !fs.statSync(file).isFile()) {
    res.writeHead(404);
    return res.end('not found');
  }
  const type = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : file.endsWith('.svg') ? 'image/svg+xml' : file.endsWith('.png') ? 'image/png' : file.endsWith('.woff2') ? 'font/woff2' : 'text/html';
  res.writeHead(200, { 'content-type': type });
  res.end(fs.readFileSync(file));
});

async function main() {
  execFileSync('npm', ['run', 'build'], { cwd: ui, env: { ...process.env, UI_BUILD_DIR: buildDir }, stdio: 'inherit' });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({
      ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE } : {}),
      headless: true,
      args: ['--no-sandbox'],
    });
    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    const pageErrors = [];
    page.on('pageerror', error => pageErrors.push(error.message));
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.getByLabel('Local login code').fill('fixture');
    await page.getByRole('button', { name: 'Unlock dashboard' }).click();
    await page.getByRole('heading', { name: /Engine overview/ }).waitFor();
    await page.getByRole('button', { name: 'Integrations', exact: true }).click();
    await page.getByRole('heading', { name: 'Provider accounts' }).waitFor();
    const workbench = page.locator('.knowledge-workbench');
    await workbench.locator(':scope > summary').click();
    const queryInput = page.getByLabel('Search authorized sources');

    await queryInput.fill('first query');
    await page.getByRole('button', { name: 'Search sources' }).click();
    await page.getByText('Evidence returned for the first search only.', { exact: true }).waitFor();

    await queryInput.fill('second query');
    await page.getByRole('button', { name: 'Search sources' }).click();
    await secondStarted;
    await page.getByRole('status').filter({ hasText: 'Searching for “second query”. Previous results for “first query” remain visible.' }).waitFor();
    assert.equal(await page.getByText('Evidence returned for the first search only.', { exact: true }).count(), 1,
      'the previous successful passage remains visible while the next search is pending');

    send(secondResponse, 503, { error: 'synthetic search failure' });
    await page.getByRole('status').filter({ hasText: 'Search for “second query” failed: synthetic search failure Showing previous results for “first query”.' }).waitFor();
    assert.equal(await page.getByText('Evidence returned for the first search only.', { exact: true }).count(), 1,
      'failed search does not discard the prior result');
    assert.equal(await page.getByRole('button', { name: 'Retry search' }).count(), 1,
      'failed current query has an explicit retry action');
    assert.equal(await page.getByText('No eligible passages matched this search.', { exact: false }).count(), 0,
      'failure is not misreported as a successful empty result');

    await page.getByRole('button', { name: 'Retry search' }).click();
    await page.getByText('Evidence returned after retry.', { exact: true }).waitFor();
    assert.deepEqual(sourceQueries, ['first query', 'second query', 'second query'],
      'retry submits the current failed query and replaces the prior result only after success');
    await page.getByText('retry-guide.md · Lines 12–14', { exact: true }).waitFor();
    await page.getByText('Indexed revision ID 40000000-0000-4000-8000-000000000001', { exact: true }).waitFor();
    assert.equal(await page.getByText('Evidence returned for the first search only.', { exact: true }).count(), 0,
      'successful retry replaces the stale passage and its citation');
    assert.equal(await page.getByRole('status').filter({ hasText: 'Showing results for' }).count(), 0,
      'successful retry no longer labels the old query as current');

    await queryInput.fill('revoked source query');
    await page.getByRole('button', { name: 'Search sources' }).click();
    await page.getByRole('alert').filter({ hasText: 'Access to source evidence was refused for the current authorized scope.' }).waitFor();
    assert.equal(await page.getByText('Evidence returned after retry.', { exact: true }).count(), 0,
      'a source permission denial withdraws the previously authorized passage');
    assert.equal(await page.getByText('retry-guide.md · Lines 12–14', { exact: true }).count(), 0,
      'a source permission denial also withdraws its citation');
    assert.equal(await page.getByRole('alert').filter({ hasText: 'Previous passages were withdrawn from this view.' }).count(), 1,
      'the denial explicitly retires prior results without associating them with the denied query');
    assert.equal(await page.getByRole('button', { name: 'Retry search' }).count(), 1,
      'denial leaves an explicit search control after withdrawing prior results');
    assert.equal(await queryInput.inputValue(), '', 'session-wide denial clears the old query');
    assert.equal(await page.getByRole('button', { name: 'Retry search' }).isDisabled(), true, 'retry requires freshly entered text and never replays a private query');
    assert.equal(await page.getByRole('button', { name: 'Clear results' }).count(), 0,
      'denied results are already withdrawn rather than waiting for a manual clear');

    await page.getByRole('button', { name: 'Search', exact: true }).click();
    const libraryInput = page.getByLabel('Search evidence');
    const describedBy = await libraryInput.getAttribute('aria-describedby');
    assert(describedBy, 'search input exposes its query limit through an accessible description');
    assert.equal(await page.locator(`[id="${describedBy}"]`).innerText(), 'Maximum 200 characters.');
    await libraryInput.fill('a'.repeat(179));
    const countRegion = page.locator('.search-query-count');
    assert.equal(await countRegion.count(), 1, 'the polite region is mounted before it receives text');
    assert.equal(await countRegion.innerText(), '', 'ordinary queries leave the live region empty');
    assert.equal(await countRegion.getAttribute('aria-live'), 'polite');
    assert.equal(await countRegion.getAttribute('aria-atomic'), 'true');
    await countRegion.evaluate(element => { window.searchCountRegionBeforeThreshold = element; });
    await libraryInput.fill('a'.repeat(180));
    assert.equal(await countRegion.evaluate(element => element === window.searchCountRegionBeforeThreshold), true,
      'the previously empty live region receives the count without being remounted');
    assert.equal(await page.locator('.search-query-count').innerText(), '20 characters remaining (180 of 200).',
      'the polite count begins at the near-limit threshold');
    await libraryInput.fill('a'.repeat(199));
    assert.equal(await page.locator('.search-query-count').innerText(), '1 character remaining (199 of 200).');
    const maximumQuery = 'm'.repeat(200);
    await libraryInput.fill(maximumQuery);
    assert.equal(await page.locator('.search-query-count').innerText(), 'Character limit reached (200 of 200).');
    await libraryInput.pressSequentially('x');
    assert.equal(await libraryInput.inputValue(), maximumQuery,
      'typing past the maximum leaves the existing query intact');
    const existingQuery = 'p'.repeat(190);
    await libraryInput.fill(existingQuery);
    const pasteResult = await libraryInput.evaluate(input => {
      const clipboard = new DataTransfer();
      clipboard.setData('text/plain', 'q'.repeat(20));
      const event = new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: clipboard });
      return { accepted: input.dispatchEvent(event), value: input.value };
    });
    assert.equal(pasteResult.accepted, false, 'an over-limit paste is rejected as a whole');
    assert.equal(pasteResult.value, existingQuery, 'rejected paste preserves the full visible query rather than truncating it');

    await libraryInput.fill('library first query');
    assert.equal(await countRegion.innerText(), '',
      'returning to a short phrase clears the count instead of announcing each ordinary character');
    await page.getByRole('button', { name: 'Run search' }).click();
    await page.getByText('Library evidence for the first query.', { exact: true }).waitFor();
    await libraryInput.fill('library second query');
    await page.getByRole('button', { name: 'Run search' }).click();
    await librarySecondStarted;
    await page.getByRole('status').filter({ hasText: 'Retrieving results for “library second query”. Previous results for “library first query” remain visible.' }).waitFor();
    assert.equal(await page.getByText('Results returned for library first query', { exact: false }).count(), 1,
      'library results remain explicitly attributed to the prior successful query while pending');
    send(librarySecondResponse, 503, { error: 'synthetic library failure' });
    await page.getByRole('status').filter({ hasText: 'Search for “library second query” failed: Collection request unavailable Showing previous results for “library first query”.' }).waitFor();
    assert.equal(await page.getByText('Library evidence for the first query.', { exact: true }).count(), 1,
      'library search failure retains the prior successful result');
    await page.getByRole('button', { name: 'Retry search' }).click();
    await page.getByText('Library evidence returned after retry.', { exact: true }).waitFor();
    assert.deepEqual(libraryQueries, ['library first query', 'library second query', 'library second query'],
      'library retry submits the failed query');
    await page.getByText('library-retry.md · lines 21–23 · rev-library-retry', { exact: true }).waitFor();
    assert.equal(await page.getByText('Library evidence for the first query.', { exact: true }).count(), 0,
      'library retry atomically replaces the retained passage and citation');

    await libraryInput.fill('library revoked query');
    await page.getByRole('button', { name: 'Run search' }).click();
    await page.getByRole('status').filter({ hasText: /Search for “library revoked query” failed:/ }).waitFor();
    assert.equal(await page.getByText('Library evidence returned after retry.', { exact: true }).count(), 0,
      'a library permission denial withdraws previously authorized evidence');
    assert.equal(await page.getByText('library-retry.md · lines 21–23 · rev-library-retry', { exact: true }).count(), 0,
      'a library permission denial also withdraws its citation');
    assert.equal(await page.getByRole('status').filter({ hasText: 'There are no earlier results to show.' }).count(), 1,
      'the denied library query is not associated with the old results');
    assert.equal(await page.getByRole('button', { name: 'Retry search' }).count(), 1,
      'the denied library query remains retryable');
    assert.deepEqual(pageErrors, []);
    console.log('PASS source and library search retention: success → pending → transient failure, retry, citation replacement, permission-denial withdrawal, and clear');
  } finally {
    secondResponse?.destroy();
    librarySecondResponse?.destroy();
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
    fs.rmSync(buildDir, { recursive: true, force: true });
  }
}

main().catch(error => { console.error(error.stack || error.message); process.exitCode = 1; });
