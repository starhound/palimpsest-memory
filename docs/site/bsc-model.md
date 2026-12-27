# BSC and other ranking signals

Compare binary similarity, lexical support and learned vectors.

## Understand native BSC / HDC / VSA { #2-understand-native-bsc-hdc-vsa }

![BSC operations: SHAKE-256 symbol encoding, XOR binding/unbinding, lossy majority bundling and normalized Hamming comparison; bounded text scoring is wired into public hybrid retrieval.](assets/diagrams/bsc.svg)

[Open diagram at full size](assets/diagrams/bsc.svg) · The steps and boundaries are explained in the text below.

`palimpsest/holographic.py` implements Binary Spatter Codes (BSC), a binary form
of hyperdimensional computing / vector-symbolic architecture:

- **Atoms:** SHAKE-256 deterministically expands a case-sensitive UTF-8 symbol
  into an 8,192-bit code by default (1,024 packed bytes). These are pseudorandom
  codes, **not learned embeddings**. Word, trigram, and versioned literal roles
  occupy separate symbol domains.
- **Binding:** bitwise XOR. Unbinding with the same key recovers the bound vector
  exactly (`(a XOR b) XOR b == a`). XOR alone is commutative; it does not encode
  subject/object order unless distinct roles or positions are supplied.
- **Bundling:** bitwise majority vote; repeated inputs count repeatedly. Even
  ties use deterministic content-derived tie bits. Bundling is lossy and is not
  associative; it is not an exact replacement for storing the source assertions.
- **Similarity:** bipolar Hamming similarity is `1 - 2 * popcount(a XOR b) / d`
  for bit dimension `d`. Independent pseudorandom atoms center near zero. The
  atlas uses normalized distance `popcount(a XOR b) / d` for placement instead.
- **Text encoding:** lowercased alphanumeric words plus character trigrams are
  bundled under `word:` and `trigram:` symbols. Trigrams are taken from the
  space-padded, normalized whole string; repeated occurrences still vote.
  Shared surface forms can produce a signal; synonyms and paraphrases have no
  general recall guarantee. This scorer does not bind, rotate, or decode records.
- **Associative experiments:** `HolographicIndex.associate/recall` binds explicit
  subject/relation/value atoms and compares unbound values to supplied candidates.
  This is not automatic factual extraction or open-ended answer generation.
- **Sequence experiments:** circular bit permutation tags positions before
  bundling. `permute/unpermute` are invertible, while the final bundle is lossy.
- **Cleanup experiments:** an implicit Sylvester-Hadamard codebook and fast
  Walsh-Hadamard transform score codewords without materializing the full matrix.
  Cleanup is against that explicit codebook, not a semantic language model.

**Wired versus available:** Store and public hybrid retrieval share native
`native_hms.score_candidates()` (text encoding and similarity). Dedicated explicit
[role and episode-step operations](bsc-projection.md) expose scoped literal evidence with optional
persistence. The general `HolographicIndex`, lossy `encode_sequence` and Hadamard
cleanup utilities are not default public retrieval, a learned associative corpus
or a persistent compressed authoritative database.

Direct Store scoring normalizes lexical score by the candidate-batch maximum
and maps bipolar BSC similarity to `[0, 1]`. It weights lexical, BSC and entity
scores at `0.50`, `0.35` and `0.15`, then weights the result at `0.95` with `0.05`
for rehearsal (`min(count / 10, 1)`). No eligible evidence means abstention, not
a zero-confidence guess. These are ranking heuristics, not probabilities or
evidence of improved task completion. The [atlas](brain-map.md) shows returned
ranks separately from projected code distances; [activity receipts](graph-activity.md)
observe selected boundaries, not ranking traversal or hidden agent reasoning.

## Put the other mechanisms in context { #3-put-the-other-mechanisms-in-context }

- **Evidence eligibility:** principal-derived namespace/workspace, visibility,
  provenance, temporal applicability, deletion and unresolved-conflict rules,
  query support and retention constrain candidates before optional ranking.
- **Bounded relationships:** explicit typed entity/edge evidence and bounded
  traversal can connect claims; shared names do not establish arbitrary predicates.
- **Corrections:** prior revisions remain linked to successors with immutable
  correction-event content hashes. Newer timestamps alone do not select truth.
- **Explicit expansion:** reviewed finite aliases, including opt-in ticket
  `next action`/`next_action` equivalence, are not broad semantic paraphrasing or
  global identifier normalization. Literal/path/context refusal rules remain.
- **Embeddings:** explicitly configured provider vectors are derived, identified
  by model/dimension/content/scope/revision and checked for compatibility. No
  positive signal or provider failure preserves a deterministic fallback.
  Retrieval does not authorize automatic production backfill.
- **Trust/rehearsal:** explicit cited feedback and event counts are stored;
  unknown trust is not a positive confidence measurement. Feedback does not
  bypass scope/provenance constraints.
- **Code evidence:** Python AST and optional tree-sitter indexing produce
  revision/path/line/hash-grounded snippets, not whole-program correctness proof.
- **Audit/recovery:** operation-specific replay, signed checkpoints where
  configured, schema admission and identity-bound restore provide bounded
  integrity evidence. NFS is not suitable for live SQLite storage.

[← Techniques](engine-techniques.md) · [Next: Persistent BSC and literal recall →](bsc-projection.md)