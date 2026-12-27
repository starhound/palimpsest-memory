# Cognition operator checks

**Keep nonlexical discovery off for routine use.** It found more paraphrases with no shared terms, but returned hits on every negative question without rejection. Rejection suppressed many correct matches too. The experiment is not a confidence guarantee.

## Run a private trial

Use an isolated installation and synthetic records first. Follow [the working-set example](cognition-working-set.md) and [token search](cognition-discovery.md) to configure the pinned local encoder, choose a dedicated sidecar, authenticate and bind 1–32 current records. Use a native registry credential or a scoped read-only loopback MCP credential, never a cluster password. Keep the input, output and sidecar private. The local candidate retains the base version: verify its SHA-256, not just its version string.

With the Bash `opts` array from the binding example, compare the same query before and after opting in:

```bash
printf '%s\n' '{"semantic":true}' | palimpsest-cognition token.index --confirm "${opts[@]}"
printf '%s\n' '{"query":"boat departure"}' | palimpsest-cognition token.search "${opts[@]}"
printf '%s\n' '{"query":"boat departure","semantic":true}' | palimpsest-cognition token.search "${opts[@]}"
printf '%s\n' '{"query":"boat departure","semantic":true,"abstain":true}' | palimpsest-cognition token.search "${opts[@]}"
```

Indexing stores local token vectors and, only on request, summaries and shared partitions. Search must opt in separately. Discovery probes up to three cells, selects at most five semantic candidates within ten total and returns at most five hits. These limits do not bound source rechecks. `retrieve` with `semantic:true` selects the existing routed token provider, not this experiment. No agent, UI, background capture or default retrieval setting changes.

Do not combine either discovery option with explicit `candidates`. A missing partition model leaves lexical candidate selection; with rejection enabled, missing score evidence yields no hits. `abstained:true` means the rule discarded a nonempty ranking. It gates the list on the first result, not every hit. Check citations before use. An unavailable response is not evidence of absence.

## Stop, revoke or rebuild

Omit both flags to stop using discovery. For a clean reset, run `printf '%s\n' '{}' | palimpsest-cognition forget --confirm "${opts[@]}"` while the binding credential is valid. This discards the **whole local working set**, not the source. Rebind only approved records. Database deletion does not guarantee physical erasure or remove backups.

Rotation preserves the native principal but changes the credential binding. The old credential stops working; the replacement must use a fresh sidecar. A revoked credential cannot be rotated. Reusing an agent name in another deployment does not grant access. After emergency revocation, quarantine the old directory and follow local secure disposal policy rather than restoring credentials to read it.

When an authenticated snapshot loses a pinned revision, the sidecar discards shared partitions before token ranking and retires invalid token rows on stable cleanup. Rebind a current set to rebuild. Generic authority failures withhold results but cannot prove deletion. Commit cleanup in Python or it rolls back with the transaction.

## Measured quality: joint target missed

The same 200 synthetic cases were reused, not a fresh blind test. These are callback-based bounded retrieval measurements with MiniLM, not end-to-end CLI timings or real-user results.

| Candidate selection | Recall@5 | Zero-overlap hits | False returns | p95 |
| --- | ---: | ---: | ---: | ---: |
| Lexical | 103/150 | 3/50 | 50/50 | 16.8 ms |
| Discovery | 143/150 | 43/50 | 50/50 | 19.4 ms |
| Discovery with rejection | 99/150 | 6/50 | 4/50 | 19.7 ms |

No arm reached 85% recall, zero false returns and p95 below 150 ms together. The frozen rule requires top MaxSim plus four times its centered-summary cosine to exceed 2.5134. On the separate small development set it kept only 12/60 positives at zero false returns. A fresh blind evaluation and explicit approval are needed before changing defaults.
