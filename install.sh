#!/usr/bin/env bash
set -euo pipefail
umask 077
unset PYTHONPATH PYTHONHOME
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
dest=${PALIMPSEST_INSTALL_DIR:-"$HOME/.local/share/palimpsest/cli"}
if [[ $dest != /* || -e $dest || -L $dest ]]; then
    printf 'Choose a new absolute PALIMPSEST_INSTALL_DIR. For an existing install run: "%s/bin/palimpsest" setup\n' "$dest" >&2
    exit 2
fi
py=${PYTHON:-python3}
"$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else "Python 3.10+ required")'
mkdir -p -- "$(dirname -- "$dest")"
mkdir -- "$dest"
"$py" -m venv "$dest"
"$dest/bin/python" -m pip install --disable-pip-version-check "$root[mcp,code,audit]" >&2
printf 'Return to setup: "%s/bin/palimpsest" setup\n' "$dest" >&2
exec "$dest/bin/palimpsest" setup "$@"