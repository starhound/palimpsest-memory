# Hermes upstream capture contract (proposed)

Maintainer handoff, not a compatibility claim. Source-only audit: Hermes host `a428f5344f777ccafe389c79d5b09384abef1437`, memory gateway `37917daa8d55de9cf79e215ad7fb587d07812f45`. The pinned host has no supported durable gateway capture callback. This contract adds no runtime integration.

## Existing routes are not capture producers

| Host path at the pin | What it does not prove |
| --- | --- |
| `gateway/run_inbound.py:1335,1437` → `gateway/run_inbound_hooks.py:60–72` (`post_gateway_admission`) | An ingress consumer can intercept before turn execution; the authority path offers the message before admission commit. This is neither completion nor writer consent. |
| `agent/turn_finalizer.py:748–808` (`on_turn_complete`) | A fail-open observer after a guarded persistence attempt; not a commit acknowledgement or delivery outcome. |
| `agent/turn_finalizer.py:621–631` → `run_agent.py:928–959` → `agent/memory_manager.py:486–525` (`MemoryProvider.sync_turn`) | A background mirror of shaped turn text and session metadata, not original admitted-human identity, gateway commit, or transport success. |
| `gateway/run_turn.py:249–291` → `gateway/run_turn_persistence.py:299–304` (`agent:end`) | Fires before failure classification and gateway transcript persistence; response is truncated. Awaiting an append is not proof either: `gateway/session_transcript.py:160–199` can skip or queue it. |
| `gateway/platforms/base.py:4150–4171,4189–4198` (normal final-text send and delivery bookkeeping) | Useful transport-side join point, not a transcript commit attestation or consumer API. `gateway/session_receipt_checkpoint.py` does not exist at the pin; a synthetic receipt fixture is not a host contract. |

The existing `register_post_delivery_callback` / `pop_post_delivery_callback` machinery (`gateway/platforms/base.py:3326,3360,4306`; `gateway/run_turn.py:1635`) is also not a supported durable capture route. Do not treat its invocation as a correlated commit-and-send receipt.

The pinned classic CLI is a gateway client too. A disposable `hermes chat
--oneshot` run completed an explicit remember turn with the provider active and
the scoped writer's consent enabled, but queued no candidate. The provider was
initialized as primary CLI; its completed-turn callback nevertheless received
non-null author metadata. `gateway/session_ingress.py` derives that author for
attribution, and `gateway/run_turn_runner.py` forwards author metadata on every
transport. Neither `platform='cli'` on the provider nor `is_bot: false` in this
metadata binds the current input to an authenticated, entitled CLI admission
and its completion. Keep the author guard; do not fix this by dropping the
author field or accepting a UID-shaped string. For the host acceptance test,
drive the real CLI path and assert a candidate only after an independently
verified owner, eligible admission, and completion; exercise sibling surfaces
and automation as separate negative controls.

## Proposed v1 eligibility and handoff

- Default off; require explicitly enabled, revocable profile registration. Admit only one authenticated human sender in an ordinary non-streamed, text-only DM. Carry a stable opaque admission ID bound to the admitted principal, profile, session and current turn owner. Preserve it across retries; do not infer it from transcript roles, text, or session ID.
- Distinguish committed, deferred/skipped, failed and unknown transcript outcomes, and accepted, rejected, partial and unknown transport outcomes. Only a durable commit and adapter-confirmed acceptance of the full final text for the same admission and current owner qualify. Transport acceptance is not a read receipt. Fail closed on missing or mismatched evidence. Exclude queued chains, stale or interrupted turns, failures, silence, uncertain or partial sends, streaming, media, commands, group chats, and non-human or synthetic event routes (a test fixture may represent a human).
- Use a versioned, profile-bound capture outbox distinct from the reply delivery ledger. Persist the eligible handoff before dispatch. Replay only that handoff, never the reply, and deduplicate candidate writes by profile and admission ID. A crash before a handoff becomes durable can lose capture even if the reply was sent; do not infer success from an unrecorded or ambiguous send. A durable write or verified prior write permits acknowledgement. Transient failure leaves the record pending with bounded retries until expiry; permanent rejection retires it without a success acknowledgement. The existing session-and-content-derived key and ambiguous `None` return do not provide this contract.
- Recheck registration and explicit writer consent before extraction on first dispatch and each replay. The proposed write boundary must fence both registration generation and the consent actor/version; re-registration must not revive older pending records. Reuse the writer-bound candidate flow in `integrations/hermes/authority.py:125–218` for consent. No fallback writer or direct promotion. Persist only minimal extraction input, with size, per-profile quota and expiry limits. Purge it on acknowledgement, revocation, permanent rejection or expiry. Keep only bounded, content-free bookkeeping as needed. Do not forward full transcripts, tool output, attachments or credentials, or log raw text.

## Next patch: proposed producer and consumer split

Subject to upstream agreement, the Hermes host would own the producer and capture outbox; the memory gateway would own the consumer and candidate acknowledgement. Start with a failing host integration test that drives real ingress, transcript persistence and normal final-text delivery, substituting a fake transport and explicit test consumer. Verify that only the correlated positive outcomes produce a handoff; cover disabled registration, stale ownership, and each nonqualifying outcome. Carry the admission ID from `gateway/run_inbound.py`, return an explicit commit outcome through `gateway/session_transcript.py` and `gateway/run_turn.py`, then join it with the send result in `gateway/platforms/base.py`.

Test a crash before the outbox record becomes durable separately from restart with a durable pending handoff and restart after candidate commit but before acknowledgement. The last case must verify the same write without creating another candidate or resending the reply. Consumer tests must cover registration and consent revocation before replay and between extraction and write, plus input purge on every terminal outcome. A fabricated receipt may test consumer branches but cannot establish host compatibility. Do not wire an adapter against this host pin.

## Upstream acceptance tests: persistence before capture

The append and turn results below are proposed internal APIs only. At the pin, `append_to_transcript()` returns `None` (`gateway/session_transcript.py:160–168`), not `committed`, `skipped`, or `deferred`. Even a proposed row-append result is not a turn outcome. `gateway/run_turn_persistence.py:575–672` mixes gateway-owned appends, optional `session_meta`, and agent-owned writes. In the normal runner, an explicit runtime `agent_persisted` flag takes precedence; absent that flag, the runner checks the agent's DB handle and, for recognized `session_persistence_failed:` outcomes, the per-user-row persistence marker (`gateway/run_turn_runner.py:115–136`). For direct callers that omit `agent_persisted`, the persistence helper defaults to the runner's current handle (`gateway/run_turn_persistence.py:588`). These are routing decisions for `skip_db`, not evidence of a complete turn commit. Upstream must agree on the required rows and durable evidence from each writer before consuming the turn result. Do not expose these results in replies, delivery callbacks, or plugin payloads.

First land persistence-only tests, with no registration, consumer, or outbox. Use the real pinned transcript store and a disposable SQLite database; inject faults at the indicated boundary and inspect rows through a separate connection. Assert the outcome for the submitted append, not for the queue head or for the session as a whole:

| Setup / fault | Required assertion |
| --- | --- |
| Append normally, then repeat with `skip_db=True` | First append reports committed and is visible from the second connection; skipped append reports skipped and creates no row. A skipped gateway append contributes no evidence of an agent commit. |
| Fail the database write before commit; restore it and append another message | First call reports deferred, with no committed row. Recovery writes the older row first and the new call reports committed only after its own row lands. Recovery does not retroactively attest the earlier turn. |
| Let an older queued row commit, then fail the submitted row | The current call is noncommitted even though the database changed. Check both rows separately. |
| Compression closes the parent during drain | With a live child, check that the submitted row lands once in the correct owning store; with no live child, check that a dropped queue head is not reported as committed. If the submitted row is behind the dropped head, distinguish a pending row from a dropped row. |
| Replace/quarantine the store or force spool fallback | Spool/JSONL success does not count as canonical SQLite commit. A failed fallback must not be called committed or treated as proof that a retry is scheduled. |
| Inject FTS-scoped failure, then allow rebuild and retry | Regression requirement: test both a lone submitted row and an older queued head followed by the submitted row. From the second connection, assert exactly the expected rows in the owning session, in FIFO order, with exactly one copy of each and no extra rows; also assert the queue is empty. At the pin, the successful recovery branch acknowledges the head and continues without advancing `msg` or returning on an empty queue (`gateway/session_transcript.py:346–356`), so it can attempt the same write again. Whether that duplicates a row depends on the write path. An empty queue or acknowledgement of the older head alone does not attest the submitted row. |
| Lose the result after the commit boundary | Without verified evidence tied to this exact write, classify as unknown; do not infer a commit from matching text or row counts. |

Then drive real ingress and normal final-text send with a fake adapter and the real persistence paths. Run the same reply with the producer absent and with proposed registration disabled; compare reply bytes, send count, callback order and transcript rows. With test-only registration, run two independent positive controls: one where the agent commits the required user and assistant rows and the gateway skips their duplicate writes, and one where the gateway commits those rows. In each, verify from a separate SQLite connection that the required rows for this admission actually landed exactly once, attribute them to the expected writer, and assert exactly one handoff for the same admission, profile and current owner only after full final-text acceptance. Neither a DB handle nor a `session_meta` commit can substitute for those rows.

Assert zero handoffs for metadata-only success, a committed user row with a deferred assistant row, and accepted transport with a changed owner after persistence. For the unavailable agent flush with a handle present, follow the real runner classification (including the user-row marker) and any gateway fallback. Verify which user and assistant rows actually landed and which writer wrote them. A user-only fallback is incomplete; if fallback commits the complete required row set, classify it on that evidence, not on the injected failure. A zero-handoff test for incomplete persistence must establish that a required row really is missing or unverified after fallback.

For a verified commit, assert zero handoffs separately for final rejection, an exception that remains unresolved, known incomplete delivery, and ambiguous final delivery. Classify after the normal `_send_with_retry` path and any supported partial-send resumption (`gateway/platforms/base.py:3508–3513,4150–4171`), not from an individual attempt. If a retry or resumption yields confirmed acceptance of the full final text, assert one handoff after that confirmation, not before. The fake adapter tests how the proposed producer responds to the evidence it receives; it does not establish that production adapters universally detect partial delivery or confirm full-text acceptance. Do not substitute a fabricated commit/send receipt for these tests.
