# Shared vector validation

Numeric validity, vector compatibility and record authority are different
checks. A valid vector is never proof that its source is current or authorized.
In SQLite mode, enrichment failure leaves deterministic hybrid retrieval
available; in [OpenSearch authority mode](opensearch-memory-authority.md#retrieval-behavior)
an invalid required embedding fails the write or hybrid query instead.

## Admitted inputs

- Components must be Python integers or floats, not booleans, numeric strings, bytes or mappings. Inputs must be finite with a nonzero finite norm.
- Normalization consumes at most 65,537 components and refuses more than 65,536 dimensions. The final detection item is not persisted. These are work limits, not quality settings.
- Embedding batch cardinality must be an integer from zero through 1,000. At most `requested_count + 1` provider rows are consumed before cardinality mismatch refusal. A synchronous iterator blocking inside `next()` is not forcibly interruptible.
- Claimed versioned metadata requires a string `source_revision` of at most 4,096 characters. Empty revisions remain supported for legacy source rows; no revision is fabricated.
- Compatibility requires the complete expected model, dimension, normalization, content hash, namespace, workspace, source revision and generation policy, not an arbitrary matching subset.

The component and batch rules are shared, but the record formats are not.
Derived adapters validate the versioned identity envelope against the source
when checking compatibility. OpenSearch authority pins model and dimension in
its dedicated mapping (dimension 1–4096), validates active records at readback,
and checks sequence number and primary term before admitting search hits.
It does not store the derived adapter's identity envelope.

## SQLite behavior

`get()` refuses malformed or nonunit versioned stored vectors without rewriting them; `search()` skips corrupt rows rather than normalizing corrupt versioned data into apparent validity. Search limits reject booleans, nonintegers and values above 1,000 before scanning. Nonpositive integer limits return no results. Keys must be nonempty strings of at most 512 characters without control characters; SQLite encoding also refuses non-UTF8 strings.

Legacy unversioned records remain unversioned. Passing low-level storage validation does not make a legacy record eligible for current-memory retrieval. Migration-stage verification retains its fixed outward verification error on corrupt stage records.

## Verification and limits

See the pinned [validation helpers](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/palimpsest/vector_identity.py)
and [compatibility regressions](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/tests/test_vector_compatibility_contract.py).
Disposable databases, synthetic providers and vendor fixtures test these
boundaries, not semantic usefulness, live vendor acceptance, remote retention
completion or client tail latency. For moving a bounded set of compatible
vectors, see [explicit projection](backend-projection.md).
