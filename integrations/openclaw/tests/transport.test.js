import test from "node:test";
import assert from "node:assert/strict";
import { McpClient, AuthorityAuthError, AuthorityToolError, AuthorityUnavailableError, AuthorityProtocolError } from "../lib/mcp-client.js";
import { startMockAuthority, READ_TOKEN, WRITE_TOKEN } from "./mock-authority.js";

async function withMock(options, fn) {
  const mock = await startMockAuthority(options);
  try {
    return await fn(mock);
  } finally {
    await mock.close();
  }
}

test("handshake then JSON-RPC tools/call over loopback JSON responses", async () => {
  await withMock({}, async (mock) => {
    const client = new McpClient({ endpoint: mock.url, timeoutMs: 1500 });
    const result = await client.call("memory_health", {}, { token: READ_TOKEN });
    assert.equal(result.status, "ok");
    assert.equal(result.credential_role, "read");
    assert.equal(mock.state.initializeCount, 1);
    await client.call("memory_usage", {}, { token: READ_TOKEN });
    assert.equal(mock.state.initializeCount, 1, "handshake is cached");
  });
});

test("rejects non-loopback endpoints before any network use", () => {
  assert.throws(() => new McpClient({ endpoint: "http://example.com/mcp" }));
  assert.throws(() => new McpClient({ endpoint: "http://127.0.0.1:15301/mcp?x=1" }));
});

test("401 is an auth failure that never echoes the token", async () => {
  await withMock({}, async (mock) => {
    const client = new McpClient({ endpoint: mock.url, timeoutMs: 1500 });
    const bad = "z".repeat(40);
    await assert.rejects(
      client.call("memory_health", {}, { token: bad }),
      (error) => {
        assert.ok(error instanceof AuthorityAuthError);
        assert.equal(error.code, "authority_auth");
        assert.ok(!error.message.includes(bad));
        return true;
      },
    );
  });
});

test("refuses redirects instead of following them", async () => {
  await withMock({ redirect: true }, async (mock) => {
    const client = new McpClient({ endpoint: mock.url, timeoutMs: 1500 });
    await assert.rejects(
      client.call("memory_health", {}, { token: READ_TOKEN }),
      (error) => error instanceof AuthorityUnavailableError && /redirect|transport/.test(error.message),
    );
  });
});

test("times out without retrying writes", async () => {
  await withMock({ delayMs: 1200 }, async (mock) => {
    const client = new McpClient({ endpoint: mock.url, timeoutMs: 200 });
    await assert.rejects(
      client.call("memory_remember", { content: "x", source: "s" }, { token: WRITE_TOKEN }),
      (error) => error instanceof AuthorityUnavailableError && /timed out/.test(error.message),
    );
    assert.equal(mock.state.requests.length, 0);
  });
});

test("malformed and oversized responses fail closed", async () => {
  await withMock({ forceMalformed: true }, async (mock) => {
    const client = new McpClient({ endpoint: mock.url, timeoutMs: 1500 });
    await assert.rejects(
      client.call("memory_health", {}, { token: READ_TOKEN }),
      (error) => error instanceof AuthorityProtocolError || error instanceof AuthorityUnavailableError,
    );
  });
  await withMock({ forceOversize: true }, async (mock) => {
    const client = new McpClient({ endpoint: mock.url, timeoutMs: 3000 });
    await assert.rejects(
      client.call("memory_health", {}, { token: READ_TOKEN }),
      (error) => error instanceof AuthorityProtocolError || error instanceof AuthorityUnavailableError,
    );
  });
});

test("tool-level refusals become AuthorityToolError with bounded text", async () => {
  await withMock({}, async (mock) => {
    const client = new McpClient({ endpoint: mock.url, timeoutMs: 1500 });
    await assert.rejects(
      client.call("memory_health", {}, { token: READ_TOKEN }).then(() =>
        client.call("memory_remember", { content: "x", source: "s" }, { token: READ_TOKEN })),
      (error) => {
        assert.ok(error instanceof AuthorityToolError);
        assert.match(error.message, /write credential required/);
        assert.ok(error.message.length < 400);
        return true;
      },
    );
  });
});

test("rejects responses whose id does not match the request", async () => {
  const mock = await startMockAuthority({});
  const realFetch = globalThis.fetch;
  try {
    const client = new McpClient({
      endpoint: mock.url,
      timeoutMs: 1500,
      fetchImpl: async (url, init) => {
        const response = await realFetch(url, init);
        const body = await response.json();
        if (body?.result && !Array.isArray(body.result)) {
          return new Response(JSON.stringify({ ...body, id: 999999 }), {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        }
        if (body?.result?.content) {
          return new Response(JSON.stringify({ ...body, id: 999999 }), {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        }
        return response;
      },
    });
    await assert.rejects(
      client.call("memory_health", {}, { token: READ_TOKEN }),
      (error) => error instanceof AuthorityProtocolError || error instanceof AuthorityUnavailableError,
    );
  } finally {
    await mock.close();
  }
});
test("accepts the FastMCP 1.30 single-text fallback when structuredContent is absent", async () => {
  await withMock({ omitStructuredContent: true }, async (mock) => {
    const client = new McpClient({ endpoint: mock.url, timeoutMs: 1500 });
    const result = await client.call("memory_health", {}, { token: READ_TOKEN });
    assert.equal(result.status, "ok");
    assert.equal(result.credential_role, "read");
  });
});

test("refuses ambiguous multi-part content when structuredContent is absent", async () => {
  const mock = await startMockAuthority({});
  const realFetch = globalThis.fetch;
  try {
    const client = new McpClient({
      endpoint: mock.url,
      timeoutMs: 1500,
      fetchImpl: async (url, init) => {
        const response = await realFetch(url, init);
        const body = await response.json();
        if (body?.result?.content) {
          const content = [...body.result.content, { type: "text", text: "{}" }];
          return new Response(
            JSON.stringify({ ...body, result: { ...body.result, content, structuredContent: undefined } }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        }
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      },
    });
    await assert.rejects(
      client.call("memory_health", {}, { token: READ_TOKEN }),
      (error) => error instanceof AuthorityProtocolError,
    );
  } finally {
    await mock.close();
  }
});
