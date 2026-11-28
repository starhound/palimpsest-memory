# Rootless browser runtime

The Local UI workflow can reuse an attested browser library and font bundle
built from `main`. It verifies producer identity, attestation, runtime
compatibility and archived content before extraction. Private staging or an
absent, outdated, or invalid artifact uses signed Ubuntu packages instead.
See [browser artifact trust](ci-browser-runtime-trust.md).

The producer sets `BROWSER_RUNTIME_FULL_APT_CLOSURE=1` and resolves dependencies
against a fresh empty dpkg status file. Its bundle therefore includes required
libraries even when they are already installed on the producer. Absolute links
from extracted packages become relative links inside the bundle; consumer
validation continues to reject absolute or escaping archive links. The direct
signed-apt fallback keeps its normal selection against the current runner.

The workflow includes a real Chromium text-render check and records producer
and consumer preparation timings in Actions summaries. Use the producer and
consumer run links in release notes to inspect actual artifact reuse. A green
fallback run alone does not establish reuse or a preparation-time improvement.
The artifact does not change runner privileges or install libraries system-wide.

## Supported fallback host

The default CI runner is pinned to Ubuntu 24.04, matching the signed Noble
APT sources used by the rootless browser runtime. An optional custom runner
must provide the verified artifact runtime or use the supported Noble fallback.
Unsupported fallback hosts fail before any APT request.
