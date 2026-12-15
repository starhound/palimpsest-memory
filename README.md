# Palimpsest Memory

**Give your AI agents a memory you can inspect, correct, and forget.**

Palimpsest keeps project decisions across sessions. Ask an agent why your team chose a database, follow the answer back to its source, and correct the record when the decision changes.

Start locally with SQLite. No model or embedding service is required. Connect Claude Code, Codex, or OpenCode over MCP, or use the native Hermes and OpenClaw integrations with an OpenSearch authority.

## Quickstart

Run the **preview installer** in a Bash terminal:

```bash
curl -fsSL https://starhound.github.io/palimpsest-memory/install.sh | bash
```

The wizard helps you set up local memory or connect to an existing service. It installs in your home directory without `sudo`. You’ll need Python 3.10+ with `venv`, `curl`, and `tar`.

[Inspect the installer](docs/site/install.sh) · [Windows and manual setup](docs/site/setup-cli.md) · [Stable releases](https://github.com/starhound/palimpsest-memory/releases)

## Where to start

- [Save and recall your first memory](docs/site/first-memory.md)
- [Troubleshoot setup and missing results](docs/site/troubleshooting.md)
- [Connect your agent](docs/site/agents.md)
- [Ask questions about a codebase with file and line citations](docs/site/coding.md)
- [Compare storage backends and plan a migration](docs/site/backend-switching.md)
- [Try opt-in cognition](docs/site/cognition.md): scoped timelines, episodes, procedures, contextual token retrieval, feedback and prefetch in a private sidecar. Default recall is unchanged.

[Documentation](https://starhound.github.io/palimpsest-memory/) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [MIT license](LICENSE)
