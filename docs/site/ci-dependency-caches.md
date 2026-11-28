# CI dependency caches

The full Python test lanes install a version-pinned, SHA-256-hashed lock tied to
the project and CI requirement manifests. The UI lane uses the existing npm
lock. Cache keys include the platform, runtime version, and lock digest, with
no fallback keys. A failed cached install retries with a clean cache, and the
small dependency-light smoke checks remain separate.

Actions summaries record cache status and install duration so cold and warm
runs can be compared on the CI runners.

The lint job installs only the exact pins in `requirements-lint.txt`, selected
with their existing hashes from the same reviewed lock. It uses a separate
lock-bound lint cache and does not install the engine or optional transports.
The full test jobs keep their complete locked dependencies and checks.
