# Unified setup CLI (`palimpsest-setup`)

Developer reference for the setup entry point: local SQLite, an existing
OpenSearch authority, a new self-hosted authority, diagnostics, and launcher
runtime repair. The user-facing site documentation is a separate lane; this
page documents the commands and the ownership contract the code implements.

```bash
palimpsest-setup --help
palimpsest-setup local --help
palimpsest-setup connect --help
palimpsest-setup create-opensearch --help
palimpsest-setup repair --help
palimpsest-setup doctor --help
```

Every command prints one JSON object on stdout and exits `0` on success, `1`
when a step was refused or failed, and `2` for an unsafe or incomplete request.

## What each command is for

| Command | Backend | Creates anything? | Touches client config? |
| --- | --- | --- | --- |
| `local` | local SQLite over MCP stdio | local data directory, launcher state, managed client entry | yes, the receipt-owned entry only |
| `connect` | an authority that already exists | no | only `--client hermes`/`--client openclaw` wiring |
| `create-opensearch` | a new self-hosted authority | only with `--apply-initialization`, one dedicated index | no |
| `repair` | either | retargets one launcher state file | no |
| `doctor` | either | nothing | no |

Creating an authority and connecting to one are separate commands with
separate flags. Nothing is inferred: a missing endpoint, namespace, workspace
or credential is refused, and no code path ever substitutes a SQLite backend
for an authority request.

## `local`: SQLite for one coding client

```bash
palimpsest-setup local --client codex --db /home/me/.local/share/palimpsest/memory.sqlite3 \
  --namespace team/default --workspace project
palimpsest-setup local --client codex --probe      # + real MCP initialize/health
```

* Supported clients are `claude`, `codex` and `opencode` — the hosts whose
  stdio configuration the repository owns.
* `--db` must be an absolute local path. The parent directory is created with
  mode `0700` when missing; the database itself is created by the server on
  first use.
* Re-runs are safe. An identical run rewrites nothing; a run that would
  replace an entry this tool does not own fails closed (there is no `--force`).
* `--probe` launches the *configured* server and completes MCP
  `initialize` → `tools/list` → `memory_health`. That opens (and on an empty
  database initializes) the configured database, so it is opt-in.

## `connect`: an authority that already exists

```bash
palimpsest-setup connect --endpoint http://127.0.0.1:15301/mcp \
  --namespace team/default --workspace project \
  --read-token-file /run/secrets/palimpsest-read \
  --write-token-file /run/secrets/palimpsest-write
```

* `--endpoint` must be the loopback `http://127.0.0.1:<port>/mcp` the shipped
  authority serves; a non-loopback value is refused rather than "made to work".
* Credentials come from owner-private token files (`0600`, no symlinks) or the
  documented environment variables. They are never echoed, never written to a
  client configuration, and never printed in the report.
* The report contains only fixed health fields: backend, schema, dimension,
  namespace, workspace and the verified read/write credential roles.
* `--client hermes` or `--client openclaw` additionally wires that host through
  the existing installer. Coding clients keep the supported stdio local mode;
  this tool does not invent an authority transport for them.

## `create-opensearch`: a new self-hosted authority

```bash
palimpsest-setup create-opensearch \
  --url http://127.0.0.1:9200 --index palimpsest-authority-example-v1 --dimension 768 \
  --embedding-url http://127.0.0.1:8080/v1 --embedding-model example-embedding-768 \
  --namespace team/default --workspace project --auth-mode none \
  --env-file /home/me/.config/palimpsest/authority.env
```

The default is a **plan**: it validates the configuration with the shipped
`OpenSearchAuthority.from_environment` contract, prints the exact
initialization and serve commands, writes the optional non-secret environment
file, and changes nothing.

`--apply-initialization` additionally runs the shipped
`palimpsest-mcp-http --storage-backend opensearch --initialize-authority`
step, which creates the dedicated index when absent and verifies it when
present. It never rewrites an incompatible index, never migrates data, never
deletes anything, and never provisions MCP tokens. Any non-loopback cluster
needs the explicit `--allow-remote-authority` acknowledgement in addition to
the contract's own TLS and credential requirements.

The environment file contains only non-secret values plus comments naming the
secret variables to export from a secret manager. It is written `0600`, and an
existing file is never replaced without `--force-env-file`.

## `repair`: runtime recovery for the stable launcher

Client entries do not point at an interpreter. They point at one stable,
absolute launcher state file:

```
$XDG_STATE_HOME/palimpsest/mcp-stdio      # default: ~/.local/state/palimpsest/mcp-stdio
```

The launcher state is an executable `/bin/sh` script that validates its own
target and `exec`s it, passing the client's arguments through unchanged:

```sh
#!/bin/sh
# Palimpsest managed MCP launcher state v1
# schema: 1
# generation: 2
target='/path/to/venv/bin/python'
...
exec "$target" -I -X utf8 -m adapters.palimpsest_mcp "$@"
```

The target is the venv entry (`<prefix>/bin/python`), never its resolved
symlink, and never a wrapper script. `-I` keeps `PYTHONPATH` in the client's
shell from changing what the server imports; `-X utf8` keeps stdout UTF-8 even
when the client's locale and `PYTHONIOENCODING` are not, which matters because
MCP responses carry stored prose verbatim.

Per launch it validates only the declared state and execs — no probing, no
second server, no health call. If the target is missing or not executable it
prints exactly one actionable line on stderr and exits `78` with empty stdout.

```bash
palimpsest-setup repair --state /home/me/.local/state/palimpsest/mcp-stdio
palimpsest-setup repair --state /home/me/.local/state/palimpsest/mcp-stdio --rollback
```

`repair` is runtime recovery only, never client-config migration:

1. Reads and validates the existing state (ownership marker, `schema: 1`, and
   the recorded `generation`) without executing or sourcing it; an
   unrecognised, foreign, or experimental JSON state is refused, and no force
   flag exists.
2. Runs a static preflight first, executing nothing: the venv layout must be
   unambiguous (one `pyvenv.cfg`, no `include-system-site-packages = true`,
   exactly one `palimpsest-memory` dist-info, an existing `bin/python`), no
   other distribution may claim a top-level package the runtime owns, and the
   installed `mcp` must satisfy the declared — extra-qualified — requirement.
   Then it proves the candidate is a real MCP server: the candidate's own interpreter must satisfy this
   source's `mcp>=1.12,<2` requirement, and a bounded stdio
   `initialize` + `notifications/initialized` must complete against a
   temporary database and scope. Failures are reported as fixed reasons
   (`mcp_dependency_missing`, `unsupported_mcp_dependency`, `runtime_exited`,
   `handshake_timeout`, `invalid_handshake`, `runtime_unavailable`); the
   candidate's stderr is discarded, never surfaced.
3. Atomically retargets the launcher state under a lock, comparing the bytes
   read before the probe so a slow probe cannot overwrite a newer target.
   Client configuration, database path and scope are untouched.

`--rollback` atomically restores the previously recorded state
(`<state>.previous`). Installing from a different virtual environment retargets
the same state file, so every client that references it picks up the new
runtime without a config edit.

## `doctor`

`palimpsest-setup doctor` works without the optional MCP extra and reports one
row per check (`client:<name>`, `sqlite:database`, `launcher:state`,
`authority:environment`, `authority:endpoint`) with `state` in
`ok|missing|warn|error` and an `action` string for anything that is not `ok`.
`--probe` additionally launches configured servers or verifies the named
authority endpoint; `--endpoint` with credentials verifies the exact scope and
both credential roles.

## Relationship to `palimpsest repair` (venv recording)

The `palimpsest` command (the installer entry point, owned by the CLI-wiring
lane) also exposes a `repair` subcommand backed by `palimpsest/launcher.py`.
The two are deliberately different surfaces and must not be pointed at the same
file:

| Surface | State | What it answers |
| --- | --- | --- |
| `palimpsest repair --state <path>` | JSON launcher state (`palimpsest.launcher`, schema + generation) | "is this replacement virtual environment a valid Palimpsest runtime, and which venv should the recorded entry resolve to?" |
| `palimpsest-setup repair --state <path>` | Launcher state script (this document, `# schema: 1`) | "retarget the stable entry every managed client references, without editing any client configuration" |

`palimpsest repair` runs from inside the replacement venv, performs a static
preflight (layout, single distribution, top-level collisions, declared MCP
range), a viability check and a bounded MCP handshake, then records the venv
entry under a generation CAS. `palimpsest-setup repair` verifies the runtime it
is running from the same way at the level it needs (its own installed
`mcp>=1.12,<2`, bounded stdio initialize) and rewrites the single executable
file that client entries point at.

They share the same acceptance discipline (probe before write, bounded
handshake, atomic locked write, no client-config or database change), but not
the same file. A follow-up should consolidate them onto one state: the venv
recorder is the natural verifier, and the stable entry can be rendered from the
recorded target. Until that decision, both refuse to touch a file they do not
own, so they cannot corrupt each other.

## Interactive and noninteractive use

With a terminal and no subcommand, the CLI prints the discovered state and asks
which path to take, then asks only for values that were not supplied. Without a
terminal — or with `--non-interactive` — a missing subcommand or flag is an
error; nothing is guessed, and no backend is selected by default.

## Ownership and activation interface (plugin lane)

* This tool owns **one** thing in a client: the `palimpsest` MCP entry it wrote,
  recorded in `<config>.palimpsest-install.json` (`version: 1`, `client`,
  `owned`, `created_map`). Repairs rewrite only that entry and update `owned`;
  uninstall removes only an entry that still equals `owned`.
* The launcher state is shared policy, not client configuration. It never
  records a client config path, a receipt path, a database or a scope, so
  retargeting it cannot move a client's data.
* Plugin/provider installation and activation (Hermes plugin, adapter patch,
  provider registration) stays with the existing installer and the plugin lane.
  `palimpsest-setup` does not install, activate, reload or restart a plugin.
* There is no single shared host configuration file: each client keeps its own
  file and receipt, and `doctor` reads them per host.
* Legacy argv migration is the only config rewrite this tool performs. It is
  receipt-guarded (the current entry must equal `owned`), one-time (a stable
  entry is left untouched), preserves the operator's database and scope flags
  and every unrelated setting, and probes the candidate runtime before writing.

## Legacy entry migration

Entries written by earlier versions named an interpreter and an adapter path
directly, which broke when the environment moved. Re-running `local` rewrites
such an entry to the stable launcher inside one receipt-guarded step, keeping
the `--db`, `--namespace` and `--workspace` arguments exactly as they were.
Uninstall works for both the legacy and the updated receipt because the receipt
records whichever entry is currently managed.

## Verification used for this change

* `tests/test_setup_cli.py` — disposable launch runtimes (two different paths),
  a throwaway authority HTTP fixture, a legacy-argv migration matrix, direct
  launcher spawn assertions (bounded failure, empty stdout, one stderr line),
  repair reason discrimination, rollback and CAS, and doctor redaction.
* Real MCP handshake against the shipped adapter (runs when the pinned
  `mcp>=1.12,<2` SDK is installed; skipped elsewhere).
* Manual end-to-end proof with a disposable OpenSearch 3.9.0 node: plan →
  `--apply-initialization` (index created, then verified on re-run) → serve the
  authority → `connect` confirming read and write roles; wrong scope and wrong
  token refused. This is fixture evidence, not production activation.
