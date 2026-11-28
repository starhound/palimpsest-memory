# MCP HTTP signal shutdown

The SQLite MCP HTTP CLI (`palimpsest-mcp-http --storage-backend sqlite`) has an
opt-in signal shutdown path. OpenSearch authority refuses supervised drain
options; stdio and embedded apps do not inherit the CLI process supervisor.
Start the SQLite listener with
`--drain-on-exit`; `--drain-timeout-ms` accepts an integer from **0 through
30,000 ms** and defaults to **1,000 ms**. Without the opt-in, the CLI keeps the
direct Uvicorn launcher and its existing admission and lifespan behavior.

With the opt-in, the CLI runs the server in its own process group. The parent
supervisor handles SIGINT or SIGTERM with a plain flag, asks the server group to
shut down, then waits for a **total process deadline** controlled by
`--shutdown-timeout-ms` (**0–61,000 ms**). The default is twice the configured
drain timeout plus one second, allowing time for Uvicorn's request wait and the
ASGI lifespan drain. A shorter explicit total deadline can end either phase
early. If the server remains alive at the total deadline, the supervisor sends
SIGKILL to only that owned server process group and waits for its child to be
reaped. This supervised CLI mode requires POSIX process groups. A second
termination signal forces that cleanup immediately. A Linux
parent-death signal and a portable parent-watch fallback also terminate an
orphaned server child.

After the parent forwards the signal, the server handler sets a plain admission
flag and queues canonical tool-queue fencing onto the event loop. It does not
acquire queue locks in signal context. Uvicorn stops accepting connections and
gives current HTTP requests the configured graceful-shutdown interval. At ASGI
lifespan exit, the server fences pending/new canonical synchronous tool calls,
waits up to the same configured interval for worker completion, then uses any
remaining part of that interval for active HTTP response continuations. A
fixed warning says when worker or response work remains. Pending synchronous
calls are refused; active operations are not forcibly cancelled.

The MCP and global JSON HTTP listeners have different defaults and lifecycle
owners. Global JSON HTTP drains by default with `--shutdown-timeout`; MCP HTTP
requires `--drain-on-exit`. Both stop their owned source-refresh scheduler in
the CLI cleanup path; its join is capped at two seconds. See
[global HTTP signal shutdown](global-http-shutdown.md) for its listener-thread
and scheduler ordering.

The Store and Service retain configuration, not a persistent SQLite connection
or connection pool. Each request context closes its SQLite connection on
normal completion. If a synchronous worker is still running at the process
deadline, the supervisor terminates its owned server process group; the
operating system closes that process's remaining SQLite handles. Active Python
work is not safely cancellable, so the worker is terminated at process scope,
not rolled back at the operation level. The global JSON HTTP listener has a
separate daemon-thread lifecycle and is not governed by this supervisor.

An admitted mutation can commit before its response is delivered. If shutdown
cuts off that response, its outcome is unknown: do not blindly retry. Reconcile
using the authoritative Store and the operation's supported idempotency key.

Disposable loopback subprocess tests send a real SIGTERM while an authenticated
read or mutation is active. They verify read completion within the grace
interval, timeout reporting for a committed mutation with no acknowledgement,
one mutation attempt, bounded supervisor exit for permanently hung work, and
reaping of the owned server process group. A killed mutation can have an
unknown outcome; the supervisor never retries it. These checks do not claim
that a killed operation was rolled back. The supervisor never sweeps unrelated
or detached process IDs; any separately owned worker must enforce its own
parent-death and deadline cleanup.

For a controlled cutover, stop new client traffic, signal the supervised parent
once, and verify exit, remaining-work warnings and authoritative mutation
readback before switching writers. Set the outer process manager's grace above
the intended supervisor budget, or it can truncate the process lifecycle.
[Operations](operations.md#bounded-mcp-embedding-host-drain) covers the
separate terminal fence for application embedders.

Source: `adapters/palimpsest_mcp_http.py`, `adapters/palimpsest_mcp.py`, `adapters/mcp_http_admission.py`, `adapters/mcp_execution.py`, `tests/test_mcp_http_supervisor.py`, `tests/test_mcp_queue_drain.py`.
