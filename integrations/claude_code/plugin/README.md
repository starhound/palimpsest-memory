# Palimpsest for Claude Code (plugin)

Version 0.17.0. A content-only plugin: one skill, no MCP server, no hooks, no commands, no settings and no credentials. The server, its absolute launcher and its database, namespace and workspace are owned by `palimpsest install claude`, so installing, updating or removing this plugin never changes which backend Claude Code opens. The plugin version tracks the release; engine and backend compatibility are checked by the setup command, not implied by the plugin version.

The plugin cannot replace its own files; versions arrive only through the marketplace entry pinned to a release commit.

Install: `/plugin install palimpsest --marketplace starhound/palimpsest-memory`
