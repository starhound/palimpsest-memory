# Global HTTP signal shutdown

The SQLite JSON HTTP entry point (`palimpsest-global`, `adapters/global_http.py`)
handles SIGINT and SIGTERM with a bounded
request drain. The default `--shutdown-timeout` is **5 seconds** and accepts a
finite value from **0 through 300 seconds**. Invalid values are refused before
the database directory is created. Embedding callers of `serve()` retain
explicit lifecycle ownership; signal orchestration belongs to the CLI.

The signal callback only assigns a plain boolean flag. The HTTP listener reads
that lock-free flag before starting a request handler and returns the existing
fixed HTTP 503 `overloaded` / `request not admitted` response after the fence.
Normal main-thread control flow then stops the listener, stops the source
refresh scheduler, and waits up to the configured duration for admitted
handlers. The listener runs on a separate thread because `BaseServer.shutdown()`
must not be called from its own `serve_forever()` thread.

The monotonic shutdown allowance begins when normal control flow observes the
signal and is shared by listener stop, scheduler stop and active-handler drain.
The listener poll interval is 50 ms. Source-refresh scheduler join is itself
capped at two seconds, so a very small configured allowance can be exceeded by
that join. Store connections remain request-scoped and are closed by each
request's Store context. If the handler allowance expires, the CLI logs the
active-handler count and returns; Python cannot safely force-stop a synchronous
handler thread. A still-running handler may be cut off as the process exits.

Already-dispatched mutations are never replayed. A write may commit before the
HTTP response is sent; if shutdown expires during that interval, the client may
lose the acknowledgement and the outcome is unknown. Reconcile by reading the
authoritative store or using the operation's idempotency contract. A missing
response, timeout or reset never authorizes a blind retry.

At cutover, stop routing new traffic, signal the owned process, and check its
exit and logs for unfinished handlers before transferring writer ownership. A
load-balancer timeout is not evidence of drain success. Verify the next
listener's authenticated health and independent scoped readback. This policy
does not fence separate MCP, stdio, maintenance CLI or external writers; see
[deployment](deployment.md#upgrade-procedure) and [MCP shutdown](mcp-http-shutdown.md).

The disposable subprocess tests cover an admitted slow read that completes
within the drain, refusal of post-signal requests, a committed write whose
response is lost after the configured timeout, and invalid startup timeout
configuration. They do not establish a hard process-exit deadline or cancel an
in-flight synchronous operation.

Source: `adapters/global_http.py`, `adapters/http_admission.py`, `palimpsest/source_refresh.py`, `tests/test_global_http_shutdown.py`.
