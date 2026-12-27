# Pattern separation

`episodes.separate` compares the explicitly bound working set, up to 64 pairs. It can help distinguish similar text when dates, versions, numbers, entities or polarity differ. `similarity_threshold` is optional. This operation does not merge records or decide which source is true; inspect the cited source memories before acting.

Separation is bounded by the working set and current source eligibility. It is not automatic discovery and does not expand authorization. This is a subset operation: only remaining readable, exactly pinned revisions may participate. See [consent, invalidation and forget](cognition-lifecycle.md).

## See why two close matches stay separate

In the [working-set example](cognition-working-set.md#a-complete-correction-and-forget-example), insert these lines inside the transaction just before `forgotten = write("forget")`:

```python
pair = cog.run(db, source, "episodes.separate", {})["pairs"][0]
print(pair["relation"], pair["merge_safe"], pair["reasons"])
```

For `Cedar release 1.0.0` and `Cedar release 1.1.0`, the result is `near_twin False ['versions']`. The wording is nearly identical, but the version is exactly the part that changed. Use the timeline and the cited revisions to decide which statement applies.

For other operation inputs, see the [operation catalog](cognition-reference.md#operation-catalog).