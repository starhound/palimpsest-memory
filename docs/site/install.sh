#!/usr/bin/env bash
# Pipe-safe source bootstrap. Keep all side effects inside the function so
# incomplete downloads cannot execute a partial sequence of install commands.
palimpsest_bootstrap() (
    set -euo pipefail
    umask 077
    unset PYTHONPATH PYTHONHOME
    revision=f1d24f62503c12cde576289832e7903a936ad6c4
    digest=8b8c0f557b3bb2cebceac465b22f23cc7a1b0bf34dd22ef9ad224046c5283b16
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
