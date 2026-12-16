#!/usr/bin/env bash
# Managed install into a dedicated venv (never the Hermes or any other shared environment).
# Default profile is "full": every supported extra (palimpsest-memory[all]).
# Opt out explicitly with --minimal or PALIMPSEST_INSTALL_PROFILE=minimal (base package only);
# the choice is recorded in <venv>/palimpsest-install-profile and honored by later upgrades.
set -euo pipefail
umask 077
unset PYTHONPATH PYTHONHOME
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
dest=${PALIMPSEST_INSTALL_DIR:-"$HOME/.local/share/palimpsest/cli"}
profile=${PALIMPSEST_INSTALL_PROFILE:-full}
args=()
for arg in "$@"; do
    if [[ $arg == --minimal ]]; then profile=minimal; else args+=("$arg"); fi
done
case $profile in
    full|minimal) ;;
    *) printf 'PALIMPSEST_INSTALL_PROFILE must be "full" or "minimal", not "%s".\n' "$profile" >&2; exit 2 ;;
esac
if [[ $dest != /* || -e $dest || -L $dest ]]; then
    printf 'Choose a new absolute PALIMPSEST_INSTALL_DIR. For an existing install run: "%s/bin/palimpsest" setup\n' "$dest" >&2
    exit 2
fi
py=${PYTHON:-python3}
"$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else "Python 3.10+ required")'
mkdir -p -- "$(dirname -- "$dest")"
mkdir -- "$dest"
finished=0
trap '[[ $finished == 1 ]] || rm -rf -- "$dest"' EXIT
"$py" -m venv "$dest"
# Native dependencies must arrive as prebuilt wheels: no silent compiler fallback.
only_binary=cryptography,pymongo,numpy,onnxruntime,tokenizers,tree-sitter,tree-sitter-javascript,tree-sitter-typescript,tree-sitter-go,tree-sitter-rust,tree-sitter-java
if [[ $profile == full ]]; then
    command=(-m pip install --disable-pip-version-check "--only-binary=$only_binary" "$root[all]")
else
    command=(-m pip install --disable-pip-version-check "$root[minimal]")
fi
if ! "$dest/bin/python" "${command[@]}" >&2; then
    printf 'Install failed and %s was removed; nothing else was changed.\n' "$dest" >&2
    if [[ $profile == full ]]; then
        printf 'A dependency may have no prebuilt wheel for this platform, or the package index is unreachable.\n' >&2
        printf 'Full install command: python -m pip install --only-binary=%s "%s[all]"\n' "$only_binary" "$root" >&2
        printf 'To install the base package only, rerun with --minimal.\n' >&2
    fi
    exit 1
fi
printf '%s\n' "$profile" > "$dest/palimpsest-install-profile"
finished=1
printf 'Install profile: %s. Return to setup: "%s/bin/palimpsest" setup\n' "$profile" "$dest" >&2
exec "$dest/bin/palimpsest" setup ${args[@]+"${args[@]}"}
