# Read-only maintenance review

For OpenSearch, supply a dedicated read credential through `PALIMPSEST_REVIEW_READ_TOKEN` and run `python -m palimpsest.maintenance --endpoint "$MCP_URL" --namespace "$NS" --workspace "$WS" --limit 100`. The limit counts inspected records. Pages are not a transactional snapshot. The reviewer compares general, fact and preference records marked `active` within the same source and category. Active status does not establish that a claim applies at the time of review. Age measures time since the last update. The report preserves `updated_at` and sets `valid_from` to `null`: the browse response does not establish when the claim took effect. Competing values can trigger contradiction review, but update order alone never suggests that one supersedes another. No candidate promotion without SQLite consent receipts. No writes. Treat identifiers and fingerprints as private.

## Local SQLite maintenance review

Run as an authorized local database operator. SQLite mode requires an existing Store and explicit scope and makes no network calls.

```sh
python -m palimpsest.maintenance --db "$DB" --namespace "$NS" --workspace "$WS" --limit 100
```

The JSON report contains IDs and fingerprints, not claim text or raw source locators. Treat it as sensitive: hashes can reveal equality. It reads one schema-validated snapshot. The newest 1–200 rows (default 100) per input stream are considered; `truncated` means the windows did not exhaust matching rows. Candidate consent checks can further shorten the output. This is not a full inventory.

- Facts and active preferences: exact namespace and workspace, global/workspace visibility only, current knowledge access and temporal eligibility, up to 4096 characters. Comparisons stay within owner, visibility, category and type. Exact text groups propose **consolidation of references**, keeping every original. One representative per group is compared. Near duplicates use word-set Jaccard ≥0.8 and at least four common words, with a small negation guard.
- Contradiction review flags simple English subject + is/are/uses/prefers value changes or matching phrases after stripping negation. Different validity times and the same source also suggest checking supersession (`ids` older first). These heuristics can miss paraphrases or flag compatible values. A newer statement does not automatically win.
- Fact decay suggests revalidation after 180 days from validity or successful revalidation. `freshness_weight` halves every 180 whole days. Neither ranking nor stored trust changes.
- Promotion is a **review referral** only for pending, unexpired canonical extracted candidates with matching explicit consent at capture and now, checked with the existing receipt and consent guards. Legacy implicit consent and sibling proposals are excluded. Inspect the exact claim and receipt using `candidate-inspect` and `candidate-explain` in the same scope. Only the existing human approval workflow may promote it, subject to fresh checks.

`confidence` measures the rule match, never truth: exact equality or verified promotion prerequisites 1, near match Jaccard, negation 0.8, competing values 0.6, possible succession 0.5, decay 1 minus freshness weight. Use `evidence` to locate originals by ID via `inspect` and `provenance-inspect`. Check context, source and revisions before any separate correction or revalidation.

To withdraw a proposal from a fresh report, append `--dismiss "$ID"` using `undo.remove`; repeat for more IDs. Omit the flag to restore it. IDs bind the scope, action and evidence fingerprints; stale or unknown IDs fail closed. This reverses review choices only, not independent writes made elsewhere.

Tests: `python -m unittest discover -s tests -p test_maintenance.py`.
