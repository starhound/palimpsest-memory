# Guided setup with `palimpsest-setup`

## One-command preview

```bash
curl -fsSL https://starhound.github.io/palimpsest-memory/install.sh | bash
```

The [Bash script](install.sh) in this revision downloads preview `f86bd6d`, checks its archive digest before extraction, and uses the terminal for prompts. The published site may lag this checkout. It requires `curl`, `tar` and Python 3.10+ with `venv`. For diagnostics without prompting, replace `bash` after the pipe with `bash -s -- --non-interactive doctor`.

To inspect the exact script you will run, download it first in a new directory:

```bash
curl -fsSLo bootstrap.sh https://starhound.github.io/palimpsest-memory/install.sh
less bootstrap.sh
bash bootstrap.sh
```

## Start from a trusted checkout

If you used the one-command installer, **skip the second install**. Choose [your first memory](first-memory.md) or [connect an agent](agents.md). For a failed or partial install, use [troubleshooting](troubleshooting.md).

With Git, Python 3.10+ and `venv`, open a terminal in the repository root. Use `bash install.sh` on Linux or macOS. It creates `~/.local/share/palimpsest/cli` and installs all supported extras by default. Set `PYTHON` to a Python executable or `PALIMPSEST_INSTALL_DIR` to a new absolute directory to override defaults. The script refuses existing destinations. If interrupted, inspect the partial environment before selecting another path. For unattended diagnostics use `bash install.sh --non-interactive doctor` on a new installation.

To return, run `~/.local/share/palimpsest/cli/bin/palimpsest setup` or substitute your chosen directory. The application environment is not the memory database. No global PATH changes are made.

## Windows PowerShell

Download the [PowerShell preview installer](install.ps1) into a new folder and review it before running. It uses a new environment under `%LOCALAPPDATA%\Palimpsest\cli`. It does not change execution policy. If your workstation blocks unsigned scripts, follow your organization’s policy or use the manual commands below.

```powershell
Invoke-WebRequest https://starhound.github.io/palimpsest-memory/install.ps1 -OutFile install.ps1
Get-Content .\install.ps1
.\install.ps1
```

For a **side-by-side CLI upgrade** from 0.19, keep the working environment. Run the reviewed candidate scripts, not an older published copy:

```bash
PALIMPSEST_INSTALL_DIR="$HOME/.local/share/palimpsest/cli-next" bash get.sh --non-interactive doctor
```

On PowerShell run `.\install.ps1 -SideBySide -Doctor` to create `Palimpsest\cli-next` under `LOCALAPPDATA`. Both commands default to full. To keep a minimal install, explicitly add `--minimal` or `-Minimal` on each replacement. Neither script overwrites an existing destination or switches clients. After diagnostics pass, use the new CLI by its absolute path; revert to the old path if a check fails. Do not rename a venv. Client repair, data migration and the stable wheel updater are separate. This preview still reports package version 0.19.0; identify it by source revision and profile.

If a legacy source is pinned, `-Minimal` is refused and the default is refused unless you pass `-AcceptLegacySubset`, which installs only the legacy MCP, code and audit extras and records `legacy-subset` (never `full`). `get.sh` uses `--minimal` and `PALIMPSEST_ACCEPT_LEGACY_SUBSET=1` and the legacy shell installer writes no marker.

Use `-Doctor` for noninteractive diagnostics on a fresh installation. The preview's managed local MCP launcher and repair require POSIX; use Bash in WSL for that workflow, keeping the database on the Linux filesystem. The PowerShell bootstrap alone does not provide a Windows-native replacement for that launcher.

For manual installation with the Python launcher, from a trusted checkout:

```powershell
$dir = Join-Path $env:LOCALAPPDATA 'Palimpsest\cli'
if (Test-Path $dir) { throw 'Use the existing installation or choose a new directory' }
py -3 -m venv $dir
if ($LASTEXITCODE) { throw 'Virtual environment creation failed' }
& "$dir\Scripts\python.exe" -m pip install '.[all]'
if ($LASTEXITCODE) { throw 'Installation failed' }
& "$dir\Scripts\palimpsest.exe" setup
```

Run the last command again to return. `palimpsest setup` and `palimpsest-cli setup` forward to `palimpsest-setup`. For existing data see [migration](backend-switching.md#move-sqlite-facts-to-opensearch).

## Setup commands

`palimpsest-setup` is one command for the three things people actually do at
install time: run a local engine for a coding client, attach to an authority
that already exists, or plan a new self-hosted OpenSearch authority. It also
diagnoses a setup and recovers a client whose Python environment has moved.

!!! note "Availability"
    The setup tool is available in 0.18.0 source and later. The `palimpsest setup`
    alias requires the guided installer preview. Older wheels may lack both. Run
    `palimpsest-setup --help` to check what you have, and use
    [Install and first memory](getting-started.md) if the command is missing.

Every command prints one JSON object and exits `0` on success, `1` when a step
was refused or failed, and `2` for an unsafe or incomplete request. Nothing is
guessed: a missing endpoint, namespace, workspace or credential is refused, and
no command ever substitutes a local SQLite database for an authority you asked
for.

## Pick a command

| You want to | Command | Creates anything? | Changes client config? |
| --- | --- | --- | --- |
| Give Claude Code, Codex or OpenCode a local SQLite memory | `local` | A data directory, the launcher, and one managed client entry | Yes, only the entry it owns |
| Attach to an authority that is already running | `connect` | No | Only for `--client hermes` or `--client openclaw` |
| Plan a new self-hosted OpenSearch authority | `create-opensearch` | Only with `--apply-initialization`: one dedicated index | No |
| Check what is configured and healthy | `doctor` | No | No |
| Point clients at a new Python environment | `repair` | Retargets one launcher file | No |

Creating an authority and connecting to one are separate commands with separate
flags, so a connection can never create a backend by accident.

With a terminal and no subcommand the tool shows what it found and asks which
path to take. Without a terminal, or with `--non-interactive`, a missing
subcommand or flag is an error. Use that mode in scripts and CI.

## Local memory for a coding client

```bash
palimpsest-setup local --client claude \
  --db /home/me/.local/share/palimpsest/memory.sqlite3 \
  --namespace team/default --workspace project
```

- `--client` is `claude`, `codex` or `opencode`.
- `--db` must be an absolute path. The parent directory is created private
  (`0700`); the server creates the database on first use.
- Running it again is safe. An identical run changes nothing. If the client
  already has a `palimpsest` entry this tool did not write, the command stops
  and leaves it alone. There is no `--force`.
- Add `--probe` to launch the configured server and complete a real MCP
  `initialize`, `tools/list` and `memory_health` check. This opens the
  configured database, so it is opt-in.

## Attach to an existing authority

```bash
palimpsest-setup connect --endpoint http://127.0.0.1:15301/mcp \
  --namespace team/default --workspace project \
  --read-token-file /run/secrets/palimpsest-read \
  --write-token-file /run/secrets/palimpsest-write
```

- The endpoint must be the loopback address the shipped authority serves. A
  non-loopback value is refused, not worked around.
- Credentials come from owner-private token files (`0600`, no symlinks) or the
  documented environment variables. They are never printed or written into a
  client configuration.
- The report lists only fixed health fields: backend, schema, dimension,
  namespace, workspace and which credential roles verified.
- Add `--client hermes` or `--client openclaw` to wire that host as well.
  Coding clients keep the local stdio mode.

## Plan a new OpenSearch authority

```bash
palimpsest-setup create-opensearch \
  --url http://127.0.0.1:9200 --index palimpsest-authority-example-v1 --dimension 768 \
  --embedding-url http://127.0.0.1:8080/v1 --embedding-model example-embedding-768 \
  --namespace team/default --workspace project --auth-mode none \
  --env-file /home/me/.config/palimpsest/authority.env
```

By default this is a plan. It validates the configuration, prints the exact
initialization and serve commands, optionally writes a non-secret environment
file, and changes nothing. `--apply-initialization` then creates the dedicated
index if it is missing, or verifies it if present. It never rewrites an
incompatible index, migrates data, deletes anything, or provisions tokens.
A non-loopback cluster also needs `--allow-remote-authority`. The environment
file is written `0600` and is never replaced without `--force-env-file`.

## Check a setup

```bash
palimpsest-setup doctor
palimpsest-setup doctor --probe
```

`doctor` prints one row per check, each with a state of `ok`, `missing`, `warn`
or `error` and an action for anything that is not `ok`. It works without the
optional MCP extra. `--probe` launches configured servers or verifies the
named authority endpoint. With `--endpoint` and credentials it verifies the
exact scope and both credential roles.

## Keep clients working when Python moves

Client entries written by `local` do not name an interpreter. They point at one
stable launcher file, by default
`~/.local/state/palimpsest/mcp-stdio`, which checks its target and then starts
the server. Moving or rebuilding the virtual environment therefore changes one
file, not every client's configuration.

If the environment is deleted or moved, the launcher prints one line on
standard error naming the missing interpreter and the repair command, and
exits `78`. Fix it from inside the replacement virtual environment:

```bash
palimpsest-setup repair --state /home/me/.local/state/palimpsest/mcp-stdio
```

Before it changes anything, `repair` checks the candidate environment without
running it, then proves it is a working MCP server by completing a bounded
handshake against a throwaway database. Your database, scope and client
configuration are never touched. If any check fails, the launcher is left
exactly as it was, and the reason is one of a fixed set, for example
`unsupported_mcp_dependency` or `handshake_timeout`.

To go back to the previous environment:

```bash
palimpsest-setup repair --state /home/me/.local/state/palimpsest/mcp-stdio --rollback
```

Rollback re-verifies the previous target the same way before activating it. A
launcher file that was edited by hand, or that this tool did not write, is
refused rather than overwritten.

Entries written by earlier versions named an interpreter directly. Running
`local` again migrates such an entry to the launcher in one step and keeps its
`--db`, `--namespace` and `--workspace` values.

## What this does not do

- It does not update the wheel. Use [Update an installation](updating.md).
- It does not install, activate or restart an agent plugin. See
  [Connect an agent](agents.md).
- It does not upgrade or migrate a running service. See
  [Deploy a service](deployment.md#upgrade-procedure).
