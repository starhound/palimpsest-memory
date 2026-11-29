import test from "node:test";
import assert from "node:assert/strict";
import {
  CONFIG_SCHEMA,
  CONFIG_DEFAULTS,
  normalizeConfig,
  assertLoopbackEndpoint,
  ConfigError,
} from "../lib/config.js";

test("accepts literal loopback /mcp endpoints", () => {
  for (const endpoint of [
    "http://127.0.0.1:15301/mcp",
    "http://127.0.0.1:1/mcp",
    "http://[::1]:15301/mcp",
  ]) {
    assert.equal(assertLoopbackEndpoint(endpoint), endpoint);
  }
});

test("rejects non-loopback, credential-bearing, query, fragment and non-mcp endpoints", () => {
  for (const endpoint of [
    "http://example.com/mcp",
    "https://127.0.0.1:15301/mcp",
    "http://127.0.0.1/mcp",
    "http://127.0.0.1:15301/other",
    "http://127.0.0.1:15301/mcp/",
    "http://user:pw@127.0.0.1:15301/mcp",
    "http://127.0.0.1:15301/mcp?x=1",
    "http://127.0.0.1:15301/mcp#frag",
    "http://localhost:15301/mcp",
    "http://127.0.0.1:15301",
    "http://127.0.0.1:0/mcp",
    "http://127.0.0.1:70000/mcp",
    "file:///tmp/mcp",
    "not a url",
  ]) {
    assert.throws(() => assertLoopbackEndpoint(endpoint), ConfigError, endpoint);
  }
});

test("applies bounded defaults", () => {
  const config = normalizeConfig({}, {});
  assert.equal(config.endpoint, CONFIG_DEFAULTS.endpoint);
  assert.equal(config.autoRecall, true);
  assert.equal(config.recallLimit, 6);
  assert.equal(config.recallBudgetBytes, 4096);
  assert.equal(config.timeoutMs, 3000);
  assert.equal(config.allowConversationAudience, false);
  assert.equal(config.allowConversationWrites, false);
  assert.equal(config.readToken, undefined);
  assert.equal(config.writeToken, undefined);
});

test("reads credentials only from the environment", () => {
  const config = normalizeConfig({}, {
    PALIMPSEST_READ_TOKEN: "r".repeat(40),
    PALIMPSEST_WRITE_TOKEN: "w".repeat(40),
  });
  assert.equal(config.readToken, "r".repeat(40));
  assert.equal(config.writeToken, "w".repeat(40));
});

test("refuses credentials placed in plugin settings", () => {
  assert.throws(
    () => normalizeConfig({ readToken: "leaked-in-config" }, { PALIMPSEST_READ_TOKEN: "r".repeat(40) }),
    (error) => error instanceof ConfigError && /environment/.test(error.message),
  );
  for (const key of ["writeToken", "bearerToken", "api_key", "secret", "password"]) {
    assert.throws(() => normalizeConfig({ [key]: "x" }, {}), ConfigError, key);
  }
});

test("refuses equal or malformed role credentials without echoing them", () => {
  const equal = "s".repeat(40);
  assert.throws(
    () => normalizeConfig({}, { PALIMPSEST_READ_TOKEN: equal, PALIMPSEST_WRITE_TOKEN: equal }),
    (error) => error instanceof ConfigError && !error.message.includes(equal),
  );
  for (const bad of ["short", "has space ".repeat(4), "tab\t".repeat(10)]) {
    assert.throws(
      () => normalizeConfig({}, { PALIMPSEST_READ_TOKEN: bad }),
      (error) => error instanceof ConfigError && !error.message.includes(bad.trim()),
    );
  }
});

test("preserves slash-separated authority namespaces without accepting malformed separators", () => {
  assert.equal(normalizeConfig({ namespace: "agent/default" }, {}).namespace, "agent/default");
  for (const namespace of ["/agent", "agent/", "agent//default", "agent/default\n", "x".repeat(65)]) {
    assert.throws(() => normalizeConfig({ namespace }, {}), ConfigError, namespace);
  }
  assert.throws(() => normalizeConfig({ workspace: "other/profile" }, {}), ConfigError);
});

test("rejects unknown config keys and out-of-range values", () => {
  assert.throws(() => normalizeConfig({ surprise: true }, {}), ConfigError);
  assert.throws(() => normalizeConfig({ recallLimit: 21 }, {}), ConfigError);
  assert.throws(() => normalizeConfig({ recallLimit: 0 }, {}), ConfigError);
  assert.throws(() => normalizeConfig({ recallBudgetBytes: 10 }, {}), ConfigError);
  assert.throws(() => normalizeConfig({ timeoutMs: 99999 }, {}), ConfigError);
  assert.throws(() => normalizeConfig({ autoRecall: "yes" }, {}), ConfigError);
  assert.throws(() => normalizeConfig({ namespace: "" }, {}), ConfigError);
  assert.throws(() => normalizeConfig({ workspace: "has space" }, {}), ConfigError);
});

test("manifest schema mirrors supported settings and no secrets", () => {
  assert.equal(CONFIG_SCHEMA.additionalProperties, false);
  const keys = Object.keys(CONFIG_SCHEMA.properties);
  assert.deepEqual(keys.sort(), [
    "allowConversationAudience",
    "allowConversationWrites",
    "autoRecall",
    "endpoint",
    "namespace",
    "recallBudgetBytes",
    "recallLimit",
    "timeoutMs",
    "workspace",
  ]);
  for (const key of keys) {
    assert.ok(!/token|secret|credential|password/i.test(key), key);
  }
});