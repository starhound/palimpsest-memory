import test from "node:test";
import assert from "node:assert/strict";
import { Authority, AuthorityConflictError } from "../lib/authority.js";
import { normalizeConfig } from "../lib/config.js";
import { startMockAuthority, READ_TOKEN, WRITE_TOKEN } from "./mock-authority.js";

function authorityFor(mock, overrides = {}, env = {}) {
  const config = normalizeConfig(
    {
      endpoint: mock.url,
      namespace: mock.state.namespace,
      workspace: mock.state.workspace,
      ...overrides,
    },
    { PALIMPSEST_READ_TOKEN: READ_TOKEN, PALIMPSEST_WRITE_TOKEN: WRITE_TOKEN, ...env },
  );
  return new Authority(config);
}

async function withMock(options, fn) {
  const mock = await startMockAuthority(options);
  try {
    return await fn(mock);
  } finally {
    await mock.close();
  }
}

async function seed(authority, content = "Cedar backup region is east") {
  return authority.remember({ content, category: "fact", source: "openclaw:test:seed" });
}

test("authenticated health verifies scope and both credential roles", async () => {
  await withMock({}, async (mock) => {
    const health = await authorityFor(mock).health();
    assert.equal(health.status, "ready");
    assert.equal(health.details.engine, "Palimpsest");
    assert.equal(health.details.memory_backend, "opensearch");
    assert.equal(health.details.embedding_dimension, 768);
    assert.equal(health.details.namespace, mock.state.namespace);
    assert.equal(health.details.workspace, mock.state.workspace);
    assert.equal(health.details.read_role, "read");
    assert.equal(health.details.write_role, "write");
  });
});

test("health fails closed when credential_role is not reported (legacy engine)", async () => {
  await withMock({ reportCredentialRole: false }, async (mock) => {
    const health = await authorityFor(mock).health();
    assert.equal(health.status, "unavailable");
    assert.match(health.message, /credential_role/);
    assert.match(health.message, /upgrade/i);
  });
});

test("health rejects a read token that authenticates as write", async () => {
  await withMock({}, async (mock) => {
    const health = await authorityFor(mock, {}, {
      PALIMPSEST_READ_TOKEN: WRITE_TOKEN,
      PALIMPSEST_WRITE_TOKEN: undefined,
    }).health();
    assert.equal(health.status, "unavailable");
    assert.match(health.message, /read credential/i);
  });
});

test("health rejects a write token that authenticates as read", async () => {
  await withMock({ extraReadToken: "e".repeat(40) }, async (mock) => {
    const health = await authorityFor(
      mock,
      {},
      { PALIMPSEST_READ_TOKEN: "e".repeat(40), PALIMPSEST_WRITE_TOKEN: READ_TOKEN },
    ).health();
    assert.equal(health.status, "unavailable");
    assert.match(health.message, /write credential/i);
  });
});

test("health reports a documented read-only state without a write token", async () => {
  await withMock({}, async (mock) => {
    const config = normalizeConfig(
      { endpoint: mock.url, namespace: mock.state.namespace, workspace: mock.state.workspace },
      { PALIMPSEST_READ_TOKEN: READ_TOKEN },
    );
    const health = await new Authority(config).health();
    assert.equal(health.status, "degraded");
    assert.match(health.message, /read-only/i);
    assert.equal(health.details.write_role, "absent");
  });
});

test("health rejects scope, engine, backend and dimension drift", async () => {
  const serverCases = [
    [{ engine: "Other" }, /engine/i],
    [{ backend: "sqlite" }, /backend/i],
    [{ authoritative: false }, /authoritative/i],
    [{ embeddingDimension: 0 }, /embedding/i],
    [{ healthStatus: "degraded" }, /status/i],
  ];
  for (const [options, pattern] of serverCases) {
    await withMock(options, async (mock) => {
      const health = await authorityFor(mock).health();
      assert.equal(health.status, "unavailable", JSON.stringify(options));
      assert.match(health.message, pattern);
    });
  }
  const configCases = [
    [{ namespace: "other-namespace" }, /namespace/i],
    [{ workspace: "other-workspace" }, /workspace/i],
  ];
  for (const [overrides, pattern] of configCases) {
    await withMock({}, async (mock) => {
      const health = await authorityFor(mock, overrides).health();
      assert.equal(health.status, "unavailable", JSON.stringify(overrides));
      assert.match(health.message, pattern);
    });
  }
});

test("health maps 401 to a credential refusal without secrets", async () => {
  await withMock({}, async (mock) => {
    const bad = "q".repeat(40);
    const config = normalizeConfig(
      { endpoint: mock.url, namespace: mock.state.namespace, workspace: mock.state.workspace },
      { PALIMPSEST_READ_TOKEN: bad },
    );
    const health = await new Authority(config).health();
    assert.equal(health.status, "unavailable");
    assert.match(health.message, /credential/i);
    assert.ok(!JSON.stringify(health).includes(bad));
    assert.ok(!JSON.stringify(health).includes(mock.url));
  });
});

test("fused search maps revisions, honors minScore and caps limits", async () => {
  await withMock({}, async (mock) => {
    const authority = authorityFor(mock);
    const created = await seed(authority);
    const page = await authority.search("Cedar", { limit: 50, minScore: 0.5 });
    assert.equal(page.hits.length, 1);
    const hit = page.hits[0];
    assert.equal(hit.reference.id, created.reference.id);
    assert.equal(hit.reference.revision, "1");
    assert.equal(hit.reference.providerId, "palimpsest-memory");
    assert.match(hit.excerpt, /Cedar/);
    assert.ok(hit.score >= 0.5);
    assert.equal(mock.state.requests.at(-1).args.limit, 20);
    const filtered = await authority.search("Cedar", { minScore: 0.95 });
    assert.equal(filtered.hits.length, 0);
    assert.equal(filtered.coverage, "complete");
  });
});

test("search abstention is empty, not fabricated", async () => {
  await withMock({}, async (mock) => {
    const page = await authorityFor(mock).search("nothing-matches", {});
    assert.deepEqual(page.hits, []);
    assert.equal(page.coverage, "complete");
    assert.equal(page.warning, undefined);
  });
});

test("inspect returns the current revision and refuses unknown ids", async () => {
  await withMock({}, async (mock) => {
    const authority = authorityFor(mock);
    const created = await seed(authority);
    const record = await authority.inspect(created.reference.id);
    assert.equal(record.status, "ok");
    assert.equal(record.revision, 1);
    assert.match(record.content, /Cedar/);
    const missing = await authority.inspect("0".repeat(32));
    assert.equal(missing.status, "not_found");
  });
});

test("inspect rejects a stale revision reference", async () => {
  await withMock({}, async (mock) => {
    const authority = authorityFor(mock);
    const created = await seed(authority);
    await authority.correct({ id: created.reference.id, expectedRevision: 1, content: "Cedar backup region is west", source: "openclaw:test:fix" });
    const stale = await authority.inspect(created.reference.id, { revision: 1 });
    assert.equal(stale.status, "not_found");
    const current = await authority.inspect(created.reference.id, { revision: 2 });
    assert.equal(current.status, "ok");
  });
});

test("remember writes unattended with a derived provenance source", async () => {
  await withMock({}, async (mock) => {
    const authority = authorityFor(mock);
    const result = await authority.remember({
      content: "Prefer terse release notes",
      category: "preference",
      source: "openclaw:agent:main:sess-1",
    });
    assert.equal(result.status, "stored");
    assert.equal(result.reference.revision, "1");
    const request = mock.state.requests.at(-1);
    assert.equal(request.name, "memory_remember");
    assert.equal(request.role, "write");
    assert.equal(request.args.source, "openclaw:agent:main:sess-1");
    assert.match(result.request_id, /^[0-9a-f-]{36}$/);
  });
});

test("correct requires a positive integer expected revision before any request", async () => {
  await withMock({}, async (mock) => {
    const authority = authorityFor(mock);
    const created = await seed(authority);
    const before = mock.state.requests.length;
    for (const bad of [undefined, 0, -1, 1.5, "1", true]) {
      await assert.rejects(
        authority.correct({ id: created.reference.id, expectedRevision: bad, content: "new" }),
        (error) => error.code === "invalid_arguments",
      );
    }
    assert.equal(mock.state.requests.length, before);
  });
});

test("correct is compare-and-swap and surfaces conflicts with the current revision", async () => {
  await withMock({}, async (mock) => {
    const authority = authorityFor(mock);
    const created = await seed(authority);
    const corrected = await authority.correct({
      id: created.reference.id,
      expectedRevision: 1,
      content: "Cedar backup region is west",
      source: "openclaw:test:fix",
    });
    assert.equal(corrected.reference.revision, "2");
    await assert.rejects(
      authority.correct({ id: created.reference.id, expectedRevision: 1, content: "Cedar backup region is north", source: "openclaw:test:fix" }),
      (error) => error instanceof AuthorityConflictError && error.code === "revision_conflict",
    );
    const current = await authority.inspect(created.reference.id);
    assert.equal(current.revision, 2);
    assert.match(current.content, /west/);
  });
});

test("forget requires expected revision and tombstones the revision", async () => {
  await withMock({}, async (mock) => {
    const authority = authorityFor(mock);
    const created = await seed(authority);
    await assert.rejects(
      authority.forget({ id: created.reference.id }),
      (error) => error.code === "invalid_arguments",
    );
    const forgotten = await authority.forget({ id: created.reference.id, expectedRevision: 1 });
    assert.equal(forgotten.status, "forgotten");
    assert.equal(forgotten.reference.revision, "2");
    assert.equal((await authority.inspect(created.reference.id)).status, "not_found");
    assert.deepEqual((await authority.search("Cedar", {})).hits, []);
  });
});

test("remember refuses oversized content locally", async () => {
  await withMock({}, async (mock) => {
    const before = mock.state.requests.length;
    await assert.rejects(
      authorityFor(mock).remember({ content: "x".repeat(4097) }),
      (error) => error.code === "invalid_arguments",
    );
    assert.equal(mock.state.requests.length, before);
  });
});