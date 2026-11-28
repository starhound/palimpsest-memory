# CI runner scale-from-zero probe

The affected public jobs select `PALIMPSEST_CI_RUNNER` when set and otherwise use `ubuntu-24.04`. A routing test checks this workflow policy; it does not observe a runner controller. Run from the repository root with the [test dependencies](development.md#contributing):

```bash
PYTHONPATH=. python -m unittest tests.test_ci_runner_routing tests.test_release_runner_boundaries -v
```

## What would establish scale from zero

A successful job assignment alone is insufficient. To certify a disposable pool, correlate authorized controller and CI observations over the same time window: zero replicas and no eligible registered runner before submission, queued job, scale request, new registration and assignment, completion, and return to the intended idle state. Record time boundaries, incomplete readings and competing workload; do not infer a missing counter as zero. Distinguish provisioning time from dependency preparation and job execution.

Run a scale probe only against a disposable pool with an approved change window,
an explicit operator, and a cleanup plan. Do not change or probe a shared or production pool as part of handbook verification. Keep internal pool names, controller URLs, runner identities and raw logs out of public evidence.

No hosted scale-from-zero receipt is published here. Even a successful probe does not establish the cause of another dispatch failure or justify changing a production minimum. See [receipt requirements](evidence.md#citations-and-receipts).
