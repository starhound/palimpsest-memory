#!/usr/bin/env bash
# Download a pinned, official GitHub CLI into a private job-local directory.
# Prints the executable path on success. Returns nonzero so callers can use
# their existing signed-package fallback when bootstrap is unavailable.
set -euo pipefail

version='2.103.3'
arch="$(uname -m)"
case "$arch" in
  x86_64) asset_arch='amd64'; archive_sha='4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d' ;;
  aarch64|arm64) asset_arch='arm64'; archive_sha='ee32df2323c8847f5fac6cb6b4b69ca75828e9329a8f22f677021f7b3306ce63' ;;
  *) printf 'unsupported GitHub CLI bootstrap architecture: %s\n' "$arch" >&2; exit 1 ;;
esac

runner_temp="${RUNNER_TEMP:-}"
[[ -n "$runner_temp" && -d "$runner_temp" && ! -L "$runner_temp" ]] || {
  printf '%s\n' 'RUNNER_TEMP is unavailable or unsafe for job-local GitHub CLI bootstrap.' >&2
  exit 1
}
[[ "$(id -u)" != 0 ]] || { printf '%s\n' 'Refusing root GitHub CLI bootstrap.' >&2; exit 1; }
command -v curl >/dev/null 2>&1 && command -v sha256sum >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1 || {
  printf '%s\n' 'GitHub CLI bootstrap prerequisites are unavailable.' >&2
  exit 1
}

# Digests are GitHub's release-asset SHA-256 values for these exact assets:
# https://api.github.com/repos/cli/cli/releases/tags/v2.103.3
asset="gh_${version}_linux_${asset_arch}.tar.gz"
url="https://github.com/cli/cli/releases/download/v${version}/${asset}"
cache_dir="$runner_temp/palimpsest-gh-cli-cache-v${version}-${asset_arch}"
archive="$cache_dir/$asset"

if [[ -L "$cache_dir" ]]; then
  printf '%s\n' 'GitHub CLI archive cache is unsafe.' >&2
  exit 1
fi
mkdir -p -- "$cache_dir" || exit 1
[[ -d "$cache_dir" && ! -L "$cache_dir" ]] || {
  printf '%s\n' 'GitHub CLI archive cache is unsafe.' >&2
  exit 1
}
chmod 700 "$cache_dir" || exit 1

valid_archive=false
if [[ -f "$archive" && ! -L "$archive" ]]; then
  actual_sha="$(sha256sum -- "$archive" | cut -d ' ' -f 1)"
  [[ "$actual_sha" == "$archive_sha" ]] && valid_archive=true
fi
if [[ "$valid_archive" != true ]]; then
  rm -f -- "$archive"
  tmp_archive="$(mktemp "$cache_dir/.${asset}.download.XXXXXX")"
  trap 'rm -f -- "${tmp_archive:-}"' EXIT
  if ! curl --fail --silent --show-error --location --connect-timeout 10 --max-time 120 \
      --output "$tmp_archive" "$url"; then
    printf '%s\n' 'Pinned GitHub CLI download failed.' >&2
    exit 1
  fi
  chmod 600 "$tmp_archive"
  actual_sha="$(sha256sum -- "$tmp_archive" | cut -d ' ' -f 1)"
  if [[ "$actual_sha" != "$archive_sha" ]]; then
    rm -f -- "$tmp_archive"
    printf '%s\n' 'Pinned GitHub CLI archive checksum mismatch.' >&2
    exit 1
  fi
  mv -- "$tmp_archive" "$archive"
  chmod 600 "$archive"
fi

# The archive is verified before extraction. Extract exactly the one regular
# executable member; never invoke tar's general-purpose extraction on release
# contents, and impose size/path/type checks before writing any bytes.
gh_path="$cache_dir/gh"
if [[ -L "$gh_path" ]]; then
  printf '%s\n' 'GitHub CLI executable cache is unsafe.' >&2
  exit 1
fi
rm -f -- "$gh_path"
python3 - "$archive" "$gh_path" "$version" "$asset_arch" <<'PY'
import pathlib
import sys
import tarfile

archive = pathlib.Path(sys.argv[1])
destination = pathlib.Path(sys.argv[2])
version, arch = sys.argv[3:]
expected = f"gh_{version}_linux_{arch}/bin/gh"
with tarfile.open(archive, "r:gz") as bundle:
    members = bundle.getmembers()
    if len(members) > 512 or sum(max(0, item.size) for item in members) > 64 * 1024 * 1024:
        raise SystemExit("GitHub CLI archive exceeds extraction limits")
    for item in members:
        path = pathlib.PurePosixPath(item.name)
        if path.is_absolute() or ".." in path.parts:
            raise SystemExit("GitHub CLI archive contains an unsafe path")
    matches = [item for item in members if item.name == expected]
    if len(matches) != 1 or not matches[0].isfile() or not (0 < matches[0].size <= 64 * 1024 * 1024):
        raise SystemExit("GitHub CLI archive lacks its expected regular executable")
    source = bundle.extractfile(matches[0])
    if source is None:
        raise SystemExit("GitHub CLI executable could not be read")
    data = source.read(64 * 1024 * 1024 + 1)
    if len(data) != matches[0].size or len(data) > 64 * 1024 * 1024:
        raise SystemExit("GitHub CLI executable has an invalid size")
destination.write_bytes(data)
destination.chmod(0o700)
PY

printf '%s\n' "$gh_path"
