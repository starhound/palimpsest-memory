# Palimpsest for Claude Code

`palimpsest install claude` configures the shared MCP server in Claude Code. `palimpsest uninstall claude` removes the managed configuration without removing memory data. The adapter does not replace Claude Code's built-in memory. That setup command, not a plugin, owns the server launcher and the database, namespace and workspace it opens.

## Marketplace plugin (updates)

`plugin/` is a generated, content-only Claude Code plugin (`scripts/build_claude_code_plugin.py`; a test fails if it drifts). It carries one skill and **declares no MCP server, settings, hooks or credentials**, so installing, updating or removing it never changes which backend Claude Code opens. Its version tracks the Palimpsest release; it does not assert engine or backend compatibility.

It reaches users through a marketplace entry pinned to an exact release commit (`git-subdir` with `sha`). `scripts/publish_client_updates.py propose --tag vX.Y.Z` verifies the tag and writes `.claude-plugin/marketplace.json` for a reviewed pull request; it does not publish anything. Until that file is merged to `main`, nothing is offered to users.

| Step | Who/what | Gate |
| --- | --- | --- |
| Pin a release | maintainer opens a PR with the proposed `.claude-plugin/marketplace.json` | human review and merge |
| See the new version | `claude plugin marketplace update palimpsest` | user action, or marketplace auto-update |
| Install it | `claude plugin update palimpsest@palimpsest`, then `/reload-plugins` | user action, or marketplace auto-update |

Unattended updates use Claude Code's own marketplace auto-update, which is **off by default for third-party marketplaces**. A user opts in from `/plugin` → Marketplaces, or an administrator sets `autoUpdate` on the marketplace's `extraKnownMarketplaces` entry. Palimpsest never edits Claude Code settings to turn it on. Claude Code applies an auto-update only after a session starts, and a running session needs `/reload-plugins`.

After restarting Claude Code, run this read-only check from a trusted checkout of the selected release, in the same environment as the client:

```bash
set -o pipefail
claude plugin list --json | python3 -B -m scripts.verify_claude_install
claude plugin details palimpsest@palimpsest
```

The check requires one enabled user registration for this ID and compares the installed files byte for byte with the build, including the skill and icon. It prints the version and file digests on success. Confirm that the host lists one `palimpsest-memory` skill and no hooks or MCP servers. An update command can report success even when the skill is missing. A disabled installation fails this readiness check without being re-enabled.

For a disposable folder marketplace, append `--local-marketplace NAME` to the Python command. This checks the folder Claude actually reads, never a cached fallback. Neither mode authenticates a release tag, proves the skill ran, or checks the separate server launcher. Run while the installation is not changing.

Installs made another way (`palimpsest install claude` alone, a copied directory, `--plugin-dir`) are not updated by this path. The wheel is updated separately with `palimpsest update`; a plugin update does not change or roll back the engine, and an engine rollback does not touch the plugin.
