#!/usr/bin/env bash
# The arguments are a hash-locked Python executable, a disposable Hermes checkout,
# and the checksum-verified, extracted Linux OpenSearch 3.9.0 distribution.
set -euo pipefail
if [[ $# != 3 ]]; then
    echo "usage: bash $0 PYTHON HERMES_SOURCE OPENSEARCH_HOME" >&2
    exit 2
fi
# Preserve the virtualenv's bin path even when its interpreter is a symlink.
python="$(realpath -- "$(dirname -- "$1")")/$(basename -- "$1")"
source=$(realpath -- "$2")
opensearch=$(realpath -- "$3")
cd -- "$(dirname -- "$0")/.."
root=$PWD
runtime=$(mktemp -d "${TMPDIR:-/tmp}/palimpsest-hermes-native.XXXXXX")
node_pid=
cleanup() {
    if [[ -n $node_pid ]]; then
        kill "$node_pid" 2>/dev/null || true
        wait "$node_pid" || true
    fi
    rm -rf -- "$runtime"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir -m 700 "$runtime/home" "$runtime/tmp"
isolated=(env -i PATH=/usr/bin:/bin HOME="$runtime/home" HERMES_HOME="$runtime/home"
          TMPDIR="$runtime/tmp" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null)

# Run the shipped preparation command from the installed wheel, not a fixture
# or an ad hoc git apply. Rechecking verifies the exact base-plus-overlay tree.
(
    cd -- "$runtime"
    "${isolated[@]}" "$python" -I -B -m palimpsest prepare-hermes --source "$source"
    "${isolated[@]}" "$python" -I -B -m palimpsest prepare-hermes --source "$source" --check
)

http_port=19274
transport_port=19375
cluster=palimpsest-hermes-capture-contract-test
# Refuse to proceed if another service already owns either loopback port.
"${isolated[@]}" "$python" -I -B - "$http_port" "$transport_port" <<'PY'
import socket
import sys

for port in map(int, sys.argv[1:]):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', port))
PY
"${isolated[@]}" OPENSEARCH_TMPDIR="$runtime/tmp" OPENSEARCH_JAVA_OPTS='-Xms512m -Xmx512m' \
    "$opensearch/bin/opensearch" \
    -Ecluster.name="$cluster" -Enode.name=hermes-capture-contract-node \
    -Enetwork.host=127.0.0.1 -Ehttp.port="$http_port" -Etransport.port="$transport_port" \
    -Ediscovery.type=single-node -Eplugins.security.disabled=true \
    -Epath.data="$runtime/data" -Epath.logs="$runtime/logs" > "$runtime/startup.log" 2>&1 &
node_pid=$!
ready="http://127.0.0.1:$http_port/"
for attempt in {1..60}; do
    if ! kill -0 "$node_pid" 2>/dev/null; then break; fi
    if "${isolated[@]}" curl -q --fail --silent --max-time 2 "$ready" > /dev/null; then break; fi
    sleep 2
done
if ! kill -0 "$node_pid" 2>/dev/null ||
   ! "${isolated[@]}" curl -q --fail --silent --show-error --max-time 2 "$ready" > /dev/null; then
    tail -n 80 "$runtime/startup.log" >&2
    exit 1
fi

# These modules are optional in generic discovery. In this isolated job all
# must execute: a missing dependency, import error, empty suite, or skip fails CI.
"${isolated[@]}" PALIMPSEST_HERMES_SOURCE="$source" PALIMPSEST_CAPTURE_HERMES_SOURCE="$source" \
    PALIMPSEST_TEST_HERMES_OPENSEARCH_PORT="$http_port" "$python" -I -B - "$root" <<'PY'
import sys
import unittest

# The acceptance tests are in the checkout; capture's subprocess does not
# inherit this path and loads the plugin solely from its synthetic profile.
sys.path.insert(0, sys.argv[1])
for name in ('tests.test_hermes_authority_provider', 'tests.test_hermes_turn_capture_runtime',
             'tests.test_hermes_managed_browse', 'tests.test_hermes_reasoned_recall',
             'tests.test_cognition_surfaces.HermesCognitionDiscovery'):
    suite = unittest.defaultTestLoader.loadTestsFromName(name)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or result.skipped or not result.testsRun:
        raise SystemExit(f'{name}: required tests failed, skipped, or did not run')
PY
