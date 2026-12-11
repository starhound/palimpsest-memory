---
name: palimpsest-memory
description: Use when recalling or recording durable facts through the Palimpsest MCP tools. Recall before asking the user to repeat themselves; never store secrets.
---

# Palimpsest memory

The `palimpsest` MCP server is configured by `palimpsest install claude`, not by this plugin. If its tools are absent, tell the user to run `palimpsest install claude` and stop; do not try to start a server or edit configuration.

- Recall relevant memory before asking the user to repeat context.
- Record only durable, user-confirmed facts. Never record credentials, tokens or private keys.
- A write that the tools refuse or cannot confirm did not happen; report it as not saved.
