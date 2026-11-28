# Offline snapshot verification and comparison

These are offline **corpus** snapshots for reviewed synthetic fixtures, not SQLite backup evidence, OpenSearch index snapshots, release attestations or record retention receipts. Hashes establish internal integrity, **not authenticated origin**. A caller can mint a consistent report; neither verification nor comparison promotes its data to memory or executes conversations. For durable data, use [backup and recovery](recovery.md).

## Create a synthetic fixture artifact

```bash
PYTHONPATH=. python scripts/snapshot_corpus.py --corpus /local/fixtures/reviewed.json --output /local/artifacts/snapshot.json
```

Review the source file for synthetic-only content first. The creation script takes
an explicit input, writes to a new path (or stdout if `--output` is omitted), and
does not run an evaluation. A passing verify result does not establish who
reviewed the fixture or certify semantic retrieval, release or runtime behavior.

## Verify

```bash
python -m palimpsest.corpus_snapshot verify /local/artifacts/snapshot.json
```

Verification requires supported schema, runner and safety-policy versions, well-formed commit and hash identifiers, a boolean dirty-tree flag, a matching snapshot hash, matching normalized corpus hash and truthful included/excluded counts. Included records and exclusions must have unique sorted IDs and cannot overlap. All included texts pass the existing synthetic corpus safety checks. Excluded text is absent from snapshots and cannot be reconstructed or verified from them.

The input must be an explicit `.json` file with no symlink path components, at most 2 MiB, strict UTF-8 JSON without duplicate keys or nonfinite numbers. There is no filesystem crawling, provider call or Store connection. Checks are bounded reads but not a hostile-filesystem sandbox: path races under a malicious concurrent filesystem actor are not claimed prevented.

Pure corpus normalization now enforces the same 1 MiB encoded input cap as file loading and a maximum of 1,000 records and 1,000 exclusions. The encoded-size check serializes already caller-owned input; it is not a pre-allocation bound on constructing that input.

## Compare

```bash
python -m palimpsest.corpus_snapshot compare /local/artifacts/before.json /local/artifacts/after.json --max-changes 100
```

Both snapshots must first verify. The report separates corpus drift from commit/dirty-tree/runner/detector provenance changes and policy/model/corpus version changes. It reports counts of added, removed and changed effective records, with at most the requested number of record IDs in total (1–1,000). Text and paths are never included. Exclusion reason changes are separate from effective record changes: changing excluded-only policy can alter corpus identity without altering included data.

Exit status is `0` for a valid verify or identical snapshots, `1` for valid comparison with drift, and `2` for invalid/unavailable input. Errors use a fixed JSON reason without paths, rejected fields or corpus text. Commands never modify input files. Equivalent corpus hashes do not imply equivalent runner code; a differing runner hash is explicitly reported.

The regression suite uses synthetic fixtures and disposable local files. It does not establish semantic retrieval benefit or validate real-conversation datasets. No production database or service configuration is changed.

Source: `scripts/snapshot_corpus.py`, `palimpsest/corpus_snapshot.py`, `tests/test_corpus_snapshot.py`.
