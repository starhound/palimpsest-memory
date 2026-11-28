# Shared vector validation

Derived indexes are not memory authority. Rejection must leave deterministic memory retrieval available.

## Admitted inputs

- Components must be Python integers or floats, not booleans, numeric strings, bytes or mappings. Inputs must be finite with a nonzero finite norm.
- Normalization consumes at most 65,537 components and refuses more than 65,536 dimensions. The final detection item is not persisted. These are work limits, not quality settings.
- Embedding batch cardinality must be an integer from zero through 1,000. At most `requested_count + 1` provider rows are consumed before cardinality mismatch refusal. A synchronous iterator blocking inside `next()` is not forcibly interruptible.
- Claimed versioned metadata requires a string `source_revision` of at most 4,096 characters. Empty revisions remain supported for legacy source rows; no revision is fabricated.
- Compatibility requires the complete expected model, dimension, normalization, content hash, namespace, workspace, source revision and generation policy, not an arbitrary matching subset.

## SQLite behavior

`get()` refuses malformed or nonunit versioned stored vectors without rewriting them; `search()` skips corrupt rows rather than normalizing corrupt versioned data into apparent validity. Search limits reject booleans, nonintegers and values above 1,000 before scanning. Nonpositive integer limits return no results. Keys must be nonempty strings of at most 512 characters without control characters; SQLite encoding also refuses non-UTF8 strings.

Legacy unversioned records remain unversioned. Passing low-level storage validation does not make a legacy record eligible for current-memory retrieval. Migration-stage verification retains its fixed outward verification error on corrupt stage records.

## Verification and limits

The next-25 core regressions use disposable local databases and synthetic providers. Safeguards do not establish improved semantic task performance, live vendor acceptance, remote retention completion or reliable client tail latency. No production backfill or schema conversion is performed by these changes.
