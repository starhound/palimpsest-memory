# Python client examples

Compare hybrid evidence with literal reads using the Python client.

## Python-client full hybrid evidence { #python-client-full-hybrid-evidence }

Use `search_hybrid` when a later client needs typed abstention, citations, native
score metadata or the canonical prefetch/history selectors rather than just rows:

```python
packet = client.search_hybrid("Cedar review", limit=5, prefetch=True, as_of=None)
if packet["retrieval_status"] == "insufficient_evidence":
    print("No eligible evidence; do not infer an answer.")
for row in packet["results"]:
    print(row["content"], row["citation"]["fact_id"])
```

Here `client` is an authenticated `RemoteClient` or a `LocalClient` constructed
with the intended Service and principal. `OfflineClient` inherits the same local
read without queuing or synchronizing anything. The complete canonical response
is returned unchanged, including `as_of`; normal scope, privacy, provenance,
conflict, expiry and prefetch controls still apply. Scope is not a method argument.
History selectors do not resurrect forgotten or otherwise ineligible evidence.
Arguments are validated by the authoritative operation; failures remain errors.
The existing `search()` convenience method still returns a row list unchanged.
Local reads use the supplied Service's selected backend, while HTTP uses the
server configuration; the wrapper does not configure or activate a provider.
Existing explicit HTTP search-overload advice is preserved with **no automatic
retry**. Mutations, unknown transport outcomes and the offline outbox are unchanged.

Executable acceptance from a source checkout:

```bash
PYTHONPATH=. python -m unittest tests.test_native_hybrid_clients -v
```

## Python-client literal recall { #python-client-literal-recall }

`LocalClient`, `RemoteClient`, and inherited `OfflineClient` reads expose the
same explicit literal operations without calling a private transport helper:

```python
association = client.bsc_association_recall("Cedar", "owner", limit=5, prefetch=False)
sequence = client.bsc_sequence_recall("Cedar", limit=32, prefetch=False)
for row in association["results"]:
    print(row["value"], row["citation"]["fact_id"])
for row in sequence["results"]:
    print(row["position"], row["value"], row["citation"]["fact_id"])
```

Here `client` is an existing authenticated `RemoteClient`, or a `LocalClient`
constructed with the intended Service and principal. These methods return the
**complete canonical response**, unlike `client.search()`'s row list. Preserve
`exhaustive`, `complete_sequence`, `ambiguous_positions`, evidence-policy and
abstention metadata when presenting results. Limits and `prefetch` are validated
at the authoritative operation; no scope override is accepted. Local reads pass
the client principal; HTTP scope/identity remains server-derived from credentials.
No new capture/review/rebuild API, normalization, provider activation, caching or
automatic retry is introduced. Transport/authorization/validation failures remain
errors, not successful empty results. The existing HTTP read-overload advice also
covers these two native BSC reads: an exact bounded server 503 admission refusal
raises `RetryableReadOverload` (an `HTTPError` subclass) with `retry_safe=True`.
It means this read was not admitted, not that an empty evidence response was
returned. The client never retries automatically; the caller chooses whether to
make a later request. Other errors, unknown outcomes and all mutations—including
`bsc_rebuild`—retain their existing error contracts. Offline reads still require
the supplied local Service and
do not enqueue mutations or alter the outbox; they are not remote synchronization.

Run the complete executable synthetic example:

```bash
PYTHONPATH=. python -m scripts.benchmark_bsc_clients
```

It uses a disposable local database and explicitly reviewed synthetic sources,
rebuilds their projections, and exercises Local, Offline, and authenticated HTTP
recall against canonical responses and source hashes. The focused contract tests
do not establish Hermes multi-chat task benefit, relay latency, deployed-client
reconnection, or production activation. Consent, provenance, visibility, expiry,
and conflict gates remain unchanged.


## Python-client acceptance boundary { #python-client-acceptance-boundary }

The BSC client workflow above is verified with an authenticated disposable HTTP
listener, not by enabling a production projection or reconnecting a cached Hermes
client. Required PR discovery also retains the real CLI listener's authenticated
200 and unauthenticated 401 controls. Its readiness check gives startup and the
first authenticated response one shared **five-second** monotonic allowance,
rather than imposing a separate one-second response deadline. A controlled real
CLI response delayed 1.2 seconds succeeds within that allowance; a six-second
response still times out, is not retried, and the fixture child is terminated and
reaped. This is test-fixture budget consistency, not a production latency gain or
proof of the cause of an earlier hosted timeout. Production HTTP behavior,
security, request deadlines and all required release gates are unchanged.

[← Techniques](engine-techniques.md) · [Next: Read budgets and MCP queues →](bsc-admission.md)
