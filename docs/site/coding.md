# Code intelligence

Use the SQLite-backed code index to find repository evidence for a task. It is
separate from [connected document RAG](sources.md): Git connectors index
searchable passages, whereas the code index records symbols and supported
static relationships. Neither index approves a memory. Native OpenSearch
memory authority exposes neither code-index nor source-RAG operations.

## Index a repository

Use an existing Git checkout you are allowed to read and a separate local
SQLite file. The command names use underscores:

```sh
palimpsest-cli --db /absolute/local/code.sqlite3 code_scope_preview /absolute/git/repository
palimpsest-cli --db /absolute/local/code.sqlite3 code_index_repository /absolute/git/repository
palimpsest-cli --db /absolute/local/code.sqlite3 code_task_context /absolute/git/repository 'Registry.rotate'
palimpsest-cli --db /absolute/local/code.sqlite3 code_freshness /absolute/git/repository
```

From a source checkout substitute `python -m palimpsest.cli` for `palimpsest-cli`.
Preview reports eligible, excluded and unassessed inputs; it does not open the
CLI database or promise every eligible file can be read. Normal indexing is
tracked-file-first. Python uses the standard library AST. For JavaScript,
TypeScript, Go, Rust and Java, install the `code` extra for grammar-backed
parsing; unavailable grammars or partial coverage are not full parses.

### Unregister a repository

On an authenticated surface, preview `code_repository_unregister_preview` and
apply `code_repository_unregister` with the returned `preview_token` and
`confirm: true`. The preview is short-lived, scope-bound and invalidated by
changes. A scope detach may leave a shared index in place; durable memories are
not deleted. See the [operation catalog](reference/operations.md).

## Scoped project overview

Run `code_project_overview /absolute/git/repository` with the same CLI database
and scope to get a bounded summary of indexed evidence. Use `code_task_context`
when you have a specific question. Check the returned support, budget and
citations; no evidence for a task is not a repository-wide absence claim. On
the full workspace UI, **Projects** reads allowed indexed repositories. A
preview or authenticated context read does not implicitly index the checkout.

## Bounded symbol search

In an API client, use `code_symbol_search` with `repository` and optional
`language`, `kind` or `qualified_name_prefix` to disambiguate symbol identities.
Use the [operation catalog](reference/operations.md) or MCP tool discovery for
exact arguments rather than converting these into assumed CLI aliases.

## Incoming recorded calls

Use `code_incoming_calls` with a selected `symbol_id` and `repository`. Inspect
recorded call sites and any unresolved or coverage information. This is static
indexed evidence, not a runtime call trace or an exhaustive caller list.

## Evidence and freshness

Check revision, path, line range and reported content hashes before acting on a
citation. `code_freshness` reports drift; `code_change_analysis` can compare
change evidence using a base revision. If the working tree changes, refresh
explicitly. Ingestion can refuse a moving snapshot; a selector or parser
refusal is not an empty graph or a reason to ignore the previous index receipt.

### Exclusion-policy receipts

Review reported exclusions and unassessed inputs before interpreting missing
results. Do not index credentials or assume a bounded preflight is exhaustive.
For exact limits and typed outcomes see the [engine techniques](engine-techniques.md).

## Compare retained index revisions

Use the read-only operations `code_revision_snapshots` and
`code_revision_compare` to compare retained index manifests for the same
repository and scope. They contain metadata, not historical source text. A
complete retained manifest describes the stored index, not necessarily the
whole checkout or all runtime calls.

## Propose architecture notes from observations

Use `code_architecture_preview` to inspect supported static import observations
from a retained snapshot. `code_architecture_propose` makes pending proposals
from caller-written statements linked to selected observations. It does not
infer design intent, approve the statements or establish their truth.

## Build project memories from reviewed evidence

Use an exact code citation or source passage as evidence. Check that it supports
the statement and then follow [capture and review](memory.md). Re-indexing
changes searchable evidence; it does not approve, correct or erase a fact.

## Bounded tracked Git inventory

Tracked scope is the ordinary path. `code_untracked_preview` is informational;
it cannot authorize another process. `code_untracked_index` is an explicit
review-and-index step for selected supported paths. Use each command's `--help`
and review the exact paths instead of broadening the default scope.

## Inspect test-impact support

Use recorded change analysis and test-impact evidence to decide what to run.
A suggested test or static edge is not test execution, production coverage or
proof that a dynamically dispatched path is unaffected.

## Current boundaries

Keep indexing, source reads, reviewed memories and test outcomes separate.
See [Engine](engine.md) for the model and [Evidence](evidence.md) for what its
acceptance suites demonstrate.
