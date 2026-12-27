// Enhance the generated catalog only. Without JS every operation stays readable.
(() => {
  const article = document.querySelector("article.md-typeset");
  if (!article?.querySelector(":scope > #operation-reference")) return;
  const headings = [...article.querySelectorAll(":scope > h2")];
  const links = new Map();
  for (const link of document.querySelectorAll('.md-nav a[href^="#"]')) {
    const id = link.hash.slice(1);
    if (!links.has(id)) links.set(id, []);
    links.get(id).push(link.closest("li") || link);
  }
  const rows = headings.map((heading) => {
    const fields = heading.nextElementSibling;
    if (!fields?.matches("ul")) return null;
    const permission = fields.querySelector("li:first-child code")?.textContent;
    const change = fields.querySelector("li:first-child strong")?.textContent;
    if (!permission || !["true", "false"].includes(change)) return null;
    const args = [...fields.querySelectorAll("li:nth-child(n+3) code")];
    return {
      heading,
      fields,
      permission,
      change,
      terms: [heading.id, ...args.map((arg) => arg.textContent)]
        .join(" ")
        .toLowerCase(),
      nav: links.get(heading.id) || [],
    };
  });
  // If the registry renderer changes, keep the original reference intact.
  if (!rows.length || rows.includes(null)) return;
  const form = document.createElement("form");
  form.className = "pm-filter";
  form.setAttribute("role", "search");
  form.setAttribute("aria-label", "Filter operations");
  form.innerHTML = `
    <label>Name or argument<input type="search" placeholder="e.g. search or request_id" autocomplete="off" spellcheck="false"></label>
    <label>Permission<select><option value="">All permissions</option></select></label>
    <label>Effect<select><option value="">Any effect</option><option value="false">Non-mutating</option><option value="true">Mutating</option></select></label>
    <output aria-live="polite"></output><button type="reset">Clear filters</button>`;
  const input = form.querySelector("input");
  const [permission, change] = form.querySelectorAll("select");
  for (const name of [...new Set(rows.map((r) => r.permission))].sort()) {
    permission.add(new Option(name, name));
  }
  const status = form.querySelector("output");
  const first = rows[0].heading;
  first.before(form);
  function update() {
    const words = input.value.trim().toLowerCase().split(/\s+/);
    let count = 0;
    for (const row of rows) {
      const show =
        (!permission.value || row.permission === permission.value) &&
        (!change.value || row.change === change.value) &&
        words.every((word) => row.terms.includes(word));
      for (const part of [row.heading, row.fields, ...row.nav])
        part.hidden = !show;
      if (show) count++;
    }
    status.textContent = count
      ? `${count} of ${rows.length} operations`
      : "No matches. Try a shorter name or clear filters.";
  }
  form.addEventListener("input", update);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const result = rows.find((row) => !row.heading.hidden);
    if (result) {
      result.heading.tabIndex = -1;
      result.heading.focus({ preventScroll: true });
      result.heading.scrollIntoView();
    }
  });
  form.addEventListener("reset", (event) => {
    event.preventDefault();
    input.value = permission.value = change.value = "";
    update();
    input.focus();
  });
  // A direct link from search or browser history wins over a stale filter.
  function revealTarget() {
    const target = rows.find(
      (row) => row.heading.id === location.hash.slice(1),
    );
    if (target?.heading.hidden) {
      input.value = permission.value = change.value = "";
      update();
      target.heading.scrollIntoView();
    }
  }
  window.addEventListener("hashchange", revealTarget);
  window.addEventListener("pageshow", () => {
    update();
    revealTarget();
  });
  update();
})();
