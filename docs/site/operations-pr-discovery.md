# PR test discovery

Check which suites ran and how socket admission is verified.

## Complete PR test discovery { #complete-pr-test-discovery }

PRs compare the tested merge tree with its base before installing dependencies.
`scripts/pr_lanes.py` combines the checks for every changed path. Each required
job reports its decision; a green routing decision is not a claim that the
underlying integration suite ran. Lint and the final PR base check still run.

- Documentation changes run documentation checks without provisioning Chrome,
  live OpenSearch, or the Hermes checkout.
- A change to one ordinary Python test runs the affected tests. Integration
  tests also activate their matching job. An isolated browser test runs in the
  browser job, not the backend matrix.
- Product changes select their consumers and relevant integration checks. For
  example, an OpenSearch conflict change gets live coverage while an isolated
  Codex change does not need a cluster.
- Changes to shared infrastructure, workflows, or dependency manifests, unknown
  paths, deletion or rename, missing diff evidence, and manual validation use
  the broad checks. The release suite is not filtered by PR paths.

A `v*` tag invokes full browser, live OpenSearch, benchmark, isolation and
native Hermes validation at the same revision before release packaging. The
release job runs serial discovery, OpenClaw tests, the evaluation suite and
strict documentation checks. The separate promotion evidence requirements
still apply. For a full pre-release run without a tag, dispatch the individual
validation workflows; manual runs ignore PR selection.

Full PR discovery uses Python 3.14 and two subprocess cohorts, with whole
modules kept together and every test from ordinary `unittest discover -s tests`
retained, including existing duplicate executions. The coordinator and both
workers independently discover the full inventory; each worker must match its
planned IDs and write a complete result. Any import error, assertion failure,
unexpected success, missing receipt, changed inventory or worker failure refuses
success. Explicit unittest skips and expected failures remain visible.

```bash
PYTHONPATH=. python scripts/run_discovery.py --workers 2 --deadline 870 \
  --report .palimpsest/discovery-result.json
```

The executable explicitly resolves its own checkout as the import root in both
the coordinator and fresh worker interpreters. It does not require an inherited
`PYTHONPATH` or the caller working directory to find source-only `tests`,
`evaluation`, and `scripts` helpers; the example still sets `PYTHONPATH=.`
explicitly for consistency with other repository scripts. A regression runs
the real executable from an unrelated directory with `PYTHONPATH` removed and
checks that helper and engine imports resolve to this exact checkout.

Use a new report path for each attempt; existing evidence is not overwritten.
The monotonic 870-second execution budget includes discovery and worker waits;
the existing CI step still has its unchanged 15-minute deadline. The coordinator
kills and reaps unfinished worker process groups on failure or deadline. Module
fixtures retain ordinary unittest behavior within a cohort; this does **not**
prove process-global interactions between different cohorts. Canonical release
acceptance retains full **serial** discovery. Evaluation, transport adapters,
prerequisite/security checks, browser, documentation and lint gates remain
separate. Cohort execution is CI throughput repair, not engine
latency, task-benefit, deployment or a guaranteed completion-time claim.

The historical Python constructor import `adapters.global_http.ThreadingHTTPServer` remains available as an alias of `BoundedHTTPServer`, with the same default 32-slot admission ceiling. Importing the old name does not restore unbounded request threads. Existing two-positional-argument construction is preserved.

### Socket-admission verification ordering { #socket-admission-verification-ordering }

The disposable MCP CLI socket saturation check waits for an actual HTTP
`100 Continue` response to an authenticated `Expect: 100-continue` request
before sending its partial body and issuing the competing request. This proves
the held connection has reached body admission instead of racing a new socket
against keep-alive probes. The next request must immediately return the unchanged
content-free 503; disconnect must restore successful initialization within the
original five-second recovery budget, and unauthenticated requests still return
401. This fixture synchronization does not change production admission, body
deadlines, credentials, mutation retry policy or resource ceilings.

[← Operations](operations.md)
