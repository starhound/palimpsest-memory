# Codex plugin submission packet (prepared, NOT submitted)

This is a source-only submission draft, not a marketplace listing. The package has
**not** been validated by a real Codex client. Do not submit without the checks below.

## Build and verify

    python3 scripts/build_codex_plugin.py            # write integrations/codex/plugin/
    python3 scripts/build_codex_plugin.py --check    # drift / extra-file / credential check
    python3 scripts/build_codex_plugin.py --zip out/palimpsest-codex-plugin-<version>.zip
    python3 -m unittest tests.test_codex_plugin

The ZIP has sorted entries, a fixed 1980-01-01 timestamp, fixed modes and no extra fields, so the
same sources give the same SHA-256 on any host. It is not in the production wheel allowlist.

## Manifest fields used (OpenAI docs, read 2026-12-15)

Source: developers.openai.com/plugins/deploy/submission (manifest field reference, Codex format),
/plugins/build/plugins (plugin structure, path rules), /plugins/deploy/desktop-only.

- Root: `name` (<=64, lowercase/hyphen), `version`, `description`, `author.name` (+ `url`),
  `homepage`, `repository`, `license`, `keywords` (<=25), `skills: "./skills/"`.
- Top level: `requires_local_executor: true` (desktop-only declaration; see risks).
- `interface`: `displayName` (<=30), `shortDescription` (<=30), `longDescription`,
  `developerName`, `category`, `capabilities` (required in Codex format), `websiteURL`,
  `supportURL`, `defaultPrompt`, `composerIcon` and `logo` (both required, `./`-relative, <=5 MiB,
  square, >=48 px).
- Not used: `mcpServers`, `apps`, hooks (public submission rejects apps and hooks),
  `extensions.com.openai.*` (review/publication objects), `$schema` (omit for Codex format).
- `.codex-plugin/` contains only `plugin.json`.

## What the user must know

The plugin is one skill. The tools come from the local install: `palimpsest install codex` writes a
delimited `[mcp_servers.palimpsest]` block to `$CODEX_HOME/config.toml` (default `~/.codex`), a
`config.toml.palimpsest-install.json` receipt, a one-time `config.toml.palimpsest-backup`, and the
shared launcher state. `palimpsest uninstall codex` removes the block and receipt only while the
block is unchanged. Verified on a disposable CODEX_HOME: it leaves the backup file and the launcher
state in place, may add a trailing newline to config.toml (not byte-identical), and never touches
memory data.

## Listing text (draft)

- Display name: Palimpsest Memory
- Subtitle (<=30): On-request local memory
- Description: see `interface.longDescription` in the manifest (local install required; recall and
  save only when asked; no automatic injection; does not replace Codex built-in memory).
- Category: Productivity (the dashboard may require a different title).

## Human steps (cannot and must not be automated)

1. In the OpenAI Platform org that will own the plugin, complete individual or business
   verification (Settings). Only an org owner, or a member with Apps Management Write, can submit.
2. Decide the publisher identity (the directory shows that verified name; the manifest says
   `Wesley Reid`, change `author`/`developerName` in the generator if the identity differs).
3. Supply HTTPS privacy-policy and terms-of-service URLs if the portal asks (not in the manifest:
   none exist for this project and they were not invented; required only for MCP review).
4. Confirm eligibility with OpenAI: the skill depends on a local stdio MCP server, which the docs
   treat as desktop-only; local MCP submissions are limited to approved partners and the org must be
   allowlisted. The portal may reject `requires_local_executor`; docs say to contact an OpenAI
   representative with the org ID in that case.
5. Open Plugins in the portal, Upload new or existing plugin, choose the verified developer identity,
   upload the ZIP, fix reported findings (metadata and skill scans must pass), then Submit for review
   and tick the policy attestations. Publish after approval.
6. Before step 5, test on a real Codex client (none was available here): add a local marketplace
   (`codex plugin marketplace add <dir>` with `.agents/plugins/marketplace.json` whose
   `source.path` is `./integrations/codex/plugin`), install, and confirm the skill loads.

## Known risks

- Unvalidated by the real Codex client; field rules were taken from the docs only.
- Directory reviewers may reject a skills-only plugin whose tools are not shipped in the package.
- `requires_local_executor` and the `Productivity` category are best readings of the docs.
