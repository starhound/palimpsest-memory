---
name: palimpsest-memory
description: Use only when the user asks to recall or remember something through the Palimpsest MCP tools. Never store secrets; never recall or save unprompted.
---

# Palimpsest memory

The `palimpsest` MCP server is configured by `palimpsest install codex`, not by this plugin. If its tools are absent, tell the user to run `palimpsest install codex` and stop; do not try to start a server or edit configuration.

- Use the tools only when the user asks you to recall or remember something. Do not search or write memory in the background.
- Record only durable facts the user has asked you to keep. Never record credentials, tokens or private keys.
- A write that the tools refuse or cannot confirm did not happen; report it as not saved.
