# Your first memory

Try this after the [Bash installation](setup-cli.md). You’ll save a proposed step in a disposable SQLite database, check that it **cannot** be recalled yet, then approve it and read it from a fresh process. No agent account or external service is needed.

Use one Bash terminal throughout. This example does not change your agent configuration. If you installed elsewhere, set `bin` to that environment’s `bin` directory.

## 1. Create a sandbox

```bash
bin="$HOME/.local/share/palimpsest/cli/bin"
demo=$(mktemp -d)
db="$demo/trial.sqlite3"
"$bin/palimpsest-cli" --db "$db" health
```

Look for `status: ok`, `integrity_check: ok`, and `active_facts: 0`. Stop if there are existing facts. Keep this database separate from your actual workspace.

## 2. Propose a step

```bash
"$bin/palimpsest-cli" --db "$db" ingest-turn onboarding session-1 turn-1 \
  'Remember that Cedar | step:0 | Verify backup' --request-id capture-1 > "$demo/input.json"
id=$("$bin/python" -c 'import json,sys; print(json.load(sys.stdin)["candidate_id"])' < "$demo/input.json")
"$bin/palimpsest-cli" --db "$db" candidate-inspect "$id"
"$bin/palimpsest-cli" --db "$db" bsc-sequence-recall Cedar
```

The proposal should be `pending`. The search should report `insufficient_evidence`. This is the expected result: capturing a message does not approve the claim. `step:0` explicitly marks the first position; this query does not infer event order from timestamps.

## 3. Review, approve and check a different question

Only proceed if the candidate says `Cedar | step:0 | Verify backup` and the scope is the sandbox you just created.

```bash
"$bin/palimpsest-cli" --db "$db" candidate-approve "$id" --request-id approval-1
"$bin/palimpsest-cli" --db "$db" bsc-sequence-recall Cedar
"$bin/palimpsest-cli" --db "$db" bsc-sequence-recall Unknown
```

| Query | Expected result | What to inspect |
| --- | --- | --- |
| `Cedar` | `supported`, one result | `value` is `Verify backup`; `citation.fact_id` matches the approved `memory_id`. |
| `Unknown` | `insufficient_evidence`, zero results | There is no eligible sequence for this name. |

Each command starts a separate process. A successful result proves the local record persisted, not that a particular agent is connected. Remove only the temporary directory printed by `echo "$demo"` when you’re finished.

Next: [connect an agent](agents.md), [correct a fact](memory.md), or [investigate a different result](troubleshooting.md).