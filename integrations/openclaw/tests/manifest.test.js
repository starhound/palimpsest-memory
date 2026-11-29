import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { CONFIG_SCHEMA } from "../lib/config.js";
import { TOOL_NAMES } from "../lib/plugin.js";

const root = new URL("../", import.meta.url);
const manifest = JSON.parse(await readFile(new URL("openclaw.plugin.json", root), "utf8"));
const pkg = JSON.parse(await readFile(new URL("package.json", root), "utf8"));

test("manifest declares the memory slot and a config schema", () => {
  assert.equal(manifest.id, "palimpsest-memory");
  assert.equal(manifest.kind, "memory");
  assert.equal(manifest.configSchema.additionalProperties, false);
  assert.deepEqual(manifest.configSchema, CONFIG_SCHEMA);
});

test("manifest config hints never mark a secret field", () => {
  for (const key of Object.keys(manifest.uiHints ?? {})) {
    assert.ok(Object.hasOwn(manifest.configSchema.properties, key), key);
    assert.notEqual(manifest.uiHints[key].sensitive, true, key);
  }
});

test("manifest declares tool ownership and side-effect metadata", () => {
  assert.deepEqual([...manifest.contracts.tools].sort(), [...TOOL_NAMES].sort());
  for (const name of TOOL_NAMES) {
    assert.ok(manifest.toolMetadata[name], name);
  }
  for (const name of ["palimpsest_remember", "palimpsest_correct", "palimpsest_forget"]) {
    assert.equal(manifest.toolMetadata[name].sideEffecting, true, name);
  }
  assert.equal(manifest.activation.onStartup, true);
  assert.deepEqual(manifest.contracts.conversationAccess, ["read"]);
});

test("package metadata is dependency-minimal and pinned to a tested host", () => {
  assert.equal(pkg.private, true, "must not be published");
  assert.equal(pkg.type, "module");
  assert.deepEqual(pkg.openclaw.extensions, ["./index.js"]);
  assert.equal(pkg.dependencies, undefined);
  assert.equal(pkg.devDependencies, undefined);
  assert.match(pkg.openclaw.compat.pluginApi, /2026\.11\.11/);
});

test("the runtime entry exists and imports the plugin factory only", async () => {
  const entry = await readFile(new URL("index.js", root), "utf8");
  assert.match(entry, /definePluginEntry/);
  assert.match(entry, /createPluginDefinition/);
});

test("no credential values are stored in the package", async () => {
  assert.ok(!JSON.stringify(manifest).match(/PALIMPSEST_(READ|WRITE)_TOKEN\s*[:=]/));
  assert.ok(!JSON.stringify(pkg).match(/PALIMPSEST_(READ|WRITE)_TOKEN\s*[:=]/));
});