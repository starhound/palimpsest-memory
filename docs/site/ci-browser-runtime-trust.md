# Browser artifact trust and key operations

The Local UI workflow downloads the latest successful browser-runtime artifact
from `main`. It installs that artifact only after producer identity,
cryptographic trust, archive contents, and this job's runtime inputs all match.
Otherwise it prepares the same runtime from signed Ubuntu apt packages and
extracts them into runner temporary storage. GitHub describes its provenance
route in [artifact attestations](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations).

## Public and private runs

The tracked trust mode is `native`. The public `main` producer builds, attests,
and uploads the bundle. In private staging it builds the bundle without
publishing an unattested artifact; consumers use signed Ubuntu packages.
The verifier still supports operator-signed bundles for deployments that provide
their own producer and trusted public key. This repository does not provision
or use a signing secret.

## What the consumer verifies

Before archive parsing, the consumer validates successful workflow-run
metadata. The run must be from this repository, the browser-runtime workflow,
`main`, and a supported `push` or `workflow_dispatch` event; its run ID,
attempt, source commit, and event must match the signed record. In operator-key
mode it then verifies the canonical Ed25519-signed envelope against the pinned
public key and rejects revoked key IDs. The signature binds the archive and
manifest SHA-256 digests, source commit, workflow, run identity, event, and
runtime-input fingerprint.

After signature verification, the consumer checks the compressed archive
hash, manifest hash, producer commit, compatibility data, and file inventory.
Compatibility covers the package list, runtime preparation script, artifact
builder/verifier, producer workflow, Playwright lock, and trust configuration,
along with Ubuntu Noble, architecture, and Playwright version. The bounded
parser limits the archive to 512 MiB compressed, 1 GiB expanded file content,
64 MiB tar overhead, 100,000 members, 1 MiB per extended header, and 8 MiB for
the manifest. It rejects unsafe paths and symlinks, duplicates, missing or
unexpected files, and hash mismatches. Installation requires a new destination
and writes only under runner temporary storage.
Archive members cannot descend through symlink entries. Link chains are resolved
against the archive inventory with explicit bounds and must remain inside the
library tree; validation does not follow targets on the host filesystem.

To claim artifact reuse, verify a public producer and a consumer that reports
`source=verified-artifact` and passes the browser/font check. A green private
staging check demonstrates the signed-package fallback, not artifact reuse.
