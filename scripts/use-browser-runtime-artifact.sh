#!/usr/bin/env bash
# Use only a verified main artifact; any absent/old/untrusted artifact falls back to signed apt.
set -euo pipefail
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cache_root="$(mktemp -d "${RUNNER_TEMP:?}/palimpsest-browser-artifact.XXXXXX")"
trap 'rm -rf -- "$cache_root"' EXIT
archive="$cache_root/browser-runtime.tar.gz"
destination="${BROWSER_RUNTIME_ROOT:-${RUNNER_TEMP}/palimpsest-browser-libs}"
started_ms="$(date +%s%N)"
use_artifact=false
gh_bin=''
trust_mode="$(python "$repo_root/scripts/browser_runtime_artifact.py" trust-mode \
  --trust-config "$repo_root/scripts/browser-runtime-trust.json" 2>/dev/null || true)"
trust_mode="$(python -c 'import json,sys; print(json.load(sys.stdin).get("mode", ""))' <<<"$trust_mode" 2>/dev/null || true)"
if command -v gh >/dev/null 2>&1 && command -v sort >/dev/null 2>&1; then
  installed_gh="$(command -v gh)"
  gh_version="$("$installed_gh" version 2>/dev/null | sed -n '1s/^gh version \([0-9.]*\).*/\1/p' || true)"
  if [[ -n "$gh_version" ]] && [[ "$(printf '%s\n' 2.102.0 "$gh_version" | sort -V | head -n1)" == 2.102.0 ]]; then
    gh_bin="$installed_gh"
  fi
fi
if [[ -z "$gh_bin" ]] && command -v sort >/dev/null 2>&1; then
  if gh_bin="$(bash "$repo_root/scripts/bootstrap-github-cli.sh" 2>/dev/null)"; then
    gh_version="$("$gh_bin" version 2>/dev/null | sed -n '1s/^gh version \([0-9.]*\).*/\1/p' || true)"
    if [[ -z "$gh_version" ]] || [[ "$(printf '%s\n' 2.102.0 "$gh_version" | sort -V | head -n1)" != 2.102.0 ]]; then
      gh_bin=''
    fi
  fi
fi
if [[ -n "$gh_bin" ]] && command -v sort >/dev/null 2>&1; then
    if run_id="$("$gh_bin" run list --repo "$GITHUB_REPOSITORY" --workflow browser-runtime.yml --branch main --status success --limit 1 --json databaseId --jq '.[0].databaseId // empty' 2>/dev/null)" && [[ "$run_id" =~ ^[0-9]+$ ]]; then
      run_metadata="$cache_root/run-metadata.json"
      if "$gh_bin" api "repos/$GITHUB_REPOSITORY/actions/runs/$run_id" > "$run_metadata" 2>/dev/null && \
        trusted_run="$(python "$repo_root/scripts/browser_runtime_artifact.py" verify-run \
          --run-metadata "$run_metadata" --repository "$GITHUB_REPOSITORY" --run-id "$run_id" 2>/dev/null)"; then
        producer_commit="$(python -c 'import json,sys; print(json.load(sys.stdin)["head_sha"])' <<<"$trusted_run")"
        if "$gh_bin" run download "$run_id" --repo "$GITHUB_REPOSITORY" --name browser-runtime --dir "$cache_root" >/dev/null 2>&1 && [[ -f "$archive" ]]; then
          if [[ "$trust_mode" == native ]]; then
            if "$gh_bin" attestation verify "$archive" --repo "$GITHUB_REPOSITORY" \
              --signer-workflow "$GITHUB_REPOSITORY/.github/workflows/browser-runtime.yml" \
              --source-ref refs/heads/main --source-digest "$producer_commit" >/dev/null 2>&1 && \
              python "$repo_root/scripts/browser_runtime_artifact.py" verify \
                --archive "$archive" --producer-commit "$producer_commit" >/dev/null 2>&1; then
              use_artifact=true
            fi
          elif [[ "$trust_mode" == operator-key ]] && \
            python "$repo_root/scripts/browser_runtime_artifact.py" verify-signature \
              --archive "$archive" --envelope "$archive.envelope.json" --signature "$archive.sig" \
              --run-metadata "$run_metadata" --repository "$GITHUB_REPOSITORY" --run-id "$run_id" \
              --trust-config "$repo_root/scripts/browser-runtime-trust.json" >/dev/null 2>&1; then
            use_artifact=true
          fi
        fi
      fi
    fi
fi
unset GH_TOKEN
if [[ "$use_artifact" == true ]]; then
  python "$repo_root/scripts/browser_runtime_artifact.py" install \
    --archive "$archive" --destination "$destination" --github-env "${GITHUB_ENV:?}"
  printf '%s\n' 'Verified rootless browser artifact installed.'
  runtime_source='verified-artifact'
else
  printf '%s\n' 'Verified browser artifact unavailable; preparing rootless runtime from signed apt metadata.'
  bash "$repo_root/scripts/prepare-browser-libs.sh"
  runtime_source='signed-apt-fallback'
fi
elapsed_ms=$(( ($(date +%s%N) - started_ms) / 1000000 ))
printf 'browser_runtime_prepare_ms=%s source=%s\n' "$elapsed_ms" "$runtime_source"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  printf '\nBrowser runtime preparation: %sms via `%s`.\n' "$elapsed_ms" "$runtime_source" >> "$GITHUB_STEP_SUMMARY"
fi
