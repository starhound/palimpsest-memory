/**
 * Palimpsest authority operations over MCP, with local validation and
 * revision-guarded mutations. Recall content is treated as untrusted data
 * by the callers; this module only transports and validates.
 */
import { randomUUID } from "node:crypto";
import { McpClient, AuthorityAuthError, AuthorityToolError, AuthorityUnavailableError } from "./mcp-client.js";
import { PROVIDER_ID } from "./config.js";

const MAX_CONTENT_CHARS = 4096;
const MAX_QUERY_CHARS = 4096;
const MAX_SOURCE_CHARS = 256;
const CATEGORIES = new Set(["general", "user_pref", "fact", "procedure", "preference"]);
const ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;
const REQUEST_ID_PATTERN = /^[A-Za-z0-9._:-]{1,128}$/;
const MAX_EXCERPT_CHARS = 2000;

export class AuthorityConflictError extends Error {
  constructor(message = "memory revision conflict") {
    super(message);
    this.name = "AuthorityConflictError";
    this.code = "revision_conflict";
  }
}

export class AuthorityInputError extends Error {
  constructor(message) {
    super(message);
    this.name = "AuthorityInputError";
    this.code = "invalid_arguments";
  }
}

function nonEmptyString(value, name, max) {
  if (typeof value !== "string" || value.length < 1) throw new AuthorityInputError(`${name} must be a non-empty string`);
  if (value.length > max) throw new AuthorityInputError(`${name} exceeds its size limit`);
  return value;
}

function positiveRevision(value) {
  if (!Number.isInteger(value) || value < 1) throw new AuthorityInputError("expected_revision must be a positive integer");
  return value;
}

function validId(value) {
  if (typeof value !== "string" || !ID_PATTERN.test(value)) throw new AuthorityInputError("id is not a valid memory id");
  return value;
}

function numberOrUndefined(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

/** Map a raw authority tool refusal onto the narrowest local failure class. */
function translate(error) {
  if (error instanceof AuthorityToolError) {
    if (/revision conflict/i.test(error.message)) return new AuthorityConflictError();
    if (/write credential required/i.test(error.message)) return new AuthorityAuthError("authority refused the write credential");
  }
  return error;
}

export class Authority {
  constructor(config, { fetchImpl } = {}) {
    this.config = config;
    this.read = new McpClient({ endpoint: config.endpoint, timeoutMs: config.timeoutMs, fetchImpl });
    this.write = new McpClient({ endpoint: config.endpoint, timeoutMs: config.timeoutMs, fetchImpl });
  }

  get hasReadCredential() {
    return typeof this.config.readToken === "string";
  }

  get hasWriteCredential() {
    return typeof this.config.writeToken === "string";
  }

  async _read(name, args, signal) {
    if (!this.hasReadCredential) throw new AuthorityAuthError("authority read credential is not configured");
    try {
      return await this.read.call(name, args, { token: this.config.readToken, signal });
    } catch (error) {
      throw translate(error);
    }
  }

  async _write(name, args, signal) {
    if (!this.hasWriteCredential) throw new AuthorityAuthError("authority write credential is not configured");
    try {
      return await this.write.call(name, args, { token: this.config.writeToken, signal });
    } catch (error) {
      throw translate(error);
    }
  }

  /**
   * Authenticated authority health: verifies engine identity, server scope and
   * both credential roles. `credential_role` is mandatory; a server build that
   * does not report it is refused rather than trusted.
   */
  async health({ signal } = {}) {
    if (!this.hasReadCredential) {
      return { status: "unavailable", message: "authority read credential is not configured" };
    }
    let readHealth;
    try {
      readHealth = await this._read("memory_health", {}, signal);
    } catch (error) {
      return { status: "unavailable", message: this._healthFailure(error, "read") };
    }
    const readFailure = this._verifyHealth(readHealth);
    if (readFailure) return { status: "unavailable", message: readFailure };
    if (readHealth.credential_role !== "read") {
      return { status: "unavailable", message: "read credential did not authenticate with the read role" };
    }

    const details = {
      engine: readHealth.engine,
      memory_backend: readHealth.memory_backend,
      authoritative: true,
      namespace: readHealth.namespace,
      workspace: readHealth.workspace,
      embedding_dimension: readHealth.embedding_dimension,
      read_role: "read",
    };
    if (typeof readHealth.schema === "string" && readHealth.schema.length <= 64) details.schema = readHealth.schema;

    if (!this.hasWriteCredential) {
      return { status: "degraded", message: "read-only: authority write credential is not configured", details: { ...details, write_role: "absent" } };
    }
    let writeHealth;
    try {
      writeHealth = await this._write("memory_health", {}, signal);
    } catch (error) {
      return { status: "unavailable", message: this._healthFailure(error, "write"), details };
    }
    const writeFailure = this._verifyHealth(writeHealth);
    if (writeFailure) return { status: "unavailable", message: writeFailure, details };
    if (writeHealth.credential_role !== "write") {
      return { status: "unavailable", message: "write credential did not authenticate with the write role", details };
    }
    return { status: "ready", details: { ...details, write_role: "write" } };
  }

  _healthFailure(error, role) {
    if (error instanceof AuthorityAuthError) return role + " credential rejected by the authority";
    if (error instanceof AuthorityUnavailableError) return "authority is unavailable";
    return "authority health check failed";
  }

  _verifyHealth(health) {
    if (!health || typeof health !== "object") return "authority health response was invalid";
    if (health.status !== "ok") return "authority reported status " + String(health.status ?? "unknown").slice(0, 32);
    if (health.engine !== "Palimpsest") return "authority engine identity mismatch";
    if (health.memory_backend !== "opensearch") return "authority memory backend mismatch";
    if (health.authoritative !== true) return "authority did not report authoritative=true";
    if (health.namespace !== this.config.namespace) return "authority namespace does not match the configured scope";
    if (health.workspace !== this.config.workspace) return "authority workspace does not match the configured scope";
    if (!Number.isInteger(health.embedding_dimension) || health.embedding_dimension < 1) {
      return "authority embedding dimension is missing or invalid";
    }
    if (!Object.hasOwn(health, "credential_role")) {
      return "authority does not report credential_role; upgrade the Palimpsest engine to a role-reporting build";
    }
    return null;
  }

  /** Fused recall over lexical, vector, BSC and entity channels. */
  async search(query, { limit, minScore, signal } = {}) {
    if (typeof query !== "string") throw new AuthorityInputError("query must be a string");
    const boundedQuery = query.length > MAX_QUERY_CHARS ? query.slice(0, MAX_QUERY_CHARS) : query;
    if (!boundedQuery.trim()) return { hits: [], coverage: "complete" };
    const effectiveLimit = Math.min(20, Math.max(1, Number.isInteger(limit) ? limit : this.config.recallLimit));
    const payload = await this._read("memory_search_hybrid", { query: boundedQuery, limit: effectiveLimit }, signal);
    const rows = payload && Array.isArray(payload.results) ? payload.results : null;
    if (!rows) throw new AuthorityUnavailableError("authority recall response was invalid");
    const seen = new Set();
    const hits = [];
    for (const row of rows) {
      if (!row || typeof row !== "object") continue;
      const id = row.id;
      if (typeof id !== "string" || !ID_PATTERN.test(id) || seen.has(id)) continue;
      if (!Number.isInteger(row.revision) || row.revision < 1) continue;
      if (typeof row.content !== "string") continue;
      const score = numberOrUndefined(row.score);
      if (typeof minScore === "number" && Number.isFinite(minScore)) {
        if (score === undefined || score < minScore) continue;
      }
      seen.add(id);
      hits.push({
        reference: { providerId: PROVIDER_ID, id, revision: String(row.revision) },
        excerpt: row.content.length > MAX_EXCERPT_CHARS ? row.content.slice(0, MAX_EXCERPT_CHARS) : row.content,
        ...(score === undefined ? {} : { score }),
        ...(typeof row.source === "string" ? { source: row.source.slice(0, MAX_SOURCE_CHARS) } : {}),
        record: {
          id,
          revision: row.revision,
          content: row.content,
          source: typeof row.source === "string" ? row.source : "",
          category: typeof row.category === "string" ? row.category : "general",
          updated_at: typeof row.updated_at === "string" ? row.updated_at : "",
          retrieval_method: typeof row.retrieval_method === "string" ? row.retrieval_method : "",
        },
      });
      if (hits.length >= effectiveLimit) break;
    }
    return { hits, coverage: "complete" };
  }

  /** Read one active revision; a stale reference is not_found, never substituted. */
  async inspect(id, { revision, from, lines, signal } = {}) {
    validId(id);
    let row;
    try {
      row = await this._read("memory_inspect", { id }, signal);
    } catch (error) {
      if (error instanceof AuthorityToolError && /unavailable|invalid arguments/i.test(error.message)) {
        return { status: "not_found" };
      }
      if (error instanceof AuthorityUnavailableError && /invalid arguments/i.test(error.message)) {
        return { status: "not_found" };
      }
      throw error;
    }
    if (!row || typeof row !== "object" || typeof row.content !== "string" || !Number.isInteger(row.revision)) {
      return { status: "not_found" };
    }
    if (revision !== undefined && revision !== null && String(revision) !== String(row.revision)) {
      return { status: "not_found" };
    }
    let text = row.content;
    let nextFrom;
    const start = Number.isInteger(from) && from >= 0 ? from : 0;
    if (start > 0 || Number.isInteger(lines)) {
      const split = text.split("\n");
      const count = Number.isInteger(lines) && lines > 0 ? lines : split.length - start;
      const selected = split.slice(start, start + count);
      text = selected.join("\n");
      nextFrom = start + selected.length < split.length ? start + selected.length : undefined;
    }
    return {
      status: "ok",
      text,
      content: row.content,
      revision: row.revision,
      reference: { providerId: PROVIDER_ID, id, revision: String(row.revision) },
      record: {
        id,
        revision: row.revision,
        source: typeof row.source === "string" ? row.source : "",
        category: typeof row.category === "string" ? row.category : "general",
        updated_at: typeof row.updated_at === "string" ? row.updated_at : "",
      },
      from: start,
      ...(nextFrom === undefined ? {} : { nextFrom }),
    };
  }

  /** Ordinary durable write. No review queue, no automatic retry. */
  async remember({ content, source, category = "general", requestId, signal } = {}) {
    nonEmptyString(content, "content", MAX_CONTENT_CHARS);
    const provenance = nonEmptyString(source, "source", MAX_SOURCE_CHARS);
    if (!CATEGORIES.has(category)) throw new AuthorityInputError("category is not supported by the authority");
    if (requestId !== undefined && (typeof requestId !== "string" || !REQUEST_ID_PATTERN.test(requestId))) {
      throw new AuthorityInputError("request_id is not a valid idempotency key");
    }
    const idempotencyKey = requestId ?? randomUUID();
    const payload = await this._write(
      "memory_remember",
      { content, source: provenance, category, request_id: idempotencyKey },
      signal,
    );
    if (!payload || typeof payload.id !== "string" || !Number.isInteger(payload.revision)) {
      throw new AuthorityUnavailableError("authority did not confirm the write");
    }
    return {
      status: "stored",
      reference: { providerId: PROVIDER_ID, id: payload.id, revision: String(payload.revision) },
      request_id: idempotencyKey,
      content_chars: content.length,
      category,
    };
  }

  /** Compare-and-swap replacement of the active revision. */
  async correct({ id, content, source, expectedRevision, signal } = {}) {
    validId(id);
    nonEmptyString(content, "content", MAX_CONTENT_CHARS);
    const provenance = nonEmptyString(source, "source", MAX_SOURCE_CHARS);
    const expected = positiveRevision(expectedRevision);
    let payload;
    try {
      payload = await this._write(
        "memory_correct",
        { id, content, source: provenance, expected_revision: expected },
        signal,
      );
    } catch (error) {
      throw translate(error);
    }
    if (!payload || !Number.isInteger(payload.revision) || payload.revision !== expected + 1) {
      throw new AuthorityUnavailableError("authority did not confirm the correction");
    }
    return {
      status: "corrected",
      reference: { providerId: PROVIDER_ID, id, revision: String(payload.revision) },
      previous_revision: expected,
    };
  }

  /** Compare-and-swap tombstone of the active revision. */
  async forget({ id, expectedRevision, signal } = {}) {
    validId(id);
    const expected = positiveRevision(expectedRevision);
    let payload;
    try {
      payload = await this._write("memory_forget", { id, expected_revision: expected }, signal);
    } catch (error) {
      throw translate(error);
    }
    if (!payload || !Number.isInteger(payload.revision) || payload.revision !== expected + 1) {
      throw new AuthorityUnavailableError("authority did not confirm the forget");
    }
    return {
      status: "forgotten",
      reference: { providerId: PROVIDER_ID, id, revision: String(payload.revision) },
      previous_revision: expected,
    };
  }
}