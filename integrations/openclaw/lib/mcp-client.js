/**
 * Dependency-free MCP Streamable HTTP client for the Palimpsest authority server.
 *
 * The server is stateless with json_response=True: plain JSON bodies, no
 * session id, no SSE. This client refuses redirects, bounds response size,
 * never retries a request on its own, and never puts a credential in an error.
 */
import { assertLoopbackEndpoint } from "./config.js";

const PROTOCOL_VERSION = "2025-06-18";
const MAX_RESPONSE_BYTES = 4 * 1024 * 1024;
const MAX_ERROR_CHARS = 240;

export class AuthorityAuthError extends Error {
  constructor(message) {
    super(message);
    this.name = "AuthorityAuthError";
    this.code = "authority_auth";
  }
}

export class AuthorityToolError extends Error {
  constructor(message) {
    super(message);
    this.name = "AuthorityToolError";
    this.code = "authority_tool";
  }
}

export class AuthorityUnavailableError extends Error {
  constructor(message, { retryable = false } = {}) {
    super(message);
    this.name = "AuthorityUnavailableError";
    this.code = "authority_unavailable";
    this.retryable = retryable;
  }
}

export class AuthorityProtocolError extends Error {
  constructor(message) {
    super(message);
    this.name = "AuthorityProtocolError";
    this.code = "authority_protocol";
  }
}

function bounded(message) {
  const text = String(message ?? "").replace(/[\u0000-\u001f\u007f]+/g, " ").trim();
  return text.length > MAX_ERROR_CHARS ? text.slice(0, MAX_ERROR_CHARS) + "…" : text;
}

export class McpClient {
  constructor({ endpoint, timeoutMs = 3000, fetchImpl = globalThis.fetch } = {}) {
    this.endpoint = assertLoopbackEndpoint(endpoint);
    if (!Number.isInteger(timeoutMs) || timeoutMs < 1) throw new TypeError("timeoutMs must be a positive integer");
    this.timeoutMs = timeoutMs;
    this.fetchImpl = fetchImpl;
    this._handshake = null;
    this._nextId = 1;
  }

  async _post(payload, token, signal) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(new Error("timeout")), this.timeoutMs);
    const onAbort = () => controller.abort(signal?.reason);
    if (signal) {
      if (signal.aborted) controller.abort(signal.reason);
      else signal.addEventListener("abort", onAbort, { once: true });
    }
    let response;
    try {
      response = await this.fetchImpl(this.endpoint, {
        method: "POST",
        redirect: "error",
        headers: {
          "content-type": "application/json",
          accept: "application/json",
          authorization: "Bearer " + token,
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
    } catch (error) {
      const reason = String(error?.message ?? "");
      if (/redirect/i.test(reason)) {
        throw new AuthorityUnavailableError("authority transport refused a redirect");
      }
      if (controller.signal.aborted || /abort|timeout/i.test(reason)) {
        throw new AuthorityUnavailableError("authority request timed out", { retryable: true });
      }
      throw new AuthorityUnavailableError("authority transport unavailable", { retryable: true });
    } finally {
      clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", onAbort);
    }

    if (response.status >= 300 && response.status < 400) {
      throw new AuthorityUnavailableError("authority transport refused a redirect");
    }
    if (response.status === 401 || response.status === 403) {
      throw new AuthorityAuthError("authority credential rejected");
    }
    if (response.status === 429 || response.status === 503) {
      throw new AuthorityUnavailableError("authority is not admitting requests", { retryable: true });
    }
    if (!response.ok) {
      throw new AuthorityUnavailableError("authority returned an unexpected status");
    }
    const declared = Number(response.headers.get("content-length") ?? 0);
    if (declared > MAX_RESPONSE_BYTES) {
      throw new AuthorityProtocolError("authority response exceeded the byte limit");
    }
    let buffer;
    try {
      buffer = await response.arrayBuffer();
    } catch {
      throw new AuthorityUnavailableError("authority response could not be read", { retryable: true });
    }
    if (buffer.byteLength > MAX_RESPONSE_BYTES) {
      throw new AuthorityProtocolError("authority response exceeded the byte limit");
    }
    let document;
    try {
      document = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buffer));
    } catch {
      throw new AuthorityProtocolError("authority response was not valid JSON");
    }
    return document;
  }

  _envelope(document, id) {
    if (document === null || typeof document !== "object" || Array.isArray(document)) {
      throw new AuthorityProtocolError("authority response envelope is invalid");
    }
    if (document.jsonrpc !== "2.0" || document.id !== id) {
      throw new AuthorityProtocolError("authority response envelope is invalid");
    }
    const hasResult = Object.hasOwn(document, "result");
    const hasError = Object.hasOwn(document, "error");
    if (hasResult === hasError) throw new AuthorityProtocolError("authority response envelope is ambiguous");
    if (hasError) {
      const message = bounded(document.error?.message ?? "authority request refused");
      throw new AuthorityToolError(message);
    }
    return document.result;
  }

  async _ensureHandshake(token, signal) {
    if (!this._handshake) {
      const id = this._nextId++;
      this._handshake = (async () => {
        const document = await this._post(
          {
            jsonrpc: "2.0",
            id,
            method: "initialize",
            params: {
              protocolVersion: PROTOCOL_VERSION,
              capabilities: {},
              clientInfo: { name: "openclaw-palimpsest", version: "0.1.0" },
            },
          },
          token,
          signal,
        );
        const result = this._envelope(document, id);
        if (!result || typeof result !== "object") {
          throw new AuthorityProtocolError("authority handshake is invalid");
        }
      })();
      this._handshake.catch(() => {
        this._handshake = null;
      });
    }
    await this._handshake;
  }

  /** Call one authority tool and return its structured payload. */
  async call(name, args, { token, signal } = {}) {
    if (typeof token !== "string" || token.length < 1) {
      throw new AuthorityAuthError("authority credential is not configured");
    }
    await this._ensureHandshake(token, signal);
    const id = this._nextId++;
    const document = await this._post(
      { jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: args ?? {} } },
      token,
      signal,
    );
    const result = this._envelope(document, id);
    if (!result || typeof result !== "object") {
      throw new AuthorityProtocolError("authority tool result is invalid");
    }
    if (result.isError === true) {
      const text = Array.isArray(result.content)
        ? result.content.filter((part) => part?.type === "text").map((part) => part.text).join(" ")
        : "";
      throw new AuthorityToolError(bounded(text || "authority operation refused"));
    }
    if (result.structuredContent !== undefined && result.structuredContent !== null) {
      if (typeof result.structuredContent !== "object" || Array.isArray(result.structuredContent)) {
        throw new AuthorityProtocolError("authority structured result is invalid");
      }
      return result.structuredContent;
    }
    // FastMCP 1.30 may return no structuredContent: exactly one text part whose
    // text is the JSON object. Anything else is ambiguous and refused.
    if (!Array.isArray(result.content) || result.content.length !== 1) {
      throw new AuthorityProtocolError("authority tool result had no unambiguous payload");
    }
    const part = result.content[0];
    if (!part || part.type !== "text" || typeof part.text !== "string" || !part.text) {
      throw new AuthorityProtocolError("authority tool result had no unambiguous payload");
    }
    let parsed;
    try {
      parsed = JSON.parse(part.text);
    } catch {
      throw new AuthorityProtocolError("authority tool payload was not JSON");
    }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new AuthorityProtocolError("authority tool payload was not a JSON object");
    }
    return parsed;
  }
}