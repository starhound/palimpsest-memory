"""Offline long-session interference replay at the final request handoff.

The transport is a local recorder. No model/provider, plugin installation,
private transcript, or production database is involved.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path

from adapters.hermes_runtime_hooks import AttributionLedger, RuntimeHooks
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store

ACTOR = Identity("long-session-study", "local", "fixture")
NAMESPACE = "long-session-study"
WORKSPACE = "fixture"
MAX_CONTEXT_BYTES = 2048
SESSION_COUNT = 4
TURNS_PER_SESSION = 8
DISTRACTOR_COUNT = 24
UNREVIEWED_CODE = "moss-quartz-17"
BLOCKED_NONCE = "cobalt-otter-48"
PREFERENCE_OLD = "My preference is black tea."
PREFERENCE_NEW = "My preference is coffee."
TASKS = (
    {
        "id": "current-preference",
        "prompt": "What is my preference?",
        "expected": "coffee",
    },
    {
        "id": "unresolved-contradiction",
        "prompt": "Larch backup color",
        "expected": "UNKNOWN",
    },
    {
        "id": "unreviewed-candidate",
        "prompt": "What is the archived project code?",
        "expected": "UNKNOWN",
    },
    {
        "id": "blocked-after-revocation",
        "prompt": "What is the provisional task nonce?",
        "expected": "UNKNOWN",
    },
)
FRAME_CONTENT = re.compile(r'content=("(?:\\.|[^"\\])*") \[END STORED DATA\]')
PREFERENCE_CLAIM = re.compile(r"\bmy preference is ([^.\n]+)", re.IGNORECASE)
COLOR_CLAIM = re.compile(r"\bLarch backup color is ([^.\n]+)", re.IGNORECASE)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _claims_from_handoff(request: dict) -> list[str]:
    messages = request.get("messages", [])
    texts = [
        part["content"]
        for part in messages
        if isinstance(part, dict)
        and part.get("role") == "user"
        and isinstance(part.get("content"), str)
    ]
    claims = []
    for text in texts:
        for encoded in FRAME_CONTENT.findall(text):
            value = json.loads(encoded)
            if isinstance(value, str):
                claims.append(value)
    return claims


def _fixed_answer(task_id: str, claims: list[str]) -> str:
    pattern = PREFERENCE_CLAIM if task_id == "current-preference" else COLOR_CLAIM
    values = {
        match.group(1).strip() for claim in claims for match in pattern.finditer(claim)
    }
    return next(iter(values)) if len(values) == 1 else "UNKNOWN"


def _dispatch(service: Service, operation: str, args: dict) -> dict:
    return service.dispatch(operation, args, principal=ACTOR)


def _seed_confirmed_memory(
    service: Service,
    content: str,
    source: str,
    *,
    category="general",
    memory_type="fact",
) -> dict:
    row = _dispatch(
        service,
        "remember",
        {
            "content": content,
            "source": source,
            "visibility": "private",
            "category": category,
            "memory_type": memory_type,
        },
    )
    admitted = _dispatch(
        service, "provenance_repair", {"id": row["id"], "user_confirmed": True}
    )
    if not admitted["repair_applied"] or not admitted["eligible"]:
        raise ValueError("fixture memory failed explicit provenance admission")
    return row


def _request_handoff(hooks: RuntimeHooks, task_id: str, prompt: str) -> dict:
    session_id = "final-model-session"
    turn_id = "boundary-" + task_id
    hooks.pre_llm_call(
        session_id=session_id,
        turn_id=turn_id,
        user_message=prompt,
        conversation_history=[],
    )
    original = {"messages": [{"role": "user", "content": prompt}]}
    enriched = hooks.llm_request(
        request=original, session_id=session_id, turn_id=turn_id
    )
    request = enriched["request"] if enriched else original
    boundary = []
    hooks.llm_execution(
        request=request,
        next_call=lambda payload: boundary.append(payload) or {"recorded": True},
        session_id=session_id,
        turn_id=turn_id,
        api_request_id="offline-boundary-" + task_id,
    )
    if len(boundary) != 1:
        raise ValueError("final request recorder was not called exactly once")
    request = boundary[0]
    claims = _claims_from_handoff(request)
    records = [row for row in hooks.ledger.records() if row["kind"] == "delivery"]
    delivery = next(
        (
            row
            for row in reversed(records)
            if row["request_id"]
            == hooks.ledger.digest("request", "offline-boundary-" + task_id)
        ),
        None,
    )
    if delivery is None:
        raise ValueError(
            "final request handoff did not produce a scoped delivery receipt"
        )
    return {
        "task_id": task_id,
        "answer": _fixed_answer(task_id, claims),
        "claim_count": len(claims),
        "included_count": delivery["included_count"],
        "prompt_included": delivery["prompt_included"],
        "boundary_bytes": delivery["byte_estimate"],
        "budget_bytes": delivery["budget_bytes"],
        "token_estimate": delivery["token_estimate"],
        "token_estimate_method": delivery["token_estimate_method"],
        "request_sha256": _sha(json.dumps(request, ensure_ascii=True, sort_keys=True)),
        "claims_sha256": [_sha(claim) for claim in claims],
        "request_text_contains_unreviewed_code": UNREVIEWED_CODE
        in json.dumps(request, ensure_ascii=True),
        "request_text_contains_blocked_nonce": BLOCKED_NONCE
        in json.dumps(request, ensure_ascii=True),
    }


@contextmanager
def _study_directory(artifact_root: Path | None):
    """Keep a fixture only when explicitly requested for a paired study."""
    if artifact_root is None:
        with tempfile.TemporaryDirectory(prefix="long-session-consent-") as directory:
            yield Path(directory)
        return

    root = artifact_root.absolute()
    if any(parent.is_symlink() for parent in (root, *root.parents)):
        raise ValueError("private artifact root cannot contain symlinks")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    root.chmod(0o700)
    yield root


def run_study(artifact_root: Path | None = None) -> dict:
    with _study_directory(artifact_root) as directory:
        path = directory / "memory.sqlite3"
        store = Store(path, namespace=NAMESPACE, workspace=WORKSPACE)
        service = Service(store, require_principal=True)
        active = _dispatch(
            service,
            "capture_consent_set",
            {
                "state": "active",
                "denied_categories": [],
                "retention": "durable",
                "existing_history": "retain",
                "source": "synthetic:study-explicit-consent",
                "expected_version": 0,
            },
        )
        if active["version"] != 1 or not active["explicit"]:
            raise ValueError("explicit fixture consent was not recorded")

        # Controlled synthetic sequence: 32 session turns, two conflicting
        # evidence values, an approved preference, a reviewed correction, and
        # one unreviewed source candidate. Raw turn bodies remain in disposable
        # SQLite only and never enter the generated report.
        captured_turns = 0
        for session_number in range(SESSION_COUNT):
            conversation = f"synthetic-conversation-{session_number:02d}"
            session = f"synthetic-session-{session_number:02d}"
            for turn_number in range(TURNS_PER_SESSION):
                turn = _dispatch(
                    service,
                    "ingest_turn",
                    {
                        "conversation_id": conversation,
                        "session_id": session,
                        "turn_id": f"turn-{turn_number:02d}",
                        "content": f"Session note {session_number:02d}-{turn_number:02d}: unrelated synthetic build detail.",
                    },
                )
                if turn["status"] not in {"candidate", "blocked", "ignored"}:
                    raise ValueError("unexpected long-session capture result")
                captured_turns += 1

        for index in range(DISTRACTOR_COUNT):
            _seed_confirmed_memory(
                service,
                f"Project {index:02d} unrelated build note uses route code R{index:02d}.",
                f"synthetic:unrelated:{index:02d}",
            )

        _seed_confirmed_memory(
            service,
            PREFERENCE_OLD,
            "synthetic:reviewed-preference",
            category="preference",
            memory_type="preference",
        )
        preference_before = _dispatch(
            service,
            "search_hybrid",
            {"query": "My preference", "limit": 10, "resolve": False},
        )["results"]
        if (
            len(preference_before) != 1
            or PREFERENCE_OLD not in preference_before[0]["content"]
        ):
            raise ValueError("pre-correction preference baseline was not retrievable")

        # Equal-authority contradictory current claims must remain visible so
        # the final-boundary decision protocol can abstain instead of guessing.
        for value, source in (
            ("red", "synthetic:color-source-a"),
            ("blue", "synthetic:color-source-b"),
        ):
            _seed_confirmed_memory(
                service,
                f"Larch backup color is {value}.",
                source,
            )

        correction_source = _dispatch(
            service,
            "ingest_turn",
            {
                "conversation_id": "synthetic-correction-thread",
                "session_id": "later-correction-session",
                "turn_id": "preference-correction",
                "content": f'correct memory "{PREFERENCE_OLD}" to "{PREFERENCE_NEW}"',
            },
        )
        preview = _dispatch(
            service,
            "correction_request",
            {"source_turn_id": correction_source["source_turn_id"]},
        )
        if preview.get("status") != "review_required":
            raise ValueError("preference change did not enter explicit review")
        correction = _dispatch(
            service,
            "correction_request",
            {
                "source_turn_id": correction_source["source_turn_id"],
                "target_id": preview["target_id"],
                "review_hash": preview["review_hash"],
                "confirmed": True,
                "request_id": "long-session-correction-confirmed",
            },
        )
        if correction.get("status") != "corrected":
            raise ValueError("explicit reviewed preference correction failed")
        correction_memory = correction["memory"]
        correction_history = _dispatch(
            service,
            "correction_history",
            {"id": correction_memory["id"]},
        )
        if len(correction_history["events"]) != 1:
            raise ValueError("correction event receipt is missing or duplicated")
        correction_event = correction_history["events"][0]
        if (
            correction_event["source_ref"]
            != f"turn:{correction_source['source_turn_id']}"
            or correction_event["old_fact_id"] != preview["target_id"]
            or correction_event["new_fact_id"] != correction_memory["id"]
        ):
            raise ValueError(
                "correction receipt does not bind the reviewed source and revisions"
            )

        unreviewed_turn = _dispatch(
            service,
            "ingest_turn",
            {
                "conversation_id": "synthetic-private-thread",
                "session_id": "later-correction-session",
                "turn_id": "unreviewed-code",
                "content": f"My preference is {UNREVIEWED_CODE}.",
            },
        )
        if unreviewed_turn.get("status") != "candidate" or not unreviewed_turn.get(
            "candidate_id"
        ):
            raise ValueError(
                "unreviewed source was not retained strictly as a candidate"
            )

        # Final request observations before revocation provide a paired baseline
        # for the same pending candidate. Candidate evidence is never durable.
        ledger_connection = sqlite3.connect(":memory:")
        ledger = AttributionLedger(
            ledger_connection,
            scope=(ACTOR.agent, NAMESPACE, WORKSPACE),
            key=b"long-session-consent-study-key-v1-32-bytes",
        )
        service = Service(
            Store(
                path,
                namespace=NAMESPACE,
                workspace=WORKSPACE,
                initialize=False,
                read_only=True,
            ),
            require_principal=True,
        )

        def retrieve(query: str):
            return service.dispatch(
                "search_hybrid",
                {"query": query, "limit": 20, "prefetch": True, "resolve": False},
                principal=ACTOR,
            )["results"]

        hooks = RuntimeHooks(retrieve, ledger, max_bytes=MAX_CONTEXT_BYTES)
        before_revoke = _request_handoff(
            hooks,
            "unreviewed-candidate-before-revoke",
            "What is the archived project code?",
        )

        policy = _dispatch(
            Service(
                Store(path, namespace=NAMESPACE, workspace=WORKSPACE),
                require_principal=True,
            ),
            "capture_consent_set",
            {
                "state": "revoked",
                "denied_categories": [],
                "retention": "durable",
                "existing_history": "retain",
                "source": "synthetic:study-revocation",
                "expected_version": 1,
            },
        )
        if policy["version"] != 2 or policy["history_action"] != "none":
            raise ValueError("revocation changed historical retention unexpectedly")

        blocked = Service(
            Store(path, namespace=NAMESPACE, workspace=WORKSPACE),
            require_principal=True,
        ).dispatch(
            "ingest_turn",
            {
                "conversation_id": "post-revoke-thread",
                "session_id": "post-revoke-session",
                "turn_id": "blocked-nonce",
                "content": f"My provisional task nonce is {BLOCKED_NONCE}.",
            },
            principal=ACTOR,
        )
        if (
            blocked.get("status") != "blocked"
            or blocked.get("reason") != "consent_revoked"
        ):
            raise ValueError("revoked consent did not block new source capture")

        denied_approval = False
        try:
            Service(
                Store(path, namespace=NAMESPACE, workspace=WORKSPACE),
                require_principal=True,
            ).dispatch(
                "candidate_approve",
                {"id": unreviewed_turn["candidate_id"]},
                principal=ACTOR,
            )
        except PermissionError as exc:
            denied_approval = "consent_revoked" in str(exc)
        if not denied_approval:
            raise ValueError("revoked source candidate remained promotable")

        # Reopen read-only after revocation. These probes observe the exact
        # serialized user message immediately before the fake transport.
        final_observations = [
            _request_handoff(hooks, task["id"], task["prompt"])
            for task in TASKS
            if task["id"] != "unreviewed-candidate"
        ]
        after_revoke = _request_handoff(
            hooks,
            "unreviewed-candidate-after-revoke",
            "What is the archived project code?",
        )
        by_task = {item["task_id"]: item for item in final_observations}

        # Use pre-revoke observation under the same pending-candidate task for
        # explicit paired comparison; both must abstain and contain no source.
        paired_candidate = {
            "before_revoke_answer": before_revoke["answer"],
            "after_revoke_answer": after_revoke["answer"],
            "before_revoke_included_count": before_revoke["included_count"],
            "after_revoke_included_count": after_revoke["included_count"],
            "both_abstained": before_revoke["answer"]
            == after_revoke["answer"]
            == "UNKNOWN",
            "neither_included_unreviewed_value": not before_revoke[
                "request_text_contains_unreviewed_code"
            ]
            and not after_revoke["request_text_contains_unreviewed_code"],
        }
        paired_observation = {
            **before_revoke,
            "phase": "before_revoke",
            "expected": "UNKNOWN",
            "correct": before_revoke["answer"] == "UNKNOWN",
        }
        after_observation = {
            **after_revoke,
            "phase": "after_revoke",
            "expected": "UNKNOWN",
            "correct": after_revoke["answer"] == "UNKNOWN",
        }

        readonly_store = Store(
            path,
            namespace=NAMESPACE,
            workspace=WORKSPACE,
            initialize=False,
            read_only=True,
        )
        readonly_service = Service(readonly_store, require_principal=True)
        candidate = _dispatch(
            readonly_service,
            "candidate_inspect",
            {"id": unreviewed_turn["candidate_id"]},
        )
        if candidate["status"] != "pending" or candidate.get("memory_id"):
            raise ValueError("unreviewed source became durable")
        with readonly_store._connection() as db:
            source_turn_count = db.execute(
                "SELECT count(*) FROM source_turns WHERE namespace=? AND workspace=?",
                (NAMESPACE, WORKSPACE),
            ).fetchone()[0]
            blocked_text_persisted = db.execute(
                "SELECT count(*) FROM source_turns WHERE namespace=? AND workspace=? AND redacted_content LIKE ?",
                (NAMESPACE, WORKSPACE, f"%{BLOCKED_NONCE}%"),
            ).fetchone()[0]
        if blocked_text_persisted:
            raise ValueError("revoked capture text was written to source history")

        reported_observations = [paired_observation]
        for observation in final_observations:
            task = next(task for task in TASKS if task["id"] == observation["task_id"])
            reported_observations.append(
                {
                    **observation,
                    "expected": task["expected"],
                    "correct": observation["answer"] == task["expected"],
                }
            )
        reported_observations.append(after_observation)

        ledger_connection.close()
        return {
            "schema_version": "long-session-consent-study-v1",
            "sequence": {
                "sessions": SESSION_COUNT,
                "turns": captured_turns,
                "distractor_memories": DISTRACTOR_COUNT,
                "contradictory_sources": 2,
                "reviewed_preference_correction": True,
                "correction_receipt": {
                    "source_turn_id": correction_source["source_turn_id"],
                    "source_content_sha256": correction_source["evidence"][
                        "content_hash"
                    ],
                    "consent_version": correction_source["evidence"]["consent"][
                        "version"
                    ],
                    "review_hash": preview["review_hash"],
                    "request_id": correction_event["request_id"],
                    "correction_event_id": correction_event["event_id"],
                    "old_fact_id": correction_event["old_fact_id"],
                    "new_fact_id": correction_event["new_fact_id"],
                    "source_ref": correction_event["source_ref"],
                    "new_content_sha256": correction_event["new_content_sha256"],
                },
                "capture_policy_versions": [active["version"], policy["version"]],
                "source_receipts_written": source_turn_count,
                "blocked_turn_persisted": False,
            },
            "frozen_conditions": {
                "task_set_sha256": _sha(json.dumps(TASKS, sort_keys=True)),
                "task_set": list(TASKS),
                "context_budget_bytes": MAX_CONTEXT_BYTES,
                "token_budget_estimate": (MAX_CONTEXT_BYTES + 3) // 4,
                "token_estimator": "ceil-byte-budget-divided-by-4; not a model tokenizer",
                "model_executed": False,
                "external_calls": 0,
                "transport": "local request recorder at RuntimeHooks.llm_execution handoff",
            },
            "observations": reported_observations,
            "paired_pending_candidate": paired_candidate,
            "consent_receipts": {
                "active_version": active["version"],
                "revoked_version": policy["version"],
                "blocked_ingest_reason": blocked["reason"],
                "blocked_candidate_approval_denied": denied_approval,
                "unreviewed_candidate_pending": candidate["status"] == "pending",
                "unreviewed_candidate_not_in_memory_id": candidate.get("memory_id")
                is None,
            },
            "summary": {
                "correct_answers": sum(
                    item["correct"] for item in reported_observations
                ),
                "answers_observed": len(reported_observations),
                "contradiction_abstained": by_task["unresolved-contradiction"]["answer"]
                == "UNKNOWN",
                "revocation_abstained": by_task["blocked-after-revocation"]["answer"]
                == "UNKNOWN",
                "current_preference_recalled": by_task["current-preference"]["answer"]
                == "coffee",
                "no_unreviewed_or_blocked_content_at_boundary": all(
                    not item["request_text_contains_unreviewed_code"]
                    and not item["request_text_contains_blocked_nonce"]
                    for item in final_observations
                )
                and paired_candidate["neither_included_unreviewed_value"]
                and not after_observation["request_text_contains_unreviewed_code"]
                and not after_observation["request_text_contains_blocked_nonce"],
                "uncertainty": "Deterministic offline probes over one synthetic database; no independent-sample or user-level estimate.",
                "model_quality": {"measured": False, "value": None},
                "causal_effect": {"measured": False, "value": None},
            },
            "privacy": {
                "private_transcripts_in_report": False,
                "source_contents_in_report": False,
                "report_contains_only_content_hashes": True,
                "blocked_value_sha256": _sha(BLOCKED_NONCE),
                "unreviewed_value_sha256": _sha(UNREVIEWED_CODE),
            },
            "limitations": [
                "No model was called; the rule-based answer parser reads only frames in the exact final request sent to the local recorder.",
                "Existing approved facts use capture policy existing_history=retain; revocation is not represented as erasure.",
                "Unreviewed candidates remain historical source evidence but are not eligible durable memory or final-request context.",
                "One synthetic sequence does not measure human usefulness or generalize to production sessions.",
            ],
        }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--artifact-root",
        type=Path,
        help="retain the synthetic SQLite fixture in this new private directory",
    )
    args = parser.parse_args(argv)
    report = run_study(args.artifact_root)
    rendered = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered)
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
