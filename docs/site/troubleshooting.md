# Troubleshoot a setup

Start with the smallest failing step. A working installation, a responding server, and an agent recalling the intended record are three different checks.

## The installer stopped

| Symptom | Action |
| --- | --- |
| No terminal or no prompt | Run in an interactive terminal. For automation, use the [non-interactive setup commands](setup-cli.md). |
| Python or `venv` is missing | Check `python3 --version` and `python3 -m venv --help`. Install Python 3.10+ with virtual environment support before retrying. |
| Checksum mismatch | Stop. Don’t disable the check. Verify the installer source and release revision before downloading a fresh copy. |
| Installation directory already exists | Run the existing setup command below. For an interrupted install, use a new absolute `PALIMPSEST_INSTALL_DIR`; keep the old directory until you know what it contains. |
| Command not found | The installer does not edit `PATH`. Invoke the executable by its full path. |

```bash
bin="$HOME/.local/share/palimpsest/cli/bin"
"$bin/palimpsest" setup doctor
```

Read the individual checks. `missing` for a client you never configured does not require a repair. A clean installation can pass diagnostics without having any client attached.

## The client cannot connect

1. Run `"$bin/palimpsest" setup doctor --probe` for configured local clients. An MCP handshake should initialize, list tools and return health. Don’t post the full report publicly.
2. If the launcher exits `78` after a Python upgrade, follow [launcher repair and rollback](setup-cli.md#keep-clients-working-when-python-moves). If it refuses an edited launcher, inspect the original and its backup instead of overwriting it.
3. For an existing OpenSearch authority, verify the exact endpoint, namespace, workspace and credential role with [connect](setup-cli.md). A sign-in page is not an authenticated data read. Don’t substitute a write token for a read token.
4. If a fresh CLI works but an agent still cannot recall, confirm which profile and provider the running process loaded. See [Hermes credentials](hermes-credentials.md) and [upgrade checks](memory-quality.md).

## Hermes says “Preview unavailable”

A working chat does not grant access to the preview panel. Sign in again on the trusted, single-owner dashboard, confirm the selected profile, and retry. The panel deliberately gives the same message for an expired session, missing permission or mismatched workspace.

1. **Check the connection.** The host needs a session provider that can verify the login, the engine in its Python environment, and a scoped read credential. Check [Hermes setup](hermes-credentials.md) and confirm the authority exposes exact revision metadata. Do not add a write token.
2. **Check permission.** If you need a new grant, obtain the verified `provider`, `user_id` and `org_id` strings from the authenticated provider or administrator. Use an empty string for an absent organization. Put only those three fields in a private JSON file. Never guess them or paste credentials into chat.
3. **Grant preview in the intended profile.** This command refuses to replace an existing grant:

    ```sh
    hermes palimpsest cognition grant-preview --confirm < owner-identity.json
    ```

Retry a known query. The panel should show at most eight IDs and revisions, not the memory text. To withdraw permission, run `hermes palimpsest cognition revoke-preview --confirm` and repeat the query. The panel should clear the references. This does not revoke or enable private chat. See [Cognition access](cognition.md#dashboard-and-hermes-access) for the difference between the two surfaces.

## A known memory is missing

Check a record you are allowed to inspect. First compare scope, then approval status, validity dates, corrections and visibility. A pending proposal, expired record or older revision may be intentionally absent. If the active record is eligible, try its exact wording before a paraphrase. See [diagnosing missing recall](retrieval-diagnosis.md#diagnosing-missing-recall).

If a result belongs to **another** workspace, stop using the affected client. Preserve the software versions and operation name, not the returned text. Report it privately using the [security policy](https://github.com/starhound/palimpsest-memory/blob/main/SECURITY.md).

## Search works, but cognition is unavailable

First identify the surface. An ordinary search proves neither a valid sidecar binding nor a private chat grant. For a local set, check the credential, workspace and pinned revisions. If the source changed, preview it again and confirm a new set. If it was revoked, do not reuse cached text.

In Hermes, check `palimpsest_cognition_status` in the affected private turn. `disabled` means the surface is off. For `needs_configuration`, verify host support, the owner grant and engine availability. The preview grant does not enable chat. For `unavailable`, check the signed-in surface and profile before retrying. [Compare cognition access paths](cognition.md).

## A record has no vector or did not rerank

1. **Check the authority.** SQLite does not need a learned embedding to save a fact. OpenSearch authority does. If a remote write failed, reconcile its outcome before retrying.
2. **Check the route.** Plain lexical search does not run the native hybrid scorer. `native_hms_status=scored` proves binary scoring, not a learned vector write. `embedding_status=no-positive-signal` is not proof that an index is empty.
3. **Check the destination.** An embedding provider alone does not persist a vector. Compare the configured model, dimension, concrete index and current source revision. A read never authorizes a backfill. [Review projection prerequisites](architecture-indexes.md) before changing anything.

## A migration stopped

Keep both writers stopped and retain the source, destination and checkpoint. Do not delete the checkpoint to bypass a refusal. Check the [migration instructions](backend-switching.md#move-sqlite-facts-to-opensearch) for the required target state. If the plan no longer matches, investigate which input changed before generating another preview. A successful preview alone is not a cutover.

## Ask for help safely

Include the OS, Python and Palimpsest versions, installation method, command name, exit code and a redacted error. Replace identifiers with placeholders. Exclude credentials, environment dumps, memory contents, configuration files and checkpoints. If possible, reproduce the behavior in the [isolated tutorial](first-memory.md).