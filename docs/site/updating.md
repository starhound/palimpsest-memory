# Update an installation

## Upgrading to 0.21.0

The published stable target is `v0.21.0` at immutable commit
`1c9fd6f19da872f9540ec75983379de026758772`; its wheel, sdist, Linux image and
checksum manifest are independently verified in [current release evidence](feature-acceptance.md#current-release-evidence-0210).

For **0.20.x**, back up the authority, working sets,
configuration and credentials before upgrading. The updater accepts only a
verified published stable wheel and does not install dependencies. Keep the
existing full or minimal profile; do not use an RC or unverified local build.
Refresh the Hermes integration separately in the same profile and scope. If you
run the maintenance operator, provision `maintenance-scopes.json` first and
preserve policy and pre-cutover holds. Verify a known recall, exact working-set
revisions and denial after revocation before retiring the old runtime. Installing 0.21.0 does not authorize an authority-generation change.

### Cognition upgrade guardrails

The 0.21.0 procedure above is the current documented stable path; this section
does not announce a 0.22 release. For any later candidate, use only its
published, verified version-specific procedure. Rehearse on a restored copy,
retain the old runtime and verified backup, and keep cognition/host grants
opted out unless separately reviewed. A wheel update does not update Hermes,
refresh cached client providers, migrate an authority, or imply ownership
transfer. Verify package/import provenance, scoped recall, exact-revision
refusal after a synthetic change, and denial after revocation. See [incident
recall and upgrade paths](cognition-incident-recall.md#upgrade-from-0210) for
the cognition-specific checklist and backend caveats.

### From 0.19.0

Use a **new sibling environment**: the 0.19.0 updater refuses dependency
changes, and `0.19.0 → 0.21.0` is not a compatible in-place updater path. Do not
force an in-place replacement. Stage and verify the 0.21.0 wheel, then install
it into the new environment as below.

1. Drain writers. Make and verify a consistent off-host backup of the database,
   configuration, credentials and client receipts. Keep the old environment and
   launch paths. Record scoped IDs, correction history and capture consent.
2. Check the wheel against the immutable release digest and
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

**Historical only:** this is not the procedure for upgrading to 0.21.0. For
current paths, use the [0.21.0 upgrade instructions](#upgrading-to-0210).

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