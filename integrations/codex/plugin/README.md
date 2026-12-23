# Palimpsest for Codex (plugin)

Version 0.20.1. A content-only plugin: one skill, one icon, no MCP server, no hooks, no apps, no settings and no credentials. It needs the local Palimpsest tools: install the `palimpsest` command, then run `palimpsest install codex`, which adds a managed `[mcp_servers.palimpsest]` block to `$CODEX_HOME/config.toml`. `palimpsest uninstall codex` removes that block (only while it is unchanged) and never deletes memory data. Installing or removing this plugin does not change the tool configuration.

Nothing is recalled or saved unless the user asks. Not yet validated by the Codex client or listed in any directory.
