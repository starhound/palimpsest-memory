# Storage cost vs recall for compressed embedding tiers

Exploratory, not a release gate. **Retrieval class: full-scan, not budget-compliant** — these
arms scan the whole corpus (single logical read, 984 candidates), so they exceed the protocol's
2-read / 10-candidate / 150 ms budget by construction. The numbers are usable for encoding size
and recall trade-offs on a fixed corpus and are **not** comparable to any bounded arm. Harness:
`benchmarks/bench_storage_encodings.py`.
Raw output: `benchmarks/storage_encodings_results.json`.

Synthetic data only — 768-d unit vectors from 200 latent topic centroids plus
Gaussian noise (σ=0.55), 200 queries, exact fp32 top-10 as ground truth. No
production vectors are read. Byte costs are payload bytes per memory; build time
and latency are reported separately.

| arm | B/memory | 10k MiB | recall@10 (10k) | recall@10 (100k) | p95 ms (10k → 100k) |
|---|---:|---:|---:|---:|---|
| dense fp32 | 3,072 | 29.3 | 1.000 | 1.000 | 0.14 → 13.5 |
| dense fp16 | 1,536 | 14.6 | 0.999 | 0.999 | 19.5 → 150.6 |
| int8 scalar | 772 | 7.4 | 0.9725 | 0.9605 | 5.3 → 68.0 |
| binary sign | 96 | 0.9 | 0.111 | 0.064 | 1.9 → 19.0 |
| sparse top-64 | 192 | 1.8 | 0.027 | 0.008 | 11.9 → 92.4 |
| BSC 8,192-bit | 1,024 | 9.8 | 0.4295 | 0.3645 | 27.6 → 208.9 |
| int8 + fp32 rerank top-100 | 772 (int8) / **3,844 with fp32 retained** | — | 1.000 | 1.000 | 5.4 → 67.9 |

## Findings

1. **int8 is the only encoding that trades space for a small, measurable recall
   loss**: 4× smaller than fp32 for 2.75 % (10k) / 3.95 % (100k) recall@10 loss.
2. **int8 is a lossless candidate generator for an fp32 rerank.** Its top-100
   contained every exact top-10 neighbour in both sizes (`candidate_recall_ceiling
   = 1.0`), and reranking those 100 candidates restored recall@10 to 1.000.
3. **The rerank only pays if the fp32 originals already exist.** int8 plus
   retained fp32 costs 3,844 B/memory — 25 % *more* than storing fp32 alone. The
   saving is real only when the fp32 vector is already the canonical record (as in
   Palimpsest, where the embedding is stored once and the int8 tier is a derived
   search index that must invalidate on source revision/deletion).
4. **fp16 is not worth a tier**: half the bytes, no recall gain, and no speed.
5. **Sign-bit binary and BSC are not compression formats for dense recall.**
   binary at 96 B collapses to 0.11/0.06; BSC at 1,024 B reaches 0.43/0.36 because
   its 8,192-bit projection is a different representation, not a quantization of
   the 768-d vector. BSC's role in this engine is association, not codec.
6. **Sparse top-64 is unmeasured, not refuted.** The synthetic corpus has no
   lexical sparsity, so magnitude top-k captures noise. It needs a text corpus
   before it means anything.

## Latency caveat

The latency column is **not** a fair encoding comparison. numpy dispatches fp32
matmul to BLAS (`sgemm`) and the int8/int16 paths to generic integer matmul, so
fp32 looks artificially fast and int8 artificially slow. Bytes and recall are the
transferable numbers here; latency must be measured again on the real index.

## Protocol notes

Reporting follows `benchmarks/recall-protocol.md`: index construction and bytes are
reported separately from query latency, p50 and p95 are both recorded, and every
arm sees the identical corpus, queries and snapshot. Deletion/revision
invalidation is out of scope for this harness: the derived int8 tier must be
invalidated by source revision and deletion before it can serve evidence.
