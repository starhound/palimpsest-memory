#!/usr/bin/env bash
# Rootless Chromium libraries from signed Ubuntu apt metadata.
set -euo pipefail
. /etc/os-release
case "${ID:-}:${VERSION_CODENAME:-}" in
  ubuntu:noble)
    apt_suite=noble
    ;;
  *)
    printf 'Rootless browser fallback does not support Ubuntu release %s (%s).\n' \
      "${VERSION_CODENAME:-unknown}" "${ID:-unknown}" >&2
    exit 1
    ;;
esac
test "$(id -u)" != 0
root="${BROWSER_RUNTIME_ROOT:-${RUNNER_TEMP:?}/palimpsest-browser-libs}"
full_closure="${BROWSER_RUNTIME_FULL_APT_CLOSURE:-0}"
case "$full_closure" in
  ""|0) full_closure=0 ;;
  1) ;;
  *) printf '%s\n' 'BROWSER_RUNTIME_FULL_APT_CLOSURE must be 0 or 1.' >&2; exit 2 ;;
esac
mkdir -p "$root/lists/partial" "$root/archives/partial" "$root/etc" "$root/libroot"
printf '%s\n' "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu ${apt_suite} main universe" "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu ${apt_suite}-updates main universe" "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://security.ubuntu.com/ubuntu ${apt_suite}-security main universe" > "$root/etc/sources.list"
opts=(-o "Dir::Etc::sourcelist=$root/etc/sources.list" -o 'Dir::Etc::sourceparts=-' -o "Dir::State::lists=$root/lists" -o "Dir::Cache::archives=$root/archives" -o 'Debug::NoLocking=1' -o 'APT::Sandbox::User=runner' -o 'Acquire::Retries=1' -o 'Acquire::https::Timeout=30')
if [[ "$full_closure" == 1 ]]; then
  status_file="$(mktemp "$root/etc/dpkg-status-empty.XXXXXX")"
  chmod 600 "$status_file"
  trap 'rm -f -- "$status_file"' EXIT
  opts+=(-o "Dir::State::status=$status_file")
fi
apt-get "${opts[@]}" update -qq
mapfile -t packages < <(awk 'NF && $1 !~ /^#/ {print $1}' scripts/browser-runtime-packages.txt)
test "${#packages[@]}" -gt 0
apt-get "${opts[@]}" --download-only --reinstall --no-install-recommends -y install "${packages[@]}"
for deb in "$root"/archives/*.deb; do dpkg-deb --extract "$deb" "$root/libroot"; done
libs="$root/libroot/usr/lib/x86_64-linux-gnu:$root/libroot/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
printf 'LD_LIBRARY_PATH=%s\n' "$libs" >> "${GITHUB_ENV:?}"
cat > "$root/fonts.conf" <<EOF
<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig><include ignore_missing="yes">/etc/fonts/fonts.conf</include><reset-dirs/><dir>$root/libroot/usr/share/fonts</dir><cachedir>$root/font-cache</cachedir></fontconfig>
EOF
printf 'FONTCONFIG_FILE=%s\n' "$root/fonts.conf" >> "$GITHUB_ENV"

printf 'Rootless browser libraries extracted; no system packages installed.\n'
