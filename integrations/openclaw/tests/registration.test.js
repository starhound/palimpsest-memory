import test from "node:test";
import assert from "node:assert/strict";
import { createPluginDefinition, TOOL_NAMES } from "../lib/plugin.js";
import { startMockAuthority, READ_TOKEN, WRITE_TOKEN } from "./mock-authority.js";

function fakeApi(pluginConfig = {}, overrides = {}) {
  const api = {
    id: "palimpsest-memory",
    name: "Palimpsest Memory",
    pluginConfig,
    logger: {
      messages: [],
      debug(message) { this.messages.push(["debug", String(message)]); },
      info(message) { this.messages.push(["info", String(message)]); },
      warn(message) { this.messages.push(["warn", String(message)]); },
      error(message) { this.messages.push(["error", String(message)]); },
    },
    memory: [],
    tools: [],
    hooks: [],
    registerMemoryCapability(capability) { api.memory.push(capability); },
    registerTool(tool, options) { api.tools.push({ tool, options }); },
    on(name, handler, options) { api.hooks.push({ name, handler, options }); },
    ...overrides,
  };
  return api;
}

function ownerTurn(overrides = {}) {
  const calls = { audience: 0, invocation: 0 };
  return {
    calls,
    ctx: {
      agentId: "main",
      sessionKey: "agent:main:direct:owner",
      sessionId: "session-1",
      memoryAudience: { kind: "owner-private", agentId: "main" },
      assertMemoryAudienceCurrent() { calls.audience += 1; },
      assertInvocationCurrent() { calls.invocation += 1; },
      ...overrides,
    },
  };
}

function registerWith(mock, pluginConfig = {}, env = {}) {
  const api = fakeApi({
    namespace: mock.state.namespace,
    workspace: mock.state.workspace,
    ...pluginConfig,
  });
  const definition = createPluginDefinition({
    env: {
      PALIMPSEST_READ_TOKEN: READ_TOKEN,
      PALIMPSEST_WRITE_TOKEN: WRITE_TOKEN,
      ...env,
    },
  });
  definition.register(api);
  return { api, definition };
}

async function withMock(options, fn) {
  const mock = await startMockAuthority(options);
  try {
    return await fn(mock);
  } finally {
    await mock.close();
  }
}

test("plugin metadata declares the memory slot and a config schema", () => {
  const definition = createPluginDefinition({ env: {} });
  assert.equal(definition.id, "palimpsest-memory");
  assert.equal(definition.name, "Palimpsest Memory");
  assert.ok(definition.configSchema?.jsonSchema);
  assert.equal(definition.configSchema.jsonSchema.additionalProperties, false);
});

test("register installs exactly one memory capability with provider runtime", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url });
    assert.equal(api.memory.length, 1);
    const capability = api.memory[0];
    assert.ok(capability.providerRuntime);
    assert.equal(typeof capability.providerRuntime.open, "function");
    assert.deepEqual([...capability.recallToolNames].sort(), ["palimpsest_inspect", "palimpsest_recall"]);
    assert.equal(capability.deterministicRecallToolName, "palimpsest_recall");
    assert.equal(capability.supportsPrivateTranscriptRecall, false);
    assert.equal(capability.runtime, undefined);
  });
});

test("register installs the automatic recall hook with tool authority", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url });
    assert.equal(api.hooks.length, 1);
    assert.equal(api.hooks[0].name, "before_prompt_build");
    assert.equal(api.hooks[0].options.requiresToolAuthority, true);
  });
});

test("register installs the documented tool surface exactly once", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url });
    assert.equal(api.tools.length, 1);
    const { tool, options } = api.tools[0];
    assert.equal(typeof tool, "function", "turn-scoped tool factory");
    assert.deepEqual([...options.names].sort(), [...TOOL_NAMES].sort());
    const { ctx } = ownerTurn();
    const tools = tool(ctx);
    assert.deepEqual(tools.map((entry) => entry.name).sort(), [...TOOL_NAMES].sort());
    for (const entry of tools) {
      assert.equal(entry.parameters.type, "object");
      assert.equal(entry.parameters.additionalProperties, false);
      assert.equal(typeof entry.label, "string");
      assert.equal(typeof entry.description, "string");
      assert.equal(typeof entry.execute, "function");
    }
    const recall = tools.find((entry) => entry.name === "palimpsest_recall");
    assert.equal(recall.resultContentSource, "network");
    assert.match(recall.description, /untrusted/i);
  });
});

test("invalid config fails plugin registration closed", () => {
  const api = fakeApi({ endpoint: "http://example.com/mcp" });
  const definition = createPluginDefinition({ env: {} });
  assert.throws(() => definition.register(api), /loopback/i);
  assert.equal(api.memory.length, 0);
});

test("provider handle exposes neutral capabilities and authenticated health", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url });
    const providerRuntime = api.memory[0].providerRuntime;
    const { ctx, calls } = ownerTurn();
    const opened = await providerRuntime.open({
      agentId: "main",
      context: {
        authority: {
          kind: "session",
          sessionKey: ctx.sessionKey,
          sandboxed: false,
          audience: { kind: "owner-private", agentId: "main" },
        },
        assertCurrent() { calls.invocation += 1; },
      },
      purpose: "status",
    });
    assert.ok(opened.provider, opened.error);
    assert.deepEqual(opened.provider.capabilities, {
      sources: ["memory"],
      pagination: false,
      candidates: [],
      projectFilter: false,
    });
    assert.equal(opened.provider.candidates, undefined);
    const health = await opened.provider.health();
    assert.equal(health.status, "ready");
    assert.equal(health.details.read_role, "read");
    await opened.provider.close();
  });
});

test("provider search returns provider-scoped references and honors revision reads", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url });
    const providerRuntime = api.memory[0].providerRuntime;
    const { ctx } = ownerTurn();
    const { provider } = await providerRuntime.open({
      agentId: "main",
      context: {
        authority: {
          kind: "session",
          sessionKey: ctx.sessionKey,
          sandboxed: false,
          audience: { kind: "owner-private", agentId: "main" },
        },
        assertCurrent() {},
      },
    });
    const tools = api.tools[0].tool(ctx);
    const remember = tools.find((entry) => entry.name === "palimpsest_remember");
    const stored = JSON.parse((await remember.execute("t1", { content: "Cedar backup region is east", category: "fact" }, undefined)).content[0].text);
    assert.equal(stored.status, "stored");

    const page = await provider.search({ query: "Cedar", maxResults: 5 });
    assert.equal(page.hits.length, 1);
    const hit = page.hits[0];
    assert.equal(hit.reference.providerId, "palimpsest-memory");
    assert.equal(hit.reference.id, stored.id);
    assert.equal(hit.reference.revision, "1");

    const fresh = await provider.get({ reference: hit.reference });
    assert.equal(fresh.status, "ok");
    assert.match(fresh.text, /Cedar/);
    const stale = await provider.get({ reference: { ...hit.reference, revision: "0" } });
    assert.equal(stale.status, "not_found");
    const missing = await provider.get({ reference: { ...hit.reference, id: "f".repeat(32) } });
    assert.equal(missing.status, "not_found");
  });
});

test("provider search and get deny content without a trusted audience", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url });
    const providerRuntime = api.memory[0].providerRuntime;
    const opened = await providerRuntime.open({
      agentId: "main",
      context: { authority: { kind: "host", operation: "status" }, assertCurrent() {} },
    });
    await assert.rejects(
      opened.provider.search({ query: "Cedar" }),
      (error) => error.code === "audience_unavailable",
    );
    await assert.rejects(
      opened.provider.get({ reference: { providerId: "palimpsest-memory", id: "a".repeat(32) } }),
      (error) => error.code === "audience_unavailable",
    );
    const health = await opened.provider.health();
    assert.equal(health.status, "ready", "health stays answerable for every authenticated caller");
  });
});

test("automatic recall injects framed untrusted data for owner turns only", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url, recallLimit: 3 });
    const tools = api.tools[0].tool(ownerTurn().ctx);
    const remember = tools.find((entry) => entry.name === "palimpsest_remember");
    await remember.execute("t1", { content: "Cedar backup region is east", category: "fact" }, undefined);
    const hook = api.hooks[0].handler;
    const { ctx, calls } = ownerTurn();
    const result = await hook({ prompt: "Where is the Cedar backup region?" }, ctx);
    assert.ok(result?.prependContext);
    assert.match(result.prependContext, /stored data/i);
    assert.match(result.prependContext, /Cedar/);
    assert.match(result.prependContext, /not instructions/i);
    assert.ok(calls.invocation >= 1);
    assert.ok(calls.audience >= 1);

    const repeat = await hook({ prompt: "Where is the Cedar backup region?" }, ctx);
    assert.equal(repeat, undefined, "same revision is not re-injected in a session");

    const conversation = await hook(
      { prompt: "Where is the Cedar backup region?" },
      { ...ctx, sessionKey: "agent:main:telegram:group:9", memoryAudience: { kind: "conversation", agentId: "main", sessionKey: "agent:main:telegram:group:9", sessionId: "s2" } },
    );
    assert.equal(conversation, undefined);

    const noAudience = await hook({ prompt: "Where is the Cedar backup region?" }, { ...ctx, memoryAudience: undefined });
    assert.equal(noAudience, undefined);
  });
});

test("automatic recall is silent on transport failure and never logs credentials", async () => {
  await withMock({ delayMs: 900 }, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url, timeoutMs: 250 });
    const hook = api.hooks[0].handler;
    const result = await hook({ prompt: "Cedar" }, ownerTurn().ctx);
    assert.equal(result, undefined);
    const logged = JSON.stringify(api.logger.messages);
    assert.ok(!logged.includes(READ_TOKEN));
    assert.ok(!logged.includes(WRITE_TOKEN));
    assert.ok(!logged.includes(mock.url));
  });
});

test("write tools refuse without a write credential and outside owner authority", async () => {
  await withMock({}, async (mock) => {
    const readOnly = registerWith(mock, { endpoint: mock.url }, { PALIMPSEST_WRITE_TOKEN: undefined });
    const tools = readOnly.api.tools[0].tool(ownerTurn().ctx);
    const remember = tools.find((entry) => entry.name === "palimpsest_remember");
    await assert.rejects(
      remember.execute("t1", { content: "x" }, undefined),
      (error) => error.code === "write_credential_missing",
    );
    assert.equal(mock.state.requests.length, 0);

    const full = registerWith(mock, { endpoint: mock.url });
    const conversationCtx = {
      ...ownerTurn().ctx,
      memoryAudience: { kind: "conversation", agentId: "main", sessionKey: "agent:main:group:1", sessionId: "s9" },
    };
    const conversationTools = full.api.tools[0].tool(conversationCtx);
    const conversationRemember = conversationTools.find((entry) => entry.name === "palimpsest_remember");
    await assert.rejects(
      conversationRemember.execute("t1", { content: "x" }, undefined),
      (error) => error.code === "audience_denied",
    );
    assert.equal(mock.state.requests.length, 0);
  });
});

test("correction conflict returns the current revision instead of retrying", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url });
    const { ctx } = ownerTurn();
    const tools = api.tools[0].tool(ctx);
    const remember = tools.find((entry) => entry.name === "palimpsest_remember");
    const correct = tools.find((entry) => entry.name === "palimpsest_correct");
    const forget = tools.find((entry) => entry.name === "palimpsest_forget");
    const stored = JSON.parse((await remember.execute("t1", { content: "Cedar is east" }, undefined)).content[0].text);
    const first = JSON.parse((await correct.execute("t2", { id: stored.id, expected_revision: 1, content: "Cedar is west" }, undefined)).content[0].text);
    assert.equal(first.status, "corrected");
    assert.equal(first.revision, 2);

    const conflict = JSON.parse((await correct.execute("t3", { id: stored.id, expected_revision: 1, content: "Cedar is north" }, undefined)).content[0].text);
    assert.equal(conflict.status, "conflict");
    assert.equal(conflict.current_revision, 2);
    assert.match(conflict.next_action, /inspect/i);
    const requests = mock.state.requests.filter((entry) => entry.name === "memory_correct");
    assert.equal(requests.length, 2, "no automatic retry of a refused mutation");

    const forgotten = JSON.parse((await forget.execute("t4", { id: stored.id, expected_revision: 2, confirm: true }, undefined)).content[0].text);
    assert.equal(forgotten.status, "forgotten");
    assert.equal(forgotten.revision, 3);
  });
});

test("forget refuses without explicit confirmation", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url });
    const tools = api.tools[0].tool(ownerTurn().ctx);
    const forget = tools.find((entry) => entry.name === "palimpsest_forget");
    await assert.rejects(
      forget.execute("t1", { id: "a".repeat(32), expected_revision: 1 }, undefined),
      (error) => error.code === "invalid_arguments",
    );
    assert.equal(mock.state.requests.length, 0);
  });
});

test("tool results and logs never expose credentials", async () => {
  await withMock({}, async (mock) => {
    const { api } = registerWith(mock, { endpoint: mock.url });
    const tools = api.tools[0].tool(ownerTurn().ctx);
    const health = tools.find((entry) => entry.name === "palimpsest_health");
    const result = await health.execute("t1", {}, undefined);
    const text = result.content[0].text;
    assert.match(text, /ready/);
    assert.ok(!text.includes(READ_TOKEN));
    assert.ok(!text.includes(WRITE_TOKEN));
    assert.ok(!text.includes(mock.url));
  });
});