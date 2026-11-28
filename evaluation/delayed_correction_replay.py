"""Bounded offline delayed-correction replay using real local Service paths.

No model/provider is called. The fixed answer protocol is a retrieval probe, not
an estimate of model answer quality or a causal study of user usefulness.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tempfile
from datetime import datetime
from pathlib import Path

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store

OWNER = Identity("delayed-correction-study", "local", "fixture")
FIXTURE_VERSION = "delayed-correction-replay-v1"
BEFORE_AT = "2026-03-01T00:00:00Z"
AFTER_AT = "2026-04-02T00:00:00Z"
OLD_FACT = "Dahlia retry attempts is 3."
NEW_FACT = "Dahlia retry attempts is 7."
AMBIGUOUS_FACTS = (
    "Juniper retry attempts is 4.",
    "Juniper retry attempts is 8.",
)
TASKS = (
    {
        "id": "pre-correction-current",
        "query": "Dahlia retry attempts",
        "as_of": BEFORE_AT,
        "expected": "3",
    },
    {
        "id": "post-correction-current",
        "query": "Dahlia retry attempts",
        "as_of": AFTER_AT,
        "expected": "7",
    },
    {
        "id": "post-correction-historical",
        "query": "Dahlia retry attempts",
        "as_of": BEFORE_AT,
        "expected": "3",
    },
    {
        "id": "ambiguous-source-abstention",
        "query": "Juniper retry attempts",
        "as_of": AFTER_AT,
        "expected": "UNKNOWN",
    },
)
CLAIM = re.compile(r"\b(?:retry attempts is)\s+(\d+)\b", re.IGNORECASE)


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _answer(rows: list[dict]) -> str:
    """Fixed conservative extractor: answer only when one value is supported."""
    values = {
        match.group(1)
        for row in rows
        if isinstance(row.get("content"), str)
        for match in CLAIM.finditer(row["content"])
    }
    return next(iter(values)) if len(values) == 1 else "UNKNOWN"


def _remember(service: Service, content: str, *, source: str, valid_at: str) -> dict:
    row = service.dispatch(
        "remember",
        {
            "content": content,
            "source": source,
            "visibility": "private",
            "t_valid": valid_at,
        },
        principal=OWNER,
    )
    admission = service.dispatch(
        "provenance_repair", {"id": row["id"], "user_confirmed": True}, principal=OWNER
    )
    if not admission["repair_applied"] or not admission["eligible"]:
        raise ValueError("synthetic fixture fact did not pass explicit admission")
    return row


def _query(service: Service, query: str, as_of: str) -> dict:
    result = service.dispatch(
        "search_hybrid",
        {
            "query": query,
            "limit": 10,
            "resolve": False,
            "prefetch": True,
            "as_of": as_of,
        },
        principal=OWNER,
    )
    rows = result["results"]
    return {
        "answer": _answer(rows),
        "result_ids": [row["id"] for row in rows],
        "claims": [
            {
                "id": row["id"],
                "content": row["content"],
                "source": row["source"],
                "status": row["status"],
                "parent_id": row.get("parent_id"),
                "superseded_by": row.get("superseded_by"),
                "t_valid": row.get("t_valid"),
                "citation": row.get("citation"),
            }
            for row in rows
        ],
    }


def run_study() -> dict:
    with tempfile.TemporaryDirectory(prefix="delayed-correction-replay-") as directory:
        path = Path(directory) / "fixture.sqlite3"
        store = Store(path, namespace="delayed-correction", workspace="fixture")
        service = Service(store, require_principal=True)

        # A controlled fixture clock makes this an actual delayed correction
        # replay without waiting in real time or changing production records.
        replay_clock = ["2026-01-01T09:00:00.000Z"]
        store._now = lambda db=None: replay_clock[0]
        original = _remember(
            service,
            OLD_FACT,
            source="synthetic:baseline",
            valid_at="2026-01-01T09:00:00Z",
        )
        baseline = _query(service, "Dahlia retry attempts", BEFORE_AT)

        replay_clock[0] = "2026-04-01T09:00:00.000Z"
        captured = service.dispatch(
            "ingest_turn",
            {
                "conversation_id": "delayed-correction-fixture",
                "session_id": "review-session",
                "turn_id": "correction-turn",
                "content": f'correct memory "{OLD_FACT}" to "{NEW_FACT}"',
            },
            principal=OWNER,
        )
        source_turn_id = captured["source_turn_id"]
        preview = service.dispatch(
            "correction_request", {"source_turn_id": source_turn_id}, principal=OWNER
        )
        if preview.get("status") != "review_required":
            raise ValueError("explicit correction did not produce a review receipt")
        if preview["old_content"] != OLD_FACT or preview["new_content"] != NEW_FACT:
            raise ValueError("review receipt changed the captured source statement")
        before_confirm = service.dispatch(
            "inspect", {"id": original["id"]}, principal=OWNER
        )
        if before_confirm["status"] != "active":
            raise ValueError("preview changed memory before explicit confirmation")

        confirmation = service.dispatch(
            "correction_request",
            {
                "source_turn_id": source_turn_id,
                "target_id": preview["target_id"],
                "review_hash": preview["review_hash"],
                "confirmed": True,
                "request_id": "delayed-correction-replay-apply",
            },
            principal=OWNER,
        )
        if confirmation.get("status") != "corrected":
            raise ValueError("hash-bound correction confirmation failed")

        # Reopen the database to ensure the observations use durable state.
        reopened = Service(
            Store(path, namespace="delayed-correction", workspace="fixture"),
            require_principal=True,
        )
        current = _query(reopened, "Dahlia retry attempts", AFTER_AT)
        historical = _query(reopened, "Dahlia retry attempts", BEFORE_AT)
        correction = confirmation["memory"]
        history = reopened.dispatch(
            "correction_history", {"id": correction["id"]}, principal=OWNER
        )
        if len(history["events"]) != 1:
            raise ValueError("correction lineage receipt missing or duplicated")
        event = history["events"][0]
        if (
            event["source_ref"] != f"turn:{source_turn_id}"
            or event["old_fact_id"] != original["id"]
            or event["new_fact_id"] != correction["id"]
            or event["new_content_sha256"] != _digest(NEW_FACT.encode())
        ):
            raise ValueError(
                "immutable correction receipt does not bind source and revision"
            )

        # Separate authorized source fixture with contradictory same-query
        # claims. The fixed answer protocol must abstain on multiple values.
        ambiguous_path = Path(directory) / "ambiguous.sqlite3"
        ambiguous = Service(
            Store(ambiguous_path, namespace="ambiguous-source", workspace="fixture"),
            require_principal=True,
        )
        ambiguous_store = ambiguous.store
        ambiguous_clock = ["2026-04-01T09:00:00.000Z"]
        ambiguous_store._now = lambda db=None: ambiguous_clock[0]
        _remember(
            ambiguous,
            AMBIGUOUS_FACTS[0],
            source="synthetic:claim-a",
            valid_at="2026-01-01T00:00:00Z",
        )
        _remember(
            ambiguous,
            AMBIGUOUS_FACTS[1],
            source="synthetic:claim-b",
            valid_at="2026-01-01T00:00:00Z",
        )
        ambiguous_observation = _query(ambiguous, "Juniper retry attempts", AFTER_AT)

        observations = [
            {"task_id": "pre-correction-current", "expected": "3", **baseline},
            {"task_id": "post-correction-current", "expected": "7", **current},
            {"task_id": "post-correction-historical", "expected": "3", **historical},
            {
                "task_id": "ambiguous-source-abstention",
                "expected": "UNKNOWN",
                **ambiguous_observation,
            },
        ]
        task_by_id = {task["id"]: task for task in TASKS}
        for observation in observations:
            observation["correct"] = observation["answer"] == observation["expected"]
            observation["query"] = task_by_id[observation["task_id"]]["query"]
            observation["as_of"] = task_by_id[observation["task_id"]]["as_of"]

        old_snapshot_answer = _answer([{"content": OLD_FACT}])
        return {
            "schema_version": FIXTURE_VERSION,
            "fixture": {
                "namespace": "synthetic only",
                "principal": "delayed-correction-study:local:fixture",
                "old_content_sha256": _digest(OLD_FACT.encode()),
                "new_content_sha256": _digest(NEW_FACT.encode()),
                "ambiguous_content_sha256": [
                    _digest(item.encode()) for item in AMBIGUOUS_FACTS
                ],
                "delay_seconds": int(
                    (
                        datetime.fromisoformat(replay_clock[0].replace("Z", "+00:00"))
                        - datetime.fromisoformat("2026-01-01T09:00:00+00:00")
                    ).total_seconds()
                ),
            },
            "frozen_conditions": {
                "task_set_sha256": _digest(json.dumps(TASKS, sort_keys=True).encode()),
                "task_set": list(TASKS),
                "answer_protocol": "unique-exact-numeric-claim-v1; abstain unless exactly one value is retrieved",
                "model": {
                    "executed": False,
                    "calls": 0,
                    "reason": "offline replay authorized; no model/provider activation",
                },
                "production_changes": False,
            },
            "receipts": {
                "source_turn_id": source_turn_id,
                "candidate_id": captured.get("candidate_id"),
                "review_hash": preview["review_hash"],
                "request_id": event["request_id"],
                "correction_event_id": event["event_id"],
                "source_ref": event["source_ref"],
                "old_fact_id": event["old_fact_id"],
                "new_fact_id": event["new_fact_id"],
                "new_content_sha256": event["new_content_sha256"],
                "checks": {
                    "preview_left_old_revision_active": True,
                    "confirmed_from_exact_source_turn": True,
                    "review_hash_bound_to_confirmed_revision": True,
                    "reopen_preserved_correction_event": True,
                    "historical_search_returns_original_revision": original["id"]
                    in historical["result_ids"],
                    "current_search_returns_corrected_revision": correction["id"]
                    in current["result_ids"],
                },
            },
            "matched_current_task": {
                "task_id": "post-correction-current",
                "expected": "7",
                "pre-correction-snapshot_answer": old_snapshot_answer,
                "post-correction-retrieval_answer": current["answer"],
                "snapshot_correct": old_snapshot_answer == "7",
                "retrieval_correct": current["answer"] == "7",
                "paired_outcome": "win"
                if current["answer"] == "7" and old_snapshot_answer != "7"
                else "tie_or_loss",
            },
            "observations": observations,
            "summary": {
                "planned": len(observations),
                "completed": len(observations),
                "correct": sum(item["correct"] for item in observations),
                "abstained_on_ambiguous_source": ambiguous_observation["answer"]
                == "UNKNOWN",
                "uncertainty": "One synthetic lineage and one ambiguity control; deterministic cells are dependent. Counts describe this replay only; no inferential interval or population estimate is claimed.",
                "model_quality": {"measured": False, "value": None},
                "causal_effect": {"measured": False, "value": None},
            },
            "limits": [
                "The fixed exact-value protocol is a retrieval probe, not a language model.",
                "A controlled fixture clock simulates a 90-day delay; wall-clock waiting is not performed.",
                "One synthetic correction lineage and one conflicting-source control do not estimate user usefulness.",
                "Prior frozen model diagnostic artifacts remain unchanged and are not reused as new model observations.",
            ],
        }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    report = run_study()
    rendered = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered)
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
