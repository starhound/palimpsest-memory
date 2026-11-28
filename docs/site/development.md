# Development and documentation

## Contributing

Work from a clean isolated branch. Use test-first changes and disposable databases. Keep one authoritative engine behind thin interfaces; preserve scope, provenance, temporal behavior, request replay, and error classification across adapters.

```bash
python -m pip install -e '.[mcp,audit,code]' -r requirements-lint.txt -r requirements-hermes-test.txt
# Point to a separate read-only checkout at eb8421ba9864cd58b0cf246cdffc6d45f6949372.
export PALIMPSEST_HERMES_SOURCE=/path/to/pinned-hermes-agent
PYTHONPATH=. python scripts/suite_preflight.py
PYTHONPATH=. python -m unittest discover -s tests -p 'test_*.py' -q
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

Focused tests accelerate iteration; the final exact-head gate is separate. PR checks actively verify Python 3.14, adapter contracts, and dependency-light installation. Minimum package compatibility metadata is not a cross-version verification claim. Tagged releases additionally run recovery-related contracts, evaluations, self-index verification, Compose checks, and image build. Do not suppress CI when hosted success is the acceptance criterion.

### PR base admission

The required full-suite job ends with **Reject an advanced PR base**. On a
pull-request event it verifies that the tested checkout has exactly the event's
base and head as its two parents, validates the literal base branch reference,
and compares the current remote base with the event's base SHA. A moved base,
missing remote branch, malformed reference or nonmatching checkout refuses the
gate. Remote lookup has a 20-second deadline and is not retried automatically;
only fixed diagnostic codes are printed, not branch names, credentials or
retrieved content. Existing test, evaluation, adapter and installation gates
are unchanged; manual workflow dispatch is not a PR merge authorization.

```bash
PYTHONPATH=. python -m unittest tests.test_pr_base_admission tests.test_ci_prerequisites tests.test_ci_runner_routing -v
```

These regressions execute the actual workflow shell against disposable local
Git remotes, including concurrent base advancement and an unchanged positive
control. An authenticated loopback HTTP Git origin additionally requires the
correct synthetic bearer-derived Basic header, refuses missing/wrong tokens,
and verifies that repository configuration is unchanged. The private GitHub
origin needs authentication even after a successful checkout: with
`persist-credentials: false`, the final lookup receives the read-only Actions
token in that step only and supplies its header through process-local Git
configuration, not a URL, argument, or saved config. The lookup remains bounded
and non-retrying with fixed outward diagnostics. These fixtures do not start
GitHub Actions or prove GitHub accepted the current candidate. This check observes the base at its
final lookup: it is **not an atomic merge lock**, cannot invalidate a previously
completed green run after a later upstream change, and does not replace
up-to-date-branch/merge-queue protection or the coordinator's final integrated
tree readback. A stale result requires fresh checks on a reconciled candidate,
not reusing older-head green or weakening the required gates. Tagged full
release validation remains tag-only; this adds no scheduled or master-push
canonical suite.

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
retrieval or an engine feature. Versioned evidence is retained in

## Verify runnable documentation, not just prose

Documentation changes need a real diff and reproducible execution evidence. Work in an isolated branch/worktree; never validate examples against a personal or production database. Restrict writes to the owned pages and diagrams. Record the source revision, interpreter, commands, exit status and assertions; never invent service responses or count a successful syntax check as a successful lifecycle run.

For the [lifecycle lab](guides.md#disposable-capture-to-retention-lab), execute the exact Python block from the page, then exercise the documented CLI against its printed database with `--namespace docs/demo --workspace lab`. Assert pending claims are absent from recall, reviewed claims are present, an unrelated query is empty, correction changes recall and preserves history, and retention preview is not reported as purge completion.

For onboarding transport changes, start disposable loopback JSON HTTP and MCP HTTP servers with synthetic credentials and a fresh local database. Verify authenticated health, unauthenticated refusal, scoped positive/negative recall and MCP initialization/tool listing. Launch the viewer with a temporary home/state directory, confirm its login boundary and backend dispatch, and cleanly stop only processes created by the test. Never probe live remote backends to make an optional-backend claim. MCP attachment is not native-provider injection; neither proves an existing conversation refreshed its cached provider.

Trace command names and payloads to `palimpsest/cli.py`, `contracts/operations.py`, `palimpsest/service.py` and the relevant adapter. Check entry points/extras in `pyproject.toml`. Distinguish tested behavior, source-only statements and future design. In particular, shared OpenSearch is not a currently runnable setup route.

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

The documentation workflow builds on relevant pull requests and publishes only from the default branch or explicit default-branch dispatch. In repository **Settings → Pages**, select **GitHub Actions**. The public artifact contains only curated current documentation, not private databases, engineering logs, or the entire repository.

Repository-level engineering notes and benchmark evidence stay in Git for provenance but are not part of the product documentation site. New user-facing capabilities must update the guide, operation reference, examples, and adapter verification together.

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
