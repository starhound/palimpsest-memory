# Procedures, outcomes and counterfactuals

**Stable · explicitly recorded.** Procedures describe a versioned plan; outcomes describe observed attempts. They are not executable automation or proof that a recommended action is safe. Bind every contributing record, and let only a trusted observer report outcomes.

## Define and record

Supply `procedure_id` and `version` to every `practice.*` call. `practice.put_procedure` takes `procedure` with `refs`, `preconditions`, ordered `steps` and `alternatives`. `practice.record_outcome` takes an `observation` with `attempt_id`, `context`, `branch_id`, ordered `trace`, `outcome`, `refs`, and `failure_code` for failures.

Then inspect with `practice.get_procedure`, `practice.get_outcome` (include `attempt_id`), or `practice.assess` (include exact `context`). Assessments use the declared context and recorded evidence; they do not generalize beyond that evidence.

```python
plan = {"procedure_id": "label", "version": "v1"}
procedure = {
    "refs": [a], "preconditions": {},
    "steps": [{"id": "fold", "text": "Fold label"}],
    "alternatives": [{"id": "tie", "steps": [{"id": "loop", "text": "Tie label"}],
                      "on_primary_failure": ["torn"]}],
}
observation = {"attempt_id": "first", "context": {}, "branch_id": "primary",
               "trace": ["fold"], "outcome": "failure", "failure_code": "torn", "refs": [b]}
cog.run(db, source, "practice.put_procedure", {**plan, "procedure": procedure}, confirm=True)
cog.run(db, source, "practice.record_outcome", {**plan, "observation": observation}, confirm=True)
report = cog.run(db, source, "practice.assess", {**plan, "context": {}})
```

The example expects `a` and `b` to be full references from a prior bind, and calls to be inside a deliberate transaction. In Python, check each result and roll back the batch on an unwanted status.

## Counterfactuals are not facts

An alternative may list `on_primary_failure` codes. Only unresolved, observed failures in matching context trigger suggestions. A success can link `resolves` to an attempt. Alternatives remain hypothetical; observed rates do not establish safety. Do not let an assessment execute a step or silently change the procedure.

For exact operations and transaction semantics, see [CLI and Python reference](cognition-reference.md). Evidence changes and forget behavior are described in [consent and invalidation](cognition-lifecycle.md).
