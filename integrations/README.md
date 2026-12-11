# Palimpsest host integrations

Each host directory owns its discovery, configuration, installation, and compatibility with that host. The memory engine, MCP protocol, and storage authority remain shared; a host package must not bootstrap a second authority behind the user's back.

| Host | Current distribution | Runtime behavior |
| --- | --- | --- |
| [Hermes](hermes/) | Palimpsest wheel installer | Native scoped OpenSearch provider on compatible Hermes builds |
| [OpenClaw](openclaw/) | Bundled package; installed by Palimpsest | Native memory slot |
| [OpenCode](opencode/) | Palimpsest wheel installer | MCP configuration only |
| [Claude Code](claude_code/) | Palimpsest wheel installer; content-only marketplace plugin for updates | MCP configuration only; the plugin declares no server |
| [Codex](codex/) | Palimpsest wheel installer | MCP configuration only |

`palimpsest install <host>` remains the common entry point. Python package paths use underscores where a host name would otherwise include a hyphen; this does not rename CLI arguments or constrain marketplace IDs. These source boundaries do not imply separate registry publication. A standalone package must declare its exact host compatibility and pass installation and read-back in a disposable profile on the real host before publication.
