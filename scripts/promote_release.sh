#!/usr/bin/env bash
# Verify in a read-only job; promote only in the environment-approved job.
set -euo pipefail
shopt -s inherit_errexit
fail() { printf 'Release promotion: %s\n' "$*" >&2; exit 1; }
verify() { python3 scripts/verify_release_promotion.py "$@"; }
mode=${1:-}
: "${GH_TOKEN:?}" "${RELEASE_RUN_ID:?}" "${BROWSER_RUN_ID:?}" "${VERSION:?}" \
  "${GITHUB_SHA:?}" "${GITHUB_REPOSITORY:?}" "${GITHUB_REPOSITORY_ID:?}" "${RUNNER_TEMP:?}"
[[ "$mode" == verify || "$mode" == publish ]] || fail 'expected verify or publish'
[[ "${GITHUB_EVENT_NAME:-}" == workflow_dispatch ]] || fail 'expected manual dispatch'
recovery=false
case "${GITHUB_REF:-}" in
  refs/heads/main) ;;
  refs/heads/release/ghcr-v0.14.8) recovery=true ;;
  *) fail 'dispatch from an authorized release ref' ;;
esac
[[ "$VERSION" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || fail 'expected a stable version'
[[ "$GITHUB_SHA" =~ ^[a-f0-9]{40}$ && "$RELEASE_RUN_ID" =~ ^[1-9][0-9]*$ && "$BROWSER_RUN_ID" =~ ^[1-9][0-9]*$ ]] || fail 'invalid SHA or run ID'
[[ "$VERSION" == "$(python3 -c 'import pathlib,tomllib; print(tomllib.loads(pathlib.Path("pyproject.toml").read_text())["project"]["version"])')" ]] || fail 'version differs from pyproject.toml'
[[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]] || fail 'checkout is not the dispatched commit'
if [[ "$recovery" == true ]]; then
  [[ "$VERSION" == 0.14.8 ]] || fail 'recovery is restricted to v0.14.8'
  # The release tag does not move when the orchestration is repaired.
  GITHUB_SHA=14668237d17816b075e2706474c03493dffbe968
fi

repo=$GITHUB_REPOSITORY
api="repos/$repo"
tag="v$VERSION"
work=$(mktemp -d "$RUNNER_TEMP/promotion.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/assets"

check_public_target() {
  local refs
  [[ "$repo" == starhound/palimpsest-memory ]] || fail 'refusing publication outside the canonical repository'
  gh api "$api" > "$work/repository.json"
  jq -e --arg id "$GITHUB_REPOSITORY_ID" --arg repo "$repo" \
    '(.id|tostring) == $id and .full_name == $repo and .private == false and .default_branch == "main"' \
    "$work/repository.json" >/dev/null || fail 'canonical repository is not public with main as default'
  # Query literal refs, not a revision shorthand that could resolve a same-named branch.
  refs=$(git ls-remote "https://github.com/$repo.git" refs/heads/main "refs/tags/$tag" "refs/tags/$tag^{}")
  [[ "$(awk '$2 == "refs/heads/main" {print $1}' <<< "$refs")" == "$GITHUB_SHA" ]] || fail 'main has advanced; dispatch the new audited revision'
  [[ "$(awk -v ref="refs/tags/$tag" '$2 == ref {tag=$1} $2 == ref "^{}" {peeled=$1} END {print (peeled ? peeled : tag)}' <<< "$refs")" == "$GITHUB_SHA" ]] \
    || fail 'the existing stable tag must resolve to the verified SHA'
}

check_environment() {
  local env_id url
  if [[ "$recovery" == true ]]; then
    # The maintainer verifies the branch-only recovery environment and its
    # required reviewer via authenticated API before dispatch. The runner's
    # anonymous settings GET is unreliable; validate the actual approval instead.
    if [[ "$mode" == publish ]]; then
      gh api "$api/actions/runs/${GITHUB_RUN_ID:?}/approvals" > "$work/approvals.json"
      python3 - "$work/approvals.json" <<'PY'
import json, sys
with open(sys.argv[1]) as stream:
    reviews = json.load(stream)
if not any(review.get('state') == 'approved' and review.get('user', {}).get('id') == 14285597
           and any(env.get('id') == 28871073525 and env.get('name') == 'release-v0-14-8'
                   for env in review.get('environments', ())) for review in reviews):
    raise SystemExit('Missing explicit maintainer approval for the recovery environment')
PY
    fi
    return
  fi
  # These public read endpoints do not need a settings/admin token. Check before
  # the protected job references the environment (which GitHub can auto-create).
  url="https://api.github.com/$api/environments/public-release"
  curl -fsS "$url" > "$work/env.json" || fail 'configure the public-release environment before dispatch'
  curl -fsS "$url/deployment-branch-policies?per_page=100" > "$work/branches.json"
  jq -e '.total_count == 1' "$work/branches.json" >/dev/null || fail 'public-release must allow only main'
  env_id=$(verify environment "$work/env.json" "$work/branches.json")
  if [[ "$mode" == publish ]]; then
    gh api "$api/actions/runs/${GITHUB_RUN_ID:?}/approvals" > "$work/approvals.json"
    verify approval "$work/approvals.json" "$env_id"
  fi
}

# Publication retries recheck run metadata, required steps and the environment.
if [[ "${PUBLISH_REQUESTED:-false}" == true ]]; then
  check_public_target
  check_environment
elif [[ "$mode" == publish ]]; then
  fail 'publication was not requested'
fi

check_run() {
  local workflow=$1 run_id=$2 job=$3 wf_id attempt result
  wf_id=$(gh api "$api/actions/workflows/$workflow" --jq .id)
  gh api "$api/actions/runs/$run_id" > "$work/run.json"
  if [[ "$job" == release ]]; then
    result=$(verify run "$work/run.json" "$run_id" "$GITHUB_REPOSITORY_ID" "$wf_id" "$GITHUB_SHA" "$VERSION")
    attempt=${result##*-}
  else
    result=$(verify browser "$work/run.json" "$run_id" "$GITHUB_REPOSITORY_ID" "$wf_id" "$GITHUB_SHA")
    attempt=$result
  fi
  gh api --paginate "$api/actions/runs/$run_id/attempts/$attempt/jobs?per_page=100" --jq '.jobs[]' \
    | jq -s '.' > "$work/jobs.json"
  verify job "$work/jobs.json" "$job" "$run_id" "$attempt" "$GITHUB_SHA"
  printf '%s\n' "$result"
}

artifact=$(check_run release-gates.yml "$RELEASE_RUN_ID" release)
browser_attempt=$(check_run local-ui.yml "$BROWSER_RUN_ID" browser)
# A rerun cannot silently substitute its artifact after approval. Bind its ID,
# browser attempt, and the exact previously verified checksums to the verify job.
gh api --paginate "$api/actions/runs/$RELEASE_RUN_ID/artifacts?per_page=100" --jq '.artifacts[]' \
  | jq -se --arg name "$artifact" '[.[] | select(.name == $name)] | select(length == 1) | .[0] | select(.expired == false) | .id' \
  > "$work/artifact-id"
artifact_id=$(<"$work/artifact-id")
[[ "$artifact_id" =~ ^[1-9][0-9]*$ ]]
gh run download "$RELEASE_RUN_ID" -R "$repo" --name "$artifact" --dir "$work/assets"
verify files "$work/assets" "$VERSION"
bundle_hash=$(sha256sum "$work/assets/SHA256SUMS")
bundle="$artifact_id:$browser_attempt:${bundle_hash%% *}"
if [[ "$mode" == verify ]]; then
  printf 'bundle=%s\n' "$bundle" >> "${GITHUB_OUTPUT:?}"
  exit 0
fi
[[ "$bundle" == "${APPROVED_BUNDLE:?}" ]] || fail 'checks or bundle changed after verification; dispatch again'

# Inspect any existing release before mutating the registry. Never adopt a draft
# for another revision or overwrite an existing release or release asset.
read_release() {
  gh api --paginate "$api/releases?per_page=100" --jq '.[]' | jq -s '.' > "$work/releases.json"
  verify release "$work/releases.json" "$VERSION" "$GITHUB_SHA"
}
read_assets() {
  gh api --paginate "$api/releases/$release_id/assets?per_page=100" --jq '.[]' | jq -s '.' > "$work/attached.json"
  verify assets "$work/attached.json" "$VERSION" "$1"
}
compare_asset() {
  # Stream each asset to disk, including private draft assets, then compare bytes.
  gh api "$api/releases/assets/$2" -H 'Accept: application/octet-stream' > "$work/asset"
  cmp -- "$work/assets/$1" "$work/asset" || fail "existing asset $1 does not match the verified bundle"
  rm -- "$work/asset"
}
release=$(read_release)
release_id=$(jq -r '.id // empty' <<< "$release")
assets=("$work/assets/"*)
if [[ -n "$release_id" ]]; then
  attached=$(read_assets "$(jq -r .draft <<< "$release")")
  for path in "${assets[@]}"; do
    name=${path##*/}
    id=$(jq -r --arg name "$name" '.[$name] // empty' <<< "$attached")
    if [[ -n "$id" ]]; then compare_asset "$name" "$id"; fi
  done
fi

image="palimpsest-memory:$VERSION"
remote="ghcr.io/$repo:$VERSION"
remote_repo="ghcr.io/$repo"
export DOCKER_CONFIG="$work/registry"
mkdir -m 700 "$DOCKER_CONFIG" "$work/anonymous"
docker image load --input "$work/assets/palimpsest-memory-linux-amd64.tar.gz"
[[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" == linux/amd64 ]]
[[ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" == "$GITHUB_SHA" ]]
[[ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$image")" == "$VERSION" ]]
[[ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.source"}}' "$image")" == "https://github.com/$repo" ]]
local_id=$(docker image inspect --format '{{.Id}}' "$image")
[[ "$local_id" =~ ^sha256:[a-f0-9]{64}$ ]]

registry_token() {
  local scope=$1; shift
  curl -fsS "$@" --get --data-urlencode 'service=ghcr.io' \
    --data-urlencode "scope=repository:$repo:$scope" https://ghcr.io/token | jq -er '.token | strings | select(length > 0)'
}
get_manifest() {
  curl -sS --output "$work/manifest.json" --write-out '%{http_code}' \
    -H "Authorization: Bearer $1" \
    -H 'Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json' \
    "https://ghcr.io/v2/$repo/manifests/$VERSION"
}
manifest_digest() {
  local hash
  jq -e --arg id "$local_id" '.schemaVersion == 2 and .config.digest == $id and (.layers | type == "array")' \
    "$work/manifest.json" >/dev/null || fail 'registry version points to a different image; will not overwrite it'
  hash=$(sha256sum "$work/manifest.json")
  printf 'sha256:%s\n' "${hash%% *}"
}

# A pull-only query can be denied before the first package push. Use a token
# with the same pull,push scope as Docker's push, and distinguish absence from
# authorization/transport failures. Never write over an existing version tag.
registry_auth=$(registry_token pull,push --user "${GITHUB_ACTOR:?}:$GH_TOKEN")
status=$(get_manifest "$registry_auth")
if [[ "$status" == 404 ]] && jq -e 'any(.errors[]; .code == "MANIFEST_UNKNOWN" or .code == "NAME_UNKNOWN")' \
    "$work/manifest.json" >/dev/null; then
  [[ "$(jq -r '.draft // false' <<< "$release")" == true || -z "$release_id" ]] || fail 'a published release lost its image; refusing to change it'
  check_public_target
  check_environment
  printf '%s\n' "$GH_TOKEN" | docker login ghcr.io --username "$GITHUB_ACTOR" --password-stdin
  docker image tag "$image" "$remote"
  docker image push "$remote"
  status=$(get_manifest "$registry_auth")
fi
[[ "$status" == 200 ]] || fail "cannot establish authenticated registry version state (HTTP $status); refusing to overwrite"
expected_digest=$(manifest_digest)
if ! public_auth=$(registry_token pull) || [[ "$(get_manifest "$public_auth")" != 200 ]]; then
  fail 'registry version is not anonymously readable; make the linked GHCR package Public and redispatch'
fi
[[ "$(manifest_digest)" == "$expected_digest" ]] || fail 'anonymous registry manifest differs from the verified image'
DOCKER_CONFIG="$work/anonymous" docker image pull --platform linux/amd64 "$remote_repo@$expected_digest"
[[ "$(docker image inspect --format '{{.Id}}' "$remote_repo@$expected_digest")" == "$local_id" ]]

check_public_target
check_environment
if [[ -z "$release_id" ]]; then
  cat > "$work/notes.md" <<EOF
Palimpsest Memory $VERSION provides evidence-first memory for AI agents, with local SQLite and an experimental OpenSearch authority mode.

- Python: download the wheel or source distribution below and install it in a virtual environment.
- Docker (Linux amd64): pull \`$remote\` or load the downloadable image archive.
- Verify downloaded files with \`sha256sum -c SHA256SUMS\`.

See the README at this tag for the source quickstart and backend configuration.

<!-- palimpsest-promotion:$GITHUB_SHA -->
EOF
  gh release create "$tag" -R "$repo" --verify-tag --draft --prerelease=false --target "$GITHUB_SHA" \
    --title "Palimpsest Memory $VERSION" --notes-file "$work/notes.md"
  release=$(read_release)
  release_id=$(jq -er '.id' <<< "$release")
fi
if [[ "$(jq -r .draft <<< "$release")" == true ]]; then
  attached=$(read_assets true)
  for path in "${assets[@]}"; do
    name=${path##*/}
    if ! jq -e --arg name "$name" 'has($name)' <<< "$attached" >/dev/null; then
      # GitHub rejects duplicate asset names; do not delete or replace any asset.
      gh api --silent --method POST -H 'Content-Type: application/octet-stream' \
        -H "Content-Length: $(stat -c %s -- "$path")" \
        "https://uploads.github.com/$api/releases/$release_id/assets?name=$name" --input "$path"
    fi
  done
  attached=$(read_assets false)
  for path in "${assets[@]}"; do
    name=${path##*/}
    id=$(jq -er --arg name "$name" '.[$name]' <<< "$attached")
    compare_asset "$name" "$id"
  done
  check_public_target
  check_environment
  [[ "$(get_manifest "$public_auth")" == 200 && "$(manifest_digest)" == "$expected_digest" ]] || fail 'registry tag changed during promotion'
  current=$(read_release)
  jq -e --argjson id "$release_id" '.id == $id and .draft == true' <<< "$current" >/dev/null || fail 'release draft changed during promotion'
  # Edit the exact verified draft ID; do not use a tag lookup for the write.
  gh api --silent --method PATCH "$api/releases/$release_id" -F draft=false -f make_latest=true
fi
if [[ "$recovery" == true ]]; then
  gh api "$api/releases/tags/$tag" > "$work/public.json"
else
  curl -fsS "https://api.github.com/$api/releases/tags/$tag" > "$work/public.json"
fi
jq -e --argjson id "$release_id" --arg tag "$tag" \
  '.id == $id and .tag_name == $tag and .draft == false and .prerelease == false' "$work/public.json" >/dev/null
jq '.assets' "$work/public.json" > "$work/public-assets.json"
verify assets "$work/public-assets.json" "$VERSION" false >/dev/null
for path in "${assets[@]}"; do
  name=${path##*/}
  curl -fsSL "https://github.com/$repo/releases/download/$tag/$name" > "$work/asset"
  cmp -- "$path" "$work/asset" || fail "public asset $name does not match the verified bundle"
  rm -- "$work/asset"
done
check_public_target
printf 'Published and verified %s and %s@%s\n' "$tag" "$remote_repo" "$expected_digest"
