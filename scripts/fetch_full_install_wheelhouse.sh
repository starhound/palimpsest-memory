#!/usr/bin/env bash
# Explicit fixture step for tests/test_full_managed_install.py: download binary wheels for
# `.[all]` plus the build backend into a directory (about 66 MB on CPython 3.14 / linux x86_64).
# Usage: scripts/fetch_full_install_wheelhouse.sh <empty-or-new-dir>
# The test then runs install.sh fully offline (PIP_NO_INDEX=1, PIP_FIND_LINKS=<dir>).
set -euo pipefail
dest=${1:?usage: fetch_full_install_wheelhouse.sh <wheelhouse-dir>}
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
py=${PYTHON:-python3}
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
git -C "$root" archive HEAD | tar -x -C "$tmp"
mkdir -p -- "$dest"
"$py" -m venv "$tmp/boot"
"$tmp/boot/bin/python" -m pip download --disable-pip-version-check --only-binary=:all: \
    -d "$dest" "setuptools>=68" wheel "$tmp[all]"
