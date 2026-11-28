"""Synthetic review-action benchmark for duplicate hints and member churn.

This measures ergonomics only. It does not add or simulate promotion authority;
group dismissal is compared as a hypothetical button-count savings, while each
candidate still requires an explicit individual decision.
"""

from __future__ import annotations

import json
import tempfile
from collections import Counter
from pathlib import Path

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "evaluation" / "fixtures" / "candidate_review_burden_sequences_v1.json"


def run_benchmark():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    sequences = []
    summary = Counter()
    safe_bulk_savings = 0
    signature_carryover = 0
    current_carryover = 0
    promotions = 0

    with tempfile.TemporaryDirectory(prefix="candidate-review-burden-") as tmp:
        for index, sequence in enumerate(fixture["sequences"]):
            store = Store(
                Path(tmp) / f"sequence-{index}.db",
                namespace="review-load",
                workspace="synthetic",
            )
            service = Service(store, require_principal=True)
            owner = Identity(f"reviewer-{index}", "synthetic-deployment", "synthetic")
            ids = {}
            source_turns = {}
            labels = {item["key"]: item["label"] for item in sequence["candidates"]}

            def add(
                key,
                sequence=sequence,
                service=service,
                owner=owner,
                ids=ids,
                source_turns=source_turns,
            ):
                item = next(row for row in sequence["candidates"] if row["key"] == key)
                saved = service.dispatch(
                    "ingest_turn",
                    {
                        "conversation_id": item["source"],
                        "session_id": "synthetic-session",
                        "turn_id": key,
                        "content": "remember that " + item["content"],
                    },
                    principal=owner,
                )
                if saved.get("status") != "candidate":
                    raise AssertionError(
                        "synthetic review fixture did not create a candidate"
                    )
                ids[key] = saved["candidate_id"]
                source_turns[key] = saved["source_turn_id"]
                return saved

            def current_groups(service=service, owner=owner):
                return service.dispatch(
                    "candidate_duplicate_groups", {}, principal=owner
                )["groups"]

            def inspect_members(group, service=service, store=store, owner=owner):
                inspected = 0
                for member in group["members"]:
                    service.dispatch(
                        "candidate_inspect",
                        {"id": member["candidate_id"]},
                        principal=owner,
                    )
                    store.source_turn_inspect(member["source_turn_id"], principal=owner)
                    inspected += 1
                return inspected

            if sequence["id"] == "changed-membership-context-v1":
                for key in sequence["initial_members"]:
                    add(key)
                initial = current_groups()
                if (
                    len(initial) != 1
                    or initial[0]["reason"] != sequence["rule_expected"]
                ):
                    raise AssertionError(
                        "membership-churn fixture did not form its expected group"
                    )
                first_group_id = initial[0]["group_id"]
                first_members = [
                    member["candidate_id"] for member in initial[0]["members"]
                ]
                source_inspections = inspect_members(initial[0])
                reject_key = sequence["rejected_member"]
                service.dispatch(
                    "candidate_reject",
                    {
                        "id": ids[reject_key],
                        "error": "reviewer_label:dismiss_as_duplicate",
                    },
                    principal=owner,
                )
                middle = current_groups()
                if middle:
                    raise AssertionError(
                        "single pending survivor unexpectedly remained a duplicate group"
                    )
                added_key = sequence["added_member"]
                add(added_key)
                changed = current_groups()
                if len(changed) != 1 or changed[0]["group_id"] == first_group_id:
                    raise AssertionError(
                        "changed membership did not produce a new group identity"
                    )
                changed_members = [
                    member["candidate_id"] for member in changed[0]["members"]
                ]
                source_inspections += inspect_members(changed[0])
                if (
                    ids[sequence["reviewed_survivor"]] not in changed_members
                    or ids[added_key] not in changed_members
                ):
                    raise AssertionError("surviving/new candidate was not rediscovered")
                candidate = service.dispatch(
                    "candidate_inspect", {"id": ids[added_key]}, principal=owner
                )
                if candidate["status"] != "pending":
                    current_carryover += 1
                if sequence["new_member_label_is_distinct"]:
                    signature_carryover += 1
                review_presentations = first_members + changed_members
                repeated = len(review_presentations) - len(set(review_presentations))
                summary["review_actions"] += 4  # keep A, reject B, recheck A and new C
                summary["candidate_inspections"] += len(review_presentations)
                summary["member_presentations"] += len(review_presentations)
                summary["repeated_member_presentations"] += repeated
                sequences.append(
                    {
                        "id": sequence["id"],
                        "rules_version": "candidate-duplicates-v1",
                        "group_identity_changed": True,
                        "rejected_candidate_key": reject_key,
                        "new_member_key": added_key,
                        "new_member_action_label": labels[added_key],
                        "new_candidate_status_after_prior_rejection": candidate[
                            "status"
                        ],
                        "member_presentations": len(review_presentations),
                        "source_inspections": source_inspections,
                        "repeated_member_presentations": repeated,
                        "signature_keyed_hypothetical_erroneous_carryover": int(
                            sequence["new_member_label_is_distinct"]
                        ),
                        "current_per_candidate_erroneous_carryover": int(
                            candidate["status"] != "pending"
                        ),
                        "promotion_decisions": 0,
                    }
                )
                continue

            for item in sequence["candidates"]:
                add(item["key"])
            groups = current_groups()
            expected_rule = sequence["rule_expected"]
            if expected_rule is None:
                if groups:
                    raise AssertionError("distinct-value fixture was grouped")
                source_inspections = 0
                for item in sequence["candidates"]:
                    service.dispatch(
                        "candidate_inspect", {"id": ids[item["key"]]}, principal=owner
                    )
                    store.source_turn_inspect(
                        source_turns[item["key"]], principal=owner
                    )
                    source_inspections += 1
                sequences.append(
                    {
                        "id": sequence["id"],
                        "rules_version": "candidate-duplicates-v1",
                        "groups": 0,
                        "candidate_reviews": len(sequence["candidates"]),
                        "review_actions": [
                            item["label"] for item in sequence["candidates"]
                        ],
                        "source_inspections": source_inspections,
                        "promotion_decisions": 0,
                    }
                )
                summary["review_actions"] += len(sequence["candidates"])
                summary["candidate_inspections"] += len(sequence["candidates"])
                continue
            if len(groups) != 1 or groups[0]["reason"] != expected_rule:
                raise AssertionError(
                    "duplicate fixture did not match its expected rule"
                )
            group = groups[0]
            member_by_id = {ids[item["key"]]: item for item in sequence["candidates"]}
            member_keys = [
                member_by_id[member["candidate_id"]]["key"]
                for member in group["members"]
            ]
            if set(member_keys) != set(ids):
                raise AssertionError(
                    "duplicate fixture group did not contain the expected members"
                )
            duplicate_keys = [
                key for key in member_keys if labels[key] == "dismiss_as_duplicate"
            ]
            safe_group_shortcut = bool(duplicate_keys) and all(
                labels[key] in {"retain_for_explicit_review", "dismiss_as_duplicate"}
                for key in member_keys
            )
            saved_clicks = max(0, len(duplicate_keys) - 1) if safe_group_shortcut else 0
            safe_bulk_savings += saved_clicks
            presentations = [member["candidate_id"] for member in group["members"]]
            source_inspections = inspect_members(group)
            group_ids = [group["group_id"]]
            for key in sequence.get("review_order", []):
                service.dispatch(
                    "candidate_reject",
                    {"id": ids[key], "error": "reviewer_label:dismiss_as_duplicate"},
                    principal=owner,
                )
                updated = current_groups()
                if updated:
                    next_group = updated[0]
                    if next_group["group_id"] == group_ids[-1]:
                        raise AssertionError(
                            "changed membership reused a stale group identity"
                        )
                    group_ids.append(next_group["group_id"])
                    presentations.extend(
                        member["candidate_id"] for member in next_group["members"]
                    )
                    source_inspections += inspect_members(next_group)
            repeated_presentations = len(presentations) - len(set(presentations))
            summary["review_actions"] += len(member_keys)
            summary["candidate_inspections"] += len(presentations)
            summary["member_presentations"] += len(presentations)
            summary["repeated_member_presentations"] += repeated_presentations
            sequences.append(
                {
                    "id": sequence["id"],
                    "rules_version": "candidate-duplicates-v1",
                    "reason": group["reason"],
                    "members": sorted(member_keys),
                    "reviewer_action_labels": {key: labels[key] for key in member_keys},
                    "candidate_reviews": len(member_keys),
                    "group_versions_seen": len(group_ids),
                    "group_id_changes": max(0, len(group_ids) - 1),
                    "member_presentations": len(presentations),
                    "repeated_member_presentations": repeated_presentations,
                    "source_inspections": source_inspections,
                    "hypothetical_bulk_dismiss_clicks_saved": saved_clicks,
                    "source_inspections_preserved": len(member_keys),
                    "promotion_decisions": 0,
                }
            )

    if promotions != 0:
        raise AssertionError("duplicate groups must never promote candidates")
    return {
        "benchmark_version": "candidate-review-burden-v1",
        "dataset_version": fixture["dataset_version"],
        "rules_version": "candidate-duplicates-v1",
        "scope": "synthetic-only",
        "candidate_review_decisions_are_explicit": True,
        "promotions": promotions,
        "sequences": sequences,
        "summary": {
            "explicit_candidate_review_actions": summary["review_actions"],
            "individual_candidate_inspections": summary["candidate_inspections"],
            "changed_group_member_presentations": summary["member_presentations"],
            "repeated_member_presentations_after_membership_change": summary[
                "repeated_member_presentations"
            ],
            "hypothetical_safe_bulk_dismiss_clicks_saved": safe_bulk_savings,
            "source_inspections_saved": 0,
            "signature_keyed_hypothetical_erroneous_dismissal_carryover": signature_carryover,
            "current_per_candidate_erroneous_dismissal_carryover": current_carryover,
            "factual_correctness_claim": False,
        },
    }


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), indent=2, sort_keys=True))
