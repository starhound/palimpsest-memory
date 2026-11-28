# CI dependency caches

The cache is a download optimization, not a trust source. `scripts/install_ci_dependencies.py` checks `requirements-ci.lock` against its inputs, installs with `--require-hashes` and retries once with `--no-cache-dir` if the locked install fails. The subsequent project build uses the checkout, `--no-deps --no-build-isolation --no-index`, and the locked build backend. Run the installer in an isolated environment; point any cache option only at a job-owned disposable directory because the retry can remove it.

The PR core and engine-smoke workflows declare distinct Python 3.14, lock-digest cache keys with no restore prefixes. Do not assume a separate platform component in those declared keys or a restore step in every job. The standalone lint workflow selects review-pinned linter entries and hashes from the same lock and does not install the engine. Its script receives a cache-status label; the workflow does not declare a separate cache restore. Dependency-light installation checks are separate from the full dependency set.

The public Local UI job runs `npm ci --ignore-scripts` directly against `ui/package-lock.json`. `scripts/install_ci_npm.sh` has a tested job-local clean-cache retry, but that job does not invoke the helper or restore a dedicated npm cache. Do not report that helper's timing as observed UI workflow performance.

## Verify and report

```bash
python scripts/check_ci_dependency_lock.py
PYTHONPATH=. python -m unittest tests.test_ci_dependency_lock tests.test_ci_npm_cache -v
```

The Python installer logs `dependency_install_seconds`, `cache` and `path`, and writes an Actions summary when available. `cache=hit` identifies the reported restore state, not proof that every package came from cache. Compare repeated runs of the same job with matching revisions, runner platform, Python/Node versions and lock digests. Separate verified restores, misses, retry paths and failures. No cold/warm improvement is asserted here.
