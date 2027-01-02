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

### Resume an interrupted Claude Code or OpenCode launcher migration

If `local` stopped while replacing a managed JSON or JSONC entry, rerun the
same command from the same environment. For example, if this was the original
command, repeat it without changing the profile, launcher path or scope:

```bash
palimpsest-setup local --client claude --config /home/me/.claude.json \
  --db /home/me/.local/share/palimpsest/memory.sqlite3 \
  --namespace team/default --workspace project
```

The adjacent `<config>.palimpsest-install.json` receipt keeps the original
entry in `owned` and the intended replacement in `pending`. If the original
is still present, setup replaces only that entry. If the replacement is
already present, setup finishes the receipt without rewriting the config.
Unrelated edits are preserved. A successful retry clears `pending`. Check
that the reported `command` has the expected launcher, database, namespace
and workspace. For Claude Code, run `claude mcp get palimpsest` in the same
profile to confirm registration. This does not verify a server handshake.

If the managed entry was removed or differs from both recorded entries,
stop and inspect the config and receipt together. Do not delete the receipt
or change the requested scope to force a retry. `repair --rollback` changes
the shared runtime, not the client entry or its receipt. This recovery path
covers process interruption during migration, not power loss or simultaneous
edits by multiple writers.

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
* `--client hermes` installs the Hermes dashboard panel and desktop plugin from the
  wheel alongside the provider and CLI (`plugins/palimpsest/dashboard/…` and
  `desktop/plugin.js`), recorded in the same ownership receipt. Pass
  `--no-hermes-ui` (`palimpsest install hermes --no-ui`) to install the provider
  and CLI only. A component whose paths already hold files Palimpsest does not own
  is left untouched and reported as `preserved`; links are never followed, and an
  edited or missing owned file blocks replacement exactly like the rest of the
  plugin. Opting out on a later upgrade removes only the files the previous
  receipt listed (the prior version is kept as `.palimpsest-plugin-backup-<version>`).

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
symlink, and never a wrapper script. `-I` is import isolation: it keeps
`PYTHONPATH` and an inherited environment from changing which packages the
server resolves, and a stray `PYTHONPATH` can otherwise make a broken venv look
healthy. `-X utf8` is defense in depth: current MCP SDKs already re-wrap stdout
as UTF-8, so it is not what makes a response encodable — it covers non-protocol
stdout writes, the default encoding for file IO, and future SDK changes.

Per launch it validates only the declared state and execs — no probing, no
second server, no health call. If the target is missing or not executable it
prints exactly one actionable line on stderr and exits `78` with empty stdout.

```bash
palimpsest-setup repair --state /home/me/.local/state/palimpsest/mcp-stdio
palimpsest-setup repair --state /home/me/.local/state/palimpsest/mcp-stdio --rollback
```

`repair` is runtime recovery only, never client-config migration:

1. Reads and validates the existing state without executing or sourcing it.
   The generated script is re-rendered from its parsed schema, generation and
   target and must match byte for byte, so appended, truncated or otherwise
   edited files are refused — a header check alone would accept a script with
   extra commands after the generated lines. A foreign file, a symlink, or an
   unsupported schema is refused, and no force flag exists. The state directory
   must be owner-private: this tool creates it as `0700` when absent, and an
   existing one must be owned by the current user and not group- or
   world-writable. An existing directory is never re-moded, so `--state` cannot
   be used to change permissions of a directory this tool does not own. The lock
   file is opened with `O_NOFOLLOW` and `fstat`-checked, so a symlink or a file
   owned by another user is refused rather than followed.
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
   read before the probe so a slow probe cannot overwrite a newer target. A
   re-run that would record the same target is treated as a verification: it
   reports `rewritten: false` and leaves the file, its generation and
   `<state>.previous` untouched. Client configuration, database path and scope
   are untouched.

`--rollback` revalidates `<state>.previous` before activating it: the previous
script must parse strictly, its target must pass the same static preflight,
viability check and bounded handshake, and both launcher snapshots are
checked again under the lock before a new, monotonically incremented
generation is written. An altered or now-broken previous target is
refused with the active script byte-identical. Installing from a different
virtual environment retargets the same file, so every client that references it
picks up the new runtime without a config edit.

The stale-target line names the missing interpreter and prints the exact repair
command for this state file. The state argument is rendered with `shlex.quote`
inside the generated script's double-quoted line, so `$`, a backtick, a
backslash or an apostrophe survive as literals and the printed command parses
back to exactly that path; for `…/od'd/mcp-stdio` it prints
`--state '/…/od'"'"'d/mcp-stdio'`.

## `doctor`

`palimpsest-setup doctor` works without the optional MCP extra and reports one
row per check (`client:<name>`, `sqlite:database`, `launcher:state`,
`authority:environment`, `authority:endpoint`) with `state` in
`ok|missing|warn|error` and an `action` string for anything that is not `ok`.
`--probe` additionally launches configured servers or verifies the named
authority endpoint; `--endpoint` with credentials verifies the exact scope and
both credential roles.

## Two spellings, one state and one writer

`palimpsest repair` and `palimpsest-setup repair` drive the same launcher.
`client_setup_common.write_launcher` is the only writer of the single generated
script; there is no second state file, no JSON repair state and no second
writer. Both accept `--state` (pass an absolute path) and `--rollback`, share
the state-file validation and refusal text in `client_setup_common`, and run the
same static preflight and viability checks through `palimpsest/launcher.py`
before executing a bounded stdio `initialize` against throwaway storage.
Neither surfaces candidate stderr, and neither probes the configured database.

They are different front ends, so their output envelopes differ. Scripts should
read the documented keys rather than assume one shape:

* `palimpsest repair` prints the launcher engine result —
  `{"ok": true, "state": …, "generation": …, "target": {"entry", "prefix",
  "module", "installed_version", "mcp_version"}}`; with `--rollback`,
  `{"ok": true, "state": …, "rolled_back": true, "generation": …,
  "target": <interpreter>, "previous_generation": …}`.
* `palimpsest-setup repair` prints the setup report —
  `{"ok": true, "action": "repair", "launcher_state": …, "candidate": […],
  "probe": {…}, "launcher": {"state", "target", "rewritten", "probe",
  "rollback_available"}}`; with `--rollback`, it adds `rolled_back`, `state`,
  `target`, `generation` and `rewritten`.

A refusal adds `error` and exits nonzero from both. `palimpsest-setup repair`
additionally reports its machine-readable `action_required`; `palimpsest repair`
does not, and only wraps the launcher error text. Both stay on throwaway
storage: `doctor --probe` is the only path that launches a configured server
against its own database, and it is opt-in.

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

## Portable cognition CLI (`pal-cog`)

The wheel installs `pal-cog` as a standalone, read-only profile diagnostic. It
requires an explicit `--hermes-home` (or an already selected `HERMES_HOME`),
reports that profile only, and never downloads model weights. `encoder_ready`
requires a profile configuration, a ready runtime and locally verified model files.
`authority_bound` checks local binding metadata and credential-file permissions, not
credential validity; it does not contact the authority. Neither flag proves chat access. No operator approval or candidate
mutation command is registered as a Hermes/model tool. The example under
`examples/hermes-pal-cog` remains a reference, not the supported installation.

```sh
pal-cog doctor --hermes-home /home/me/.hermes/profiles/work
```

### Inside Hermes

With the managed provider selected, `hermes palimpsest cognition status` checks
exact-revision support on the selected profile. Run `hermes palimpsest cognition --help`
for the operations. Take JSON input from stdin, not shell arguments. For example:

```sh
printf '%s\n' '{"query":"deployment checklist"}' | hermes palimpsest cognition select
```

Inspect the selection before binding. Send an object with `ids` (the selected IDs)
and `selection` (the complete selection response) to `bind --confirm --set work`.
Read it with `refs --set work` and `{}` as input. Sets are private to this profile;
binding does not enroll them in any remote maintenance schedule.

Private chat and Library previews have **separate** operator grants. From a trusted
local terminal, verify the account against the configured identity provider, then
supply the exact identity object on stdin to `hermes palimpsest cognition grant-preview
--confirm` (`provider`, `user_id`, `org_id`) or `grant-chat --confirm` (`provider`,
`user_id`, `issuer`). Include the empty string for an absent organization or issuer.
Never use values suggested by a model. The server must independently verify the
session and scope; grants alone cannot enable unsupported hosts or shared turns.
For a single private chat, an operator may add both `session_id` (the exact
server-admitted session key, up to 256 characters) and `project` (a printable
search label up to 96 characters) to the `grant-chat` input. Verify the key
independently; omit both fields if it is unavailable. This restricts the grant
to that session. In evidence queries, “this project” then expands to the label.
An unqualified decision overview such as “What did we decide about this project
and why?” searches for the project label. More specific questions retain their
constraints. This is a search hint, not a project access boundary or proof of relevance.
The label alone does not change the authority workspace or enable history.

Only if the owner intends to allow historical evidence, add `"history":"previous"`
to that session-bound chat grant. For a decision overview the in-process engine
may return one retained predecessor in `historical_evidence`. Cite its revision
and validity interval as superseded, never as current. Without that field, say
that the original decision is unverified. The managed child fallback stays
current-only. Current and historical evidence share the eight-record, 4 KiB limit.

Existing grants cannot be overwritten. `revoke-preview --confirm` or `revoke-chat
--confirm` retires one grant to a private file even when the authority is offline.
Set `PALIMPSEST_COGNITION=0` in the host environment to turn off access without
deleting sets, changing ordinary recall or approving any candidate.

## Full and minimal installer profiles

The shell installer defaults to `full`; `--minimal` or
`PALIMPSEST_INSTALL_PROFILE=minimal` explicitly selects the minimal extra set.
The selected profile is recorded in the managed venv. The installer refuses to
reuse an existing destination; use the package's supported update workflow for
an already managed runtime. Neither profile bundles encoder weights. A model/weight download is a separate operator action;
install and diagnostics do not fetch one.

## Verification used for this change

* `tests/test_pal_cog.py` exercises profile validation, profile-scoped
  diagnostics, and the real command entry point with no model download.
* Hermes host probes bind the runtime's reported `HERMES_HOME` to the selected
  profile before setup can read authority credential files.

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
