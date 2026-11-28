const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const source = fs.readFileSync(path.join(__dirname, 'src/atlas-node-surface.mjs'));
  const server = http.createServer((request, response) => {
    if (request.url === '/atlas-node-surface.mjs') {
      response.writeHead(200, { 'content-type': 'text/javascript; charset=utf-8' });
      response.end(source);
      return;
    }
    response.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
    response.end('<!doctype html><canvas id="scene" width="320" height="120"></canvas>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    const pixels = await page.evaluate(async () => {
      const { paintNodeSurface } = await import('/atlas-node-surface.mjs');
      const canvas = document.querySelector('#scene');
      const ctx = canvas.getContext('2d');
      const visual = { hue: 210, saturation: 70, lightness: 50, alpha: 1 };
      for (const [type, x, provenance] of [
        ['memory', 40, 'verified'],
        ['memory', 105, 'legacy'],
        ['repository', 185, 'verified'],
        ['document', 265, 'verified'],
      ]) {
        paintNodeSurface(ctx, {
          x, y: 60, radius: 28, node: { type, provenance }, visual,
        });
      }
      const sample = (x, y) => [...ctx.getImageData(x, y, 1, 1).data];
      return {
        center: sample(40, 60),
        highlight: sample(29, 48),
        lowerRim: sample(40, 84),
        legacyCenter: sample(105, 60),
        legacyRim: sample(105, 32),
        repositoryCenter: sample(185, 60),
        repositoryOuterCorner: sample(157, 32),
        documentCenter: sample(265, 60),
        documentFoldCutout: sample(292, 32),
        documentLowerCorner: sample(292, 86),
      };
    });
    const luminance = ([r, g, b]) => 0.2126 * r + 0.7152 * g + 0.0722 * b;
    assert(pixels.center[3] > 245, 'approved sphere core is filled and opaque');
    assert(luminance(pixels.highlight) > luminance(pixels.center) + 12,
      'upper-left surface has a directional specular highlight');
    assert(luminance(pixels.lowerRim) < luminance(pixels.center) - 12,
      'lower sphere edge has visible depth shading');
    assert.equal(pixels.legacyCenter[3], 0, 'legacy record remains hollow');
    assert(pixels.legacyRim[3] > 0, 'legacy outline remains visible');
    assert(pixels.repositoryCenter[3] > 245);
    assert.equal(pixels.repositoryOuterCorner[3], 0, 'repository retains a diamond silhouette');
    assert(pixels.documentCenter[3] > 245);
    assert.equal(pixels.documentFoldCutout[3], 0, 'document has a folded upper corner');
    assert(pixels.documentLowerCorner[3] > 245, 'document silhouette remains a beveled square');
    console.log('PASS atlas node surface: directional sphere pixels, hollow legacy, distinct repository/document silhouettes');
  } finally {
    await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
