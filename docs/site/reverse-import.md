# Copy current OpenSearch facts to a new SQLite database

**Source preview:** Check `palimpsest migrate --help` for `opensearch-to-sqlite` before starting. The original guided preview at `9c66d57` only supports the forward route.

`palimpsest migrate opensearch-to-sqlite` copies **one entire, dedicated fact index**, not a filtered search result, a vector index, or a service backup. It does not switch clients, initialize OpenSearch, delete records, or merge into an existing database. One unsupported record blocks the whole copy.

## Check eligibility first

- Use a current, concrete [OpenSearch memory authority](opensearch-memory-authority.md) with **1–1,000 documents** in exactly one namespace and workspace. The operator must have unfiltered access to all documents and fields, index and cluster identity, and permission to refresh on apply. Do not use document- or field-level security filters, proxies that rewrite responses, or a shared index. The command cannot detect restrictions that consistently hide data.
- Use only standalone facts safe for **global visibility within the SQLite scope**. Do not use this route if ownership, security, audit, evidence, documents, retention, or any other semantics depend on separate indices or services. The CLI rejects a configured authority credential index; it cannot discover arbitrary external sidecars. If unsure, **stop**. Do not strip metadata or disable protections to make a preview pass.
- All records must be active, first-revision, first-version facts with no end time, expiry, histories, correction or conflict metadata, ownership fields, or extra fields. Required fields must be present. Allowed categories: `general`, `fact`, `user_pref`, `preference`, `procedure`. Canary, document projections, candidate-review records, request-bound IDs, and noncanonical entity or vector payloads are refused.
- Native facts must be ordinary creations without a request ID. For a whole unchanged [SQLite-to-OpenSearch import](backend-switching.md#move-sqlite-facts-to-opensearch), instead supply its **original, trusted, completed current-only checkpoint** using `--forward-checkpoint /private/import.json` on both commands. The file is read, not rewritten. It must match the concrete destination, scope, model, count and every ID-bound row digest. It is not signed; never use a reconstructed or untrusted checkpoint. Mixed origins, partial imports and correction chains are unsupported.

## Preview and apply

Back up the source. Stop and drain **all** writers and background jobs, including retries and retention, and keep them fenced through verification. Run one importer. Use the same authority environment, scope and embedding model configuration as the source; the command checks the configuration but does not call the embedder. Keep secrets out of arguments.

Choose a new absolute filename in an existing private directory you own (mode `0700`, no symlink components) on a trusted local POSIX filesystem supporting hard links and directory sync. The file and its `-wal`, `-shm` and `-journal` sidecars must not exist, even as dangling symlinks. Do not use an active database or vector path.

```bash
cli="$HOME/.local/share/palimpsest/cli/bin/palimpsest"
args=(opensearch-to-sqlite --namespace my-team --workspace my-project
      --target-db /private/recovery/facts.sqlite3)
# Only for a completed SQLite-origin import:
# args+=(--forward-checkpoint /private/import.json)
"$cli" migrate "${args[@]}"
```

The default `dry_run` uses search-visible totals and realtime reads. It does not refresh or write. Check the cluster and index UUIDs, model, scope, destination and `planned_count` against your inventory. Review the mapping below before using the returned `plan_id`:

```bash
"$cli" migrate "${args[@]}" --apply "$PLAN_ID" --writers-stopped
```

`--writers-stopped` is your confirmation, **not a lock**. Apply refreshes the source and repeats the full checks before staging and before publication. Inexact totals, partial shards, duplicate IDs, mismatched sequence numbers, a changed plan or failed SQLite readback prevent publication. A previously invisible write can invalidate a preview. Investigate and preview again rather than bypassing the fence.

## What to verify

The new SQLite Store has a fresh database identity. It keeps **OpenSearch IDs** (not original pre-import SQLite IDs), scope, content, source and category. `updated_at` becomes `created_at`; `valid_from` becomes `t_valid` without rounding, including a checkpoint-proven null start. Facts are active and ownerless with ordinary SQLite `legacy` provenance, not newly attested evidence. SQLite entity links and full-text search are rebuilt and checked. Native vectors, model, creation digests and concurrency tokens are validation inputs, not SQLite enrichment, retry receipts or provenance. Retain the source and any forward checkpoint.

Require `status: verified`, matching `planned_count` and `verified_count`, and an independent scoped read before any manual client change. Publication links the verified, private (`0600`) staged database into place without replacement. There is no overwrite or resume mode. If interrupted, inspect the directory privately: a completed file can exist even if the final sync or report failed, and a crash may leave a `.reverse-` staging directory. Keep clients on the original authority until reconciled. Never run both writers or assume later writes will replicate back.
