# Update an installation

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
  virtual environment. It refuses custom builds and dependency changes rather
  than modifying them in place. It does not restart a service, update an agent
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