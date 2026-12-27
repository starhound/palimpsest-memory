# Git documents on OpenSearch

Use this opt-in path for operator-managed repositories, not as a general source connector. [Check the authority setup](opensearch-setup.md) before enabling sync.

## Operator-managed Git documents

Provision a native `read-write` principal before binding a document source.
Pass `--authority-document-config /path/to/documents.json` and the matching
`--credential-registry-index` to the OpenSearch authority CLI. The config names
approved local repositories, a fixed ref, a dedicated concrete index, and the
exact principal granted access to each source. Use a regular JSON file owned by
the user running the CLI, not writable by group or others. For example:

```json
{
  "repositories": {"notes": "/srv/git/notes"},
  "list_limit": 20,
  "sync_state_dir": "/var/lib/palimpsest/git-sync",
  "sources": [{
    "source_id": "engineering-notes",
    "alias": "notes",
    "ref": "refs/heads/main",
    "index": "palimpsest-engineering-notes",
    "principal": {
      "principal_id": "<ID returned by credential provisioning>",
      "agent": "notes-owner",
      "deployment": "operator",
      "workspace": "default"
    }
  }]
}
```

Initialize the document index once with `--initialize-authority`. To apply a
Git snapshot, set `PALIMPSEST_DOCUMENT_SYNC_TOKEN` from a secret store and run
the same CLI with `--sync-authority-source engineering-notes` instead. Offline
sync requires `sync_state_dir`: a pre-created, maintainer-owned `0700` directory
outside the repository, on a persistent local POSIX filesystem with locking,
atomic rename, and file and directory `fsync`. Use the same directory and user
for every invocation. Preserve the journal and lock files across restarts.

Without a configured Git checkpoint or a saved journal, initial sync requires
an empty dedicated index. The runtime refreshes the exact index, then requires
a complete, exact search total of zero from its primary shards before planning
or writing documents. It does not use replicas to establish emptiness.
The OpenSearch service credential needs refresh permission and unrestricted
visibility of documents in that index; a filtered view is not proof of
emptiness. Keep other writers out during initial sync. The check is not a
writer lock. If the index is populated and the checkpoint is missing, stop and
reconcile the state before choosing a checkpoint; do not guess one.

The journal records the exact base, target, and plan before the first document
write. Sync requires `index.translog.durability=request` (the OpenSearch default).
Do not change index settings during sync or while a checkpoint is pending. The
runtime checks durability before arming a checkpoint, before document writes,
and before confirmation; these checks do not lock index settings or prove that
an earlier asynchronous write reached disk. If settings changed during a sync,
reconcile the index and checkpoint before retrying.

Otherwise, if sync fails or returns no receipt, retry with the original config
and state directory, keeping both Git commits available locally. Only after a
receipt is confirmed should you set `indexed_commit` to the returned
`target_commit` to admit a newer snapshot. The CLI never edits the config. If
the journal or required commits are lost, stop and reconcile the index or
rebuild into a new dedicated index. Writes are conditional per document, not a
batch transaction; a read may see partial progress. If a write response was lost
before refresh, replay does not count the revision as unchanged until a
non-realtime read returns the same document version. If it is not yet visible,
the checkpoint stays pending; retry after the index refreshes. Replay does not
rewrite a matching revision or force an index refresh.

To opt into a versioned local journal, add `--sync-authority-checkpoint-history`
to `--sync-authority-source engineering-notes`. The flag is only valid with
that offline sync action and uses the same credential and JSON receipt. Trusted
Python operators can use `OpenSearchDocumentRuntime.sync_source(..., checkpoint_history=True)`.
The versioned journal keeps up to four distinct confirmed plan receipts, including
while a new plan is pending. These identify verified plans, not invocation counts
or current index state.

Without opt-in, the CLI still uses the legacy format. Once a slot is versioned,
writers without history enabled (including older maintainers) refuse it. Keep
passing the flag on retries and future CLI syncs for that slot, and do not upgrade
slots that must remain writable by legacy maintainers. Preserve the same state
directory and lock. There is no automatic downgrade. Remote history is off by
default.

To inspect history without refreshing, run the offline action with the same
OpenSearch workspace, document configuration, native registry, and
`PALIMPSEST_DOCUMENT_SYNC_TOKEN` used for sync:

```sh
palimpsest-mcp-http --storage-backend opensearch \
  --authority-document-config /path/to/documents.json \
  --credential-registry-index credentials \
  --read-authority-sync-history engineering-notes
```

Use the same namespace and workspace options as for sync if they are not the
defaults. The action exits without serving and cannot be combined with
initialization, bootstrap, sync, or the sync history opt-in flag. It prints one
JSON object with `source_id` and `completed`: up to four receipts, each with
`binding`, `base` (possibly null), `target`, and `plan`. An empty `completed`
array means no confirmed plans. The offline reader refuses a missing or busy
maintainer lock without creating or replacing it. Failures exit nonzero without
a JSON receipt.

Trusted Python operators can call `OpenSearchDocumentRuntime.read_sync_history(principal, source_id)`
with a principal authenticated by the native credential registry. This uses
exact source grants and a write-capable role, verifies the configured index
identity, and reads either journal format under the same maintainer lock. It
returns only confirmed plan receipts, not document content or refresh metrics,
and does not invoke Git or ingest documents. The trusted Python default may
create the local lock file; pass `require_existing_lock=True` to refuse a missing
lock. Reading history may sync the state directory but does not rewrite the
journal or mutate OpenSearch.

To expose confirmed plan history on the scoped HTTP MCP server, set
`"expose_sync_history": true` in the same `--authority-document-config` JSON.
This opt-in requires `sync_state_dir` and adds only `source_sync_history(source_id)`;
it does not expose Git sync, filesystem paths, or alternate scopes. The request's
own native bearer must have a write-capable role and the exact source grant.
The tool reads confirmed receipts in journal order and excludes pending plans.
It refuses a missing or busy maintainer lock instead of creating one, and does
not invoke Git, rewrite the journal, or mutate OpenSearch. Reading nonempty
history may sync the state directory to confirm durability.

Python MCP clients can call `AuthorityClient.source_sync_history(source_id)`
against that opt-in server. The client checks the configured scope with its
write credential and uses the same credential for the history request. It
rejects malformed receipts and does not fall back to another credential or
backend. These receipts describe confirmed plans, not the current index state.

When serving, the granted principal can call `source_documents` and
`source_document`. Neither tool accepts filesystem paths or Git refs. Reads
recheck current ACLs, and withdrawn documents are not returned. The list is
bounded and reports `truncated` when it finds more candidates than the limit.
Git sync is not exposed as a remote write tool. These tools do not make indexed
documents part of ordinary memory recall.

For the scoped OpenSearch HTTP MCP server, set `"expose_sync_status": true`
explicitly in the JSON passed to `palimpsest-mcp-http --storage-backend opensearch
--authority-document-config /path/to/documents.json --credential-registry-index credentials`.
The setting defaults to false and requires `sync_state_dir` when true. It adds
only `source_sync_status(source_id)`; the existing tool schemas are unchanged.
The request's own native bearer credential must have the exact source grant and
an `admin` or `read-write` role. The server does not substitute the offline
sync token or elevate a read credential. No remote sync or history action is added.

The response contains only `source_id` and `confirmed_target_commit`. The latter
is the existing confirmed checkpoint's Git target, or null if no checkpoint is
confirmed or a plan is pending (even if the journal retains older receipts).
The remote reader requires the maintainer's existing lock file. If that lock is
missing or busy, the request fails without creating or replacing a lock file.
From a loopback MCP client, call `AuthorityClient.source_sync_status(source_id)`
with the dedicated write credential configured on the client. It verifies the
writer role and authority scope before requesting status, accepts only the
matching source ID and a full Git commit ID or null, and does not retry or
fall back to another operation. Server opt-in and the source grant still apply.
Trusted Python callers can read it directly via
`OpenSearchDocumentRuntime.read_sync_status(principal, source_id)`; the opt-in
controls MCP registration, not that Python method. The read checks index identity
and uses the journal lock and durability checks. Only a trusted local caller
using the Python method's default may create a local lock file. Neither surface
rewrites the checkpoint, invokes Git, reads documents, or refreshes or mutates
OpenSearch. The result is not live document state, refresh
history, or evidence that document writes were atomic.

To read just the active confirmation without starting MCP, run the same
scoped command and configuration as for offline history, but use
`--read-authority-sync-status engineering-notes` in place of
`--read-authority-sync-history`. It uses `PALIMPSEST_DOCUMENT_SYNC_TOKEN`, the
native registry, and the exact source grant for an `admin` or `read-write`
principal. It checks the configured OpenSearch index identity and does not
require either MCP exposure flag.

The command prints one JSON object with only `source_id` and
`confirmed_target_commit`. With an existing maintainer lock, an absent journal
or pending plan yields `null`, even if older confirmations are retained.
A missing or busy lock, invalid checkpoint, failed durability check, or
failed authorization exits nonzero without a JSON receipt. The command never
creates the lock, invokes Git, reads documents, rewrites the journal, or
refreshes or mutates OpenSearch. It may sync the state directory when reporting
a confirmation. It cannot be combined with history, sync, initialization,
bootstrap, or serving modes, and does not fall back to another operation.
