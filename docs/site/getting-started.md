# Start with your task

For a guided first install, run `bash install.sh` from a reviewed source checkout with Python 3.10+ and `venv`. [Guided setup](setup-cli.md) includes the installation paths and PowerShell commands. To move supported existing SQLite facts, follow [backend migration](backend-switching.md#move-sqlite-facts-to-opensearch); installing a client does not copy data.

Choose one route. A new local engine, an agent attached to an existing service, and a dashboard are different installations. The dashboard does not create an engine; attaching an agent must not create a second database.

**Fast path:** start with [Route A](#route-a-new-local-engine) if you are new. Use
[Route B](#route-b-attach-hermes-to-an-existing-service) only when an operator
has already provisioned the service and your scoped credential. Choose
[Route C](#route-c-browse-the-dashboard) to inspect an existing HTTP engine;
the viewer is not an engine installer.

| Your starting point | Route | Success means |
| --- | --- | --- |
| No engine yet | [A: new local engine](#route-a-new-local-engine) | Disposable SQLite health, reviewed recall and a negative control |
| An authenticated service already exists | [B: attach Hermes](#route-b-attach-hermes-to-an-existing-service) | MCP initialization and scoped recall from the actual client |
| You want to inspect stored evidence | [C: browse the dashboard](#route-c-browse-the-dashboard) | Viewer login, inventory and eligible search without write controls |

## Choose SQLite or OpenSearch authority

Choose based on which system must own records, not just where you want to run
vector search. If you want local records with an external candidate index,
keep SQLite authority and configure an explicitly supported [projection](backend-projection.md).
If you want OpenSearch to own records, use its dedicated authority mode.
See [how the engine works](engine.md) for where BSC, dense embeddings, and
the authority boundary meet.

Use one authoritative backend per deployment. The MCP HTTP server can use
either of the following modes; they are not interchangeable at runtime.

| Dimension | SQLite mode (default) | OpenSearch authority mode |
| --- | --- | --- |
| Authority | One local SQLite database selected with `--db` | One dedicated OpenSearch index |
| Best for | A first engine, one host, the full feature set, capture/review, provenance, retention and recovery drills | An existing replicated OpenSearch cluster and a deliberately bounded memory core |
| Requires | Python and local disk | OpenSearch with k-NN, a scoped OpenSearch identity, and an embedding endpoint |
| Interfaces | CLI/Python, JSON HTTP, MCP, viewer | MCP HTTP only (`/mcp`) |
| Maturity | Default | Experimental; not SQLite feature parity |

Start with SQLite unless an operator has given you an existing authority
deployment and a reason to use it. OpenSearch authority mode opens no SQLite
database, rejects an explicit `--db`, does not run the SQLite refresh scheduler,
and never falls back to a local store. It also omits capture/review candidates,
history, attribution, source connectors, document sync, retention, the viewer
backend, and Hermes's automatic background memory flows.

If you need the authority path, read the complete
[OpenSearch authority guide](opensearch-memory-authority.md) before initializing
an index. Use a new dedicated index per namespace/workspace, never the old
derived vector projection.

## Route A: new local engine

This route uses the default SQLite mode.

Use Git and Python 3.10 or newer with `venv`. The deterministic memory core does
not need a model API. Install extras only for the interfaces you use.

```bash
git clone https://github.com/starhound/palimpsest-memory.git
cd palimpsest-memory
python3 -m venv .venv
. .venv/bin/activate
python -m pip install '.[all]'
```

`[all]` is the union of all eight extras (documents, ui-sso, mongodb, audit, mcp,
opensearch-json, code, semantic); `semantic` is the CPU MiniLM runtime (numpy,
onnxruntime, tokenizers) on platforms that have wheels for it, and never
downloads model weights: see the [cognition workspace](cognition.md#dashboard-and-hermes-access)
for the confirmed download and staged reindex. The managed installer (`install.sh`, `install.ps1`)
uses it by default in its own dedicated venv, never in a shared one. A plain
`pip install .` still installs the base package only. To opt out
explicitly, use `install.sh --minimal` (PowerShell: `-Minimal`), or `pip install
'.[minimal]'` from a checkout. Only the managed installers record the choice
in `<venv>/palimpsest-install-profile` for later upgrades. Native dependencies
(cryptography, pymongo, numpy, onnxruntime, tokenizers, tree-sitter) must come as prebuilt wheels: on a platform
without one the managed install stops, removes only the venv it just created and
prints the exact pip command and the `--minimal` alternative. `palimpsest update`
never fetches dependencies; it reports any missing `[all]` packages and the
command to install them after a successful update. Review that command and
run it in the same virtual environment only if you want those dependencies.

The original 0.19.0 updater refuses a change to *any* dependency, including
extras. For that transition use `palimpsest update --stage-only` once a newer
release is published. Verify the staged wheel against the release checksums,
then explicitly install `python -m pip install '/absolute/path/to/verified.whl[all]'`
with the actual wheel filename (or `[minimal]` to keep the opt-out). Check
`python -m pip check`. Installing an extra does not remove existing packages.
Pinned bootstraps install the revision they name, not the current checkout.

This walkthrough installs current source. For a pinned source install, check
out a published release tag before installing and use its matching
documentation. If the version you want is published, the [release install
guide](https://github.com/starhound/palimpsest-memory/blob/main/RELEASE.md#release-assets)
covers the checksummed wheel, source distribution and offline Linux `amd64`
Docker archive, plus the matching GHCR image. Palimpsest itself is not
published to PyPI for this release. This route does not need those downloads
or the separate [CI browser runtime](ci-browser-runtime.md).
Use [Update an installation](updating.md) to choose the maintenance path for
the installation method you picked.
Once installed, [Guided setup](setup-cli.md) configures a coding client, attaches to an existing authority, and diagnoses or repairs a setup with one command.

| Extra | Purpose |
| --- | --- |
| `mcp` | MCP server and transport dependencies |
| `code` | Packaged grammars for additional code languages |
| `audit` | Cryptographic checkpoint support |

### Create a disposable local database

Always select a database explicitly. The CLI is a trusted local interface with filesystem authority; it is not a remote authentication boundary.

```bash
export DEMO_DIR="$(mktemp -d "${TMPDIR:-/tmp}/palimpsest-demo.XXXXXX")"
export DEMO_DB="$DEMO_DIR/memory.sqlite3"
palimpsest-cli --db "$DEMO_DB" health
palimpsest-cli --db "$DEMO_DB" ingest-turn demo-conversation session-A turn-1 \
  'Remember that Cedar | step:0 | Verify backup' --request-id demo-capture-1 \
  > "$DEMO_DIR/capture.json"
cat "$DEMO_DIR/capture.json"
palimpsest-cli --db "$DEMO_DB" candidate-list --status pending --limit 5
```

The capture receipt identifies a pending candidate. It is not yet a durable fact.
Read the candidate ID from the receipt, inspect the claim and recorded evidence,
and check that recall abstains while the candidate is pending:

```bash
CANDIDATE_ID="$(python -c 'import json, sys; print(json.load(sys.stdin)["candidate_id"])' < "$DEMO_DIR/capture.json")"
palimpsest-cli --db "$DEMO_DB" candidate-inspect "$CANDIDATE_ID"
palimpsest-cli --db "$DEMO_DB" candidate-explain "$CANDIDATE_ID"
palimpsest-cli --db "$DEMO_DB" bsc-sequence-recall Cedar
```

If you approve that exact synthetic statement, apply the separate review:

```bash
palimpsest-cli --db "$DEMO_DB" candidate-approve "$CANDIDATE_ID" \
  --request-id demo-review-1
palimpsest-cli --db "$DEMO_DB" bsc-sequence-recall Cedar
palimpsest-cli --db "$DEMO_DB" bsc-sequence-recall Unknown
```

After approval, `Cedar` returns the reviewed step with its original source
citation; `Unknown` abstains. If you decline the statement, use
`candidate-reject` instead. Approval is an explicit review decision, not a
setup step to automate for real conversations.

This exercises literal position-bound BSC recall in fresh CLI processes. For
ordinary default hybrid BSC text ranking, run the separate
[default-scoring verification](retrieval.md#verify-default-native-bsc-scoring).
Plain CLI `search` stays lexical. No model API, vector server or rebuild is
needed for these request-local BSC operations.

Continue with the [capture-to-retention lab](guides.md#disposable-capture-to-retention-lab)
to observe a correction and retention preview in another disposable database.

### Optional: serve this disposable engine over HTTP

In the same activated shell, generate a demo-only credential without displaying it:

```bash
export PALIMPSEST_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
palimpsest-global --db "$DEMO_DB" --host 127.0.0.1 --port 15400
```

Leave that foreground process running. A fresh database imports this token as an admin credential; an existing credential registry is not reset by changing the environment variable. Use provisioned least-privilege credentials for real clients. Stop with Ctrl-C after the exercise; preserve the directory if you want to inspect its evidence. See [operations](operations.md) for authenticated checks.

## Route B: attach Hermes to an existing service

Do not run Route A against the service database. Obtain its MCP HTTP URL and a credential for the intended scope from its operator. The JSON API at `/v1/dispatch` is not an MCP endpoint. A loopback URL refers to the Hermes host; use the existing approved relay when the engine is elsewhere.

For a portable attachment, use Hermes' supported MCP configuration rather than copying the deployment-specific native provider. In the active profile's `config.yaml`, merge this server entry without replacing other servers (substitute your operator-provided endpoint):

```yaml
mcp_servers:
  palimpsest:
    url: "http://127.0.0.1:15300/mcp"
    headers:
      Authorization: "Bearer ${PALIMPSEST_TOKEN}"
```

Supply `PALIMPSEST_TOKEN` through that profile's supported secret environment, not a literal token in YAML, a URL, command history or chat. See the authoritative [Hermes MCP setup](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp/) for environment interpolation and client refresh behavior.

If the service uses OpenSearch authority mode, its MCP endpoint is still `/mcp` on the loopback listener, but the operator supplies distinct read and write tokens named `PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN` and `..._WRITE_TOKEN`; the token is bound to one workspace and is not a SQLite credential. That mode advertises only the seven `memory_*` tools described in the [authority guide](opensearch-memory-authority.md); it has no JSON HTTP backend and no viewer.

Before refreshing Hermes, this read-only protocol probe tests the existing endpoint from its host shell:

```bash
python - <<'PY'
import json, os, urllib.request
body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {},
    "clientInfo": {"name": "onboarding-probe", "version": "1"}}}
request = urllib.request.Request("http://127.0.0.1:15300/mcp",
    data=json.dumps(body).encode(), headers={
        "Authorization": "Bearer " + os.environ["PALIMPSEST_TOKEN"],
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
with urllib.request.urlopen(request, timeout=15) as response:
    print(response.read(65536).decode())
PY
```

Then refresh/restart using Hermes' supported mechanism, confirm the Palimpsest tools are listed, call `memory_health`, and search for an operator-approved synthetic fixture plus an unrelated negative query. Tool attachment does not prove automatic context injection or successful current-chat recall.

The repository's native `adapters/hermes.py` provider is a separate, deployment-bound integration: normal mode pins `/data`, default identity, `cloud-hermes/default`, `global`, and `http://127.0.0.1:15300/mcp`. Its exposed settings are credential and bounded prefetch count, not arbitrary backend/profile selectors. Do not invent admin toggles or use evaluation settings to bypass those restrictions. See [agent integration](agents.md) and [credential diagnosis](hermes-credentials.md).

## Route C: browse the dashboard

Start from an existing authenticated JSON HTTP engine, not the MCP URL. On its host, with the package installed and `PALIMPSEST_TOKEN` supplied securely:

```bash
palimpsest-ui --backend http://127.0.0.1:15400 --port 17840
```

Open `http://127.0.0.1:17840`. Read the private one-time code from `~/.local/state/palimpsest-ui/login-code` on the viewer host and enter it in the login page. Do not enter the engine token in the browser. For remote viewing, forward the viewer only:

```bash
ssh -N -L 17840:127.0.0.1:17840 memory-host
```

Inspect inventory, then search a reviewed synthetic claim and an unrelated negative control. Inventory can contain active records excluded from context; health counts may be database-wide while inventory is scoped. The normal viewer session is read-only. Optional, separately configured and unlocked administration can change supported process-local tuning and preview repository registration; it does not approve candidates or purge retention. See [viewer setup and limits](local-ui.md).

## If your route fails

| Symptom | Next action |
| --- | --- |
| Local CLI cannot open the database | Check the explicit absolute path and local directory ownership; do not fall back to the default database |
| MCP returns 401/403 | Check credential/profile/scope with the operator; do not retry writes or borrow another profile's token |
| Connection refused or timeout | Check the correct HTTP versus MCP listener and approved relay before changing credentials |
| Inventory has a record but search does not | Inspect provenance and eligibility; follow [missing recall](retrieval.md#diagnosing-missing-recall), not threshold weakening |
| Viewer login works but backend fails | Check backend authenticated health and token scope; a provider failure is not an empty search |

## Continue with evidence

- **Local tools:** CLI or Python Service calls.
- **Agent tools:** [MCP and client setup](agents.md).
- **Shared service:** [Authenticated HTTP deployment](deployment.md).

Use a disposable database for learning, never an existing production database. Do not put SQLite on NFS or a shared NAS mount.

<div class="pm-next" markdown>
[← Start](index.md) [Next: capture and review →](memory.md) [Search in the viewer](local-ui.md)
</div>
