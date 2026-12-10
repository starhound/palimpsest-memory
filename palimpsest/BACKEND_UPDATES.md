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

## SQLite writer-fence boundary

The operator-mode transition drains admitted `Store` writes through commit and then durably refuses new `Store` writes, including schema initialization. The fence for this purpose is the mode file adjacent to the canonical database (`<database>.service-mode.json`); an override can impose another restriction but cannot bypass that fence. Scope and workspace do not partition the fence because they share a database. Use the canonical database and mode paths across the HTTP service, local CLI, and any other cooperative process. A stale mode revision cannot clear the fence; an explicit revision-checked operator change can.

This is an advisory fence, not proof of exclusive ownership or server shutdown. A future managed updater must reject deployments with unmanaged processes, mutable path aliases or filesystem replacements, noncooperative or older clients, other administrators able to change mode during maintenance, or any writer outside the Store lease. In particular, raw SQLite, independently opened vector and collection databases, runtime-hook stores, and maintenance/migration/restore tools must not be pointed at the managed database or its files. Keep schedulers and separate adapter instances out of the managed process until ownership and shutdown are verified. Never restore the mode or lock files over an active fence. There is no managed enrollment or service cutover command yet.

## Internal SQLite lifecycle rehearsal (not a deployment profile)

On Linux, the lifecycle tests use `/usr/bin/bwrap` with unprivileged user, PID and network namespaces, `--bind-fd` support, Linux pidfds, and `/usr/bin/python3` with SQLite. The internal supervisor creates a previously absent owner-private directory and uses its canonical database and mode paths. It opens no existing authority, accepts no external PID or launcher, and starts only the current trusted SQLite HTTP code on an isolated loopback listener. No credential or endpoint is supplied by the host.

The rehearsal verifies authenticated health, durably switches the cooperative writer fence to read-only, drains the listener, and waits for clean exit of its own PID namespace. A separate verified backup can read from the resulting source only while the expected read-only revision is locked. Timeout, missing clean-exit evidence, or a changed authority or fence refuses backup. The test profile assumes exclusive use of a dedicated authority UID and private local paths; it cannot fence root, programs sharing that UID, or direct SQLite writers. Do not use it for a running authority. Runtime selection, restart after recovery, cutover, and unattended apply are not enabled.

The internal HTTP validation listener is separate from normal startup. It is for isolated, quiesced restore copies in rollback-journal format only. It refuses WAL mode, leftover journal files, incompatible schema checkpoints, and unprovisioned credentials instead of recovering or initializing them. It binds loopback and serves only authenticated health and record inspection, without recording protocol audit writes. A normal startup can create the operator-mode lock sidecar and, on layouts missing the extension ledger, record adoption checkpoints before a request. Successful validation does not establish that a writable cutover would be safe. This is not a public command or an admission decision for an existing authority.

The opt-in canonical-wheel fixture tests also rehearse stored schedules and rollback. The internal control journal commits the selected release digest and its recovery phase together, separately from authority data. The fixture keeps the original read-only fence held, verifies separately restored copies before and after selection, and tests an authenticated prior-release restart after a post-switch refusal and after killing the rehearsal owner before its success commit. An interrupted selection is not a successful update; the fixture recovers only after the previous process tree is known to be gone. The journal is not connected to a service launcher, a scheduler, or an unattended apply command.

The managed service rehearsal connects that journal to the owned supervisor and the canonical release verifier. Both planned and rollback digests must be verified before selection. Each released SQLite listener runs in its own private PID and network namespace on a read-only, identity-checked restore; no source authority or host configuration is mounted. The parent verifies termination of the namespace init by pidfd. Authenticated health and exact retained record ID/content are required; an authentication failure after selection triggers rollback only after the candidate has been reaped. No release is installed or left serving by this check, and it is not wired to an updater command.

The internal writable trial uses a separate identity-checked restore with a durable ownership reservation. It compares the file inventory at readiness before allowing any HTTP request; startup schema, data, key or journal changes refuse the trial. The released listener must authenticate, return the exact retained record, and write and read back a synthetic record on the disposable copy. Only verified namespace exit and wrapper reaping clear the reservation. A crash or unconfirmed receipt leaves a refusal rather than authorizing another writable start. The trial copy and its writes are discarded, never promoted. This does not enable deployment startup, access by clients, or unattended apply.

The persistent promotion fixture prepares two **untouched** generations from a separate retained backup. It binds each generation to the authority, deployment fingerprint, immutable wheel digest, database inode and required sidecars. The offline schedule refuses early startup instead of allowing writes against a stale snapshot. A private, restricted in-process transport is exposed only after startup inventory, authenticated verification and a durable client-admission commit. A definitively reaped pre-admission failure can restore the prior generation. After admission, restarting a cleanly stopped service preserves new writes on the active generation; automatic fallback to the prior snapshot would lose those writes and is forbidden. After owner death, the internal supervisor can reopen only the committed generation, and only if its journal proves the previously recorded namespace init has exited in the same boot and the deployment fingerprint, authority identity, retained-record selector and immutable release still match. This recovery profile requires the initial Linux PID namespace with its matching procfs and local owner-private state under a dedicated UID. An interrupted pre-admission launch, missing identity, a live or recycled live PID, a different boot, an unresolved journal or a changed generation refuses without starting another listener. It never signals a numeric PID or rolls back a generation that may have served clients. This is an internal fixture lifecycle, not a public service command, daemon timer, network endpoint or unattended updater.
