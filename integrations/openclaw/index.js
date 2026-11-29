import { definePluginEntry } from "openclaw/plugin-sdk/plugin-entry";
import { createPluginDefinition } from "./lib/plugin.js";

export default definePluginEntry(createPluginDefinition());