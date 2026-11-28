const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { chromium } = require('playwright');

(async () => {
  const runtimeRoot = process.env.BROWSER_RUNTIME_ROOT || `${process.env.RUNNER_TEMP}/palimpsest-browser-libs`;
  const fontconfig = path.join(runtimeRoot, 'libroot/usr/bin/fc-match');
  assert(fs.existsSync(fontconfig), `rootless fontconfig binary is missing: ${fontconfig}`);
  const matched = spawnSync(fontconfig, ['-f', '%{file}', 'Liberation Sans'], { encoding: 'utf8' });
  assert.equal(matched.status, 0, `fontconfig failed: ${matched.stderr}`);
  assert(matched.stdout.startsWith(`${runtimeRoot}/libroot/`), `font was not loaded from rootless artifact: ${matched.stdout}`);
  let browser;
  try {
    const started = Date.now();
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage();
    await page.setContent('<!doctype html><style>body{font-family:"Liberation Sans",sans-serif}</style><p id="probe">Palimpsest browser runtime</p>');
    const rendered = await page.locator('#probe').evaluate(async element => {
      await document.fonts.ready;
      await document.fonts.load('16px "Liberation Sans"');
      const style = getComputedStyle(element);
      const canvas = document.createElement('canvas');
      const context = canvas.getContext('2d');
      context.font = style.font;
      return { loaded: document.fonts.check('16px "Liberation Sans"'), width: context.measureText(element.textContent).width };
    });
    assert.equal(rendered.loaded, true);
    assert(rendered.width > 100, `font rendered an implausible width: ${rendered.width}`);
    console.log(JSON.stringify({ browser: 'chromium', font: 'Liberation Sans', font_path: matched.stdout,
      text_width: rendered.width, launch_and_render_ms: Date.now() - started }));
  } finally {
    if (browser) await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
