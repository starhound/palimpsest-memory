'use strict';
const { chromium } = require('playwright');
const { spawn } = require('node:child_process');
const path = require('node:path');
const readline = require('node:readline');
const assert = require('node:assert/strict');

(async () => {
  const child = spawn(process.env.PALIMPSEST_TEST_PYTHON || 'python',
    ['-u', '-m', 'tests.oidc_browser_fixture', '--management'],
    { cwd: path.resolve(__dirname, '..'), stdio: ['pipe', 'pipe', 'pipe'] });
  let stderr = '';
  child.stderr.on('data', data => { stderr += data; });
  const exited = new Promise(resolve => child.on('exit', resolve));
  const lines = readline.createInterface({ input: child.stdout });
  let browser;
  try {
    const fixture = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('fixture timeout ' + stderr)), 15000);
      lines.once('line', line => { clearTimeout(timer); resolve(JSON.parse(line)); });
    });
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'],
      ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE } : {}) });
    const context = await browser.newContext({ ignoreHTTPSErrors: true });
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(fixture.origin);
    await page.getByRole('link', { name: 'Continue with Authentik', exact: true }).click();
    await page.getByRole('button', { name: 'Integrations', exact: true }).waitFor();
    const results = await page.evaluate(async () => {
      const post = async (name, body) => {
        const response = await fetch('/api/' + name, { method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Palimpsest-UI': '1' }, body: JSON.stringify(body) });
        return { status: response.status, body: await response.json() };
      };
      const status = await post('knowledge', { operation: 'knowledge_status', args: {} });
      const configured = await post('source-oauth-configure', { provider: 'onedrive',
        client_id: '11111111-2222-3333-4444-555555555555', tenant: 'common' });
      const accounts = await post('knowledge', { operation: 'source_accounts', args: {} });
      return { status, configured, accounts };
    });
    assert.equal(results.status.status, 200);
    assert.equal(results.status.body.can_manage, true);
    assert.equal(results.status.body.management_authentication, 'sso');
    assert.equal(await page.locator('input[type=password]').count(), 0, 'SSO management does not request a local management code');
    assert.equal(results.configured.status, 200);
    assert.equal(results.configured.body.configured, true, 'SSO admin can save optional Microsoft app configuration');
    const microsoft = results.accounts.body.providers.find(provider => provider.provider === 'onedrive');
    assert.equal(microsoft.authorization_method, 'microsoft-device-code');
    assert.equal(microsoft.capabilities.can_authorize, true);
    assert.deepEqual(errors, []);
  await require('./workspace-navigation.cjs').assertSafeRouteStorage(page);    assert.equal(await page.evaluate(() => localStorage.length + Object.keys(sessionStorage).filter(key=>key!=='palimpsest-view').length), 0);
    console.log('PASS signed TLS OIDC admin group grants bounded source management: browser Microsoft setup, no local management code or provider consent');
  } finally {
    if (browser) await browser.close();
    child.stdin.end('stop\n');
    const code = await Promise.race([exited, new Promise(resolve => setTimeout(() => resolve(null), 7000))]);
    if (code === null) { child.kill('SIGKILL'); throw new Error('fixture cleanup timeout ' + stderr); }
    assert.equal(code, 0, stderr);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
