# Browser artifact trust and key operations

The consumer looks up the most recent successful `main` producer run and tries to reuse its browser archive. Reuse requires validated run metadata, cryptographic provenance, compatible inputs and safe extraction. Without a verified artifact it prepares a rootless runtime from signed Ubuntu APT metadata instead. GitHub documents the native route in [artifact attestations](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations).

## Public and private runs

The tracked trust mode is `native`. The producer workflow is restricted to `main`; the attest/upload steps additionally require a public repository and native mode. A private build does not publish an unattested substitute. Operator-key mode is an alternate verifier protocol for a separately configured producer and trusted public keys, not a signing key provisioned by this repository.

## What the consumer verifies

Before archive parsing, the consumer validates successful run metadata for the same repository, browser-runtime workflow, `main`, and a supported `push` or `workflow_dispatch` event. In native mode, `gh attestation verify` binds the archive to the repository, signer workflow, `refs/heads/main` and the producer's source commit. In operator-key mode, the verifier binds the run ID/attempt, source commit and event to a canonical Ed25519-signed envelope; it also checks the archive and manifest digests, input fingerprint and key revocation. Do not conflate the two verification paths.

Archive verification checks the manifest, producer commit, compatibility data and file inventory; native attestation binds the archive bytes, while the operator envelope supplies explicit archive and manifest digests.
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

Do not retry an installation failure by manually extracting the archive. A failure to establish trust reaches signed APT fallback; if installation of an already selected artifact fails, the consumer step fails. Keep the verification and extraction checks intact when investigating either path.

## Current reuse gap

At public base `1466823`, `.github/workflows/browser-runtime.yml` packs, attests and uploads `browser-runtime.tar`; `scripts/use-browser-runtime-artifact.sh` looks for `browser-runtime.tar.gz` after download. The packer writes gzip regardless of suffix; the differing filenames are still a source-level mismatch. The produced file under that name cannot satisfy the consumer's file check, so do not claim native reuse from this pairing. The [runtime checks](ci-browser-runtime.md#reproduce-and-interpret-the-checks) describe the receipt needed after a matching producer/consumer pair is available. Local verifier tests and a green fallback run are not that receipt.
