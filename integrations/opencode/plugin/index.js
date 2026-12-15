// Palimpsest native OpenCode plugin prototype (experimental).
//
// Explicit recall/capture only. Automatic startup recall is opt-in, at most
// once per host session, bounded by an absolute 500 ms deadline, and injects
// at most 2048 UTF-8 bytes as JSON-framed untrusted memory.
//
// No credentials live in this file or in the config file written by the
// installer. Tokens and the endpoint come from environment variables named in
// plugin options.
import path from "node:path";
import fs from "node:fs";
import { createHash } from "node:crypto";

const PLUGIN_ID = "palimpsest-opencode";
const RECALL_DEADLINE_MS = 500;
const INJECTION_BYTE_LIMIT = 2048;
const CAPTURE_TIMEOUT_MS = 10000;
const READBACK_TIMEOUT_MS = 5000;
const MAX_CAPTURE_TEXT = 32768;
const encoder = new TextEncoder();

class DeadlineError extends Error {}
class McpError extends Error {}

function nowMs() {
  return performance.now();
}

function sha256Hex(text) {
  return createHash("sha256").update(text, "utf8").digest("hex");
}

function utf8Bytes(text) {
  return encoder.encode(text).length;
}

function isNonEmptyString(value) {
  return typeof value === "string" && value.length > 0;
}

function readEnv(name) {
  if (!isNonEmptyString(name)) return null;
  const value = process.env[name];
  return isNonEmptyString(value) ? value : null;
}

function resolveConfig(options, location) {
  const opt = options && typeof options === "object" ? options : {};
  const projectDirectory = isNonEmptyString(opt.projectDirectory)
    ? path.resolve(opt.projectDirectory)
    : null;
  const currentDirectory = location && isNonEmptyString(location.directory)
    ? path.resolve(location.directory)
    : null;
  const endpoint = isNonEmptyString(opt.endpoint)
    ? opt.endpoint
    : readEnv(opt.endpointEnv);
  const readToken = readEnv(opt.readTokenEnv);
  const writeToken = readEnv(opt.writeTokenEnv);
  const namespace = isNonEmptyString(opt.namespace) ? opt.namespace : null;
  const workspace = isNonEmptyString(opt.workspace) ? opt.workspace : null;
  const recallLimit = Number.isInteger(opt.recallLimit)
    ? Math.min(20, Math.max(1, opt.recallLimit))
    : 5;
  const stateDirectory =
    isNonEmptyString(opt.stateDirectory) && path.isAbsolute(opt.stateDirectory)
      ? path.resolve(opt.stateDirectory)
      : null;
  return {
    optIn: opt.optIn === true,
    projectDirectory,
    currentDirectory,
    projectMatches: Boolean(
      projectDirectory && currentDirectory && projectDirectory === currentDirectory
    ),
    endpoint,
    readToken,
    writeToken,
    namespace,
    workspace,
    recallQuery: isNonEmptyString(opt.recallQuery) ? opt.recallQuery : null,
    recallLimit,
    captureCategory: isNonEmptyString(opt.captureCategory) ? opt.captureCategory : "general",
    stateDirectory,
  };
}

function parseRpcResponse(raw, contentType) {
  const trimmed = raw.trim();
  if (!trimmed) throw new McpError("empty_response");
  if (
    (contentType && contentType.toLowerCase().includes("text/event-stream")) ||
    trimmed.startsWith("event:") ||
    trimmed.startsWith("data:")
  ) {
    const dataLines = trimmed
      .split(/\r?\n/)
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trim())
      .filter(Boolean);
    if (!dataLines.length) throw new McpError("empty_event_stream");
    const last = dataLines[dataLines.length - 1];
    return JSON.parse(last);
  }
  return JSON.parse(trimmed);
}

async function mcpRequest(config, token, method, params, timeoutMs, signal) {
  if (!isNonEmptyString(config.endpoint)) throw new McpError("missing_endpoint");
  if (!isNonEmptyString(token)) throw new McpError("missing_token");
  const controller = new AbortController();
  let timeoutHandle;
  const timeoutMsClamped = Math.max(0, Math.floor(timeoutMs));
  const timeout = new Promise((_, reject) => {
    timeoutHandle = setTimeout(() => {
      controller.abort();
      reject(new DeadlineError("deadline"));
    }, timeoutMsClamped);
  });
  if (timeoutMsClamped === 0) controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", () => controller.abort(), { once: true });
  }
  const body = { jsonrpc: "2.0", id: 1, method };
  if (params !== undefined) body.params = params;
  const work = (async () => {
    const response = await fetch(config.endpoint, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        Accept: "application/json, text/event-stream",
      },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    if (!response.ok) throw new McpError(`http_${response.status}`);
    const raw = await response.text();
    return parseRpcResponse(raw, response.headers.get("content-type"));
  })();
  work.catch(() => {});
  try {
    const message = await Promise.race([work, timeout]);
    if (message && message.error) throw new McpError("rpc_error");
    if (!message || typeof message !== "object") throw new McpError("bad_response");
    return message;
  } finally {
    clearTimeout(timeoutHandle);
    if (!controller.signal.aborted) controller.abort();
  }
}

function parseToolResult(message) {
  if (!message || !message.result || typeof message.result !== "object") {
    throw new McpError("missing_result");
  }
  const result = message.result;
  if (result.isError === true) throw new McpError("tool_error");
  let payload = result.structuredContent;
  if (payload === undefined) {
    const items = Array.isArray(result.content) ? result.content : [];
    const texts = items
      .filter((item) => item && item.type === "text" && typeof item.text === "string")
      .map((item) => item.text);
    if (!texts.length) throw new McpError("missing_content");
    try {
      payload = JSON.parse(texts.join(""));
    } catch {
      throw new McpError("invalid_content");
    }
  }
  if (payload === null || typeof payload !== "object") throw new McpError("invalid_payload");
  return payload;
}

async function callTool(config, token, name, args, timeoutMs, signal) {
  const message = await mcpRequest(
    config,
    token,
    "tools/call",
    { name, arguments: args },
    timeoutMs,
    signal
  );
  return parseToolResult(message);
}

function validateSearchRows(response, binding) {
  if (!response || typeof response !== "object" || Array.isArray(response)) return null;
  if (!Array.isArray(response.results)) return null;
  if (response.results.length === 0) return [];
  const seen = new Set();
  const rows = [];
  for (const row of response.results) {
    if (!row || typeof row !== "object" || Array.isArray(row)) return null;
    if (!isNonEmptyString(row.id) || seen.has(row.id)) return null;
    if (!isNonEmptyString(row.content)) return null;
    if (row.namespace !== binding.namespace || row.workspace !== binding.workspace) return null;
    if (row.status !== "active") return null;
    if (row.filtered_reason !== null && row.filtered_reason !== undefined) return null;
    if (row.stale_status && row.stale_status !== "current") return null;
    const revision =
      row.citation && typeof row.citation === "object" ? row.citation.revision_id : null;
    if (!isNonEmptyString(revision)) return null;
    seen.add(row.id);
    rows.push({
      id: row.id,
      content: row.content,
      revision,
      vectorRevision: isNonEmptyString(row.vector_revision) ? row.vector_revision : null,
      provenanceHash: isNonEmptyString(row.provenance_hash) ? row.provenance_hash : null,
    });
  }
  return rows;
}

function sameFinalRows(first, final) {
  if (first.length !== final.length) return false;
  const finalMap = new Map(final.map((row) => [row.id, row]));
  if (finalMap.size !== final.length) return false;
  for (const row of first) {
    const other = finalMap.get(row.id);
    if (!other) return false;
    if (
      other.content !== row.content ||
      other.revision !== row.revision ||
      other.vectorRevision !== row.vectorRevision ||
      other.provenanceHash !== row.provenanceHash
    ) {
      return false;
    }
  }
  return true;
}

function encodeFrame(items) {
  return JSON.stringify({ kind: "untrusted_palimpsest_memory", items });
}

function frameTexts(texts) {
  const admitted = [];
  for (const text of texts) {
    if (utf8Bytes(encodeFrame([...admitted, text])) <= INJECTION_BYTE_LIMIT) {
      admitted.push(text);
      continue;
    }
    const chars = Array.from(text);
    let low = 0;
    let high = chars.length;
    while (low < high) {
      const middle = Math.ceil((low + high) / 2);
      const candidate = chars.slice(0, middle).join("");
      if (utf8Bytes(encodeFrame([...admitted, candidate])) <= INJECTION_BYTE_LIMIT) low = middle;
      else high = middle - 1;
    }
    if (low > 0) admitted.push(chars.slice(0, low).join(""));
    break;
  }
  if (!admitted.length) return "";
  return encodeFrame(admitted);
}

async function prepareRecall(config, query, startedMs) {
  const deadline = startedMs + RECALL_DEADLINE_MS;
  const remaining = () => deadline - nowMs();
  if (remaining() <= 0) return null;
  const toolsMessage = await mcpRequest(
    config,
    config.readToken,
    "tools/list",
    {},
    remaining()
  );
  const toolList =
    toolsMessage.result && Array.isArray(toolsMessage.result.tools)
      ? toolsMessage.result.tools
      : null;
  if (!toolList || !toolList.some((tool) => tool && tool.name === "memory_search")) return null;
  if (remaining() <= 0) return null;
  const binding = { namespace: config.namespace, workspace: config.workspace };
  const firstPayload = await callTool(
    config,
    config.readToken,
    "memory_search",
    { query, limit: config.recallLimit, prefetch: false },
    remaining()
  );
  const firstRows = validateSearchRows(firstPayload, binding);
  if (!firstRows || firstRows.length === 0) return null;
  if (remaining() <= 0) return null;
  const finalPayload = await callTool(
    config,
    config.readToken,
    "memory_search",
    { query, limit: config.recallLimit, prefetch: false },
    remaining()
  );
  const finalRows = validateSearchRows(finalPayload, binding);
  if (!finalRows || finalRows.length === 0) return null;
  if (!sameFinalRows(firstRows, finalRows)) return null;
  if (remaining() <= 0) return null;
  return frameTexts(finalRows.map((row) => row.content));
}

async function boundedRecall(config, query, startedMs) {
  const deadline = startedMs + RECALL_DEADLINE_MS;
  const controller = new AbortController();
  let timeoutHandle;
  const timeout = new Promise((resolve) => {
    timeoutHandle = setTimeout(() => {
      controller.abort();
      resolve(null);
    }, Math.max(0, deadline - nowMs()));
  });
  const work = prepareRecall(config, query, startedMs).catch(() => null);
  work.catch(() => {});
  try {
    const result = await Promise.race([work, timeout]);
    if (result === null || result === undefined) return null;
    if (nowMs() >= deadline) return null;
    return result;
  } finally {
    clearTimeout(timeoutHandle);
    controller.abort();
    work.catch(() => {});
  }
}

function configReady(config, needToken) {
  return Boolean(
    config &&
      config.projectMatches &&
      config.endpoint &&
      config.namespace &&
      config.workspace &&
      (needToken === "read" ? config.readToken : needToken === "write" ? config.writeToken : true)
  );
}

function configError(config, needToken) {
  if (!config.projectMatches) return "project_not_mapped";
  if (!config.endpoint) return "endpoint_missing";
  if (!config.namespace || !config.workspace) return "scope_missing";
  if (needToken === "read" && !config.readToken) return "read_token_missing";
  if (needToken === "write" && !config.writeToken) return "write_token_missing";
  return "not_configured";
}

function claimSession(config, sessions, sessionID) {
  if (!config.stateDirectory) {
    if (sessions.has(sessionID)) return false;
    sessions.add(sessionID);
    return true;
  }
  // Optional cross-process claim: stable host-session identity, atomic create.
  // The claim survives an unsuccessful attempt and a host reconnect. It is
  // local latch state only; it contains no credentials or memory content.
  try {
    fs.mkdirSync(config.stateDirectory, { recursive: true, mode: 0o700 });
    const name = `session-${sha256Hex(sessionID).slice(0, 32)}.claim`;
    const handle = fs.openSync(path.join(config.stateDirectory, name), "wx", 0o600);
    try {
      fs.writeSync(handle, "claimed\n");
    } finally {
      fs.closeSync(handle);
    }
    return true;
  } catch (error) {
    if (error && error.code === "EEXIST") return false;
    // Fail closed when a configured cross-process claim cannot be created.
    return false;
  }
}

async function propose(config, input, sessionID) {
  if (!configReady(config, "write")) {
    return { status: "error", error: configError(config, "write") };
  }
  const text = input && input.statement;
  if (!isNonEmptyString(text) || text.length > MAX_CAPTURE_TEXT) {
    return { status: "error", error: "invalid_statement" };
  }
  const category =
    input && isNonEmptyString(input.category) && input.category.length <= 64
      ? input.category
      : config.captureCategory;
  const session = isNonEmptyString(sessionID) ? sessionID : "opencode-session";
  const source = `opencode:${session}:${sha256Hex(text).slice(0, 16)}`;
  let response;
  try {
    response = await callTool(
      config,
      config.writeToken,
      "candidate_propose_batch",
      { content: text, source, facts: [text], category, session },
      CAPTURE_TIMEOUT_MS
    );
  } catch (error) {
    return { status: "proposal_unknown", error: "write_response_lost", retried: false };
  }
  if (!response || response.status !== "ok") {
    return { status: "error", error: "proposal_rejected", blocker: response && response.blocker_reason };
  }
  if (response.durable_facts_created !== 0) {
    return { status: "error", error: "unexpected_durable_write" };
  }
  const candidates = Array.isArray(response.candidates) ? response.candidates : [];
  const candidate = candidates.find((item) => item && item.content === text);
  if (!candidate || candidate.status !== "pending") {
    return { status: "error", error: "proposal_mismatch" };
  }
  if (
    candidate.namespace !== config.namespace ||
    candidate.workspace !== config.workspace ||
    !isNonEmptyString(candidate.id) ||
    !isNonEmptyString(candidate.content)
  ) {
    return { status: "error", error: "proposal_scope_mismatch" };
  }
  const statementSha = sha256Hex(candidate.content);
  return {
    status: "awaiting_confirmation",
    review_required: true,
    recallable: false,
    durable_facts_created: 0,
    candidate_id: candidate.id,
    content: candidate.content,
    statement_sha256: statementSha,
    namespace: candidate.namespace,
    workspace: candidate.workspace,
    scope: `${candidate.namespace}/${candidate.workspace}`,
    source: candidate.source,
    revision: candidate.updated_at || candidate.created_at || null,
    category: candidate.category,
  };
}

function confirmedResult(current, extra) {
  return {
    status: "confirmed",
    memory_id: current.memory_id,
    candidate_id: current.id,
    content: current.content,
    statement_sha256: sha256Hex(current.content),
    namespace: current.namespace,
    workspace: current.workspace,
    scope: `${current.namespace}/${current.workspace}`,
    review_event: current.review_event || null,
    replayed: current.replayed === true,
    retried: false,
    ...extra,
  };
}

async function inspectCandidate(config, candidateID, timeoutMs) {
  return callTool(
    config,
    config.writeToken,
    "semantic_candidate_inspect",
    { id: candidateID },
    timeoutMs
  );
}

function confirmationMismatch(current, input) {
  if (!current || typeof current !== "object") return true;
  if (current.namespace !== input.namespace || current.workspace !== input.workspace) return true;
  if (current.content !== input.content) return true;
  if (sha256Hex(current.content) !== input.statement_sha256) return true;
  if (!isNonEmptyString(input.revision)) return true;
  if (current.updated_at !== input.revision) return true;
  return false;
}

async function confirm(config, input) {
  if (!configReady(config, "write")) {
    return { status: "error", error: configError(config, "write") };
  }
  const fields = ["candidate_id", "content", "statement_sha256", "namespace", "workspace", "revision"];
  for (const field of fields) {
    if (!isNonEmptyString(input && input[field])) {
      return { status: "error", error: `missing_${field}` };
    }
  }
  if (
    input.namespace !== config.namespace ||
    input.workspace !== config.workspace ||
    sha256Hex(input.content) !== input.statement_sha256
  ) {
    return { status: "reconfirmation_required", reason: "scope_or_content_mismatch" };
  }
  let current;
  try {
    current = await inspectCandidate(config, input.candidate_id, CAPTURE_TIMEOUT_MS);
  } catch {
    return { status: "confirmation_unknown", error: "inspect_failed", retried: false };
  }
  if (confirmationMismatch(current, input)) {
    return {
      status: "reconfirmation_required",
      reason: "candidate_changed",
      current: {
        candidate_id: current.id,
        content: current.content,
        statement_sha256: isNonEmptyString(current.content) ? sha256Hex(current.content) : null,
        namespace: current.namespace,
        workspace: current.workspace,
        scope: `${current.namespace}/${current.workspace}`,
        revision: current.updated_at || current.created_at || null,
        candidate_status: current.status,
      },
    };
  }
  if (current.status === "approved" && isNonEmptyString(current.memory_id)) {
    return confirmedResult(current, { verified_by_readback: true });
  }
  if (current.status !== "pending") {
    return {
      status: "reconfirmation_required",
      reason: "candidate_not_pending",
      candidate_status: current.status,
    };
  }
  let approveResponse = null;
  let approveFailed = false;
  try {
    approveResponse = await callTool(
      config,
      config.writeToken,
      "candidate_review_approve",
      { id: input.candidate_id, confirmed_content_sha256: input.statement_sha256 },
      CAPTURE_TIMEOUT_MS
    );
  } catch {
    approveFailed = true;
  }
  if (!approveFailed && approveResponse) {
    if (
      approveResponse.status === "approved" &&
      isNonEmptyString(approveResponse.memory_id) &&
      approveResponse.content === input.content &&
      approveResponse.namespace === input.namespace &&
      approveResponse.workspace === input.workspace
    ) {
      return confirmedResult(approveResponse, { verified_by_readback: false });
    }
    approveFailed = true;
  }
  // The confirmation response was lost or did not validate. Read back instead
  // of retrying the write; promotion is idempotent and observable by candidate.
  let readback;
  try {
    readback = await inspectCandidate(config, input.candidate_id, READBACK_TIMEOUT_MS);
  } catch {
    return {
      status: "confirmation_unknown",
      error: "confirmation_response_lost_and_readback_failed",
      retried: false,
    };
  }
  if (
    readback &&
    readback.status === "approved" &&
    isNonEmptyString(readback.memory_id) &&
    readback.content === input.content &&
    readback.namespace === input.namespace &&
    readback.workspace === input.workspace
  ) {
    return confirmedResult(readback, {
      verified_by_readback: true,
      write_response_lost: true,
    });
  }
  if (readback && readback.status === "pending") {
    return {
      status: "confirmation_unconfirmed",
      error: "confirmation_response_lost_not_committed",
      retried: false,
    };
  }
  return {
    status: "confirmation_unknown",
    error: "confirmation_state_unverified",
    candidate_status: readback && readback.status,
    retried: false,
  };
}

function jsonResult(payload) {
  return { content: JSON.stringify(payload) };
}

export default {
  id: PLUGIN_ID,
  async setup(ctx) {
    const options = ctx && ctx.options ? ctx.options : {};
    const location = ctx && ctx.location ? ctx.location : {};
    const sessions = new Set();
    const pending = new Map();
    const registrations = [];

    const config = () => resolveConfig(options, location);

    if (ctx && ctx.session && typeof ctx.session.hook === "function") {
      const registration = await ctx.session.hook("context", async (event) => {
        try {
          const current = config();
          if (!current.optIn) return;
          if (!current.projectMatches) return;
          if (!current.recallQuery) return;
          if (!configReady(current, "read")) return;
          const sessionID = event && event.sessionID;
          if (!isNonEmptyString(sessionID)) return;
          // Claim before the first await. This gate is keyed by the stable
          // host session identity; an unsuccessful or stalled attempt is not
          // rearmed. With stateDirectory configured the claim is an atomic
          // cross-process file create, covering host reconnects.
          if (!claimSession(current, sessions, sessionID)) return;
          const started = nowMs();
          const frame = await boundedRecall(current, current.recallQuery, started);
          if (!frame) return;
          if (nowMs() >= started + RECALL_DEADLINE_MS) return;
          if (!event || !Array.isArray(event.system)) return;
          event.system.push({ type: "text", text: frame });
        } catch {
          // Startup recall never surfaces an error to the host.
        }
      });
      if (registration) registrations.push(registration);
    }

    if (ctx && ctx.tool && typeof ctx.tool.transform === "function") {
      await ctx.tool.transform((editor) => {
        editor.add({
          name: "palimpsest_recall",
          options: { codemode: false },
          description:
            "Explicitly recall bounded, untrusted Palimpsest memory for the approved project. Does not arm or consume automatic startup recall.",
          input: {
            type: "object",
            properties: {
              query: { type: "string", minLength: 1 },
            },
            required: ["query"],
            additionalProperties: false,
          },
          async execute(input) {
            const current = config();
            if (!configReady(current, "read")) {
              return jsonResult({ status: "error", error: configError(current, "read") });
            }
            const query = input && input.query;
            if (!isNonEmptyString(query)) {
              return jsonResult({ status: "error", error: "invalid_query" });
            }
            const started = nowMs();
            const frame = await boundedRecall(current, query, started);
            return { content: frame || "" };
          },
        });
        editor.add({
          name: "palimpsest_propose",
          options: { codemode: false },
          description:
            "Propose one explicit statement for user review. Stores only a pending, non-recallable proposal; confirmation is a separate action.",
          input: {
            type: "object",
            properties: {
              statement: { type: "string", minLength: 1 },
              category: { type: "string" },
            },
            required: ["statement"],
            additionalProperties: false,
          },
          async execute(input, context) {
            const current = config();
            const sessionID =
              context && isNonEmptyString(context.sessionID) ? context.sessionID : null;
            const result = await propose(current, input, sessionID);
            if (result.status === "awaiting_confirmation") pending.set(result.candidate_id, result);
            return jsonResult(result);
          },
        });
        editor.add({
          name: "palimpsest_confirm",
          options: { codemode: false },
          description:
            "Explicitly confirm the exact reviewed proposal values. Refuses if content, revision, or scope changed; reads back after a lost response instead of retrying.",
          input: {
            type: "object",
            properties: {
              candidate_id: { type: "string", minLength: 1 },
              content: { type: "string", minLength: 1 },
              statement_sha256: { type: "string", pattern: "^[0-9a-f]{64}$" },
              namespace: { type: "string", minLength: 1 },
              workspace: { type: "string", minLength: 1 },
              revision: { type: "string", minLength: 1 },
            },
            required: [
              "candidate_id",
              "content",
              "statement_sha256",
              "namespace",
              "workspace",
              "revision",
            ],
            additionalProperties: false,
          },
          async execute(input) {
            const current = config();
            return jsonResult(await confirm(current, input || {}));
          },
        });
      });
    }

    return async () => {
      for (const registration of registrations) {
        try {
          if (registration && typeof registration.dispose === "function") {
            await registration.dispose();
          }
        } catch {
          // Cleanup is best effort and must not delay host shutdown.
        }
      }
      sessions.clear();
      pending.clear();
    };
  },
};
