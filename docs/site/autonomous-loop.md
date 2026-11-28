# Autonomous-loop task receipts

The optional `palimpsest-loop` command records a task's local owner lease,
verified checkpoints, and progress/delivery receipts. Nothing starts this flow
automatically: it has no scheduler, watcher, daemon, network listener, or
notification sender. Every command requires an explicit task-local `--state-dir`.

Use it only when a human or an external coordinator already runs and verifies
the work. It is not a memory capture mode, a Hermes plugin, or an SQLite or
OpenSearch requirement. A safe first check is `palimpsest-loop --help`; from
source, use `python -m palimpsest.autonomous_loop --help`.

All participants for a repository must use the same canonical state directory
to share the ownership fence. Separate state directories are independent; this
is not a distributed GitHub issue lock. GitHub assignee reconciliation is a
read-only eligibility check, and an unknown remote-host process is never assumed
dead. Do not point this CLI at another coordinator's existing state format.

The state directory must be a real directory owned by the current account with
mode `0700`; existing public/shared directories are refused. Its lock must be
an owner-private regular file; symlinks and FIFOs are refused before locking.
State is JSON stored with mode `0600`, written by fsync plus atomic rename while
a POSIX file lock serializes writers. The lease records the issue, repository,
owner, owner process identity, expiration time, worktree, and full Git head. A
checkpoint records the last passing milestone and its head. Keep the returned
owner token private; it authorizes checkpoint updates for that issue.

## Claim and checkpoint

Run from a trusted worktree with `gh` already authenticated and a deliberate
task-local state directory. Claiming performs a
read-only `gh issue view` request. A closed issue or an issue assigned to someone
else is refused. The owner PID must be live on this Linux host; provide the PID
of the long-running task owner, not the short-lived CLI process.

```sh
python -m palimpsest.autonomous_loop \
  --state-dir /absolute/path/task-state claim \
  --issue 273 --repo example-org/example-repo --owner example-org \
  --owner-pid "$TASK_OWNER_PID" --worktree /absolute/path/worktree \
  --head "$(git rev-parse HEAD)" --lease-seconds 900
```

The JSON response includes an `owner_token`. After verifying a milestone at a
specific full commit SHA, record it with:

```sh
python -m palimpsest.autonomous_loop \
  --state-dir /absolute/path/task-state checkpoint \
  --issue 273 --owner-token "$OWNER_TOKEN" \
  --milestone focused-tests-passed --head "$VERIFIED_HEAD"
```

Checkpoints refuse stale tokens, expired leases, or owner processes whose Linux
PID/start-time identity no longer matches. `show --issue 273` reads the saved
task state without creating it.

Long-running owners renew before expiry with `renew --issue 273
--owner-token "$OWNER_TOKEN" --lease-seconds 900`. Renewal refuses expired
leases, so an owner cannot resurrect ownership after a recovery decision.

## Recover an interrupted owner

Recovery is explicit. It requires an expired lease, checks the original owner
process identity, then reads the current GitHub issue state and assignees before
changing ownership. A still-live process, remote lookup failure, changed
assignment, unknown/remote process host, or repository mismatch refuses
recovery. A closed issue is marked
completed and cannot be reclaimed. An open issue with a dead owner becomes
reclaimable; the prior verified milestone remains intact. Claiming again creates
a new owner token. The workflow is Linux/POSIX-specific because process identity
and cross-process locking use `/proc` and `flock`.

```sh
python -m palimpsest.autonomous_loop \
  --state-dir /absolute/path/task-state recover \
  --issue 273 --repo example-org/example-repo
```

## Record execution separately from delivery

Each run starts with independent execution, productive-delta, blocker, test, and
delivery fields. Recording an outcome does not send or claim delivery. A
no-progress or blocked outcome requires a named blocker. A delivered improvement
requires a productive delta and passing test result; delivery failure remains a
failed delivery even after a commit and passing tests. A blocked report may be
acknowledged as delivered while `delivered_improvement` remains false.

```sh
python -m palimpsest.autonomous_loop --state-dir /absolute/path/task-state \
  start --issue 274
# Copy the emitted run_id into RUN_ID before the following commands.
python -m palimpsest.autonomous_loop --state-dir /absolute/path/task-state \
  progress --run-id "$RUN_ID" --outcome blocked --blocker 'upstream review pending'
python -m palimpsest.autonomous_loop --state-dir /absolute/path/task-state \
  test --run-id "$RUN_ID" --result not_run
python -m palimpsest.autonomous_loop --state-dir /absolute/path/task-state \
  delivery --run-id "$RUN_ID" --status acknowledged --kind blocked_report
```

For a productive run, use `--outcome productive --summary '...' --commit-sha
"$COMMIT_SHA"`, record the test result, and record delivery with `--kind
improvement`. The commit SHA is stored with the progress receipt. Delivery status is
an operator-entered receipt of an independently completed delivery attempt. The
CLI never posts an issue comment, sends a notification, edits external
coordinator state, runs code, or changes a worktree. Runs are immutable after
each individual field is set; a delivery outcome is one-use and cannot be
silently retried or overwritten.

These records are local workflow evidence, not proof of a merged PR, release,
deployment, or production readback. Keep those states separate and verify them
through the project's normal guarded gates.
