#!/usr/bin/env bash
# Verify in a read-only job; promote only in the environment-approved job.
# A maintainer preflight (mode: preflight) configures the approval environment
# from a trusted machine with the GitHub CLI's own login and pins its exact id
# in a repository variable; no long-lived token is stored anywhere.
set -euo pipefail
shopt -s inherit_errexit
fail() { printf 'Release promotion: %s\n' "$*" >&2; exit 1; }
verify() { python3 scripts/verify_release_promotion.py "$@"; }
mode=${1:-}
[[ "$mode" == verify || "$mode" == publish || "$mode" == preflight ]] || fail 'expected verify, publish or preflight'

preflight() {
  # Runs on a maintainer machine inside the checkout with `gh auth login`
  # (repository administration). It configures the required-reviewer
  # environment and pins its exact numeric id in a repository variable, so the
  # hosted jobs never need unauthenticated settings reads or a stored token.
  local repo api login uid reviewer id main_present env_id variable pinned
  gh auth status >/dev/null 2>&1 || fail 'authenticate with the GitHub CLI first (gh auth login)'
  repo=$(gh repo view --json nameWithOwner --jq .nameWithOwner) || fail 'run the preflight from the repository checkout'
  api="repos/$repo"
  gh api "$api" > "$work/repository.json"
  jq -e --arg repo "$repo" '.full_name == $repo and .default_branch == "main"' \
    "$work/repository.json" >/dev/null || fail 'the preflight needs the canonical repository with main as default'
  login=$(gh api user --jq .login) || fail 'cannot resolve the authenticated account'
  uid=$(gh api user --jq .id) || fail 'cannot resolve the authenticated account id'
  ids=("$uid")
  for reviewer in "$@"; do
    [[ "$reviewer" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,38}$ && "$reviewer" != *- && "$reviewer" != *--* ]] \
      || fail "invalid GitHub reviewer login: $reviewer"
    id=$(gh api "users/$reviewer" --jq .id) || fail "cannot resolve the reviewer $reviewer"
    ids+=("$id")
  done
  jq -n --argjson ids "$(printf '%s\n' "${ids[@]}" | jq -s .)" \
    '{reviewers: [$ids[] | {type: "User", id: .}], can_admins_bypass: false,
      deployment_branch_policy: {protected_branches: false, custom_branch_policies: true}}' > "$work/environment.json"
  gh api --silent --method PUT --input "$work/environment.json" "$api/environments/public-release" \
    || fail 'cannot configure public-release (the account needs repository administration)'
  gh api --paginate "$api/environments/public-release/deployment-branch-policies?per_page=100" \
    --jq '.branch_policies[]' | jq -s '.' > "$work/branch-policies.json"
  main_present=false
  for id in $(jq -r '.[].id' "$work/branch-policies.json"); do
    if jq -e --argjson id "$id" 'any(.[]; .id == $id and .name == "main" and .type == "branch")' "$work/branch-policies.json" >/dev/null; then
      main_present=true
    else
      gh api --silent --method DELETE "$api/environments/public-release/deployment-branch-policies/$id" \
        || fail 'cannot remove a branch policy other than main'
    fi
  done
  if [[ "$main_present" == false ]]; then
    printf '{"name":"main","type":"branch"}\n' > "$work/main-policy.json"
    gh api --silent --method POST --input "$work/main-policy.json" \
      "$api/environments/public-release/deployment-branch-policies" || fail 'cannot restrict the environment to main'
  fi
  gh api "$api/environments/public-release" > "$work/env.json"
  gh api --paginate "$api/environments/public-release/deployment-branch-policies?per_page=100" \
    --jq '.branch_policies[]' | jq -s '{total_count: length, branch_policies: .}' > "$work/policies.json"
  env_id=$(verify environment "$work/env.json" "$work/policies.json") \
    || fail 'public-release must require reviewers and allow only main; fix the environment and rerun'
  variable=PUBLIC_RELEASE_ENVIRONMENT_ID
  if ! gh api --silent --method PATCH "$api/actions/variables/$variable" -f name="$variable" -f value="$env_id" 2>/dev/null; then
    gh api --silent --method POST "$api/actions/variables" -f name="$variable" -f value="$env_id" \
      || fail "cannot pin the environment id (repository variable $variable)"
  fi
  pinned=$(gh api "$api/actions/variables/$variable" --jq .value) || fail "cannot read back the $variable repository variable"
  [[ "$pinned" == "$env_id" ]] || fail "the $variable repository variable did not persist"
  printf 'Pinned %s=%s (environment public-release, reviewers: %s%s, branches: main only)\n' \
    "$variable" "$env_id" "$login" "${1:+ +$*}"
}

if [[ "$mode" == preflight ]]; then
  work=$(mktemp -d)
  trap 'rm -rf -- "$work"' EXIT
  preflight "${@:2}"
  exit 0
fi

: "${GH_TOKEN:?}" "${RELEASE_RUN_ID:?}" "${BROWSER_RUN_ID:?}" "${VERSION:?}" \
  "${GITHUB_SHA:?}" "${GITHUB_REPOSITORY:?}" "${GITHUB_REPOSITORY_ID:?}" "${RUNNER_TEMP:?}"
[[ "${GITHUB_EVENT_NAME:-}" == workflow_dispatch && "${GITHUB_REF:-}" == refs/heads/main ]] || fail 'dispatch from main'
[[ "$VERSION" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || fail 'expected a stable version'
[[ "$GITHUB_SHA" =~ ^[a-f0-9]{40}$ && "$RELEASE_RUN_ID" =~ ^[1-9][0-9]*$ && "$BROWSER_RUN_ID" =~ ^[1-9][0-9]*$ ]] || fail 'invalid SHA or run ID'
[[ "$VERSION" == "$(python3 -c 'import pathlib,tomllib; print(tomllib.loads(pathlib.Path("pyproject.toml").read_text())["project"]["version"])')" ]] || fail 'version differs from pyproject.toml'
[[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]] || fail 'checkout is not the dispatched commit'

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
  # The maintainer preflight configures the environment and pins its exact
  # numeric id in the PUBLIC_RELEASE_ENVIRONMENT_ID repository variable (the
  # workflow passes it here as PUBLIC_RELEASE_ENV_ID). Anonymous api.github.com
  # settings reads are IP-quota-limited and fail with HTTP 403 on shared hosted
  # runners, so bind the human approval to this run and the pinned environment
  # through the authenticated Actions approvals API instead; the job token's
  # actions:read permission needs no stored credentials.
  [[ "${PUBLIC_RELEASE_ENV_ID:-}" =~ ^[1-9][0-9]*$ ]] \
    || fail 'run scripts/promote_release.sh preflight once, pinning PUBLIC_RELEASE_ENVIRONMENT_ID'
  if [[ "$mode" == publish ]]; then
    gh api "$api/actions/runs/${GITHUB_RUN_ID:?}/approvals" > "$work/approvals.json"
    verify approval "$work/approvals.json" "$PUBLIC_RELEASE_ENV_ID" \
      || fail 'no explicit public-release environment approval for this promotion run'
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

# The image identity comes from the staged archive's own content-addressed
# bytes, never from a Docker daemon image ID: daemon IDs vary with the
# runner's storage backend and once falsely rejected a correctly pushed image.
archive_json=$(verify archive "$work/assets/palimpsest-memory-linux-amd64.tar.gz" \
  "$VERSION" "$GITHUB_SHA" "https://github.com/$repo" "$work/archive-config")
config_digest=$(jq -r .config <<< "$archive_json")
jq -r '.layers[]' <<< "$archive_json" > "$work/layers"
diff_ids=$(jq -c .diff_ids <<< "$archive_json")
docker image load --input "$work/assets/palimpsest-memory-linux-amd64.tar.gz"

registry_token() {
  local scope=$1; shift
  curl -fsS "$@" --get --data-urlencode 'service=ghcr.io' \
    --data-urlencode "scope=repository:$repo:$scope" https://ghcr.io/token | jq -er '.token | strings | select(length > 0)'
}
# Registry reads use the issued scope token, so the authenticated view
# precedes the push and the public anonymous view is verified after it.
# Only short-lived, job-scoped tokens are involved; none is stored.
get_manifest() {
  curl -sS --output "$3" --write-out '%{http_code}' \
    -H "Authorization: Bearer $1" \
    -H 'Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json' \
    "https://ghcr.io/v2/$repo/manifests/$2"
}
get_blob() {
  local scheme='Bearer'
  # GHCR serves blobs via an HTTPS CDN redirect. curl drops Authorization on
  # cross-host redirects unless explicitly told to trust the destination.
  curl -fsSL --proto-redir '=https' -H "Authorization: $scheme $1" --output "$3" "https://ghcr.io/v2/$repo/blobs/$2"
}
resolve_effective() {
  # A tag may point at an OCI index or a Docker manifest list (for example a
  # multi-platform push). Resolve the exactly-one linux/amd64 child and fail
  # closed on anything else; never treat an index as the image manifest.
  local token=$1 child
  resolved_child=
  if ! jq -e 'type == "object" and has("manifests")' "$work/tag-manifest.json" >/dev/null; then
    cp -- "$work/tag-manifest.json" "$work/effective.json"
    return
  fi
  child=$(jq -er '[.manifests[]? | select((.platform.os // "") == "linux" and (.platform.architecture // "") == "amd64")] | if length == 1 then .[0].digest else empty end' "$work/tag-manifest.json") \
    || fail 'registry tag is a manifest index without exactly one linux/amd64 image; refusing it'
  [[ "$(get_manifest "$token" "$child" "$work/effective.json")" == 200 ]] \
    || fail 'cannot fetch the linux/amd64 child manifest of the registry tag'
  resolved_child=$child
}

# The scoped token fetch fails closed when the job cannot authenticate to GHCR
# at all, before any push is attempted. Distinguish an absent tag (404) from a
# refused read, and never write over an existing version tag.
registry_auth=$(registry_token pull,push --user "${GITHUB_ACTOR:?}:$GH_TOKEN")
status=$(get_manifest "$registry_auth" "$VERSION" "$work/tag-manifest.json")
if [[ "$status" == 404 ]] && jq -e 'any(.errors[]; .code == "MANIFEST_UNKNOWN" or .code == "NAME_UNKNOWN")' \
    "$work/tag-manifest.json" >/dev/null; then
  [[ "$(jq -r '.draft // false' <<< "$release")" == true || -z "$release_id" ]] || fail 'a published release lost its image; refusing to change it'
  check_public_target
  check_environment
  printf '%s\n' "$GH_TOKEN" | docker login ghcr.io --username "$GITHUB_ACTOR" --password-stdin
  docker image tag "$image" "$remote"
  docker image push "$remote"
  status=$(get_manifest "$registry_auth" "$VERSION" "$work/tag-manifest.json")
fi
[[ "$status" == 200 ]] || fail "cannot establish the public registry version state (HTTP $status); refusing to overwrite"
resolve_effective "$registry_auth"
verify manifest "$work/effective.json" "$config_digest" "$work/layers" \
  || fail 'registry version points to a different image; will not overwrite it'
hash=$(sha256sum "$work/effective.json")
expected_digest="sha256:${hash%% *}"
if [[ -n "$resolved_child" && "$expected_digest" != "$resolved_child" ]]; then
  fail 'the registry child manifest does not match its own digest'
fi
if ! public_auth=$(registry_token pull) || [[ "$(get_manifest "$public_auth" "$VERSION" "$work/tag-manifest.json")" != 200 ]]; then
  fail 'registry version is not anonymously readable; make the linked GHCR package Public and redispatch'
fi
resolve_effective "$public_auth"
verify manifest "$work/effective.json" "$config_digest" "$work/layers" \
  || fail 'anonymous registry manifest differs from the verified image'
hash=$(sha256sum "$work/effective.json")
[[ "sha256:${hash%% *}" == "$expected_digest" ]] || fail 'anonymous registry manifest differs from the verified image'
get_blob "$public_auth" "sha256:$config_digest" "$work/registry-config" || fail 'cannot fetch the registry image config anonymously'
cmp --silent "$work/archive-config" "$work/registry-config" \
  || fail 'registry image config bytes differ from the verified archive'
DOCKER_CONFIG="$work/anonymous" docker image pull --platform linux/amd64 "$remote_repo@$expected_digest"
pulled="$remote_repo@$expected_digest"
[[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$pulled")" == linux/amd64 ]]
[[ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$pulled")" == "$GITHUB_SHA" ]]
[[ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$pulled")" == "$VERSION" ]]
[[ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.source"}}' "$pulled")" == "https://github.com/$repo" ]]
[[ "$(docker image inspect --format '{{json .RootFS.Layers}}' "$pulled" | jq -c .)" == "$diff_ids" ]] \
  || fail 'the anonymously pulled image layers differ from the verified archive'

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
  # The stable tag has already been verified. Bind this draft to the numeric
  # ID returned by creation rather than relying on the release list to show it.
  jq -n --arg tag "$tag" --arg sha "$GITHUB_SHA" --arg title "Palimpsest Memory $VERSION" \
    --rawfile body "$work/notes.md" \
    '{tag_name:$tag,target_commitish:$sha,name:$title,body:$body,draft:true,prerelease:false}' > "$work/create-release.json"
  gh api --method POST "$api/releases" --input "$work/create-release.json" > "$work/created-release.json" || fail 'could not create release draft'
  jq -s '.' "$work/created-release.json" > "$work/created-release-list.json"
  release=$(verify release "$work/created-release-list.json" "$VERSION" "$GITHUB_SHA") || fail 'created draft identity did not match'
  release_id=$(jq -er --arg sha "$GITHUB_SHA" 'select(.draft == true and .target_commitish == $sha)|.id' <<< "$release") || fail 'created draft ID or target did not match'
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
  [[ "$(get_manifest "$public_auth" "$VERSION" "$work/tag-manifest.json")" == 200 ]] || fail 'registry tag changed during promotion'
  resolve_effective "$public_auth"
  verify manifest "$work/effective.json" "$config_digest" "$work/layers" || fail 'registry tag changed during promotion'
  hash=$(sha256sum "$work/effective.json")
  [[ "sha256:${hash%% *}" == "$expected_digest" ]] || fail 'registry tag changed during promotion'
  gh api "$api/releases/$release_id" > "$work/current-release.json" || fail 'could not read back the release draft by ID'
  jq -s '.' "$work/current-release.json" > "$work/current-release-list.json"
  current=$(verify release "$work/current-release-list.json" "$VERSION" "$GITHUB_SHA") || fail 'release draft changed during promotion'
  jq -e --argjson id "$release_id" '.id == $id and .draft == true' <<< "$current" >/dev/null || fail 'release draft changed during promotion'
  # Edit the exact verified draft ID; do not use a tag lookup for the write.
  gh api --silent --method PATCH "$api/releases/$release_id" -F draft=false -f make_latest=true
fi
# Authenticated read; the anonymous download check below still proves public access.
gh api "$api/releases/tags/$tag" > "$work/public.json"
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
