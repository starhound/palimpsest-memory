#!/usr/bin/env bash
# Pipe-safe source bootstrap. Keep all side effects inside the function so
# incomplete downloads cannot execute a partial sequence of install commands.
palimpsest_bootstrap() (
    set -euo pipefail
    umask 077
    unset PYTHONPATH PYTHONHOME
    revision=ef7ff0587de41447df5b6ae05338836e757ac07b
    digest=fd8ae7a14433aabab484606d9051cfa48d3eeaedc4677d0377b626879c6b2fb5
    py=${PYTHON:-python3}
    "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else "Python 3.10+ required")'
    if [[ $# == 0 ]]; then
        exec </dev/tty || { echo 'Run in a terminal or pass --non-interactive doctor.' >&2; exit 2; }
    else
        exec </dev/null
    fi
    work=$(mktemp -d "${TMPDIR:-/tmp}/palimpsest.XXXXXXXX")
    trap 'rm -rf -- "$work"' EXIT
    curl --proto '=https' --proto-redir '=https' -fsSL --retry 2 --max-time 180 \
        "https://codeload.github.com/starhound/palimpsest-memory/tar.gz/$revision" -o "$work/source.tar.gz"
    "$py" -c 'import hashlib, sys
with open(sys.argv[1], "rb") as f:
    if hashlib.sha256(f.read()).hexdigest() != sys.argv[2]:
        sys.exit("Palimpsest source checksum mismatch; refusing installation")' "$work/source.tar.gz" "$digest"
    tar -xzf "$work/source.tar.gz" -C "$work"
    bash "$work/palimpsest-memory-$revision/install.sh" "$@"
)
palimpsest_bootstrap "$@"
