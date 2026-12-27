# Update an installation

## Upgrading to 0.21.0

For 0.20.x, back up the authority, working sets, configuration and credentials
before upgrading. The updater requires a verified published wheel and does not
install dependencies. Do not use a release candidate or an unverified local
build as an updater target. Preserve your full or minimal installation profile.
Refresh the Hermes integration separately in the same profile and scope. If you
run the maintenance operator, provision the private `maintenance-scopes.json`
first and preserve existing policy and pre-cutover holds. Verify a known recall,
exact working-set revisions and denial after revocation before retiring the old
runtime. An upgrade does not authorize a generation change.

### From 0.19.0

Use a **new sibling environment**. The installed 0.19.0 updater rejects even
optional dependency changes. Do not force an in-place replacement.

1. Drain writers. Make and verify a consistent off-host backup of the database,
   configuration, credentials and client receipts. Keep the old environment and
   launch paths. Record scoped IDs, correction history and capture consent.
2. After publication, check the wheel against the immutable release digest and
   `SHA256SUMS`. From the download directory, use a new path:

    ```sh
    python3 -m venv cli-next
    cli-next/bin/python -m pip install './palimpsest_memory-0.21.0-py3-none-any.whl[all]'
    cli-next/bin/python -m pip check
    ```

    For an explicit minimal install substitute `[minimal]`. Direct pip does not
    record a managed profile. Keep existing opt-outs; do not enable capture,
    download models or grant review access as part of the upgrade.
3. Test the replacement on a restored copy first. Compare health, scoped recall,
   `correction_history` and `capture-consent-inspect`. Start in legacy mode;
   protected SQLite review is a separate opt-in that creates a grants table.
   Switch the authority path only after checks pass, then refresh clients and
   verify a new session. Do not run two writers.
4. On interruption, stop the replacement. Check integrity and compare the
   recorded state before returning to the old path. If schema compatibility is
   uncertain, test the old version on the verified pre-upgrade copy. Preserve
   and reconcile any newer writes before restoring. Retry in a clean sibling
   and repeat the checks; never assume a killed pip process rolled back.

## Upgrading from 0.18.0 to 0.19.0

Keep a verified off-node backup, previous service directory, plugin receipt and configuration. No index migration is required. Upgrade the authority before reinstalling the native provider. Check `memory_health`, then `memory_browse` with both managed sources. Drain and restart long-lived hosts; verify native selection and [measure recall](evaluation.md). If checks fail, restore the previous provider and service paths, restart and verify access. Do not overwrite newer data. Sharing and maintenance are opt-in.

The Palimpsest wheel, the running memory service, and the agent integration
are separate components. Updating one does not prove the others changed.

| What you installed | How to update it | What to verify |
| --- | --- | --- |
| Published wheel in a pip-managed virtual environment | Use the wheel updater below, from that environment. | The installed version and CLI health. |
| Source checkout or container | Follow the [deployment upgrade procedure](deployment.md#upgrade-procedure) with a pinned replacement. | The running version, same database or index, and authenticated client recall. |
| A client whose Python environment moved or was rebuilt | Run `palimpsest-setup repair` from the replacement environment ([Guided setup](setup-cli.md#keep-clients-working-when-python-moves)). | The client connects and reads the same database and scope. |
| Hermes or another agent client | Follow the [agent integration guide](agents.md) for the installation method you used. | The intended client profile can still recall from the same authority. |

## Check, stage or apply a wheel

From the target environment, choose the command that matches what you intend to
change:

```bash
palimpsest update --check
palimpsest update --stage-only
palimpsest update
```

- `--check` reports the installed/source version and latest stable public
  release without writing to the update cache or changing the installation.
- `--stage-only` downloads and verifies the newer wheel without installing it.
- With no flag, the updater replaces the published wheel in the active
  virtual environment. The 0.20 updater refuses custom builds and changed base
  requirements. It does not install new extras, restart a service, update an agent
  plugin, change settings or migrate data.

The updater checks the wheel against the public release's asset digest and
`SHA256SUMS`. It stages the previous published wheel before applying an update
and attempts to restore it if installation or verification fails. If the updater
is interrupted during installation, **verify the installed version before
retrying**: rollback is not guaranteed after the process is killed.

## Update a running service

Test the pinned replacement against an isolated restore first. Keep the
previous runtime and configuration, retain an independently verified backup,
and follow the [upgrade procedure](deployment.md#upgrade-procedure). After
cutover, verify the service through its actual authenticated transport and
confirm that a real client can recall a known record from the expected scope.
If the release requires a schema change, rehearse data recovery too: switching
back to the old binary is not a database rollback.