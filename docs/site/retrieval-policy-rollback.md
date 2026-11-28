# Retrieval policy preview and rollback

Two admin operations review and apply an optional native result-presentation
policy:

- `retrieval_policy_rollback_preview` compares the scope's current selection
  with one target version on a bounded authorized query window. It reports
  current/target versions, unsupported comparison options, the query-window
  corpus revision, changed returned IDs and a signed review token. It returns
  no content/source data and does not write audit or policy state.
- `retrieval_policy_rollback_apply` requires the exact preview token and
  `current_policy_revision`. It rechecks the sample and compare-and-swaps the
  scoped selection revision in one SQLite transaction with an audit record.
  A stale policy or changed sample refuses; preview again before retrying.

The absent state means `native-default-v1`: existing native lexical, BSC and
entity behavior remains the default. An explicit admin apply can select one of
the installed `result-diversity-v1` through `result-diversity-v4` policies for
default Service `search` and `search_hybrid` calls. An explicit request policy
takes precedence. With an active selection, `search_hybrid` uses the
deterministic policy path and bypasses BSC and configured vector providers.
Selecting `native-default-v1` restores the original default.
The selection is stored in a scope-hashed reserved row in the existing
`documents` table and is independent for each namespace/workspace in the same
database. It does not create facts or alter vectors, materializations, cleanup
jobs or provider configuration.

The preview reuses the bounded lexical query-window comparison. It does not
simulate native BSC ranking, configured embedding-provider reranking,
relationship traversal, normalization, typo fallback, expansion, or interval
filters; these appear in `unsupported_options`. The IDs therefore describe the
authorized query-window policy comparison, not a full-store or hybrid replay.
No quality judgment is made. A source label used by diversity is not an
independence or authority claim.

Both operations require an authenticated workspace admin. The preview token is
bound to actor, scope, selected target, policy revision, fixed query window,
and corpus revision. Its signature uses the active registered admin
credential, so another Service process can verify it while that credential
remains active. Credential rotation or revocation invalidates outstanding
tokens. Read-only stores allow preview but refuse apply. Removed or unsupported
policy implementations fail closed without falling back to another policy.

Review tokens are signed but not encrypted. They encode the submitted query and
review parameters, so keep them private even though the comparison does not
return source text. The producer and consumer share a 16-KiB token limit; a
preview refuses an oversized token instead of issuing an unusable one. Apply
rechecks the active admin credential after acquiring the writer lock and
returns the policy revision captured in that transaction.
