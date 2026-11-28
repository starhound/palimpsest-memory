# Degraded authoritative-store read-only mode

The service can start in an operator-selected degraded read-only mode when the authoritative SQLite store must remain untouched. Mode configuration is a separate private sidecar next to the database; it is never stored in or migrated into the authoritative database.

## Select and inspect the mode

The normal service mode is the default when no sidecar exists. The default configuration path is `<database>.service-mode.json`; `PALIMPSEST_SERVICE_MODE_FILE` selects a different private sidecar path before startup. An administrator can set the desired mode with the local CLI:

```sh
python -m palimpsest.cli --db /path/to/memory.sqlite3 --workspace production \
  service-mode-configure --desired-mode degraded_read_only \
  --reason "authoritative store incident 123" \
  --expected-revision 0
```

Set `PALIMPSEST_TOKEN` in the CLI environment or pass `--token` to the subcommand. The sidecar directory must exist, belong to the service account, and not be group or world writable; the sidecar and lock are owner-only. Mode updates require a live registry credential with the admin role in the database workspace, a bounded reason, and the current sidecar revision. The private sidecar records the schema version, desired mode, reason, timestamp, actor identity, and a bounded history of changes. Updates use a lock, compare-and-swap revision, private file permissions, and atomic replacement. A caller-provided role or scope field does not grant access.

The response reports both `effective_mode` and `desired_mode`, plus `restart_required` and `new_writes_refused`. Setting `degraded_read_only` immediately fences new dispatches and direct Store writes in already-running processes. Each Store write holds a shared sidecar lock through commit; a mode change waits for admitted Store transactions to finish before it atomically changes the desired mode. Thus writes admitted before the transition may commit, and the administrator call does not return until they finish. No rollback or cancellation of an admitted transaction is claimed. New writes after the change are refused across processes. Restart to apply the mode to SQLite itself; degraded startup uses `Store(read_only=True, initialize=False)`, so missing databases are refused and no core or extension schema creation, migration, credential bootstrap, audit write, or derived-state write occurs.

Changing from degraded mode back to `normal` does not enable writes in processes that were opened with a physically read-only SQLite connection. Restart those processes before resuming writes. A running process that started in normal mode reports `effective_mode: normal` while the desired degraded mode is active, but `new_writes_refused: true` until restart.

`service-mode-read` returns the full configuration, including its recorded reason and actor. The command authenticates its token against the existing credential registry and requires an admin credential. Authenticated health responses expose only the effective and desired modes, whether a restart is required, and whether writes are enabled.

A normal, unconfigured Store can still use a group-writable project directory.
Operator mode cannot be enabled at that location: configuration refuses, and
status reports `mode_configurable: false`. Existing sidecar or lock state is
never ignored to obtain normal mode. Select an owner-controlled, protected
operator directory before startup to use the cross-process fence. Moving that
trust boundary or changing directory permissions while writers run requires
stopping and restarting the managed processes; it is not an atomic mode change.

## Read and write behavior

Schema admission and credential authentication remain required. Reads run against the admitted SQLite snapshot. Every mutating operation is refused by the Service boundary after contract/authentication/scope checks but before operation handlers, provider work, cleanup, or audit attempts. The refusal uses code `degraded_read_only` and HTTP status 503 (MCP reports an explicit tool error); the handler and provider work are never entered. These refused requests do not append Store audits or activity-stream records because the authoritative Store is read-only. The durable operator sidecar records mode changes and reasons, not request-level denials. The canary tripwire fails closed if it would need a write to report a suspicious result.

The operator sidecar is the sole configuration exception: authenticated administrators may set the *desired* mode while Store writes are fenced. This writes only the sidecar. A normal-mode process applies the write fence immediately; a physically read-only process needs restart to resume writes after normal mode is selected. No production activation is implied by this feature.

An ingestion transaction’s existing monotonic deadline also bounds waiting for the operator sidecar writer fence. Deadline expiry refuses admission before opening its SQLite transaction; the mode transition still waits for writes already admitted.
