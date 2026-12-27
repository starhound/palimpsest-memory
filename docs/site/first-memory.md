# Your first memory

This walkthrough uses a disposable SQLite database. You’ll capture a proposed step, verify it is not recallable while pending, approve it, then check recall from fresh CLI processes. It does not change agent configuration or require an external service.

Use one Bash terminal. After the [Bash installation](setup-cli.md), set the CLI path below; if you installed elsewhere, adjust `bin`. Keep this sandbox separate from real workspace data.

## 1. Create and check a sandbox { #1-create-a-sandbox }

```bash
bin="$HOME/.local/share/palimpsest/cli/bin"
demo=$(mktemp -d)
db="$demo/trial.sqlite3"
"$bin/palimpsest-cli" --db "$db" health
```

**Check:** expect `status: ok`, `integrity_check: ok`, and `active_facts: 0`. Stop if health is not okay or facts already exist. The database stays in the temporary directory printed by `echo "$demo"`.

## 2. Capture a proposal and check pending recall { #2-propose-a-step }

```bash
"$bin/palimpsest-cli" --db "$db" ingest-turn onboarding session-1 turn-1 \
  'Remember that Cedar | step:0 | Verify backup' --request-id capture-1 > "$demo/input.json"
id=$("$bin/python" -c 'import json,sys; print(json.load(sys.stdin)["candidate_id"])' < "$demo/input.json")
"$bin/palimpsest-cli" --db "$db" candidate-inspect "$id"
"$bin/palimpsest-cli" --db "$db" bsc-sequence-recall Cedar
```

**Check:** the candidate is `pending` and recall reports `insufficient_evidence`. That is expected: captured text is not approved memory. `step:0` explicitly marks the first position; this query does not infer order from timestamps.

## 3. Review and approve only the exact proposal { #3-review-approve-and-check-a-different-question }

Inspect the candidate and proceed only if its content is exactly `Cedar | step:0 | Verify backup` and its scope is the sandbox you just created.

```bash
"$bin/palimpsest-cli" --db "$db" candidate-approve "$id" --request-id approval-1
"$bin/palimpsest-cli" --db "$db" bsc-sequence-recall Cedar
"$bin/palimpsest-cli" --db "$db" bsc-sequence-recall Unknown
```

**Check:**

| Query | Expected result |
| --- | --- |
| `Cedar` | `supported`, one result; `value` is `Verify backup`, and `citation.fact_id` matches the approved `memory_id`. |
| `Unknown` | `insufficient_evidence`, zero results. |

Each command starts a fresh process. A successful read shows that the local record persisted; it does not prove an agent is connected. When finished, remove only this sandbox with `rm -rf -- "$demo"` after confirming `echo "$demo"` names the temporary directory you created.

Next: [follow the full capture-to-retention lab](guides.md#disposable-capture-to-retention-lab), [connect an agent](agents.md), [correct a fact](memory.md), or [investigate a different result](troubleshooting.md).
