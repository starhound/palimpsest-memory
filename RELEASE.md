# Tagged release gates

GitHub Actions runs the full release gate only for version tags. The tag-only workflow is `.github/workflows/release-gates.yml`. Separate pull-request workflows run the suite on Python 3.14, deterministic evaluation, the static release contract and the advanced-base admission gate; they can also be dispatched manually and never deploy a service or replace release image validation:

- `.github/workflows/pull-request.yml` — the full suite on Python 3.14 (complete discovery, evaluation/replay suites, deterministic evaluation, the static release contract, and the final advanced-base admission gate).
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

An authorized version-tag push starts the tagged workflow; it is not itself
authorization to publish a GitHub Release or change repository visibility. The
workflow checks the tagged revision, runs the full venv test suite,
deterministic evaluation, self-index revision verification, Compose
config/image validation, whitespace checks, and static release-contract checks.

## Release assets

The release plan is to stage the following files in private GitHub Actions for
the exact candidate revision, then attach the verified files to its versioned
GitHub Release only when publication is authorized:

| Asset | Use |
| --- | --- |
| Python wheel (`.whl`) | Install into a Python 3.10+ virtual environment with `python -m pip install ./FILENAME.whl`. |
| Python source distribution (`.tar.gz`) | Install from the downloaded source distribution with `python -m pip install ./FILENAME.tar.gz`. |
| Compressed Linux `amd64` Docker image archive (`palimpsest-memory-linux-amd64.tar.gz`) | Run `docker load --input ./palimpsest-memory-linux-amd64.tar.gz`; use the image tag reported by `docker load`. |
| `SHA256SUMS` | In the directory containing the downloaded assets and manifest, run `sha256sum -c SHA256SUMS` before installing or loading anything. |

Replace `FILENAME` with the exact downloaded asset name. This plan does not
publish Palimpsest to PyPI or push an image to a container registry. Private
Actions artifacts are staging outputs, not public downloads. If release assets
are not available, use the [source quickstart](README.md#quickstart).

The checksum manifest checks file integrity; it is not native provenance
attestation. Public publication and native attestation are deferred. The CI
browser bundle and its signed-package fallback are separate from the wheel,
source distribution, and Docker image.
