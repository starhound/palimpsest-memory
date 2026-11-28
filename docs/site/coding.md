# Code intelligence

## Index a repository

Use a separate local development database and a real Git checkout:

```bash
palimpsest-cli --db "$PWD/.palimpsest/code.sqlite3" code_scope_preview /absolute/git/repository
palimpsest-cli --db "$PWD/.palimpsest/code.sqlite3"   code_index_repository /absolute/git/repository
palimpsest-cli --db "$PWD/.palimpsest/code.sqlite3"   code_task_context /absolute/git/repository 'Registry.rotate' --max-bytes 7000
palimpsest-cli --db "$PWD/.palimpsest/code.sqlite3"   code_freshness /absolute/git/repository
```

Python parsing uses the standard-library AST. The `code` extra provides packaged tree-sitter grammars for JavaScript/TypeScript, Go, Rust, and Java. Install parsers before indexing; retrieval should not download runtimes or models. Optional grammar parsing runs in one isolated, scope-owned worker per repository index. Each source and result is capped at 2 MB, worker address space at 512 MiB, and parsing at four CPU seconds or eight wall seconds per file, further bounded by the shared 60-second repository deadline. The worker is reaped on refusal or when indexing ends. Parser crash, timeout, or resource refusal aborts the index transaction and preserves the previous complete snapshot rather than recording an empty graph. Unsupported or unavailable grammars remain explicit; unavailable grammars use the existing bounded lexer fallback and are not reported as complete grammar parses. On platforms without the required POSIX resource controls, optional grammar indexing refuses safely.

`code_scope_preview` is a read-only preflight through Service, authenticated
HTTP, CLI and read-only MCP. It reports tracked-path and exclusion counts by
fixed reason codes without returning repository paths or writing index/audit
rows. The standalone CLI opens no database and creates no database directory,
including when its `--db` target does not exist. Git metadata reads are capped
at 16 KiB; metadata and inventory subprocesses ignore ambient Git configuration
and repository-selection environment variables. Secret- and environment-excluded paths are filtered before any file
metadata or content probe. The preview checks a bounded number of supported
language files (128 paths, 8 MiB aggregate content, 2,000,000 bytes per file)
within a 30-second cooperative budget; Git enumeration retains its 100,000
path, 16 MiB and 30-second caps. The output separates files eligible by path
from sampled readable, oversized, symlink, unreadable and unsupported-content
outcomes. `unassessed_eligible` and a partial status make the remaining unknown
scope explicit. A stable Git revision is reported for comparison with a later
index receipt; a revision change during preview yields a partial result. This
is not an atomic filesystem snapshot or a certification that every candidate
will be indexed.

### Unregister a repository

Use the authenticated `code_repository_unregister_preview` MCP operation before
calling the mutating `code_repository_unregister` operation with its returned
`preview_token` and `confirm: true`. Both calls require an authorized principal;
the token is one-use, expires after five minutes, and is bound to that principal,
namespace/workspace, repository HEAD, index rows and code-memory links. A changed
revision or index requires a new preview. Process restart or another listener
does not preserve confirmation state.

The preview returns exact row counts and at most 50 file, symbol, edge and link
examples without writing index or audit rows. It refuses to mint a confirmation
when the bounded digest would exceed one million rows or retained backend
metadata exceeds its one MiB limit. Unregistering one of several scopes only detaches the
requesting scope and retains the shared index. Removing the last scope clears its
index rows but keeps the repository identity and invalidates, rather than
deletes, code-memory citations. Durable memory records are not changed. Success
and refusal are audited through Service; no operation promotes memories.

## Compare retained index revisions

Indexing explicitly records a bounded metadata-only revision snapshot. The
read-only `code_revision_snapshots(path, limit=10)` operation lists retained
snapshot IDs, Git revision and branch, counts, manifest state and hash. The
read-only `code_revision_compare(path, from_snapshot_id, to_snapshot_id,
limit=100)` compares snapshots for the same registered repository and current
principal/workspace scope. Comparisons report added, removed, changed and
uniquely content-hash-matched renamed files, plus symbol and edge changes.

History is installed lazily inside an explicit index transaction; startup and
history reads do not create its schema. At most ten snapshots per repository,
scope and principal are retained. A snapshot contains only indexed paths,
content hashes, parser metadata, symbol/edge names and source positions. It
never stores or reconstructs historical source bytes or snippets. If a valid
index exceeds the history limit (100,000 records or 16 MiB of manifest metadata),
indexing still succeeds and the receipt records `unavailable_limit`; comparisons
from that snapshot are unavailable rather than incomplete results labeled
complete. `manifest_state: complete` means all stored index rows fit the
retained manifest; `index_coverage` separately reports excluded or unavailable
tracked paths and parser incompleteness for the indexed scope. Historical rows
from older indexes are not synthesized from current files. Registration,
history and comparison remain read-only with respect to durable memories and do
not promote suggestions.

## Propose architecture notes from observations

Use `code_architecture_preview(path, snapshot_id, limit=20)` to inspect bounded
resolved static import observations from one retained snapshot. Each item has
the exact source and target path, source line, both indexed content hashes, and
the snapshot ID. The preview reads stored index metadata only; it does not read
source text or comments, infer system design, or generate architecture claims.
Coverage remains explicit when the indexed snapshot is partial.

To propose a note, call `code_architecture_propose` with the same snapshot ID,
the cited `observation_ids`, and caller-authored `manual_statements`. Each
statement must cite one observation from that snapshot. The operation uses the
existing capture-consent and candidate-review lifecycle: it creates pending
candidates with source-turn provenance containing the exact snapshot manifest
hash and selected structured evidence. Statements are marked unverified and
require a human decision; this operation creates no durable facts and never
approves or promotes a claim. A statement that goes beyond its citation can
still be submitted by its author, so candidate review must evaluate the claim
itself before approval.

## Scoped project overview

After indexing, inspect a project without guessing its architecture:

```bash
palimpsest-cli --db "$PWD/.palimpsest/code.sqlite3" code_project_overview /absolute/git/repository --limit 10 --max-bytes 6000
```

The same `code_project_overview` operation is exposed through Service,
authenticated HTTP `/v1/dispatch`, and the discoverable read-only MCP tool.
It requires explicit registration in the server-derived namespace/workspace;
a newer index for another repository never substitutes for the requested one.
Paths refer to the server filesystem, not a browser/client upload.

`project-overview-v2` returns indexed file/symbol/module totals, language file
counts, and resolved/unresolved structural-edge counts. Aggregate SQLite work
shares a 200,000-instruction / 0.5-second budget per overview read. If a query is
interrupted, its aggregate values are `null` with a per-section
`aggregate_status` of `incomplete`; they are not zero or partial counts. The
response sets `truncated=true` and withholds citations from an interrupted sample
query. A later read receives a fresh budget. **Complete totals describe
the indexed snapshot**, not a freshly scanned whole repository, runtime call
graph, compiler semantics or architectural intent. `modules` is a bounded
sample of indexed files (including configuration files), each carrying a file
citation at line 1, indexed revision, content hash and symbol count. Only files
whose current bounded read matches their indexed hash receive a citation;
no source text or inferred design statements are returned.

When the output byte budget permits, sampled file rows include `parse_outcome`,
which distinguishes `declarations`,
`no_declarations`, `syntax_error`, `unsupported_grammar`,
`parser_unavailable`, and `not_recorded`. `parser_unavailable` means the
optional grammar parser could not be loaded; conservative fallback rows may
still exist and are not a completeness guarantee. Unknown or unsupported file
grammars remain indexed as file evidence. A syntax-error file likewise remains
visible with its hash-checked citation even when it contributes no symbols or
edges. The graph never claims completeness. Outcomes are bound to the indexed
file hash and parser fingerprint in the existing parser snapshot; an older
snapshot reports `not_recorded` until an explicit index/refresh. Overview reads
cap parser snapshot materialization at 1 MiB, and report `size_limited` when the
metadata exceeds that bound. These fields describe parser coverage, not a
compiler validation result.

The graph section also returns exact structural-edge totals grouped by indexed
language and stored edge kind. Each returned group separates resolved and
unresolved edges. Missing language and edge-kind labels are shown as
`unclassified` and `unknown`; those are stored-data fallbacks. Edges whose indexed
file is missing or outside this repository remain counted as `unclassified`;
foreign-file metadata is never used to label them. The group list
has a hard 64-row limit and also shares the serialized `max_bytes` budget.
`graph.coverage_truncated` reports when any groups were omitted; aggregate
graph totals still describe the full indexed snapshot when complete. Coverage
aggregation uses the same per-read SQL-step and deadline budgets; if it is
interrupted, `graph.coverage_by_language_edge_kind` is `null` and
`aggregate_status.graph_coverage` reports the incomplete reason. Row and
response-byte caps limit returned detail, while the shared SQL budget bounds
the work needed to group indexed edges.

`graph.unresolved_diagnostics` classifies only a bounded, deterministically
ordered sample. It marks an edge `ambiguous` only when multiple indexed
same-name symbols support that result; other cases remain `unclassified`.
Samples include a path, line, indexed revision and content hash only when the
current file bytes still match. `category_counts_exact` is false when more
unresolved edges exist than the sample cap; `full_resolution_claim` is always
false. The extractor does not infer external packages, dynamic dispatch or
missing files from a generic unresolved edge. The row and output caps limit returned detail; its SQLite query shares the
per-read SQL-step/deadline budget. When the response byte cap requires it, the
diagnostic detail is omitted while core overview citations are retained.
Missing or foreign source-file metadata does not remove an authorized edge from
the diagnostic population, but cannot supply a citation. `ambiguous` records
multiple indexed same-name candidates, not a proved runtime resolution cause.
Interrupted diagnostics return unknown counts and the Projects view displays
unavailability rather than zero unresolved edges. A frozen four-file JavaScript
corpus now checks actual emitted symbols/edges and indexed diagnostics under
Python 3.14 with tree-sitter/JavaScript grammar pairs **0.25.2/0.23.1** and
**0.26.0/0.25.0**. Both pairs preserve the independently specified graph,
classification abstention, fresh/stale citations, scope refusal, and exact
Service/real CLI graph parity. This is bounded existing-behavior acceptance,
not equivalence across all parsers/languages, compiler correctness, a new BSC
feature, or representative human task benefit. The versioned synthetic report

```bash
python3.14 -m venv .venv-parser-older
. .venv-parser-older/bin/activate
python -m pip install --upgrade 'pip==25.1.1'
python -m pip install 'tree-sitter==0.25.2' 'tree-sitter-javascript==0.23.1'
python -m pip --version
PYTHONPATH=. python -m unittest tests.test_unresolved_parser_semantics -v
deactivate

python3.14 -m venv .venv-parser-current
. .venv-parser-current/bin/activate
python -m pip install --upgrade 'pip==25.1.1'
python -m pip install 'tree-sitter==0.26.0' 'tree-sitter-javascript==0.25.0'
python -m pip --version
PYTHONPATH=. python -m unittest tests.test_unresolved_parser_semantics -v
deactivate
```

The hosted Python 3.14 full-suite check exercises the pair resolved by its
installed `code` extra; it is not a pinned matrix job for both pairs. The older
pair is local recorded evidence unless the first command above is run in a
separate environment. The test uses the installed grammar and never changes
parser-version metadata. Installing these test dependencies is an explicit
developer action; engine retrieval does not install or download them.
`limit` is an integer from 1–30 (default 10). At most that many file contents
are checked per call. The embedded freshness result is always
`exhaustive=false`; stale sampled files are withheld and counted, and HEAD
revision drift is reported without reindexing. Run `code_freshness` for an
exhaustive diagnostic or `code_refresh` explicitly to update the index.
`truncated=true` means files/language rows/citations were omitted by sampling,
staleness or response budget, or that one or more SQL aggregates were incomplete.
Only aggregate fields whose status is `complete` contain exact values.

`max_bytes` is an integer from 1,500–50,000 (default 6,000), bounding the whole
returned object serialized as `json.dumps(result).encode("utf-8")` with Python's
default escaping and separators. This includes citation paths and metadata,
not just source bytes. HTTP/MCP framing and CLI pretty-printing are outside
that object budget. An impossible metadata envelope is refused. Aggregate SQL
work and Git execution time are **not** bounded by this response-size contract.
Nothing is captured, proposed, approved, or promoted into durable memory.
Source-derived labels remain untrusted data.

## Incoming recorded calls

`code_incoming_calls` traverses only recorded resolved call edges from a stable
`symbol_id` in an explicitly registered repository. Use `code_symbol_search`
to select the exact ID, then call the discoverable read-only MCP tool or
HTTP `POST /v1/dispatch` with this JSON body (replace the server path and ID):

```json
{"operation":"code_incoming_calls","args":{"repository":"/absolute/git/repository","symbol_id":1,"depth":2,"limit":20,"max_bytes":12000}}
```

It is also a Service operation; there is no dedicated CLI subcommand. Source
citations carry indexed revision, hash, path and line. Returned source symbol
IDs/names preserve the index's attribution, which can be module-level, not
necessarily the runtime enclosing function. Unresolved same-name references
remain separate observations, never inferred callers.

Depth is 1–5, at most 50 incoming rows per expansion, 100 visited nodes and 500
edges. SQL traversal has a 100,000-instruction / 0.5-second cooperative budget;
this is not a hard end-to-end deadline for filesystem/Git/serialization work.
Pages contain 1–30 results, with offsets 0–500. Continuations pass the returned
`snapshot_id` as `snapshot` and `next_offset` as `offset`, with the same query
arguments. An index refresh invalidates the token. This token identifies the
indexed snapshot, not an immutable filesystem snapshot. Stale source hashes
are rechecked/withheld and may affect which evidence is still available.

`max_bytes` (2,000–30,000) bounds `json.dumps(result).encode("utf-8")`, not
outer HTTP/MCP framing. Omitted evidence sets partial/truncated reasons. If
one call edge or the metadata envelope cannot fit, the operation refuses;
it never supplies a nonadvancing continuation page. Increase the explicit
budget or reduce depth. This structural view does not establish compiler
semantics, runtime causality, executed coverage or comparative task usefulness.

Run the disposable scope/cycle/snapshot/stale/size and actual authenticated
HTTP/stdio MCP regressions:

```bash
PYTHONPATH=. python -m unittest tests.test_code_incoming_calls tests.test_coding_transports
```

`code_outgoing_dependencies` applies the same repository, snapshot and citation
checks while traversing selected recorded `call`, `import`, `reference`, `base`,
and `decorator` edges from a stable symbol ID. Depth, fan-out, node count, total edge count,
SQLite instructions, elapsed time, page size and serialized bytes are bounded.
Resolved edges retain their recorded kind; Python unresolved base/decorator and
metaclass observations retain those static relationship kinds in the separate
unresolved sample. Decorator, base, and target symbol kinds are included when
resolved. Dynamic class expressions and metaclasses stay unresolved; these
edges describe source references and do not establish runtime inheritance,
decorator effects, dispatch, or entailment.
External-looking names remain unresolved observations, not verified packages.
The Service, authenticated HTTP `/v1/dispatch`, and discoverable read-only MCP
operation require `repository`, `symbol_id`, and a nonempty unique `kinds` list.
Find an exact ID with `code_symbol_search` first; source attribution can be
module-level, not necessarily the enclosing runtime function. There is no
dedicated CLI command or UI for this traversal. A byte budget that cannot fit
one remaining resolved edge is refused rather than returning a nonadvancing
page. The separate unresolved sample is capped at 50 with an explicit partial
reason when observations are omitted; it is not exhaustively paginated or
filtered by the requested resolved kinds. The complete returned object uses
`json.dumps(result).encode("utf-8")`; HTTP/MCP framing is outside this cap.

Disposable public-path acceptance:

```bash
PYTHONPATH=. python -m unittest tests.test_code_outgoing_dependencies tests.test_code_incoming_calls tests.test_coding_transports
```

Executable acceptance (disposable repositories/databases only):

```bash
PYTHONPATH=. python -m unittest tests.test_project_overview tests.test_coding_transports
```

These checks exercise real CLI, authenticated HTTP and MCP initialize/discovery/
call paths; same-size/same-mtime stale suppression; scope and HEAD drift;
escaped-Unicode budgets; and refusal of invalid bounds. They establish a
structural inventory workflow, not comparative agent usefulness or production
deployment. No production project is indexed by these tests.

## Bounded symbol search

`code_symbol_search` requires an explicitly indexed repository in the caller's
namespace/workspace. It supports exact language and kind filters plus a literal,
case-sensitive qualified-name prefix. Results use deterministic keyset pages
ordered by file path, line, qualified name and symbol ID, with a maximum of 100
rows. Each result carries the indexed file hash and revision.

The continuation cursor binds the repository, index snapshot, filters and page
size. A changed snapshot or filter set returns `cursor_invalid` (HTTP 409) and
requires restarting without the cursor. Results describe indexed data, not
edits that have not been refreshed.

## Evidence and freshness

Task context includes repository revision, paths, line ranges, hashes, related definitions, likely tests, and eligible linked decisions. Symbol resolution is conservative; ambiguous targets may abstain. Likely tests are suggestions, not coverage.

Python import aliases are resolved within their lexical scope when the static
binding is clear. A parameter or local assignment that shadows an imported name
is left unresolved; shadowing in one function does not suppress a separate safe
use in another. Calls under star imports and conditional imports without a
clear binding remain unresolved. Relative imports are qualified from the
source package path and resolve only to matching indexed module paths. Missing
or package-mismatched imports stay unresolved rather than matching a unique
basename elsewhere. Edge rows retain their source file and line for citation;
this is static resolution evidence, not runtime import proof. Conflicting imports that reuse the same local alias (including one multi-import statement) are withheld for the entire lexical scope, rather than attributing earlier calls to the last import. Repeated identical bindings remain eligible. This is conservative abstention, not execution-order analysis.

`code_refresh` explicitly refreshes a registered index. An unchanged file is reused
only when its source hash **and** the `parser-cache-v1` extraction fingerprint
match. The fingerprint binds the Python implementation/version, local extractor
source hashes and policy version, language/TSX variant, and installed tree-sitter
runtime/grammar package versions and availability. Parser installation remains
an operator action: neither reads nor indexing download packages.

After upgrading parsers or the extractor, explicitly run `code_refresh` (or
`code_index_repository`) once. Legacy snapshots without fingerprints re-extract
on that explicit operation; ordinary reads do not migrate or refresh them.
Unversioned installed grammar packages are refused rather than certifying an
unknown native binary. Package metadata is an identity input, **not** a package
signature or proof against a same-version binary substitution. Do not install
packages into a running ingestion process; restart after an operator upgrade.

Fingerprints and extracted rows commit in the same existing SQLite transaction;
a detected identity change during extraction or an extraction failure rolls
back the replacement. The manifest is read with the cached rows, not from an
older preflight snapshot. This is drift detection, not a package/filesystem lock
or a guarantee against change-and-restore races. Existing revision/hash-bound
source links and prior-backend provenance are preserved; re-extraction does not
rewrite source citations or assert new source authority. No new schema or
production migration is required.

### Exclusion-policy receipts

Each committed index snapshot also records a versioned fingerprint of the
tracked-path scope and the exact exclusion rules: excluded directory parts,
secret/generated patterns and flags, environment-file and sensitive-extension
rules, maximum source size, and safe-text rules. The receipt reports raw tracked
path count, policy-eligible paths, excluded paths by fixed category, indexed
paths, unavailable paths, and whether coverage is partial. Unsupported grammar
outcomes are parser outcomes; they do not mean the source bytes were unavailable.
Excluded paths are represented only by category counts, never by path name.

New explicit index/refresh receipts include `coverage.unavailable_path_counts`,
with the same counts retained by `code_status` under
`exclusion_policy.indexed_coverage`. `unsafe_text` counts bytes rejected by the
existing NUL-prefix, UTF-8 or control-character checks; binary assets can be
intentionally unavailable. `unreadable_or_oversize` combines existing no-follow
regular-file read refusals, including size, missing-file and symlink boundaries;
it does not diagnose a specific filesystem error. The fixed category counts sum
to `unavailable_path_count`, omit zero categories and disclose no paths, content
or OS exception text. Excluded paths remain separate and are not opened.

Counts are recomputed during explicit indexing, persisted in its transaction,
and returned unchanged through authenticated HTTP and discoverable MCP. Legacy
receipts omit reason counts rather than reconstructing them from current files.
Invalid present labels or accounting require explicit refresh. Binary rejection,
2,000,000-byte source limits, scope, snapshot rechecks and the normal 60-second
ingestion deadline are unchanged. `partial` still means excluded or unavailable
tracked paths exist; reason counts do not certify parser completeness, stable
timing, deployment or task benefit.

Changing an exclusion rule, or reading an older snapshot without a valid receipt,
does not silently refresh or present the old graph as current. `code_status`
continues to expose `exclusion_policy.refresh_required`, its reason, and the
recorded coverage. Graph and source-index reads refuse with
`code_exclusion_policy_stale` until an authorized, explicit `code_refresh`
commits a new receipt. A policy change during indexing aborts the transaction,
preserving the previous snapshot. Coverage describes tracked-path admission and
readability only; it is not a claim that every eligible file produced graph
declarations.

Executable disposable acceptance:

```bash
PYTHONPATH=. python -m unittest tests.test_parser_cache_identity tests.test_code_index -v
```

Compact task context has a 7,000-byte cap or a smaller requested allowance; expanded detail is explicit. The final response is measured after status finalization. Embedded freshness covers candidates examined during that request, not an exhaustive filesystem scan; use `code_freshness` for whole-repository diagnostics.

A client must register/index the repository in its authorized scope. A server cannot read files on a remote client merely because that client sends a pathname.

## Build project memories from reviewed evidence

Indexing is not permission to turn repository prose or comments into trusted
memories. Use this explicit sequence through the Service/HTTP/MCP operations:

1. `code_index_repository` registers and indexes a server-accessible checkout.
2. `code_task_context` and `code_evidence` retrieve relevant definitions with
   revision, path, line ranges and hashes. Treat all source text as untrusted.
3. Inspect capture consent; explicitly enable capture only under the appropriate
   user's policy. `candidate_propose_batch` takes the source evidence and the
   statements a reviewer wants considered. It creates **pending proposals**, not
   approved facts, and does not infer architecture or intent.
4. Review the exact statement. `candidate_review_approve` requires its SHA-256;
   it creates a separately attributed review event. The event records reviewer
   confirmation, not proof that a code comment was true. Ordinary
   `candidate_approve` deliberately refuses these explicit-batch proposals.
5. `code_link_memory` links the approved memory to the indexed repository,
   path, line and revision. A link establishes source association; it is not
   semantic entailment or proof of a design decision.
6. After edits, run `code_refresh` and inspect `code_memory_links`. A changed
   file invalidates its old link. **The approved memory remains independently
   retrievable** until explicitly corrected or forgotten; source-link
   invalidation does not automatically rewrite or suppress the memory.

### Run the complete disposable example

From a source checkout:

```bash
PYTHONPATH=. python scripts/project_memory_lab.py
```

The lab creates its own temporary Git repository and local SQLite database,
uses a fixed synthetic statement and explicit synthetic consent/review, and
removes the files on exit. It does not ingest your projects, use your production
database, call an embedding provider, or execute repository code. It prints
content-free evidence for:

- zero durable facts before review and one after review;
- refusal of unreviewed approval and a mismatched statement hash;
- replay returning the same approved memory;
- grounded source linking and invalidation after an explicit refresh;
- fresh-session recall, workspace isolation, and absence after forget.

The executable example is also covered by `tests.test_project_memory_lab`.
For a real project, replace the synthetic reviewer step with an actual human or
explicitly authorized review workflow. Do not automatically approve extracted
statements merely because the repository contains them.

## Current boundaries

The native graph records parsed symbols and conservative static relationships;
it is not runtime tracing, whole-program type resolution, or autonomous design
understanding. Unsupported/generated/binary/excluded files do not become parsed
symbols. Repository code is never run to discover behavior. A local CLI path
refers to its machine's filesystem, and an HTTP/MCP path refers to the server's
filesystem—not the user's laptop. Use a dedicated project workspace/database
when experimenting; keep live SQLite on local storage, not NFS.

## Repository revision drift during ingestion

Native indexing rechecks the repository root, HEAD and branch after graph and
lexical-posting updates, before committing the Store unit of work. If those
values changed, `code_index_repository` (and refresh through the same indexer)
refuses with `repository revision changed during indexing`. The prior code
index remains intact; a failed first index does not register a partial project.
Inspect the checkout, then explicitly request indexing again once it is stable.
This refusal does not retry the mutation automatically.

This is a final revision check, **not an atomic Git/filesystem snapshot or a
repository lock**. Uncommitted edits remain supported and snippets still require
content-hash freshness checks. A checkout changed and restored between checks,
or changed after the final check, is not excluded by this guard. The file-read boundary below is separate from revision-drift detection; neither
creates a filesystem snapshot.

## Bounded native source reads

Initial indexing, configuration-edge extraction, lexical-posting refresh, task
context/freshness source checks and worktree change-analysis parsing use one
bounded regular-file reader. Each read requests at most 2,000,001 bytes (the
2,000,000-byte cap plus one detection byte); oversized, unreadable, symlinked and
non-regular files are omitted. A file that grows after an earlier check cannot
cause an unbounded source reread in these paths. Files exactly at the cap remain accepted.
The cap bounds raw bytes per read, **not** total parser allocations, repository
size, elapsed time, or the number of tracked files.

On the supported Unix host, the reader walks absolute-root and relative-path
components through no-follow directory descriptors and opens the final file
nonblocking. A concurrent parent-path symlink substitution cannot redirect that
open to outside content; an already opened descriptor can still return the
original file. Traversal/absolute relative paths and FIFOs are refused. Handles
close on success and refusal. These are guarantees for the named read paths, not a lock,
a content snapshot, a general authorization sandbox or a guarantee about every
legacy retrieval/linking path. Repository content remains untrusted.

Verify the ingestion boundary and its neighboring contracts from a checkout:

```bash
PYTHONPATH=. python -m unittest tests.test_ingestion_read_bounds tests.test_ingestion_snapshot_safety tests.test_code_index tests.test_coding_v2 tests.test_coding_tools tests.test_coding_transports
```

The read-bound regression observes real initial/configuration/posting file reads;
the race regression substitutes an actual parent symlink immediately before
stream construction. Additional controls cover exact/oversize input, static
links/traversal, a FIFO without a writer, and growth before both reread stages.
This is deterministic safety evidence, not measured model-task or latency gain.

### Coding-read resource regression evidence

Run the public Service regressions and real adapter neighbors:

```bash
PYTHONPATH=. python -m unittest tests.test_coding_read_bounds tests.test_coding_tools tests.test_coding_transports
```

A two-file disposable repository demonstrated unbounded `read(-1)` during task
context and worktree change analysis on the predecessor. The corrected paths
request 2,000,001 bytes, preserving fresh snippets and change symbols while
withholding an oversized changed file. A concurrent parent-symlink substitution
with byte-identical outside content verifies that hash equality is not used as
a confinement substitute: the outside file is never opened. These are observed
allocation-request and refusal controls, not total RSS, latency or model-task
benefit measurements. Tracked Git inventory is bounded as described below; other Git output, total
source work and parser memory remain separate resources without these bounds. Production activation requires release
and actual client gates; source tests alone do not certify a deployed change.

### Authenticated context reads never implicitly index

Authenticated `code_task_context` calls (HTTP/MCP and the Projects viewer) keep
index refresh explicit even when `PALIMPSEST_CODE_AUTO_REFRESH=1` is configured.
This prevents a read operation from performing an indexing mutation through a
read-only credential. Use the separately authorized `code_refresh` operation,
then repeat the query. Legacy in-process calls without an authenticated principal
retain the opt-in auto-refresh policy. Normal read auditing is unchanged.

## Bounded tracked Git inventory

Explicit `code_index_repository` and `code_refresh` collect `git ls-files -z`
through a bounded Unix pipe before indexing any files. Defaults are **100,000 raw
paths, 16 MiB raw inventory bytes (including NUL delimiters), and 30 seconds for
that enumeration**. Count and byte caps apply before generated/vendor/secret
exclusions, so ignored source classes cannot evade enumeration limits. File
ordering and NUL-delimited newline/tab/Unicode filenames are preserved. The
collector requests at most 65,536 bytes, further reduced to the remaining byte
allowance plus one detection byte; it never uses `check_output` for this inventory.

An exceeded limit or deadline refuses the whole index attempt; it is not a
partial successful index. Initial registration remains absent and an existing
code index remains unchanged. The producer process group is killed on refusal,
the direct child is reaped, and pipe/selector handles close. The same monotonic
allowance covers pipe reads and waiting for Git to exit after EOF. Review the
checkout before an explicit subsequent indexing attempt; no automatic retry or
silent limit increase is performed. Existing authenticated transport/scope
requirements remain authoritative. The fixed refusal messages are `git inventory
path limit exceeded`, `git inventory byte limit exceeded`, and `git inventory
deadline exceeded`.

This is **not** a complete ingestion deadline, a filesystem snapshot, a parser
memory limit, a whole-process RSS bound, or a hard OS scheduling/kill guarantee.
Repository discovery and other Git metadata/diff operations are separate; source
parsing, graph/SQL work and total ingestion time are not certified by this cap.
No repository code is executed. Very large repositories are explicitly refused
rather than partially indexed; no production limits are browser-selectable.

Executable disposable Service/HTTP refusal, source-recall, unusual-name,
count/byte boundary and real child-cleanup controls:

```bash
PYTHONPATH=. python -m unittest tests.test_git_inventory_bounds tests.test_ingestion_read_bounds tests.test_ingestion_snapshot_safety tests.test_coding_transports
```

### Previewed untracked additions

Tracked Git files remain the default index scope. `code_untracked_preview`
reports paged names and sizes for non-ignored untracked files in the registered
repository. It applies the same path exclusions, 2 MB per-file limit, safe-text
check and no-follow regular-file confinement used by indexing; excluded files
are not opened. Preview reads eligible candidates to bind their content hashes,
but does not write the index or expose source contents. Preview is bounded by the
existing path and raw-inventory byte caps, a 32 MiB candidate-read cap and the
30-second inventory allowance.

The returned token is short lived (five minutes), single use, and bound to the
repository HEAD/branch, exclusion-policy fingerprint, service namespace and
workspace, authenticated principal, and candidate path/content-hash set. Only
paths displayed on a preview page can be selected. To opt in, call
`code_refresh` with the selected `untracked_paths` and `preview_token`; the
refresh re-enumerates and rechecks the same policy, revision, paths and hashes
before indexing. Changed, expired, replayed, cross-principal, or disappearing
selections fail without publishing a partial index. The selection applies to
that operation only: a later ordinary `code_refresh` returns to tracked-only
scope. The preview token is process-local, so a server restart requires a new
preview. A preview token also cannot move between independent server listeners;
request and use it on the same listener. The CLI's `code_untracked_preview` is
database-free and informational; it does not print an authorization token or
approve source bytes. For CLI indexing, `code_untracked_index` performs a fresh
complete preview and selection check in the same process. Its explicit
`--confirm` flag confirms the exact selected path list against the current
repository revision shown in the result. An earlier listing may help choose
path names, but it does not approve earlier file contents; the fresh operation
rechecks their current hashes before indexing.

```bash
palimpsest-cli code_untracked_preview /absolute/git/repository
palimpsest-cli code_untracked_index /absolute/git/repository \\
  --untracked-path path/to/reviewed.py --confirm
```

## Inspect test-impact support

`code_task_context` returns `test_evidence` with the exact indexed relation kind,
target, test path/line and resolved target symbol. The Projects view displays
these static explanations. Suggestions whose proof is trimmed by the object
budget are withheld too.

`code_change_analysis` adds a `support` list to each suggested test: either a
resolved indexed edge to the changed file's exact qualified symbol, or an
explicit `filename_relationship`. Each support item carries the hash-checked
test path and indexed revision; static edges also cite their line and target.
Ambiguous ownership never becomes a resolved-edge explanation. Filename support
may remain, explicitly lexical, even without a resolved edge. Stale or unindexed
tests are withheld, including filename matches. An unchanged checkout returns no
change suggestions. Deleted files have no current symbols.

```bash
palimpsest-cli --db "$PWD/.palimpsest/code.sqlite3" code_change_analysis /absolute/git/repository
PYTHONPATH=. python -m unittest tests.test_test_impact_explanations tests.test_coding_v2 tests.test_coding_transports
```

Both operations are available through authenticated HTTP and discoverable MCP.
`coverage_measured=false`: these are bounded static suggestions, not executed
coverage, guaranteed relevance, execution-order analysis or proof that an agent
will repair a task. Indexed target relations describe that snapshot, not a fresh
compiler analysis of the edited implementation. The regression corpus is
synthetic workflow evidence, not representative-human task-benefit measurement.

### Computed-dispatch observations

`code_project_overview` can label an unresolved JavaScript/TypeScript call as
`dynamic_dispatch` only when its sampled source is hash-current and the installed
optional grammar proves that the call target is a computed subscript expression
(for example `obj[key]()`). This is a syntactic observation, **not** an explanation
of runtime resolution failure or identification of the invoked function.

The read-only classifier reuses the existing sampled source read, consumes at most
64 KiB of source across a request, and visits at most 4,096 syntax nodes per file.
The shared overview deadline is checked before/after native parsing and during
traversal; native parsing is byte-bounded, not preemptible. Missing grammars,
invalid syntax, expired deadlines, excessive work, unsampled/stale/foreign source,
and unsupported syntax abstain. Existing same-name ambiguity counts remain
indexed structural observations. Undeclared packages and unsupported missing-file
causes remain unclassified; target spelling alone is not evidence. No source executes, parser
downloads, memory writes, reindexing, or production ingestion occur on this path.

Inspect after explicit repository indexing:

```bash
python -m palimpsest.cli --db ./isolated.db code_project_overview /path/to/repo --max-bytes 50000
```
 The same graph contract is
available via authenticated HTTP and the discoverable read-only MCP tool. The
frozen parser corpus is exercised under both documented parser pairs; synthetic
contract/transport acceptance does not establish representative task benefit.

### Exact relative-import absence observations

The same `code_project_overview` graph can label `missing_file` for an unresolved
JavaScript/TypeScript static import only when fresh sampled source proves the
literal `./path/file.js` (or `.jsx`, `.ts`, `.tsx`, `.mjs`, `.cjs`) and a no-follow
filesystem probe observes that **exact path** absent. Samples include `missing_path`
relative to the authorized repository and the hash-bound importing source citation.
This is a point-in-time filesystem observation, **not** proof that runtime loading
fails: aliases, generated files, transpilers and custom loaders may resolve differently.
It is not an atomic repository snapshot or exhaustive missing-dependency inventory.

At most 32 probes share the existing overview deadline and 64 KiB/4,096-node
syntax budgets; a single parser walk supplies both computed calls and imports.
Import literals are at most 512 ASCII characters and 16 components. Only `ENOENT`
within a successfully opened repository is absence evidence. Existing files,
symlinks (including dangling ones), symlinked ancestors, non-directories,
permission errors, missing repository ancestry and exhausted deadlines abstain.
Parent traversal, absolute paths, escapes, extensionless imports, package names,
unsupported syntax, missing grammars and stale/unsampled/foreign sources abstain.
No target file contents are read and no source is executed or indexed implicitly.

Use the existing CLI example above, authenticated HTTP `code_project_overview`,
or the discoverable read-only MCP tool. A new file appearing at the exact path
removes the missing observation on the next request, without reindexing the importer.
Run the contract and transport regressions with:

```bash
PYTHONPATH=. python -m unittest tests.test_unresolved_missing_file tests.test_unresolved_computed_dispatch tests.test_unresolved_parser_semantics
```

### Declared external-package observations

The existing read-only `code_project_overview` Service/CLI/authenticated HTTP/MCP
path can report `external_package` only when **two independent indexed source
hashes are current**: a sampled root-level ECMAScript static string import and
the repository-root `package.json` with a matching dependency declaration. The
sample includes `package_name`, `dependency_section`, the importing line citation,
and a whole-document `declaration_citation` (path, line_start, revision, hash).
This proves a declaration and syntax observation, **not** package installation,
registry origin, loader behavior or the cause of an unresolved edge. Runtime
aliases can still change resolution. No package tool, download or source executes.

The deliberately conservative initial contract handles lower-case npm-shaped
bare and scoped/subpath imports, with explicit `dependencies`, `devDependencies`,
`peerDependencies` or `optionalDependencies` entries whose versions are `*` or
an optional `^`/`~` followed by a three-part numeric version (optional prerelease).
Unsupported ranges/tags, file/link/workspace schemes, self-references, malformed
or duplicate-key JSON, conflicting cross-section versions and same-line identifier
collisions abstain. Nested importers/package contexts are **not yet supported**;
the root declaration is never guessed to apply to another package.

Manifest parsing is capped at **16 KiB**, **128 entries per supported section**;
manifest and sampled syntax share the existing **64 KiB** request allowance,
**4,096 nodes/file**, SQL-work and overview deadline. The manifest is fetched by
an exact scoped indexed path rather than a repository scan. Source reading keeps
the existing separate 2,000,001-byte bounded no-follow read contract; these syntax
caps are not a new file-allocation/RSS or atomic-snapshot guarantee. Invalid,
missing, symlinked, stale, foreign, unsampled or parser-unavailable evidence stays
unclassified. The existing output-byte and 32-edge/8-sample category caps still apply.

Use the CLI example above or `code_project_overview` through authenticated HTTP
or discoverable read-only MCP after explicit repository indexing/refresh. A changed
manifest or importer suppresses the observation until explicitly refreshed.

```bash
PYTHONPATH=. python -m unittest tests.test_unresolved_external_package tests.test_unresolved_missing_file tests.test_unresolved_computed_dispatch tests.test_unresolved_parser_semantics
```

Focused tests cover the bounded source and workflow contracts. Operator-run
repository inventories, timing results, and their receipts are not distributed.
Synthetic checks do not establish complete source coverage, retained history for
a particular repository, representative task benefit, relay/model latency, or
deployment performance. Broader issue #251 is not automatically closed by this
bounded source slice.
