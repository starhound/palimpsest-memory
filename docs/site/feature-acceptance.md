# Feature acceptance

This page explains what the selected feature-family gate proves and preserves a separately labeled historical summary. It is not a release badge or an inventory of production capabilities; see the [engine inventory](development.md#engine-facet-inventory) for source paths and gaps.

## Public-base local receipt

A clean, isolated checkout at `14668237d17816b075e2706474c03493dffbe968` (version 0.14.8, Python 3.14.4) ran the commands below. The report selected 713 distinct tests across 18 families: 712 passed and one was skipped. The one skip was in `ci-runner-boundaries`, for a study revision not included in the public snapshot. Its unittest process exited 0; the feature-family runner correctly exited 1 because it requires zero skips. Seventeen families passed; no `ResourceWarning` was detected in the family logs. The renderer produced a summary without changing the checkout. This is a local selected-contract receipt, not a full-suite, hosted CI or release result.

## Historical summary: 0.13.10

The following counts were reported before the public source snapshot. The tested revision and original per-family logs are not included here. These numbers are historical, not reproducible on this checkout and not acceptance results for the current release.

| Family | Executed tests | Skipped | Result |
|---|---:|---:|---|
| durable-evidence | 42 | 0 | pass |
| reviewed-capture | 20 | 0 | pass |
| conflict-and-freshness | 14 | 0 | pass |
| retention-and-forget | 50 | 0 | pass |
| working-context | 17 | 0 | pass |
| outcome-learning | 7 | 0 | pass |
| code-intelligence | 31 | 0 | pass |
| public-adapter-contracts | 95 | 0 | pass |
| recovery | 54 | 0 | pass |
| derived-backend-fixtures | 63 | 0 | pass |
| repository-ingestion-bounds | 44 | 0 | pass |
| native-bsc-memory | 17 | 0 | pass |
| source-indexing-and-access | 73 | 0 | pass |
| source-account-connectors | 47 | 0 | pass |
| sphere-representation-and-activity | 28 | 0 | pass |
| bounded-mcp-draining | 26 | 0 | pass |
| deployment-planning | 8 | 0 | pass |
| ci-runner-boundaries | 14 | 0 | pass |

Total: 650 tests executed, 0 skipped; 650 distinct tests selected. Overall: **pass**.
Resource warnings: none observed.

## Reproduce the measurement

To measure the current checkout, start from a separate clean clone with the [suite prerequisites](development.md#full-suite-preflight). The report directory must not exist and should be outside the checkout. Do not overwrite the historical summary with the renderer output.

```bash
python3 scripts/validate_feature_acceptance.py --output /new/local/acceptance-report
python3 scripts/render_feature_acceptance.py --report /new/local/acceptance-report/report.json --output /new/local/feature-acceptance.md
```

`scripts/validate_feature_acceptance.py` defines the current matrix. It refuses a non-clean checkout and records the source commit and tree, runner digest, selected test IDs, exit status, counts, warnings and log digests. A skipped, timed-out or failed family does not pass the gate. The renderer rejects missing source identities, duplicate tests and inconsistent success claims. Keep the JSON and original synthetic logs together; digests identify evidence, not who ran it. See [receipts](evidence.md#citations-and-receipts) before publishing an excerpt.

## Acceptance boundaries

- These are selected contract regressions, not every input, transport or deployment combination. A skipped test does not count as exercised acceptance.
- Provider and derived-backend fixtures do not establish live vendor acceptance or production activation.
- Sphere tests cover representation and activity contracts. Browser appearance and interaction require the separate UI checks.
- Connection lifecycle warnings remain visible even when assertions pass.
- Agent task benefit, citation quality, latency at scale and release/deployment gates require separate measurements.
- These tests use temporary fixtures; they do not authorize production ingestion or change production configuration.
