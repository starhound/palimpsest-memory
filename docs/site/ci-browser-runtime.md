# Rootless browser runtime

The Local UI workflow (`.github/workflows/local-ui.yml`) prepares Chromium libraries and fonts in a job-local directory before running UI checks. The intended fast path verifies a bundle built from `main`; an absent, incompatible or unverified bundle falls back to signed Ubuntu packages. See [browser artifact trust](ci-browser-runtime-trust.md) for verification and the current reuse gap.

The producer sets `BROWSER_RUNTIME_FULL_APT_CLOSURE=1` and resolves dependencies
against a fresh empty dpkg status file. Its bundle therefore includes required
libraries even when they are already installed on the producer. Absolute links
from extracted packages become relative links inside the bundle; consumer
validation continues to reject absolute or escaping archive links. The direct
signed-apt fallback keeps its normal selection against the current runner.

The workflow installs the locked UI dependencies with `npm ci --ignore-scripts`, explicitly installs Chromium using the locked Playwright CLI, then runs `node ui/test-browser-runtime-font.cjs` to exercise text rendering. A successful package download is not a browser readiness test. The runtime itself neither elevates runner privileges nor installs system-wide libraries.

## Supported fallback host

The default CI runner is pinned to Ubuntu 24.04, matching the signed Noble
APT sources used by the rootless browser runtime. An optional custom runner
must provide the verified artifact runtime or use the supported Noble fallback.
Unsupported fallback hosts fail before any APT request.

## Reproduce and interpret the checks

```bash
PYTHONPATH=. python -m unittest tests.test_browser_runtime_artifact tests.test_browser_runtime_workflow -v
```

On public base `1466823` with Python 3.14.4, the command reported 32 passes and one skip: the local fontconfig preference test needs fontconfig tools. These are verifier and workflow regressions, not a Chromium run on a hosted runner.

For a hosted receipt, record the producer and consumer run/attempt, source SHAs, runner platform, `source=verified-artifact` or `source=signed-apt-fallback`, the consumer's `browser_runtime_prepare_ms` and the browser/font result. A green fallback is not reuse. To claim a speedup, compare the same preparation phase across repeated matched runs with cache and fallback status recorded; no hosted timing comparison is published here.
