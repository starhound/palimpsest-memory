# Choose a deployment

Start with who may read the same records and where the authoritative copy will live. Adding another client does not require another database.

## Personal workstation · Stable

`CLI or stdio client → SQLite on local disk`

Use the [first-memory exercise](first-memory.md) before adding a viewer or provider. Keep the database under a trusted account on local storage, not NFS. Open the same path in a new process and compare the returned citation. A local process with direct file access is inside the trust boundary.

## Self-hosted service · Opt-in

`Authenticated clients → JSON HTTP or MCP HTTP → local SQLite`

Keep the database on the service host. Choose the listener that speaks the client's protocol, provision the registry and protect the connection. Test one permitted read and one refused request before exposing the service. A health endpoint alone cannot establish isolation. [Deploy the service](deployment.md) and [rehearse a restore](recovery.md).

## Multiple agents · Opt-in

`Agent A / Agent B → distinct credentials → scoped workspaces`

Use separate credentials and explicit sharing rules. Give each agent a private synthetic marker. Verify each can retrieve its own marker but not the other's. Grant only the intended shared layer and repeat the test after revocation. If the second agent sees private evidence, stop onboarding and inspect scope. Never copy a personal sidecar between agents. [Review sharing rules](layers.md).

## Distributed storage · Experimental

`Local MCP client → loopback authority adapter → secured OpenSearch cluster`

The adapter remains on loopback even when the cluster lives elsewhere. Protect cluster traffic with TLS and scoped credentials. Verify the concrete index, mapping and embedding configuration before a synthetic write, read, correction and forget. Test snapshot recovery separately. A cluster outage does not redirect writes to SQLite.

If you need the SQLite review pipeline, keep SQLite authoritative and assess a [derived index](architecture-indexes.md) instead. Those two designs have different backup and cleanup obligations. Neither design supplies an automatic multi-writer migration. [Read the authority runbook](opensearch-memory-authority.md).
