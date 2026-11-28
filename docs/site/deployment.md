# Deployment

## Choose the authority first

| Intended installation | Process and durable state | Deployment boundary |
| --- | --- | --- |
| Full engine, local | `palimpsest-cli` or `palimpsest-mcp`; authoritative SQLite on a local filesystem | Filesystem owner is trusted. Use the [client installer](agents.md#mcp-clients) for supported stdio clients. |
| Full engine, authenticated service | `palimpsest-global` for JSON HTTP; optionally `palimpsest-mcp-http --storage-backend sqlite` for MCP | Provision the SQLite registry first. These are separate listeners, not interchangeable URLs. |
| Narrow OpenSearch memory authority | `palimpsest-mcp-http --storage-backend opensearch`; scoped OpenSearch index | Loopback MCP only, no `--db`, no SQLite fallback or full Service parity. Follow the [authority runbook](opensearch-memory-authority.md). |
| Browser UI | `palimpsest-ui` in front of SQLite JSON HTTP, or the separate `python -m adapters.authority_viewer` bridge for OpenSearch authority | Browser login is not an API credential. The authority bridge is read-only and OIDC-only. See [security](security.md) and the [support table](api.md). |

Do not select the authority by changing an embedding provider or search index. Those are separate choices; [backends](backends.md) describes projections, and [recovery](recovery.md) defines what to back up.

## Local Compose service

For a fresh SQLite JSON HTTP deployment, select a reviewed release commit or digest before running the example. On an existing service, inventory the mounted data first; do not run a fresh bootstrap on an empty replacement directory. Use an absolute local data directory and provide its owner and mode before starting. Supply `PALIMPSEST_TOKEN` through the process secret environment or a protected, ignored `.env`.

```bash
# Run from the selected clean checkout; select PALIMPSEST_DATA_DIR and UID/GID first.
export PALIMPSEST_SOURCE_COMMIT="$(git rev-parse HEAD)"
export PALIMPSEST_COMMIT="$PALIMPSEST_SOURCE_COMMIT"
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

Compose binds HTTP to `127.0.0.1:15400`, runs as an unprivileged user, and mounts a local data directory. Make that directory writable by the configured UID/GID. Never print resolved Compose configuration containing credentials or commit `.env`.

The container listens on `0.0.0.0:15400` internally and publishes only to host loopback. `compose.yaml` runs JSON HTTP only; `Dockerfile` defaults to the `documents` extra, not `mcp` or `ui-sso`. The Compose tag and caller-supplied health stamp are not proof of image identity. Compare the authenticated health stamp against an independently recorded expected revision, and verify digest/image labels separately when deploying a release artifact. Compose uses its configured bearer for the healthcheck: rotating or revoking that credential without updating its secret input can make the container unhealthy while other credentials still work.

## First-start runbook

1. Record the intended revision/digest, owner, mounted database path or OpenSearch index identity, namespace, workspace, listener address, backend and client route. Save configuration separately from its secrets. On an existing SQLite store, confirm the expected database ID and rehearse the target against a restore before startup.
2. For writable SQLite JSON HTTP, the bootstrap token seeds an admin only if the registry has no credential rows. Use that authority to provision separate least-privilege credentials, then test them. An existing registry does not take a new token from the environment. SQLite MCP HTTP does not bootstrap credentials; start it only after provisioning, with the same intended `--db`, `--namespace` and `--workspace`, and with the `mcp` extra installed. The host-side example listener is `palimpsest-mcp-http --db "$PALIMPSEST_DB" --namespace "$PALIMPSEST_NAMESPACE" --workspace "$PALIMPSEST_WORKSPACE" --host 127.0.0.1 --port 15300`.
3. For OpenSearch authority, verify TLS, the embedding endpoint/model/dimension and index privileges before explicit `--initialize-authority`. That command verifies or creates the mapping and exits; it does not start serving, copy SQLite data or enable a projection. Start the loopback service without that flag. Keep separate read/write bearers and use the read bearer for a read-only viewer or client.
4. Run the [authenticated health and recall checks](operations.md#check-health-and-actual-recall). Probe each enabled transport with the actual client: MCP initialization, discovery, health and a bounded read; browser login and scoped readback if configured. Use reviewed synthetic positive/negative controls, check missing/invalid credentials and out-of-scope results, and prove a read credential cannot perform a mutation. Prove write and readback only against an authorized disposable fixture with a suitable write credential.
5. Test restart under the intended process owner and read back identity and the fixture again. If reboot persistence is a requirement, verify after an authorized reboot; `ps`, a running container and enabled restart policy do not establish it. Record the restore point, drain policy and owner for any later cutover.

### Authority-specific configuration

For OpenSearch authority, set `PALIMPSEST_OPENSEARCH_AUTHORITY_URL`, `PALIMPSEST_OPENSEARCH_AUTHORITY_INDEX`, `PALIMPSEST_OPENSEARCH_AUTHORITY_DIMENSION`, and the backend TLS/authentication settings. Set `REMOTE_GPU_EMBEDDING_URL` and `REMOTE_GPU_EMBEDDING_MODEL` explicitly; configure the provider credential separately if required. Do not also set `PALIMPSEST_NATIVE_VECTOR_BACKEND`. Set `PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN` and `PALIMPSEST_OPENSEARCH_AUTHORITY_WRITE_TOKEN` for serving; the CLI's initialization branch does not start an MCP listener or provision client credentials.

```bash
# With the mcp extra installed and the authority environment supplied:
palimpsest-mcp-http --storage-backend opensearch --initialize-authority \
  --namespace "$PALIMPSEST_NAMESPACE" --workspace "$PALIMPSEST_WORKSPACE"
palimpsest-mcp-http --storage-backend opensearch \
  --namespace "$PALIMPSEST_NAMESPACE" --workspace "$PALIMPSEST_WORKSPACE" \
  --host 127.0.0.1 --port "$PALIMPSEST_MCP_PORT"
```

Choose `PALIMPSEST_MCP_PORT` explicitly; it is a shell variable in this example, not a server environment setting. If using the bundled authority viewer, its MCP URL is fixed to `http://127.0.0.1:15302/mcp` by `adapters/authority_viewer.py`; it does not follow the CLI's default port. Supply a protected read-token file (the viewer's `--read-token` takes the **path**), certificate/key and owned OIDC configuration, not the upstream cluster credentials. The SQLite viewer instead uses `--backend` and a server-side registry bearer. Both are optional; read the [viewer](local-ui.md) and [security](security.md) guides before exposing a browser listener.

## Remote access

Keep API listeners on loopback behind an approved authenticated relay or reverse proxy; use TLS across untrusted networks. Forward the bearer only to its intended origin, do not forward client-supplied identity as authority, and do not expose OpenSearch credentials or its raw API to application clients. Browser OIDC and backend authentication remain separate. Verify and update each listener independently.

## Upgrade procedure

1. Resolve the intended release commit and preserve current image/configuration.
2. [Back up and restore-test](recovery.md) the correct authority and its required configuration/key custody. For SQLite, include the sidecars and distinguish independent data stores from rebuildable projections.
3. Prove target Store/Service admission or OpenSearch index/mapping admission against the isolated restore, including explicit migration where applicable.
4. Run the release's checks and build or select the exact verified image. `palimpsest-deployment-plan` can compare local artifact/runtime evidence; it is not an installer, deployer or runtime health probe.
5. Fence or stop all writers, including background refresh as applicable, reconcile outstanding mutations, then take the final consistent recovery point and switch ownership.
6. Start only the intended listeners; read back the release and authority identity (where exposed), integrity or mapping readiness, scoped positive/negative recall, and unauthenticated refusal.
7. Verify the actual agent client, then retain protected rollback artifacts.

A refused schema is a stop condition, not permission to delete checkpoints or initialize over the database. Apply only an explicitly reviewed compatible migration on copies first. Reconcile writes accepted after cutover before any rollback.

Source: `compose.yaml`, `Dockerfile`, `pyproject.toml`, `adapters/global_http.py`, `adapters/palimpsest_mcp_http.py`, `adapters/local_ui.py`, `adapters/authority_viewer.py`, `palimpsest/opensearch_authority.py`, `palimpsest/deployment_plan.py`, `scripts/verify_release_promotion.py`.
