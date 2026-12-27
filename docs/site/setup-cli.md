# Guided setup with `palimpsest-setup`

Use these steps to install Palimpsest, then choose local memory, connect to an existing authority, or plan a new one. The [first-memory walkthrough](first-memory.md) is a safe next step after installation.

## 1. Install the CLI { #one-command-preview }

### Linux or macOS { #start-from-a-trusted-checkout }

From a reviewed checkout, run:

```bash
bash install.sh
```

Or review the published bootstrap script before running it:

```bash
curl -fsSLo bootstrap.sh https://starhound.github.io/palimpsest-memory/install.sh
less bootstrap.sh
bash bootstrap.sh
```

The installer needs Git (for a checkout), `curl`, `tar`, and Python 3.10+ with `venv`. It installs a full environment by default under `~/.local/share/palimpsest/cli`; use `PYTHON` or a new absolute `PALIMPSEST_INSTALL_DIR` to choose alternatives. Existing destinations are refused, not overwritten. No global PATH changes are made. If installation stops partway, inspect the destination before choosing another path.

### Windows PowerShell

Download and inspect the preview installer in a new folder, then run it:

```powershell
Invoke-WebRequest https://starhound.github.io/palimpsest-memory/install.ps1 -OutFile install.ps1
Get-Content .\install.ps1
.\install.ps1
```

It creates a full environment under `%LOCALAPPDATA%\Palimpsest\cli` and does not change execution policy. If policy blocks it, follow your organization’s policy or use the manual commands below.

For a manual install from a trusted checkout:

```powershell
$dir = Join-Path $env:LOCALAPPDATA 'Palimpsest\cli'
if (Test-Path $dir) { throw 'Choose a new directory or use the existing installation' }
py -3 -m venv $dir
if ($LASTEXITCODE) { throw 'Virtual environment creation failed' }
& "$dir\Scripts\python.exe" -m pip install '.[all]'
if ($LASTEXITCODE) { throw 'Installation failed' }
& "$dir\Scripts\palimpsest.exe" setup
```

**Check:** the guided setup starts. Run `palimpsest setup` (or the installed executable’s `setup` command) again to return. If you used the installer, do not install a second time; continue below or try [your first memory](first-memory.md).

## 2. Choose what you need { #pick-a-command }

<span id="setup-commands"></span>Palimpsest 0.21.0 includes both `palimpsest setup` and `palimpsest-setup`. Run `palimpsest-setup --help` from the installation’s `bin` directory (or `Scripts` on Windows). For older versions without these commands, use [manual setup](getting-started.md).

| Goal | Command | Effect |
| --- | --- | --- |
| Local SQLite for Claude Code, Codex, or OpenCode | `local` | Creates a data directory and launcher; adds only its managed client entry. |
| Connect to an already-running authority | `connect` | Does not create a backend. Only `--client hermes` or `--client openclaw` changes client config. |
| Plan a self-hosted OpenSearch authority | `create-opensearch` | Plan only by default; initialization requires an explicit flag. |
| Check configuration and health | `doctor` | Read-only. |
| Retarget a launcher after Python moves | `repair` | Updates one launcher file after checks. |

Each command emits one JSON object: exit `0` means success, `1` a refused or failed step, and `2` an unsafe or incomplete request. Missing endpoints, scope, or credentials are refused; an authority request is never silently replaced with local SQLite. Without a terminal, or with `--non-interactive`, provide all required arguments.

## 3. Set up local memory (optional) { #local-memory-for-a-coding-client }

```bash
palimpsest-setup local --client claude \
  --db /home/me/.local/share/palimpsest/memory.sqlite3 \
  --namespace team/default --workspace project
```

Choose `claude`, `codex`, or `opencode`. `--db` must be absolute; its parent is created private (`0700`) and the database is created on first use. Repeating an identical command is safe. If an existing `palimpsest` entry was not written by this tool, setup stops; there is no force option.

Add `--probe` only when you want a real MCP handshake (`initialize`, `tools/list`, `memory_health`). It opens the configured database. **Check:** the command reports success; for an explicit probe, confirm health is `ok`.

## 4. Connect to an existing authority (optional) { #attach-to-an-existing-authority }

```bash
palimpsest-setup connect --endpoint http://127.0.0.1:15301/mcp \
  --namespace team/default --workspace project \
  --read-token-file /run/secrets/palimpsest-read \
  --write-token-file /run/secrets/palimpsest-write
```

Use the authority’s served loopback endpoint; non-loopback endpoints are refused unless the documented remote-authority option applies. Token files must be owner-private (`0600`) and not symlinks; documented environment variables are also supported. Credentials are not printed or stored in client configuration. Add `--client hermes` or `--client openclaw` only when you intend to wire that host; coding clients use local stdio mode.

**Check:** run `palimpsest-setup doctor --endpoint ...` with the exact endpoint and credentials, and confirm the reported scope and both credential roles. Reports expose only fixed health fields.

## 5. Plan a new OpenSearch authority (optional) { #plan-a-new-opensearch-authority }

```bash
palimpsest-setup create-opensearch \
  --url http://127.0.0.1:9200 --index palimpsest-authority-example-v1 --dimension 768 \
  --embedding-url http://127.0.0.1:8080/v1 --embedding-model example-embedding-768 \
  --namespace team/default --workspace project --auth-mode none \
  --env-file /home/me/.config/palimpsest/authority.env
```

This is a plan: it validates settings, prints initialization and serve commands, and may write a non-secret environment file. It changes no backend. `--apply-initialization` explicitly creates the dedicated index if missing or verifies it if present; it does not rewrite an incompatible index, migrate data, delete anything, or provision tokens. Remote clusters require `--allow-remote-authority`. The env file is mode `0600` and is not replaced without `--force-env-file`.

**Check:** review the plan and scope before any initialization. Keep authority creation and client connection as separate operations.

## 6. Diagnose or repair { #check-a-setup }

```bash
palimpsest-setup doctor
palimpsest-setup doctor --probe
```

`doctor` reports `ok`, `missing`, `warn`, or `error` per check and gives an action for non-`ok` results. `--probe` launches configured servers or checks the named endpoint; with endpoint and credentials, it verifies the exact scope and both roles.

### Keep clients working when Python moves

Managed local entries call one stable launcher, normally `~/.local/state/palimpsest/mcp-stdio`, rather than naming the virtual-environment interpreter. If that environment moves or is deleted, the launcher exits `78` and prints a repair command. From the replacement environment, run:

```bash
palimpsest-setup repair --state /home/me/.local/state/palimpsest/mcp-stdio
```

Repair checks the candidate without running it, then verifies a bounded MCP handshake against a throwaway database. It does not touch your database, scope, or client configuration. On failure, the launcher remains unchanged. To restore the previous environment:

```bash
palimpsest-setup repair --state /home/me/.local/state/palimpsest/mcp-stdio --rollback
```

Rollback verifies the previous target too. Hand-edited or unmanaged launchers are refused, not overwritten. Earlier entries that named an interpreter directly can be migrated by running `local` again; their database and scope values are retained.

## Limits and next steps { #what-this-does-not-do }

- Setup does not update the wheel: see [Update an installation](updating.md).
- It does not activate or restart an agent plugin: see [Connect an agent](agents.md).
- It does not upgrade or migrate a running service: see [Deploy a service](deployment.md#upgrade-procedure).
- Existing data migration is separate: see [Move SQLite facts to OpenSearch](backend-switching.md#move-sqlite-facts-to-opensearch).
- The preview’s managed local MCP launcher and repair require POSIX. For that workflow on Windows, use Bash in WSL and keep the database on the Linux filesystem; the PowerShell bootstrap alone is not a native Windows replacement launcher.
