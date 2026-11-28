#!/usr/bin/env bash
# Install the exact UI lock; if cached integrity fails, retry in a fresh cache.
set -euo pipefail
started="$(date +%s%N)"
runner_temp="${RUNNER_TEMP:?RUNNER_TEMP is required}"
cache_dir="${NPM_CONFIG_CACHE:?NPM_CONFIG_CACHE is required}"
expected="$runner_temp/palimpsest-npm-cache"
if [[ "$cache_dir" != "$expected" ]]; then
  printf '%s\n' 'refusing unexpected npm cache path' >&2
  exit 2
fi

cache_hit="miss"
if [[ "${NPM_CACHE_HIT:-}" == 'true' ]]; then cache_hit='hit'; fi
retry='none'
if ! npm ci --ignore-scripts; then
  if [[ -L "$cache_dir" ]]; then
    printf '%s\n' 'refusing symlink npm cache after integrity failure' >&2
    exit 2
  fi
  if [[ -d "$cache_dir" ]]; then rm -rf -- "$cache_dir"; fi
  clean_cache="$(mktemp -d "$runner_temp/palimpsest-npm-cache-fallback.XXXXXX")"
  trap 'rm -rf -- "$clean_cache"' EXIT
  npm ci --ignore-scripts --prefer-online --cache "$clean_cache"
  retry='clean-cache'
fi
elapsed_ms=$(( ($(date +%s%N) - started) / 1000000 ))
printf 'npm_install_ms=%s cache=%s retry=%s\n' "$elapsed_ms" "$cache_hit" "$retry"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  printf '\nUI dependencies: %sms; cache `%s`; retry `%s`.\n' "$elapsed_ms" "$cache_hit" "$retry" >> "$GITHUB_STEP_SUMMARY"
fi
