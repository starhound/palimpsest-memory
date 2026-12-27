// After installing ui dependencies and Playwright Chromium, serve site/ and run
// node docs/check-reader.cjs http://127.0.0.1:8877/ (or pass the site mount URL).
const { chromium } = require(
    require("node:module")
      .createRequire(
        require("node:path").resolve(__dirname, "../ui/package.json"),
      )
      .resolve("playwright"),
  ),
  assert = require("node:assert/strict");
(async () => {
  let b = await chromium.launch({ executablePath: process.env.CHROME_BIN });
  try {
    const root = process.argv[2] || "http://127.0.0.1:8877/";
    for (const width of [1440, 390, 320]) {
      const p = await b.newPage({ viewport: { width, height: 900 } });
      p.setDefaultTimeout(6000);
      const errors = [];
      p.on("pageerror", (e) => errors.push(e.message));
      const snap = async () => {
        await p.evaluate(() => document.fonts.ready);
        assert.equal(
          await p.evaluate(() => document.documentElement.scrollWidth),
          width,
        );
      };
      await p.goto(root + "reference/operations/");
      const f = p.locator(".pm-filter"),
        q = f.locator("input"),
        n = p.locator("article h2:visible");
      await f.waitFor();
      const total = await p.locator("article h2").count();
      assert.ok(total > 0);
      assert.equal(await n.count(), total);
      await f.locator("select").first().selectOption("admin");
      assert.equal(await n.count(), 8);
      await f.locator("select").last().selectOption("false");
      assert.equal(await n.count(), 4);
      await snap();
      await q.fill("unmatched_operation_000");
      assert.equal(await n.count(), 0);
      await f.locator("button").click();
      assert.equal(await n.count(), total);
      await q.fill("request_id");
      assert.ok((await n.count()) > 0);
      await q.fill("candidate approve");
      assert.equal(await n.count(), 2);
      await q.fill("candidate_approve");
      assert.equal(await n.count(), 1);
      await q.press("Enter");
      assert.equal(
        await p.evaluate(() => document.activeElement.id),
        "candidate_approve",
      );
      await p.evaluate(() => (location.hash = "audit_list"));
      await p.locator("article #audit_list").waitFor();
      assert.equal(await n.count(), total);
      await p.goto(root + "product-tour/");
      await snap();
      for (const [j, term] of [
        [1, "Verify backup"],
        [2, "no_eligible_literal_sequence"],
        [0, "insufficient_evidence"],
      ]) {
        await p.locator(".pm-lab label").nth(j).click();
        const active = p.locator(".pm-lab .tabbed-block:visible");
        assert.equal(await active.count(), 1);
        assert.ok((await active.textContent()).includes(term));
      }
      await p.goto(
        root + "architecture/#optional-projection-is-explicit-and-replaceable",
      );
      await p.locator("article :target").waitFor();
      await p.locator('article a[href*="architecture-indexes/#"]:visible').click();
      await p.locator("article h2:target").waitFor();
      await snap();
      await p.goto(root + "architecture/#implementation-ownership");
      await p.locator("article a:target").click();
      await p.locator("article h2:target").waitFor();
      await p.goto(root + "cognition/");
      await snap();
      if (width >= 1440)
        await p
          .locator(".md-tabs a")
          .filter({ hasText: "Cognition" })
          .first()
          .waitFor();
      assert.deepEqual(errors, []);
      console.log(width, "catalog, tour, bookmarks and cognition OK");
      await p.close();
    }
    const plain = await b.newPage({ javaScriptEnabled: false });
    await plain.goto(root + "reference/operations/#audit_list");
    await plain.locator("article h2:target").waitFor();
    assert.equal(
      await plain.locator("article h2:visible").count(),
      await plain.locator("article h2").count(),
    );
  } finally {
    await b.close();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
