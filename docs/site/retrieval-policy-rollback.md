# Retrieval policy preview and rollback

Two SQLite admin operations review and apply an optional result-presentation
policy. Use trusted Service dispatch or authenticated HTTP `/v1/dispatch`;
these are not OpenSearch authority tools or a backend rollback.

- `retrieval_policy_rollback_preview` compares the scope's current selection
  with one target version on a bounded authorized query window. It reports
  current/target versions, unsupported comparison options, the query-window
  corpus revision, changed returned IDs and a signed review token. It returns
  no content/source data and does not write audit or policy state.
- `retrieval_policy_rollback_apply` takes `review_token` and
  `expected_policy_revision` (the preview's `current_policy_revision`). It
  rechecks the sample at the original `as_of` and rejects a stale selection or
  changed sample; preview again before retrying. The sample check precedes the
  writer transaction. Policy compare-and-swap and success audit commit together.

The absent state means `native-default-v1`: Service keeps its normal lexical,
native hybrid or configured embedding route, as applicable. An explicit admin
apply can select one of `result-diversity-v1` through `result-diversity-v4` for
otherwise unoverridden Service `search` and `search_hybrid` calls. An explicit
request policy, interval bound or `subject_id` bypasses the saved selection;
`as_of` alone does not. With an applicable saved selection, `search_hybrid`
uses the deterministic policy path and bypasses BSC and configured vectors.
Selecting `native-default-v1` restores the original default.
The selection is stored in a scope-hashed reserved row in the existing
`documents` table and is independent for each namespace/workspace in the same
database. It does not create facts or alter vectors, materializations, cleanup
jobs or provider configuration. A direct `Store.search*()` call does not read
this Service setting, and `search_page` and `context_packet` do not inherit it.
See the [retrieval route table](retrieval.md#1-follow-the-actual-route).

The preview reuses the [bounded lexical query-window comparison](retrieval.md#compare-presentation-policies-on-a-shared-query-window),
substituting `lexical-v1` for any `native-default-v1` arm. It does not
simulate native BSC ranking, configured embedding-provider reranking,
relationship traversal, normalization, typo fallback, expansion, or interval
filters; these appear in `unsupported_options`. The IDs therefore describe the
authorized query-window policy comparison, not a full-store or hybrid replay.
No quality judgment is made. A source label used by diversity is not an
independence or authority claim. The default preview compares five results per
arm, with up to 256 candidates, 32,768 logical steps and 200,000 SQLite
instructions. No token is issued for incomplete comparison or a no-op target.
Inspect `comparison_complete`, `policy_change_required`, `unsupported_options`
and `changed_result_count` (null when incomplete) before deciding to apply.
An empty delta in a complete sample is not proof that real hybrid order will
stay the same.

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

After applying, run a fresh rollback preview in the same scope and compare
its `current_policy` and `current_policy_revision` with the apply response.
Check an unoverridden positive query for the expected ranking metadata; identical
result IDs do not prove the old ranker ran. To restore, preview
`{"version":"native-default-v1"}` and apply its newly reviewed token. After
an unconfirmed response, read the current policy before retrying.

Source: [preview and apply](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/retrieval_policy_rollback.py#L170-L308)
and [Service selection](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/service.py#L548-L566).
[Rollback tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_retrieval_policy_rollback.py)
cover authorization, no provider calls, scoped writes, restart, restoration,
concurrent CAS, rotated credentials and stale samples.
