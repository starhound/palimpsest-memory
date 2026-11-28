# Deployment

## Local Compose service

```bash
cp .env.example .env
# Set a strong token in the ignored file or your service secret manager.
# Review local data ownership, UID/GID, namespace and workspace first.
export PALIMPSEST_COMMIT="$(git rev-parse HEAD)"
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

Compose binds HTTP to `127.0.0.1:15400`, runs as an unprivileged user, and mounts a local data directory. Make that directory writable by the configured UID/GID. Never print resolved Compose configuration containing credentials or commit `.env`.

The source Compose image label is a build tag, not proof of code identity. Pin your deployment image and record `PALIMPSEST_COMMIT`; compare authenticated health with the expected Git SHA after startup. Use the latest tested release, not an arbitrary branch tip.

## Remote access

Keep the service loopback-only behind an authenticated relay or reverse proxy. Use TLS across untrusted networks. Remote callers get credential-bound scope; proxy headers are not authority to select another identity. MCP and HTTP may be separate processes: verify and update each one independently.

## Upgrade procedure

1. Resolve the intended release commit and preserve current image/configuration.
2. [Back up and restore-test](recovery.md) data and key sidecars.
3. Prove target Store and Service admission against the isolated restore.
4. Run the release's tests and build the exact image.
5. Stop all database writers for the final consistent snapshot and ownership switch.
6. Start the new HTTP and MCP processes; read back commit, identity, integrity, relevant recall, negative recall, and unauthenticated refusal.
7. Verify the actual agent client, then retain protected rollback artifacts.

A refused schema is a stop condition, not permission to delete checkpoints or initialize over the database. Apply only an explicitly reviewed compatible migration on copies first. Reconcile writes accepted after cutover before any rollback.
