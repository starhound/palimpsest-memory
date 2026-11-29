import http from "node:http";
import { randomBytes } from "node:crypto";

export const READ_TOKEN = "r".repeat(40);
export const WRITE_TOKEN = "w".repeat(40);

const hex32 = () => randomBytes(16).toString("hex");

/**
 * Minimal FastMCP-compatible authority mock.
 * Stateless + json_response=True: plain JSON bodies, no session header, no SSE.
 */
export async function startMockAuthority(options = {}) {
  const state = {
    namespace: options.namespace ?? "openclaw-test",
    workspace: options.workspace ?? "global",
    engine: options.engine ?? "Palimpsest",
    backend: options.backend ?? "opensearch",
    authoritative: options.authoritative ?? true,
    embeddingDimension: options.embeddingDimension ?? 768,
    reportCredentialRole: options.reportCredentialRole ?? true,
    healthStatus: options.healthStatus ?? "ok",
    records: new Map(),
    requests: [],
    initializeCount: 0,
  };
  const readToken = options.readToken ?? READ_TOKEN;
  const writeToken = options.writeToken ?? WRITE_TOKEN;
  const extraReadToken = options.extraReadToken ?? null;

  function sendJson(res, status, payload, headers = {}) {
    const body = JSON.stringify(payload);
    res.writeHead(status, { "content-type": "application/json", ...headers });
    res.end(body);
  }

  function toolError(id, message) {
    return {
      jsonrpc: "2.0",
      id,
      result: {
        content: [{ type: "text", text: message }],
        isError: true,
      },
    };
  }

  function ok(id, payload) {
    const result = {
      content: [{ type: "text", text: JSON.stringify(payload) }],
      isError: false,
    };
    if (!options.omitStructuredContent) result.structuredContent = payload;
    return {
      jsonrpc: "2.0",
      id,
      result,
    };
  }

  function roleOf(header) {
    const match = /^Bearer (.+)$/.exec(header ?? "");
    if (!match) return null;
    if (match[1] === readToken) return "read";
    if (extraReadToken && match[1] === extraReadToken) return "read";
    if (match[1] === writeToken) return "write";
    return null;
  }

  function health(role) {
    const body = {
      status: state.healthStatus,
      engine: state.engine,
      memory_backend: state.backend,
      authoritative: state.authoritative,
      schema: "authority-v1",
      namespace: state.namespace,
      workspace: state.workspace,
      embedding_dimension: state.embeddingDimension,
    };
    if (state.reportCredentialRole) body.credential_role = role;
    return body;
  }

  function activeRecord(id) {
    const row = state.records.get(id);
    if (!row || row.state !== "active") return null;
    return row;
  }

  function inspect(id) {
    const row = activeRecord(id);
    if (!row) return { error: "memory unavailable or invalid arguments" };
    return {
      id,
      namespace: state.namespace,
      workspace: state.workspace,
      revision: row.revision,
      updated_at: row.updated_at,
      content: row.content,
      source: row.source,
      category: row.category,
      entities: [],
      status: "active",
    };
  }

  function search(query, limit) {
    const needle = String(query).toLowerCase();
    const terms = needle.split(/[^a-z0-9]+/).filter((term) => term.length >= 3);
    const rows = [];
    for (const [id, row] of state.records) {
      if (row.state !== "active") continue;
      const hay = row.content.toLowerCase();
      const matched = hay.includes(needle) || terms.some((term) => hay.includes(term));
      if (!matched) continue;
      const score = hay.includes(needle) ? 0.9 : 0.62;
      rows.push({
        ...inspect(id),
        score,
        embedding_score: 0.5,
        entity_score: 0,
        lexical_rank: 1,
        semantic_rank: 2,
        retrieval_method: "opensearch-lexical+vector+bsc+entity-v1",
      });
    }
    rows.sort((a, b) => b.score - a.score || a.id.localeCompare(b.id));
    const results = rows.slice(0, limit);
    return {
      results,
      retrieval_status: results.length ? "supported" : "insufficient_evidence",
      abstention_reason: results.length ? null : "no_eligible_evidence",
      retrieval_metadata_version: "opensearch-authority-v1",
      as_of: null,
    };
  }

  const server = http.createServer(async (req, res) => {
    if (req.method !== "POST" || req.url !== "/mcp") {
      sendJson(res, 404, { error: "not found" });
      return;
    }
    let raw = "";
    for await (const chunk of req) raw += chunk;
    let message;
    try {
      message = JSON.parse(raw);
    } catch {
      sendJson(res, 400, { error: "invalid json" });
      return;
    }
    if (options.redirect) {
      res.writeHead(302, { location: "http://127.0.0.1:1/mcp" });
      res.end();
      return;
    }
    if (options.forceMalformed) {
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{not json");
      return;
    }
    if (options.forceOversize) {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ jsonrpc: "2.0", id: message.id, result: { pad: "x".repeat(5 * 1024 * 1024) } }));
      return;
    }
    if (options.delayMs) {
      await new Promise((resolve) => setTimeout(resolve, options.delayMs));
    }

    const role = roleOf(req.headers.authorization);
    const isInitialize = message?.method === "initialize";
    if (isInitialize) {
      state.initializeCount += 1;
      sendJson(res, 200, {
        jsonrpc: "2.0",
        id: message.id,
        result: {
          protocolVersion: "2025-06-18",
          capabilities: { tools: {} },
          serverInfo: { name: "palimpsest-opensearch", version: "0.14.9" },
        },
      });
      return;
    }
    if (!role) {
      sendJson(res, 401, { error: "unauthorized" });
      return;
    }
    if (message?.method !== "tools/call" || !message.params?.name) {
      sendJson(res, 200, toolError(message?.id, "unsupported method"));
      return;
    }

    const name = message.params.name;
    const args = message.params.arguments ?? {};
    state.requests.push({ name, args, role });
    const needsWrite = ["memory_remember", "memory_correct", "memory_forget"].includes(name);
    if (needsWrite && role !== "write") {
      sendJson(res, 200, toolError(message.id, "Error calling tool '" + name + "': write credential required"));
      return;
    }

    if (name === "memory_health") {
      sendJson(res, 200, ok(message.id, health(role)));
      return;
    }
    if (name === "memory_usage") {
      sendJson(res, 200, ok(message.id, { operations: {}, since_restart: {} }));
      return;
    }
    if (name === "memory_search_hybrid") {
      const limit = args.limit ?? 5;
      if (!Number.isInteger(limit) || limit < 1 || limit > 20) {
        sendJson(res, 200, toolError(message.id, "Error calling tool 'memory_search_hybrid': limit must be 1 through 20"));
        return;
      }
      sendJson(res, 200, ok(message.id, search(args.query ?? "", limit)));
      return;
    }
    if (name === "memory_browse") {
      const rows = [...state.records.entries()]
        .filter(([, row]) => row.state === "active")
        .map(([id]) => inspect(id));
      sendJson(res, 200, ok(message.id, { results: rows, next_offset: null }));
      return;
    }
    if (name === "memory_inspect") {
      const result = inspect(args.id);
      if (result.error) {
        sendJson(res, 200, toolError(message.id, "Error calling tool 'memory_inspect': " + result.error));
        return;
      }
      sendJson(res, 200, ok(message.id, result));
      return;
    }
    if (name === "memory_remember") {
      const id = hex32();
      state.records.set(id, {
        state: "active",
        revision: 1,
        content: String(args.content),
        source: String(args.source),
        category: args.category ?? "general",
        updated_at: "2026-11-28T00:00:00Z",
        request_id: args.request_id ?? null,
      });
      sendJson(res, 200, ok(message.id, {
        id,
        namespace: state.namespace,
        workspace: state.workspace,
        revision: 1,
        updated_at: "2026-11-28T00:00:00Z",
        content: args.content,
        source: args.source,
        category: args.category ?? "general",
        status: "active",
      }));
      return;
    }
    if (name === "memory_correct" || name === "memory_forget") {
      const row = state.records.get(args.id);
      if (!row) {
        sendJson(res, 200, toolError(message.id, "Error calling tool '" + name + "': memory unavailable or invalid arguments"));
        return;
      }
      if (row.state !== "active") {
        sendJson(res, 200, toolError(message.id, "Error calling tool '" + name + "': memory unavailable or invalid arguments"));
        return;
      }
      if (row.revision !== args.expected_revision) {
        sendJson(res, 200, toolError(message.id, "Error calling tool '" + name + "': memory revision conflict; inspect before retrying"));
        return;
      }
      const revision = row.revision + 1;
      if (name === "memory_correct") {
        state.records.set(args.id, {
          ...row,
          revision,
          content: String(args.content),
          source: String(args.source),
          updated_at: "2026-11-28T00:01:00Z",
        });
        sendJson(res, 200, ok(message.id, {
          id: args.id,
          namespace: state.namespace,
          workspace: state.workspace,
          revision,
          updated_at: "2026-11-28T00:01:00Z",
          content: args.content,
          source: args.source,
          category: row.category,
          status: "active",
        }));
        return;
      }
      state.records.set(args.id, { ...row, state: "forgotten", revision, content: "" });
      sendJson(res, 200, ok(message.id, { id: args.id, status: "deleted", revision }));
      return;
    }
    sendJson(res, 200, toolError(message.id, "unsupported memory operation or arguments in OpenSearch authority mode"));
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  return {
    state,
    readToken,
    writeToken,
    port,
    url: `http://127.0.0.1:${port}/mcp`,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}