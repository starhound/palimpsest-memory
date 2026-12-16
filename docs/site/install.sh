#!/usr/bin/env bash
# Pipe-safe source bootstrap. Keep all side effects inside the function so
# incomplete downloads cannot execute a partial sequence of install commands.
palimpsest_bootstrap() (
    set -euo pipefail
    umask 077
    unset PYTHONPATH PYTHONHOME
    revision=f86bd6d69308a83212785413b18d2f253b4e8b71
    digest=e34bffcecc950032ca75672b1e0194e203081f1e154d097d08a969103e2e3e6c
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
    src="$work/palimpsest-memory-$revision"
    # Profile guard. The reviewed pin may predate the full/minimal install contract.
    # A profile-aware archive declares the explicit empty "minimal" extra and records
    # the profile itself; anything else is legacy and must never be reported as full
    # or silently lose an explicit --minimal / PALIMPSEST_INSTALL_PROFILE=minimal.
    if grep -Eq '^minimal[[:space:]]*=' "$src/pyproject.toml" 2>/dev/null &&
        grep -q palimpsest-install-profile "$src/install.sh" 2>/dev/null; then
        bash "$src/install.sh" "$@"
        exit
    fi
    requested=${PALIMPSEST_INSTALL_PROFILE:-full}
    for arg in "$@"; do
        [[ $arg == --minimal ]] && requested=minimal
    done
    case $requested in
        minimal)
            echo 'Refusing install: the pinned source predates the minimal profile and would ignore your opt-out. Nothing was installed. Use a profile-aware pin or install manually: python -m pip install /path/to/source[minimal]' >&2
            exit 2 ;;
        full) ;;
        *) echo 'PALIMPSEST_INSTALL_PROFILE must be "full" or "minimal".' >&2; exit 2 ;;
    esac
    if [[ ${PALIMPSEST_ACCEPT_LEGACY_SUBSET:-} != 1 ]]; then
        echo 'Refusing install: the pinned source predates the full profile and installs only [mcp,code,audit], not every supported extra. Nothing was installed. To accept that subset, rerun with PALIMPSEST_ACCEPT_LEGACY_SUBSET=1.' >&2
        exit 2
    fi
    echo 'Legacy source: installing the [mcp,code,audit] subset. This is NOT the full profile and no profile marker is recorded.' >&2
    bash "$src/install.sh" "$@"
)
palimpsest_bootstrap "$@"
