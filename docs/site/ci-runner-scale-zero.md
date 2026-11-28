# CI runner scale-from-zero probe

A successful CI job assignment alone does not prove that a runner pool reached
zero or scaled from zero. Establish the intended observation from both the CI
service and the runner controller using current, authorized read-only metrics.

Run a scale probe only against a disposable pool with an approved change window,
an explicit operator, and a cleanup plan. Record the exact source revision and
the observations needed to distinguish job assignment, runner registration,
replica count, and return to idle. Do not infer missing controller counters as
zero. Do not change a shared or production pool as part of a test.

No operator-run probe receipts or infrastructure observations are distributed
with this guide. A scale-from-zero result does not establish the cause of a
different dispatch failure or justify changing a production minimum.
