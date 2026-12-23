# Hermes Pal-Cog operator example (opt-in)

Source-only operator CLI; nothing installs or enables it. It registers no
Hermes/model-facing tools, does not capture turns, and never creates an
authority or credential. Each command uses the active profile explicitly
configured by its process environment. No profile names, endpoints, scopes or
credentials are embedded in this example.

## Configure an existing profile and authority

Use an existing scoped authority and tokens provisioned by the authority's
normal admission process. Set these variables in the active profile's operator
environment (do not put token contents in environment variables or shell
arguments):

```sh
export PAL_COG_HERMES_ROOT="/path/to/hermes-home"
export PAL_COG_HERMES_HOME="/path/to/hermes-home/profiles/example-profile"
export PAL_COG_AUTHORITY="http://127.0.0.1:PORT/mcp"
export PAL_COG_NAMESPACE="your-authorized-namespace"
export PAL_COG_WORKSPACE="your-authorized-workspace"
export PAL_COG_READ_TOKEN_FILE="/owner/private/path/read-token"
export PAL_COG_WRITE_TOKEN_FILE="/owner/private/path/proposal-token"
export PAL_COG_SIDECAR_ROOT="/owner/private/path/cognition-sets"
install -d -m 700 "$PAL_COG_SIDECAR_ROOT"
```

Token files must be regular, owned by the effective user, and mode `0600` (or
stricter). The sidecar root must already exist, be a non-symlink owner-only
`0700` directory under a trusted parent. The optional `PAL_COG_NATIVE_DB` may
select an existing local database for cognition selection/bind/refs only;
candidate operations require the existing scoped authority and its distinct
write/proposer token. `PAL_COG_SET` is not used; use the CLI's `--set` option.

The authority client validates exact namespace/workspace and credential roles.
Candidate/proposal calls use the AuthorityClient's typed public methods and
leave final authorization to the authority. The `propose` command additionally
requires `capture_consent_inspect` to show explicit active durable consent with
no denied categories. The authority's protected proposal contract must be
advertised by its health response. Proposal submission creates a pending item;
it does not promote or write a memory. No approval/rejection command is
included because reviewer authentication and preview confirmation belong to
the separately provisioned review workflow.

## Commands

Run directly from the repository checkout, or install/copy the source into an
operator-controlled environment with Palimpsest available:

```sh
python examples/hermes-pal-cog/pal_cog.py --help
python examples/hermes-pal-cog/pal_cog.py status
python examples/hermes-pal-cog/pal_cog.py --set release-notes select \
  --query 'release decision' --max-ids 4 --max-bytes 2048
```

`status` performs an authenticated read-only authority health/scope check; it
is not a deployment check. `select` is read-only. `--set` is incorporated into
a profile-specific sidecar directory name; distinct labels use distinct
working sets. Binding consumes an exact selection object from a private JSON
request file and requires explicit confirmation:

```sh
python examples/hermes-pal-cog/pal_cog.py --set release-notes bind \
  --confirm --request-file /owner/private/path/bind-request.json
python examples/hermes-pal-cog/pal_cog.py --set release-notes refs
```

The request file must be a bounded (at most 1 MiB), regular owner-only file
containing exactly the input expected by `palimpsest.cognition` (for example
`{"ids":[...],"selection":{...}}`). `refs` requires an already-existing
owner-only set; it does not create one.

Operator candidate/proposal commands require a separately admitted protected
proposal-capable credential:

```sh
python examples/hermes-pal-cog/pal_cog.py pending --limit 20
python examples/hermes-pal-cog/pal_cog.py inspect CANDIDATE_ID
python examples/hermes-pal-cog/pal_cog.py propose --confirm \
  --intent 'Record this explicit preference' --content 'Synthetic or user-approved text' \
  --source 'operator:explicit' --request-id 'UNIQUE-REQUEST-ID' --category preference
```

`pending` and `inspect` use the authority's public typed client calls. Proposal
IDs and request IDs are not generated or guessed by this example; supply a new
request ID for a new intent and reuse it only for an exact replay. The client
and authority enforce the protected proposal contract and scoped writer role.

## Boundaries and tests

This is not a Hermes plugin manifest, deployment, permission grant, isolation
boundary, or substitute for server admission. It does not store credentials,
change consent, create an authority, capture turns, auto-promote proposals, or
approve/reject candidates. Same-UID processes may still access local files;
remote authority isolation depends on its independently provisioned credential
and policy. No live authority was contacted for this example's tests.

From the repository root:

```sh
python -m unittest -v tests.test_example_pal_cog
```

The suite includes a real subprocess invocation of `python -m
palimpsest.cognition` against a synthetic local Store for select, confirmed
bind, and refs. Candidate/status policy tests use a synthetic AuthorityClient
fixture; they do not claim live protected-authority qualification.
