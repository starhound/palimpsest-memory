# Development and documentation

## Contributing

The current stable `0.21.0` release evidence, immutable commit and artifact
identity are recorded in [feature acceptance](feature-acceptance.md#current-release-evidence-0210).
That release receipt is distinct from local tests, source inspection and live
deployment evidence.

Work from a clean isolated branch and a fresh virtual environment. Use disposable data. Trace operations from `contracts/operations.py` through `palimpsest/service.py` to the responsible engine and adapters. Preserve scope, provenance, temporal behavior, replay and typed errors across surfaces. The separate OpenSearch authority has a smaller contract; do not assume parity from matching tool names.

### Live OpenSearch authority checks

Use a disposable single-node OpenSearch instance with the k-NN plugin, bound
only to loopback. Use cluster name `palimpsest-authority-contract-test`, a
fresh data directory and an unused port. Never point the tests at a live
memory workspace. The tests verify the cluster name before creating unique
synthetic indexes and remove only those indexes and their test templates.

```bash
PALIMPSEST_TEST_OPENSEARCH_PORT=19273 \
  python -m unittest tests.test_opensearch_authority_live -v
```

Do not count a skipped run as live verification. These checks exercise writes,
readback, recall, forgetting and concurrent corrections, not full SQLite
feature parity, production security configuration or ranking quality.

```bash
python -m pip install -e '.[mcp,audit,code,documents,ui-sso]' -r requirements-lint.txt -r requirements-hermes-test.txt -r requirements-docs.txt
# Point to a separate read-only checkout at eb8421ba9864cd58b0cf246cdffc6d45f6949372.
export PALIMPSEST_HERMES_SOURCE=/path/to/pinned-hermes-agent
PYTHONPATH=. python scripts/suite_preflight.py
PYTHONPATH=. python scripts/run_discovery.py --workers 2 --deadline 870 --start tests --report /new/local/discovery.json
PYTHONPATH=. python -m unittest discover -s evaluation -p 'test_*.py' -q
git diff --check
```

### Full-suite preflight

Run `scripts/suite_preflight.py` with the **same interpreter, PATH, source and
TMPDIR as the suite**. The PR Python matrix runs it before discovery with the
same `/dev/shm` temporary directory. It returns a `suite-preflight-v1` JSON
report and exits **0 only if all prerequisites pass**, or **2 with per-check
actions** on missing prerequisites. It checks Python >=3.10, working Git, Ruff
**0.14.3**, actual imports for the MCP/audit/parser test extras, and all four
Hermes source SHA-256 hashes pinned by the native-context acceptance fixture.
The real Hermes provider loader also requires **PyYAML 6.0.3**, pinned separately
in `requirements-hermes-test.txt` for PR and tagged-release validation. Missing
`yaml` fails preflight with an installation action before the long discovery
run; the fresh-process loader test still exercises the real loader, without a
stub or skip. This is a test-only prerequisite, not a core runtime dependency.
A directory existing is not enough; missing or drifted source fails rather
than silently skipping native integration coverage.

`RUFF_BIN=/path/to/isolated/tools/bin/ruff` supports a separate tool venv.
`--hermes-source` and `--temp-dir` explicitly override the corresponding
environment variables. `--min-temp-free-bytes` defaults to **268435456** (256 MiB)
and must be positive. This is an initial free-space check, **not a reservation,
peak-memory measurement, resource guarantee or full-suite result**. It also
creates, writes and closes one automatically removed temporary probe file.
The JSON reports both currently free and total capacity for the selected temp
filesystem, the required free-space threshold, and the configured concurrent
discovery worker count (two by default, matching the PR runner). These values
make the storage budget visible before discovery; concurrent writers can still
consume space after the check, so a failed write remains an explicit test
failure. Each preflight owns only its temporary probe; concurrent invocations
do not sweep shared temporary directories.
No engine database, runtime configuration, service or dependency is changed;
no network request, installation or automatic cleanup of other files occurs.
Source hashes check the reviewed integration files, not authenticity of an
entire external checkout or installation in the active Hermes runtime.

Keep the discovery report and logs, including failures and skips. The PR workflows target Python 3.14 and have separate adapter, evaluation and dependency-light checks. Minimum package compatibility metadata is not a cross-version result. Tagged validation and [artifact promotion](#build-and-release-safety) are separate. Public-source fixtures that need unavailable history are not recreated by fetching private history, and their skips do not count as passes.

### PR base admission

The required full-suite job ends with **Reject an advanced PR base**. On a
pull-request event it verifies that the tested checkout has exactly the event's
base and head as its two parents, validates the literal base branch reference,
and compares the fetched remote base with the event's base SHA. A moved base,
missing remote branch, malformed reference or nonmatching checkout refuses the
gate. The single fetch is not retried; the workflow does not set a separate per-fetch timeout at this base. Outward diagnostics are fixed codes; manual workflow dispatch is not a PR merge authorization.

```bash
PYTHONPATH=. python -m unittest tests.test_pr_base_admission tests.test_ci_prerequisites tests.test_ci_runner_routing -v
```

These regressions execute the actual workflow shell against disposable local
Git remotes, including concurrent base advancement and an unchanged positive
control. An authenticated loopback HTTP Git origin additionally requires the
correct synthetic bearer-derived Basic header, refuses missing/wrong tokens,
and verifies that repository configuration is unchanged. A Git origin may require authentication even after a successful checkout: with
`persist-credentials: false`, the final lookup receives the read-only Actions
token in that step only and supplies its header through process-local Git
configuration, not a credential embedded in a URL or saved remote. These fixtures do not start
GitHub Actions or prove GitHub accepted the current candidate. This check observes the base at its
final lookup: it is **not an atomic merge lock**, cannot invalidate a previously
completed green run after a later upstream change, and does not replace
up-to-date-branch/merge-queue protection or the coordinator's final integrated
tree readback. A stale result requires fresh checks on a reconciled candidate,
not reusing older-head green or weakening the required gates.

### Deterministic lifecycle fixture clocks

A migration/retention test must first prove its source was actually admitted.
Do not use a calendar deadline that eventually expires against the live clock,
move that deadline farther into the future, or relax production expiry checks.
The retained-snapshot fixture pins **only its disposable Store instance** to
`2026-10-01T00:00:00Z` through creation, migration and rollback; the existing
`2026-11-01T00:00:00Z` expiry and explicit later retention-preview clocks remain
unchanged. Cleanup restores the instance clock. Admission asserts exactly one
source key before migration starts, so an empty migration cannot falsely test a
history hold. A regression advances the ambient Store clock to 2040 and verifies
snapshot retention, content-free preview and clock restoration.

```bash
PYTHONPATH=. python -m unittest tests.test_retention_receipts tests.test_vector_migration tests.test_retention_backend_identity tests.test_retention_completion_fences -v
```

This focused gate includes real disposable CLI/HTTP/MCP paths, migration expiry
refusal and historical-destination/transaction cleanup fences. It does not
replace exact-head PR checks or certify deployment, physical erasure, faster
retrieval or an engine feature. Record the test IDs and observations with your receipt.

## Engine facet inventory

These are source and focused test entry points at public base `1466823`, not a release checklist or a claim that every test path ran in the same environment. Read each row's gap alongside its test. The [evaluation page](evaluation.md) gives the comparisons with actual synthetic measurements.

| Facet | Implementation and focused evidence | Gap / boundary |
| --- | --- | --- |
| Durable memory and reviewed capture | `palimpsest/store.py`, `palimpsest/candidate_review.py`; `tests/test_capture_provenance_binding.py`, `tests/test_correction_provenance_binding.py`, `tests/test_temporal_intervals.py` | Pending evidence is not durable approval; correction times and scope are tested, not the truth of user claims. |
| SQLite query routing and pagination | `palimpsest/service.py`, `palimpsest/native_hms.py`, `palimpsest/search_pagination.py`; `tests/test_default_bsc_routing.py`, `tests/test_search_pagination.py`, `tests/test_hms_vector_fusion.py` | Default plain and paged reads are lexical; native hybrid ranks admitted candidates without requiring persistent BSC projections. Opt-in dense reranking ignores incompatible vectors without rewriting them and is not direct dense candidate discovery. Cursor validity is bounded, not a durable query snapshot. |
| Retrieval options and rollback | `palimpsest/search_capabilities.py`, `palimpsest/retrieval_policy_rollback.py`; `tests/test_policy_composition_counterexamples.py`, `tests/test_retrieval_policy_rollback.py` | Capability discovery is not query validation or authorization. A scoped policy rollback is not a fact/vector migration or a deployment change. |
| BSC evidence and projections | `palimpsest/bsc_association.py`, `palimpsest/bsc_sequence.py`, `palimpsest/bsc_projection.py`; `tests/test_bsc_source_binding.py`, `tests/test_bsc_sequence_gaps.py`, `tests/test_bsc_ablation.py` | Reviewed literal recall does not infer relations from prose or certify a complete episode. Persistent and experimental projections are distinct from native default scoring. |
| Authority and derived vectors | `palimpsest/opensearch_authority.py`, `adapters/opensearch_authority_mcp.py`, `palimpsest/backend_projection.py`; `tests/test_opensearch_authority_mcp.py`, `tests/test_backend_projection.py`, `tests/test_native_search_backends.py` | Experimental OpenSearch authority is a separate MCP HTTP route, not SQLite failover or a projection. Protocol fixtures are not live cluster acceptance. |
| Forget, retention and restore | `palimpsest/retention.py`, `palimpsest/vector_lifecycle.py`, `palimpsest/recovery_drill.py`; `tests/test_retention_completion_fences.py`, `tests/test_recovery_drill.py` | SQLite backup fixtures distinguish committed WAL data from uncommitted writes. A preview or restore does not establish physical erasure, external snapshot cleanup, or disaster-recovery time. |
| Sessions and final model context | `palimpsest/session_handoff.py`, `adapters/hermes_runtime_hooks.py`; `tests/test_session_handoff_boundaries.py`, `tests/test_hermes_bsc_handoff.py`, `tests/test_hermes_frame_freshness.py` | Handoff admission is not prompt delivery; pinned native assembly tests use a fake model network. Opt-in revalidation is not a freshness lease or an installed-runtime receipt. |
| Code intelligence | `palimpsest/code_index.py`, `palimpsest/coding_search.py`; `tests/test_code_rename_citation_accuracy.py`, `tests/test_code_index_crash_recovery.py` | Repo/revision/path/span and recovery checks on authored fixtures do not establish understanding of arbitrary repositories or better coding outcomes. |
| Sources and access | `palimpsest/knowledge_service.py`, `palimpsest/source_policy.py`, `palimpsest/source_turns.py`; `tests/test_knowledge_scope.py`, `tests/test_source_refresh.py`, `tests/test_source_turn_evidence.py` | Source receipts and indexed passages are not automatic memory promotion. Scope and refresh fixtures do not certify live vendor accounts or future revocation propagation. |
| Adapter authorization and failure | `contracts/operations.py`, `adapters/global_http.py`, `adapters/mcp_execution.py`; `tests/test_generated_authorization.py`, `tests/test_schema_cross_surface.py`, `tests/test_mcp_queue_drain.py` | Positive and negative contract evidence, not a whole-deployment security audit or a throughput guarantee. A refusal is not an empty successful recall. |
| Viewer and graph activity | `adapters/local_ui.py`, `palimpsest/graph_activity.py`; `tests/test_atlas_representations.py`, `tests/test_graph_request_activity.py`, `ui/test-browser-runtime-font.cjs` | API/graph fixtures, browser rendering and actual user navigation are separate. A visualization is not authoritative evidence or an independent task measurement. |

## Verify runnable documentation, not just prose

Documentation changes need a real diff and reproducible execution evidence. Work in an isolated branch/worktree; never validate examples against a personal or production database. Restrict writes to the owned pages and diagrams. Record the source revision, interpreter, commands, exit status and assertions; never invent service responses or count a successful syntax check as a successful lifecycle run.

For the [lifecycle lab](guides.md#disposable-capture-to-retention-lab), execute the exact Python block from the page, then exercise the documented CLI against its printed database with `--namespace docs/demo --workspace lab`. Assert pending claims are absent from recall, reviewed claims are present, an unrelated query is empty, correction changes recall and preserves history, and retention preview is not reported as purge completion.

For onboarding transport changes, start disposable loopback JSON HTTP and MCP HTTP servers with synthetic credentials and a fresh local database. Verify authenticated health, unauthenticated refusal, scoped positive/negative recall and MCP initialization/tool listing. Launch the viewer with a temporary home/state directory, confirm its login boundary and backend dispatch, and cleanly stop only processes created by the test. Never probe live remote backends to make an optional-backend claim. MCP attachment is not native-provider injection; neither proves an existing conversation refreshed its cached provider.

Trace command names and payloads to `palimpsest/cli.py`, `contracts/operations.py`, `palimpsest/service.py` and the relevant adapter. Check entry points/extras in `pyproject.toml`. Distinguish tested behavior, source-only statements and future design. A public local example does not certify a shared OpenSearch deployment.

## Build this site

```bash
python -m pip install -r requirements-docs.txt
python -m unittest tests.test_docs_information_architecture -q
python scripts/generate_docs_reference.py --check
mkdocs build --strict
python scripts/check_docs.py
git diff --check
mkdocs serve
```

Run these from the repository root; `mkdocs serve` is optional interactive preview after the gates pass. The site source is `docs/site/`; navigation is explicit in `mkdocs.yml`. The operation reference is generated from the current canonical registry. The `--check` gate must not silently regenerate unrelated owned files; regenerate only when the contract actually changes and that edit is authorized. Add explanatory guides by hand; do not claim generated argument inventories document every behavioral nuance.

## GitHub Pages

At base `1466823`, `.github/workflows/docs.yml` builds and validates on same-repository pull requests or manual dispatch; it does not deploy Pages. A configured `site_url` or a successful strict build is not a publish receipt. Publish only the curated build, not the checkout, test logs or runtime data, through a separately authorized deployment path.

## Build and release safety

The docs build is not a package build or release promotion. For a local source change, use the static checks below; they do not publish anything:

```bash
python scripts/check_ci_dependency_lock.py
python scripts/check_ci_boundaries.py
python scripts/check_release_contract.py
```

Tagged `.github/workflows/release-gates.yml` builds from an allowlisted `git archive` of the tag, not the runner checkout. It rejects unexpected file types and sensitive file patterns, then reloads and smoke-tests the exported image without network, host mounts or persistent data. `.github/workflows/publish-release.yml` separates read-only verification from the explicitly requested, environment-gated publishing job. Consult the [public release procedure](https://github.com/starhound/palimpsest-memory/blob/1466823/RELEASE.md) for exact run, image and download identity requirements. A green docs or smoke job does not transfer artifact identity across revisions.

Keep checkouts credential-free after checkout, avoid running untrusted inputs in privileged jobs, and do not import private fixtures or raw logs into the docs artifact. See [browser trust](ci-browser-runtime-trust.md) and [locked dependencies](ci-dependency-caches.md) for those separate build inputs.

## Keep the documentation navigable

Each page has **one primary home** in the six-section navigation. Start is a
walkthrough; Guides are task-oriented; Engine explains concepts; Operate is the
service runbook; Reference is exact lookup; Evidence separates measured outcomes
from implementation claims. Every section begins with a landing page. Link
across sections instead of duplicating pages in the navigation.

Keep each explanatory flow visible without a JavaScript diagram renderer. Static
SVG sources live in `docs/site/assets/diagrams/`, with title/description, adjacent
text explanation and full-size links. Update diagrams with their code-path
claims. Never invent measured performance bars for an unmeasured comparison.

The docs workflow validates unique navigation homes, overview-first sections,
local links/anchors/images and accessible non-executable SVG. Before publishing,
exercise desktop section tabs, mobile drawer navigation, actual rendered images,
site search and viewport overflow in a layout-capable browser. A strict build
alone is not a visual or navigation acceptance result.
