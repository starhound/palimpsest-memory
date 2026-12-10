# Backend update safety and current support

## What `palimpsest update` does today

The installer command `palimpsest update` checks the canonical public GitHub release, verifies the published wheel and checksum manifest, then updates the installed Python distribution in the active environment. It does **not** supervise or restart a running backend process, move a service between runtime directories, or manage a container. `--check` is read-only; `--stage-only` downloads and verifies a wheel without installing it:

```sh
palimpsest update --check
palimpsest update --stage-only
```

Do not treat a successful wheel install as a successful backend service update. The updater's current rollback is an in-process recovery path; a forced process termination during installation can leave the installed package changed. Verify the installed version after any interrupted update and follow the reported recovery guidance.

## Disposable backend protocol check

An explicitly versioned, diagnostic-only command is available for Linux hosts with unprivileged Bubblewrap and `/usr/bin/python3`:

```sh
palimpsest-backend-check --version 0.17.0
```

It verifies the named immutable public wheel through the canonical updater, stages and extracts it only in one owner-private temporary workspace, and runs authenticated health plus disposable remember/inspect readback against a fresh SQLite database inside Bubblewrap. It never mounts an existing authority, accepts an arbitrary wheel, or applies/restarts an update. This check's record is created inside the disposable candidate service; it does not establish retained-record compatibility against an existing authority, writer fencing, migration safety, or rollback and is not an update admission gate.

There is currently no supported unattended self-update path for a running self-hosted backend. Do not schedule `palimpsest update` as a service updater and do not restart an unowned service or container to apply a wheel. Use the deployment's normal operator-controlled maintenance process until a managed backend updater is available.

An automatic updater must not proceed unless it can prove exclusive writer ownership, take and verify a recoverable backup, preserve configuration and every required data sidecar, admit the candidate without data/schema/index migrations, persist crash-recovery state, switch only its owned runtime, and verify the candidate through the authenticated service protocol. Health alone does not prove data compatibility. If any condition cannot be established, leave the old runtime in place and refuse the update.

## Data backends and migration boundaries

- **SQLite:** the service may initialize schemas or record protocol audit events at startup/request time. Any startup-time change to the copied database or required SQLite sidecar is a failed admission unless a separately reviewed, reversible migration mechanism explicitly covers it. Keep the authority quiesced for offline inspection and backup; do not infer safety from `user_version` alone.
- **OpenSearch:** index mappings, aliases, documents, and cluster lifecycle are external to the Python wheel. No automatic index migration, cluster restart, or rollback is provided by this updater.
- **Container-managed or otherwise externally managed services:** their image, process, volume, and upgrade lifecycle belong to the external orchestrator. This updater neither restarts nor upgrades them.

The SQLite candidate-probe prototype is experimental and is not a supported operator command or update admission gate. It must not be used against production data. Until the managed updater's writer fencing, full sidecar inventory, durable recovery, verified rollback, and locked integration tests are complete, unattended backend apply remains disabled.
