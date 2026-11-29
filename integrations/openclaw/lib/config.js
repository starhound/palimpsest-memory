/** Configuration, credential and endpoint policy for the Palimpsest memory slot. */
export class ConfigError extends Error {
  constructor(message) {
    super(message);
    this.name = "ConfigError";
    this.code = "invalid_config";
  }
}

export const READ_ENV = "PALIMPSEST_READ_TOKEN";
export const WRITE_ENV = "PALIMPSEST_WRITE_TOKEN";
export const PROVIDER_ID = "palimpsest-memory";
export const DEFAULT_ENDPOINT = "http://127.0.0.1:15301/mcp";

export const CONFIG_DEFAULTS = Object.freeze({
  endpoint: DEFAULT_ENDPOINT,
  namespace: "openclaw",
  workspace: "global",
  autoRecall: true,
  recallLimit: 6,
  recallBudgetBytes: 4096,
  timeoutMs: 3000,
  allowConversationAudience: false,
  allowConversationWrites: false,
});

const CONFIG_KEYS = new Set(Object.keys(CONFIG_DEFAULTS));
const SECRET_LIKE = /(token|secret|credential|password|passwd|bearer|api[-_]?key)/i;
const INVALID_SCOPE_CHAR = /[^A-Za-z0-9._:-]/;
const HOSTS = new Set(["127.0.0.1", "[::1]", "::1"]);

export const CONFIG_SCHEMA = Object.freeze({
  type: "object",
  additionalProperties: false,
  properties: {
    endpoint: {
      type: "string",
      default: DEFAULT_ENDPOINT,
      description:
        "Literal loopback authority endpoint: http://127.0.0.1:<port>/mcp or http://[::1]:<port>/mcp. No credentials, query or fragment.",
    },
    namespace: {
      type: "string",
      default: CONFIG_DEFAULTS.namespace,
      description: "Expected server-controlled namespace reported by authenticated authority health.",
    },
    workspace: {
      type: "string",
      default: CONFIG_DEFAULTS.workspace,
      description: "Expected server-controlled workspace reported by authenticated authority health.",
    },
    autoRecall: {
      type: "boolean",
      default: true,
      description: "Inject a bounded, framed fused-recall block before the model prompt for trusted owner turns.",
    },
    recallLimit: {
      type: "integer",
      minimum: 1,
      maximum: 20,
      default: 6,
      description: "Maximum fused recall records per automatic recall block or search page.",
    },
    recallBudgetBytes: {
      type: "integer",
      minimum: 512,
      maximum: 32768,
      default: 4096,
      description: "UTF-8 byte budget for one automatic recall block.",
    },
    timeoutMs: {
      type: "integer",
      minimum: 250,
      maximum: 15000,
      default: 3000,
      description: "Per-request authority timeout. Reads are retried on the next turn; writes are never retried.",
    },
    allowConversationAudience: {
      type: "boolean",
      default: false,
      description: "Allow recall reads in group/channel conversations. Owner-private turns are always allowed.",
    },
    allowConversationWrites: {
      type: "boolean",
      default: false,
      description: "Allow durable writes from conversation audience. Owner-directed writes are the default.",
    },
  },
});

/**
 * Accept only the literal loopback MCP transport the authority server serves.
 * Credentials, query strings, fragments, redirects and non-loopback hosts are
 * rejected before any socket is opened.
 */
export function assertLoopbackEndpoint(value) {
  let url;
  try {
    url = new URL(String(value));
  } catch {
    throw new ConfigError("authority endpoint is not a valid URL");
  }
  if (url.protocol !== "http:") throw new ConfigError("authority endpoint must use http on loopback");
  if (url.username || url.password) throw new ConfigError("authority endpoint must not embed credentials");
  if (url.search || url.hash) throw new ConfigError("authority endpoint must not carry a query or fragment");
  if (url.pathname !== "/mcp") throw new ConfigError("authority endpoint path must be exactly /mcp");
  if (!HOSTS.has(url.hostname)) throw new ConfigError("authority endpoint must be loopback (127.0.0.1 or ::1)");
  if (!url.port) throw new ConfigError("authority endpoint must name an explicit port");
  const port = Number(url.port);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new ConfigError("authority endpoint port is invalid");
  return url.origin + "/mcp";
}

function assertScope(value, name) {
  const parts = typeof value === "string" && value.length <= 64
    ? (name === "namespace" ? value.split("/") : [value]) : [];
  if (!parts.length || parts.some((part) => !part || INVALID_SCOPE_CHAR.test(part))) {
    throw new ConfigError(`${name} must be 1-64 characters of letters, digits, dot, colon, underscore or dash${name === "namespace" ? ", with optional slash separators" : ""}`);
  }
  return value;
}

function assertBoolean(value, name) {
  if (typeof value !== "boolean") throw new ConfigError(`${name} must be a boolean`);
  return value;
}

function assertInteger(value, name, min, max) {
  if (!Number.isInteger(value) || value < min || value > max) {
    throw new ConfigError(`${name} must be an integer between ${min} and ${max}`);
  }
  return value;
}

function readToken(env, name) {
  const raw = env?.[name];
  if (raw === undefined || raw === null || raw === "") return undefined;
  if (typeof raw !== "string") throw new ConfigError(`${name} must be a string`);
  if (Buffer.byteLength(raw, "utf8") > 8192) throw new ConfigError(`${name} exceeds the credential size limit`);
  if (!/^[\x21-\x7e]{32,8192}$/.test(raw)) {
    throw new ConfigError(`${name} must be 32-8192 printable non-space ASCII characters`);
  }
  return raw;
}

/**
 * Normalize non-secret plugin settings and the two role credentials.
 * Credentials are read from the environment only; settings that look secret
 * are refused rather than ignored, so a mis-scoped token cannot sit in config.
 */
export function normalizeConfig(pluginConfig, env = {}) {
  const raw = pluginConfig ?? {};
  if (typeof raw !== "object" || Array.isArray(raw)) throw new ConfigError("plugin config must be an object");
  for (const key of Object.keys(raw)) {
    if (SECRET_LIKE.test(key)) throw new ConfigError("credentials must come from the environment, not plugin settings");
    if (!CONFIG_KEYS.has(key)) throw new ConfigError(`unsupported plugin setting: ${key}`);
  }

  const config = {
    endpoint: assertLoopbackEndpoint(raw.endpoint ?? CONFIG_DEFAULTS.endpoint),
    namespace: assertScope(raw.namespace ?? CONFIG_DEFAULTS.namespace, "namespace"),
    workspace: assertScope(raw.workspace ?? CONFIG_DEFAULTS.workspace, "workspace"),
    autoRecall: assertBoolean(raw.autoRecall ?? CONFIG_DEFAULTS.autoRecall, "autoRecall"),
    recallLimit: assertInteger(raw.recallLimit ?? CONFIG_DEFAULTS.recallLimit, "recallLimit", 1, 20),
    recallBudgetBytes: assertInteger(raw.recallBudgetBytes ?? CONFIG_DEFAULTS.recallBudgetBytes, "recallBudgetBytes", 512, 32768),
    timeoutMs: assertInteger(raw.timeoutMs ?? CONFIG_DEFAULTS.timeoutMs, "timeoutMs", 250, 15000),
    allowConversationAudience: assertBoolean(
      raw.allowConversationAudience ?? CONFIG_DEFAULTS.allowConversationAudience,
      "allowConversationAudience",
    ),
    allowConversationWrites: assertBoolean(
      raw.allowConversationWrites ?? CONFIG_DEFAULTS.allowConversationWrites,
      "allowConversationWrites",
    ),
    readToken: readToken(env, READ_ENV),
    writeToken: readToken(env, WRITE_ENV),
  };
  if (config.readToken && config.writeToken && config.readToken === config.writeToken) {
    throw new ConfigError("read and write credentials must be distinct role tokens");
  }
  return Object.freeze(config);
}