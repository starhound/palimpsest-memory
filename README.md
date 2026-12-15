# Palimpsest Memory

![Palimpsest — evidence-first memory for AI agents](docs/site/assets/diagrams/palimpsest-hero.svg)

[![Latest stable release](https://img.shields.io/github/v/release/starhound/palimpsest-memory?label=stable)](https://github.com/starhound/palimpsest-memory/releases/latest)
[![Engine smoke checks](https://github.com/starhound/palimpsest-memory/actions/workflows/engine-smoke.yml/badge.svg?branch=main)](https://github.com/starhound/palimpsest-memory/actions/workflows/engine-smoke.yml)
[![Read the docs](https://img.shields.io/badge/docs-read%20online-326787)](https://starhound.github.io/palimpsest-memory/)
[![MIT license](https://img.shields.io/badge/license-MIT-28594D)](LICENSE)
[![Palimpsest Memory on Glama](https://glama.ai/mcp/servers/starhound/palimpsest-memory/badges/score.svg)](https://glama.ai/mcp/servers/starhound/palimpsest-memory)
[![Hermes Community Plugin](https://img.shields.io/badge/Hermes-Community%20Plugin-28594D)](https://github.com/NousResearch/hermes-agent/blob/main/plugin-catalog/palimpsest.yaml)

**Why did we choose SQLite?** Ask your agent next week, follow the answer back to the original decision, and correct the record when your team changes course.

## Top features

| Capability | What you can do | Where to start |
| --- | --- | --- |
| Local memory | Save a decision and recall it in another session without an embedding service. | [SQLite walkthrough](docs/site/first-memory.md) |
| Code citations | Check an answer against the source file and line it cites. | [Codebase guide](docs/site/coding.md) |
| Corrections and history | Update a decision and inspect earlier revisions. Retention rules determine what remains readable. | [OpenSearch authority](docs/site/opensearch-memory-authority.md) |
| Scoped access | Separate projects by namespace and workspace, and grant read and write access separately. | [Deployment options](docs/site/deployment.md) |
| Timelines and episodes | Explore how a decision evolved across selected memories. The optional sidecar leaves default recall unchanged. | [Opt-in cognition](docs/site/cognition.md) |

## Quickstart

### Claude Code, Codex and OpenCode

After [installing the CLI](docs/site/setup-cli.md), connect a local SQLite database over MCP. Replace `opencode` with `claude` or `codex` in both commands for those clients.

```bash
palimpsest install opencode --db /absolute/local/memory.sqlite3 --namespace team/default --workspace project
palimpsest doctor --client opencode --probe --timeout 15
```

The probe checks connectivity, tools and health. It does not test recall or enable automatic capture. [Verify recall](docs/site/first-memory.md) · [Switch or remove a client](docs/site/agents.md#mcp-clients)

### Hermes Agent

Already running a Palimpsest OpenSearch authority? Install the community memory provider from the Hermes catalog:

```bash
hermes plugins install palimpsest
```

[Connect your Hermes profile](docs/site/hermes-credentials.md#catalog-install) to the local authority. The catalog installs the reviewed plugin, not the server.

### OpenClaw

Use the [native OpenClaw integration](integrations/openclaw/README.md) with a scoped OpenSearch authority.

### Standalone or new server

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