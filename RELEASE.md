# Tagged release gates

## 0.23.0 changes (proposed)

- **Recall:** Native selection rechecks access and revisions before returning
  evidence. Experimental fused retrieval remains opt-in and has not passed
  independent qualification.
- **Project organization:** SQLite and OpenSearch can suggest topics for
  eligible records. Suggestions are not verified relationships.
- **Maintenance:** OpenSearch review no longer treats the last update time
  as the date a decision took effect.

## 0.22.0 changes

- **Inspect evidence.** Bounded cognition receipts show which source revisions
  supported a result and which budgets applied. A receipt is not a grant:
  refresh rechecks access and expiry, and withdrawn sources cannot supply evidence.
- **Troubleshoot recall.** The [incident recall guide](docs/site/cognition-incident-recall.md)
  walks through scoped evidence checks. [Endurance results](docs/qualification-endurance.md)
  describe the tested workloads, not a latency guarantee across storage backends.
- **Experimental Native retrieval stays off by default.** Five retrieval lanes can
  combine evidence and abstain on unsupported details. Development results are
  not independent qualification. Follow the [acceptance protocol](docs/retrieval-acceptance-v022.md)
  before considering promotion. No OpenSearch retrieval parity is claimed.

**Upgrade from 0.21.0:** keep the published version until promotion is complete.
Rehearse with a restored backup of the authority, working sets and configuration.
Preserve the installation profile, policy holds and grants. Verify citations,
revocation and withdrawal before switching. Retain the old runtime and matching
backup for rollback. A package update does not migrate the authority, enable
capture or change the Hermes host.

## 0.21.0 changes

- **Private cognition in Hermes.** The operator CLI, signed-in dashboard preview and
  private chat evidence have separate permissions. [Preview](integrations/hermes/PRIVATE_PREVIEW.md)
  returns IDs and revisions only. [Chat](integrations/hermes/NATIVE_COGNITION.md) requires
  a compatible host and a current admission. Neither enrolls a working set or enables capture.
- **Memory lifecycle.** Scoped rechecks, candidate decisions and consolidation are subject
  to explicit, expiring personal policy. Protected review stays separate. Keep human review
  for conflicts and unverifiable evidence. Experimental fused retrieval remains off.
- **Operations.** [Maintenance](docs/cognition-maintenance-operator.md) reads an independent
  owner-only scope map, not a bundled profile list. Systemd files are optional examples.
  OpenSearch generation changes require an [explicit, fenced cutover](docs/authority-generation-activation.md);
  installing this release does not switch indexes or migrate a running service.
- **Compatibility.** Engine modules are organized by domain, retaining public import paths.
  Installer-managed Hermes settings bind to the selected profile. The minimal managed
  installation remains an explicit opt-out from the full dependency set.

**Upgrade from 0.20.1 or a development build:** verify backups of authority data, local
working sets and configuration before staging an upgrade. If using the maintenance operator,
provision `maintenance-scopes.json` before switching binaries. Preserve policy expiry,
state roots and any `--precutover-dir` holds. Check the selected host revision, role,
namespace and workspace for each profile. Test a known recall, exact evidence and denied
access after revocation before retiring the old runtime. Do not copy another profile's grants.

## 0.20.1 changes

OpenSearch clients can reconcile an interrupted forget request using a
read-only receipt instead of repeating the mutation. Opt-in protected review
adds pending add, edit and forget proposals, a single reviewer decision per
proposal and separate decision receipts. Submission is not approval.

**Before enabling protected review:** follow the [provisioning and recovery
contract](docs/opensearch-protected-proposals.md). Isolate the reviewer from
the agent and provision separate submit, review and receipt principals. Supply
`--authority-proposal-evidence-key-file` with a dedicated random 32-byte raw
key (authority-owned regular file, mode `0600`, one link). Preserve it across
restarts and back it up separately from the indexes. Stock Hermes does not
support protected writes. Both write paths require a separately patched host;
this release does not include that patch.

**Rollback:** drain writers and verify a restorable snapshot before upgrading.
Before downgrading a protected deployment, enforce and test a read-only fence
outside the old service. Keep all writes blocked until the protected stack is
restored with its original key and outstanding decisions are reconciled.
Disabling protected review or reverting to an older writer can bypass review.

## 0.20.0 changes

Managed installations default to the full dependency set, with an explicit
minimal option. Direct wheel installs still default to the base package.
Installing the CPU runtime does not download model weights or enable sharing.
Scoped [cognition](docs/site/cognition.md) requires confirmation of the working
set, separate from approving proposed memories. Protected review is opt-in on
SQLite; legacy startup does not create its grants table.

**From 0.19.0:** use the [side-by-side upgrade and rollback procedure](docs/site/updating.md).
The old updater rejects changed optional requirements. The bootstrap pin below
selects versioned source, not a published wheel. Verify the release gates before
promoting the installers.

## Release checks

GitHub Actions runs the full release gate only for version tags. The tag-only workflow is `.github/workflows/release-gates.yml`. Separate pull-request workflows select affected checks on Python 3.14, deterministic evaluation, the static release contract and the advanced-base admission gate; they can also be dispatched manually and never deploy a service or replace release image validation:

- `.github/workflows/pull-request.yml` — affected checks on pull requests; full Python 3.14 acceptance for releases (complete discovery, evaluation/replay suites, deterministic evaluation, the static release contract, and the final advanced-base admission gate).
- `.github/workflows/engine-smoke.yml` — a curated engine/transport lane with the hash-locked dependency install and the strict documentation build.
- `.github/workflows/docs.yml`, `.github/workflows/lint.yml`, `.github/workflows/local-ui.yml` — documentation, lint, and local UI checks.
- `.github/workflows/browser-runtime.yml` — the separate rootless CI browser runtime producer for `main`, not an engine release asset. Private runs do not upload the browser bundle; consumers use the signed Ubuntu package fallback. The public GitHub native attestation and artifact reuse path is deferred. See the [CI browser runtime trust policy](docs/site/ci-browser-runtime-trust.md).

The public snapshot ships no pre-sanitization private history. The frozen brain-map study revision and the pinned rollback reader commit are absent, so the Local UI lane and the full suite do not fetch them, and the corresponding legacy workflow-contract checks are isolated with documented skips.

Before creating a release, run the local checks from the repository root:

```sh
.venv/bin/python scripts/check_release_contract.py
.venv/bin/python -m unittest discover -s tests -p 'test_*.py' -q
PYTHONPATH=. .venv/bin/python scripts/evaluate.py
.venv/bin/python scripts/index_self.py --json
PALIMPSEST_TOKEN=local-release-check docker compose config --quiet
PALIMPSEST_TOKEN=local-release-check docker compose build
```

## Bumping the version

A release commit must update every place the version is pinned: `pyproject.toml`,
`compose.yaml`, `integrations/hermes/plugin/plugin.yaml`,
`integrations/hermes/plugin/dashboard/manifest.json`, and the version strings in
this file.

`requirements-ci.lock` carries a fingerprint of its inputs and `pyproject.toml`
is one of them, so a version-only bump makes the hash-locked CI install fail with
`CI dependency lock is stale`. Refresh the fingerprint and re-check:

```sh
python3 scripts/check_ci_dependency_lock.py --refresh-header
python3 scripts/check_ci_dependency_lock.py
```

If dependency inputs change rather than just the version, regenerate the lock and
its hashes instead of refreshing the fingerprint.

An authorized version-tag push starts the tagged workflow; it is not itself
authorization to publish a GitHub Release or change repository visibility. The
workflow checks the tagged revision, runs the full venv test suite,
deterministic evaluation, self-index revision verification, Compose
config/image validation, whitespace checks, and static release-contract checks.

## Release assets

If `v0.23.0` is published, look for these four files in
[GitHub Releases](https://github.com/starhound/palimpsest-memory/releases):

| File | Purpose |
| --- | --- |
| `palimpsest_memory-0.23.0-py3-none-any.whl` | Python wheel |
| `palimpsest_memory-0.23.0.tar.gz` | Python source distribution |
| `palimpsest-memory-linux-amd64.tar.gz` | Offline Docker image for Linux `amd64` |
| `SHA256SUMS` | SHA-256 checksums for the other three files |

GHCR is intended to serve the same staged Linux `amd64` image as
`ghcr.io/starhound/palimpsest-memory:0.23.0`, without a rebuild. This release
does not publish Palimpsest to PyPI. A tag, a draft release, or a private
Actions artifact is not a public release. If the assets are not available,
use the [source quickstart](README.md#quickstart) from an accessible checkout.

### Install the Python wheel

Download the four attached files (not GitHub's autogenerated source archives)
into one directory and run the following from there. Stop if any checksum fails.
Use Python 3.10+ with `venv`.

```sh
sha256sum --check --strict SHA256SUMS
```

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install ./palimpsest_memory-0.23.0-py3-none-any.whl
DEMO_DIR="$(mktemp -d "${TMPDIR:-/tmp}/palimpsest-demo.XXXXXX")"
palimpsest-cli --db "$DEMO_DIR/memory.sqlite3" health
```

To install the sdist instead, use `python -m pip install ./palimpsest_memory-0.23.0.tar.gz`
in a fresh virtual environment after checking the same manifest. Pip may
fetch Python dependencies or build tools; this is not a PyPI install of
Palimpsest itself. With either package installed, skip the source install in
the [local walkthrough](docs/site/getting-started.md#route-a-new-local-engine) and continue at the `DEMO_DIR` command.
That SQLite walkthrough needs no extras. For the full dependency set in a
dedicated environment use `python -m pip install './palimpsest_memory-0.23.0-py3-none-any.whl[all]'`.

### Update an existing installation

For compatible updates only (not 0.19.0 → 0.23.0), check the published stable
release, or apply the update explicitly:

```sh
palimpsest update --check
palimpsest update
```

The updater reads the canonical public GitHub release anonymously. It only
applies immutable stable releases, verifies the exact wheel against GitHub's
asset digest and the release checksum manifest, and keeps the prior verified
wheel for rollback. Apply requires the current install to match its published
wheel, not just its version number. The updater does not upgrade dependencies;
if prerequisites changed, prepare a fresh virtual environment instead of
updating in place. Rollback handles reported install or verification failures,
not a process or machine crash during pip replacement. The checksums verify
bytes against GitHub's immutable release records; they are not a signature.

The updater replaces only the wheel in the active virtual environment. It does
not refresh host copies of either provider. Re-run `palimpsest install openclaw`
against the updated wheel to refresh its managed copy. For Hermes, re-run
`palimpsest install hermes` with the same profile and authority options; only
receipt-owned, unmodified modules or an exact matching install can be reused.
See [Hermes setup and credentials](docs/site/hermes-credentials.md) and the
[OpenClaw plugin guide](integrations/openclaw/README.md).

For a source checkout or a service with its own deployment procedure, use
`palimpsest update --stage-only` to download the verified wheel without applying
it. The updater does not change memory data, restart services, activate agent
plugins, or recreate containers. Keep existing mounts and configuration when
moving a Docker or systemd deployment to a new version.

### Run the Docker image

After the image is public, use the versioned registry tag:

```sh
docker pull --platform linux/amd64 ghcr.io/starhound/palimpsest-memory:0.23.0 &&
  IMAGE=ghcr.io/starhound/palimpsest-memory:0.23.0
```

For an offline machine, download and verify the four files as above before
transferring them. Check the manifest again on the target before loading.
Do not proceed to the smoke test if the pull or load failed.

```sh
sha256sum --check --strict SHA256SUMS &&
  docker image load --input ./palimpsest-memory-linux-amd64.tar.gz &&
  IMAGE=palimpsest-memory:0.23.0
```

With either image, run a disposable SQLite health check without opening a port
or mounting host data; it should report `"engine": "Palimpsest"` and
`"native_engine": true`:

```sh
docker run --rm --platform linux/amd64 --network none --read-only \
  --tmpfs /data:uid=10001,gid=10001,mode=0700 \
  --entrypoint palimpsest-cli "$IMAGE" --db /data/cli.sqlite3 health
```

For a persistent service, see [Deployment](docs/site/deployment.md). Use one
authoritative backend per deployment: local SQLite by default, or the separate
[experimental OpenSearch MCP authority](docs/site/opensearch-memory-authority.md).
OpenSearch authority mode does not open or fall back to SQLite. Optional
vector projections are not additional authorities.

## Promote a verified release

1. This repository is already public. Leave its visibility unchanged. Before
   pushing a candidate tag, review the exact source, history, packaging inputs
   and expected Actions output for disclosure risks. Treat tags, logs and
   artifacts as public; stop if any finding is unresolved. Tag the exact `main` candidate
   with an unused `v0.23.0-rc.N` tag (replace `N` with a positive integer).
   Dispatch `local-ui.yml` on `main` and verify it and `Tagged release gates`
   passed for that same commit. Record both run IDs and confirm the tagged
   run's staged artifact exists and has not expired. The upload is retained
   for 14 days.
2. Dispatch `publish-release.yml` (shown as **Promote a verified release**) on
   `main` with `version=0.23.0` (no `v`), `release_run_id` set to that successful
   tagged run ID, `browser_run_id` set to the successful Local UI dispatch run
   ID, and `publish=false`. The rehearsal checks both runs' identities
   and all staged files without pushing an image or creating a release. If the
   candidate changes, repeat both gates and the rehearsal on the new revision.
3. Once — and again whenever the approval environment changes — a repository
   administrator configures and pins the approval environment from a trusted
   checkout:

   ```sh
   gh auth login
   bash scripts/promote_release.sh preflight [additional-reviewer ...]
   ```

   The preflight uses the CLI's own login; no long-lived token is stored in
   the repository. It configures `public-release` with required reviewers (the
   running account plus any named co-reviewers), restricts deployments to a
   single `main` **Branch** rule with no tag rules, verifies the resulting
   configuration, and pins the environment's exact numeric id in the
   `PUBLIC_RELEASE_ENVIRONMENT_ID` repository variable. The hosted jobs bind
   the human approval to the dispatched run and that pinned environment
   through the authenticated Actions approvals API; they no longer read the
   anonymous environment settings endpoints, which are IP-quota-limited and
   fail with HTTP 403 on shared runners.
4. Complete the [disclosure review](docs/public-release-checklist.md) of the
   repository, Actions history, logs and staged release artifacts, including
   the image layers. Resolve all findings and obtain explicit publication
   approval. Verify the repository is still public and `main` still points to
   the rehearsed SHA. Stop on any mismatch. Create `v0.23.0` at that commit
   and verify the tag resolves to that exact SHA. Never move a stable tag.
   This step does not replace the separate `public-release` reviewer gate.
5. Dispatch the same workflow on `main` using the same version and both run
   IDs, explicitly setting `publish=true`, then have a required reviewer approve
   the job. It loads the staged image and pushes it to GHCR without rebuilding.
   The image identity is verified from the staged archive's own
   content-addressed bytes — the config blob, every layer blob, and the image
   manifest the archive carries — never from a Docker daemon image ID, which
   depends on the runner's storage backend. A GHCR tag that resolves to an OCI
   index or a Docker manifest list is resolved to its single `linux/amd64`
   child; anything ambiguous or mismatched fails closed and is never
   overwritten. If the first push leaves the package private, a package
   administrator must set it to **Public** in Package settings and rerun
   promotion: the workflow refuses to publish the GitHub Release until the
   matching image is readable anonymously, its config bytes match the archive,
   and a real credential-free `docker pull` of the pinned digest succeeds.
6. From a clean machine without GitHub or registry credentials, confirm that
   all four release files download, check `SHA256SUMS`, and pull the versioned
   GHCR image. Check the image platform, revision and version, then run the
   smoke above. A green rehearsal does not verify these public surfaces.

The checksum manifest checks file integrity; it is not native provenance
attestation. The CI browser bundle and its signed-package fallback are
separate from the wheel, source distribution, and Docker image.

## Propose client updates (after the release exists)

Before the release commit lands on `main`, regenerate the committed Claude Code plugin with `.venv/bin/python scripts/build_claude_code_plugin.py` and commit the result; `scripts/build_claude_code_plugin.py --check` (also run by `tests/test_client_updates.py`) fails on drift, and `propose` refuses a tag whose plugin differs from its sources.

Publishing a release does not update any Hermes or Claude Code client. After the stable tag `vX.Y.Z` is on `main`, generate the reviewable proposals from that exact tag:

```sh
.venv/bin/python scripts/publish_client_updates.py propose --tag vX.Y.Z --output "$(mktemp -d)/proposal" \
  --marketplace-file .claude-plugin/marketplace.json
```

The tool refuses release candidates, tags the canonical GitHub repository (`starhound/palimpsest-memory`, fixed; there is no remote option) does not confirm as a published, stable, immutable release whose tag ref, peeled through annotated tags, equals the local commit (a bare `git ls-remote` ref is not accepted; `--local-candidate` is a rehearsal that skips this, marks the output `production: false` with a "not for publication" banner, never writes a marketplace file and cannot be passed to `status`), any output path that exists and is not an empty directory (nothing in it is ever deleted or reused), tags not reachable from `origin/main`, a tag whose `pyproject.toml` version differs, a generated plugin that differs from its sources, a marketplace file it did not write, a downgrade, and a version that would move to another commit. It writes a Hermes catalog entry and a commit-pinned Claude Code marketplace file; it opens no pull request and publishes nothing. Submitting the Hermes entry to `NousResearch/hermes-agent` and merging the marketplace file here are separate human-reviewed gates. `publish_client_updates.py status --proposal <dir>` reports how far each has progressed; neither state means a user has the update. See [Hermes](integrations/hermes/README.md#catalog-updates) and [Claude Code](integrations/claude_code/README.md#marketplace-plugin-updates).

## Bootstrap pin refresh gate (`get.sh`, `docs/site/install.ps1`)

Both bootstraps pin one source `revision` and SHA-256 `digest`. Keep the site
copy `docs/site/install.sh` byte-identical to `get.sh`. This integration uses
the merged `main` source `5641f08e2a4967c04a5cd1c7fb4dc1eaf25e23fd` (PR #101,
version metadata 0.22.0). This pin does not establish release status.
The digest covers the `codeload` tarball
(gzip-compressed tar, single `palimpsest-memory-<revision>/` top directory),
not any release asset. Do not promote the preview until the gates below
pass. The superseded preview-branch pin was
`6a907af540b22aa5fa297e5ac78a2c9245e12aaa`; the older
pin `f1d24f62503c12cde576289832e7903a936ad6c4` predates the install-profile
contract: its `install.sh` installs only `[mcp,code,audit]`, its `all` extra is
incomplete and it has no `minimal` extra. A profile guard after digest verification
treats the archive as legacy unless its `pyproject.toml` defines the `minimal`
extra. Bash also requires that the delegated `install.sh` records
`palimpsest-install-profile`:

- `--minimal`, `-Minimal` or `PALIMPSEST_INSTALL_PROFILE=minimal` is refused, never dropped.
- The default (full) is refused unless `PALIMPSEST_ACCEPT_LEGACY_SUBSET=1` (bash) or
  `-AcceptLegacySubset` (PowerShell). The accepted install is announced as not full;
  PowerShell records `legacy-subset`, never `full`; the legacy `install.sh` records no profile.
- A profile-aware archive receives its arguments and environment unchanged.

First land the versioned source on `main`. Use its actual merged SHA, not the
preview branch or a predicted merge SHA. In a second reviewed commit change all
three bootstrap copies and exact pin assertions together. Verify that only the
pin and related tests/docs differ from the pinned source. Freeze the resulting
`main` tip for the RC, Local UI and rehearsal gates, not the earlier source SHA.
For a production pin all of the following must hold:

1. The new revision is reachable from `origin/main` and contains the profile-aware
   `install.sh` and `pyproject.toml` (`minimal` extra, complete `all`).
2. `digest` is the SHA-256 of the exact `codeload.github.com/.../tar.gz/<revision>` bytes,
   computed from a fresh download and cross-checked by a second reviewer.
3. `python -m unittest tests.test_bootstrap_profile_guard tests.test_windows_installer tests.test_full_install`
   passes, and a real run against the new archive shows the profile-aware branch
   (default records `full`, `--minimal`/`-Minimal` records `minimal`).
4. Real Windows PowerShell runs `-Minimal` and the default once (`RUN_WINDOWS_INSTALL=1`);
   offline tests only cover the archive probe and, when PowerShell is installed, the legacy refusals.