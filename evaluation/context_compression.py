"""Matched context-packet serialization experiment (#304).

Evaluation only. It does not change the public context_packet wire format,
retrieval order, or what evidence is eligible for delivery.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.improvements import _frame_context_item, serialize_context_packet
from palimpsest.service import Service
from palimpsest.store import Store

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "evaluation/corpora/context_compression_v1.json"
FIXTURE_VERSION = "context-compression-fixture-v1"
ENCODINGS = (
    "json-utf8-v1",
    "context-reference-index-v1",
    "context-reference-position-v1",
)
MAX_FIXTURE_BYTES = 32 * 1024
MAX_BUDGETS = 8
LARGE_BUDGET = 200_000


def _packet_size(packet: dict) -> int:
    return len(serialize_context_packet(packet))


def _stamp_size(packet: dict) -> dict:
    packet = copy.deepcopy(packet)
    packet["serialized_bytes"] = 0
    for _ in range(8):
        size = _packet_size(packet)
        if packet["serialized_bytes"] == size:
            return packet
        packet["serialized_bytes"] = size
    raise ValueError("serialized byte counter did not stabilize")


def _compact_packet(packet: dict, encoding: str) -> dict:
    if encoding not in ENCODINGS[1:]:
        raise ValueError("unsupported compact encoding")
    evidence = copy.deepcopy(packet["items"])
    id_to_index = {item["id"]: index for index, item in enumerate(evidence)}
    if len(id_to_index) != len(evidence):
        raise ValueError("duplicate evidence identity")

    def indexes(rows):
        return [id_to_index[row["id"]] for row in rows]

    compact = {
        key: copy.deepcopy(value)
        for key, value in packet.items()
        if key
        not in {
            "items",
            "primary_evidence",
            "supporting_evidence",
            "contradictory_evidence",
            "citations",
            "data_frames",
            "serialization",
            "serialized_bytes",
        }
    }
    compact["serialization"] = encoding
    compact["evidence"] = evidence
    if encoding == "context-reference-index-v1":
        compact["references"] = {
            "items": list(range(len(evidence))),
            "primary_evidence": indexes(packet["primary_evidence"]),
            "supporting_evidence": indexes(packet["supporting_evidence"]),
            "contradictory_evidence": indexes(packet["contradictory_evidence"]),
            "citations": indexes(
                [
                    next(item for item in evidence if item["attribution"] == citation)
                    for citation in packet["citations"]
                ]
            ),
            "data_frames": indexes(
                [
                    next(
                        item for item in evidence if _frame_context_item(item) == frame
                    )
                    for frame in packet["data_frames"]
                ]
            ),
        }
    else:
        category = {}
        for key, code in (
            ("primary_evidence", "p"),
            ("supporting_evidence", "s"),
            ("contradictory_evidence", "c"),
        ):
            for item in packet[key]:
                category[item["id"]] = code
        if set(category) != set(id_to_index):
            raise ValueError("evidence buckets do not cover packet items exactly")
        compact["bucket_codes"] = "".join(category[item["id"]] for item in evidence)
    return _stamp_size(compact)


def decode_packet(packet: dict) -> dict:
    """Expand one versioned compact envelope back to canonical packet form."""
    encoding = packet.get("serialization")
    if encoding not in ENCODINGS[1:]:
        raise ValueError("unsupported context reference encoding")
    evidence = packet.get("evidence")
    if not isinstance(evidence, list) or len(evidence) > 20:
        raise ValueError("invalid evidence table")
    out = {
        key: copy.deepcopy(value)
        for key, value in packet.items()
        if key not in {"evidence", "references", "bucket_codes"}
    }
    if encoding == "context-reference-index-v1":
        references = packet.get("references")
        expected = {
            "items",
            "primary_evidence",
            "supporting_evidence",
            "contradictory_evidence",
            "citations",
            "data_frames",
        }
        if not isinstance(references, dict) or set(references) != expected:
            raise ValueError("invalid reference groups")

        def resolve(name):
            indexes = references[name]
            if not isinstance(indexes, list) or any(
                type(index) is not int or not 0 <= index < len(evidence)
                for index in indexes
            ):
                raise ValueError("invalid evidence reference")
            return [copy.deepcopy(evidence[index]) for index in indexes]

        out["items"] = resolve("items")
        for name in (
            "primary_evidence",
            "supporting_evidence",
            "contradictory_evidence",
        ):
            out[name] = resolve(name)
        out["citations"] = [item["attribution"] for item in resolve("citations")]
        out["data_frames"] = [
            _frame_context_item(item) for item in resolve("data_frames")
        ]
    else:
        codes = packet.get("bucket_codes")
        if (
            not isinstance(codes, str)
            or len(codes) != len(evidence)
            or set(codes) - {"p", "s", "c"}
        ):
            raise ValueError("invalid positional evidence references")
        out["items"] = copy.deepcopy(evidence)
        out["primary_evidence"] = [
            copy.deepcopy(item)
            for item, code in zip(evidence, codes, strict=True)
            if code == "p"
        ]
        out["supporting_evidence"] = [
            copy.deepcopy(item)
            for item, code in zip(evidence, codes, strict=True)
            if code == "s"
        ]
        out["contradictory_evidence"] = [
            copy.deepcopy(item)
            for item, code in zip(evidence, codes, strict=True)
            if code == "c"
        ]
        out["citations"] = [copy.deepcopy(item["attribution"]) for item in evidence]
        out["data_frames"] = [_frame_context_item(item) for item in evidence]
    out["serialization"] = "json-utf8-v1"
    return _stamp_size(out)


def _candidate_envelope(
    template: dict, selected: dict[str, list], considered: int, budget: int
) -> dict:
    primary = selected["primary_evidence"]
    supporting = selected["supporting_evidence"]
    contradictory = selected["contradictory_evidence"]
    delivered = primary + supporting + contradictory
    packet = copy.deepcopy(template)
    packet.update(
        items=delivered,
        primary_evidence=primary,
        supporting_evidence=supporting,
        contradictory_evidence=contradictory,
        citations=[item["attribution"] for item in delivered],
        data_frames=[_frame_context_item(item) for item in delivered],
        unknowns=[]
        if delivered
        else (
            ["no evidence within budget"] if considered else ["no matching evidence"]
        ),
        confidence=round(min(1, len(delivered) / 3), 3),
        retrieval_explanation={
            **template["retrieval_explanation"],
            "considered": considered,
            "delivered": len(delivered),
            "budget_chars": budget,
            "budget_bytes": budget,
        },
        chars=sum(len(item["content"]) for item in delivered),
        budget=budget,
        bounded=True,
        truncated=bool(considered - len(delivered)),
        omitted_count=considered - len(delivered),
        serialization="json-utf8-v1",
        serialized_bytes=0,
    )
    return packet


def _admit(template: dict, budgets: list[int], encoding: str) -> list[dict]:
    considered = template["retrieval_explanation"]["considered"]
    group_for_id = {}
    for name in ("primary_evidence", "supporting_evidence", "contradictory_evidence"):
        for item in template[name]:
            group_for_id[item["id"]] = name
    if len(group_for_id) != len(template["items"]):
        raise ValueError("packet groups do not uniquely cover evidence")
    reports = []
    for budget in budgets:
        selected = {
            "primary_evidence": [],
            "supporting_evidence": [],
            "contradictory_evidence": [],
        }
        for item in template["items"]:
            group = group_for_id[item["id"]]
            trial = {
                key: [*rows, item] if key == group else rows
                for key, rows in selected.items()
            }
            full_trial = _candidate_envelope(template, trial, considered, budget)
            encoded_trial = (
                _stamp_size(full_trial)
                if encoding == "json-utf8-v1"
                else _compact_packet(full_trial, encoding)
            )
            wire_size = _packet_size(encoded_trial)
            if wire_size <= budget:
                selected = trial
        full_packet = _stamp_size(
            _candidate_envelope(template, selected, considered, budget)
        )
        encoded = (
            full_packet
            if encoding == "json-utf8-v1"
            else _compact_packet(full_packet, encoding)
        )
        if _packet_size(encoded) > budget:
            raise ValueError("selected packet exceeded complete envelope budget")
        decoded = decode_packet(encoded) if encoding != "json-utf8-v1" else full_packet
        if decoded != full_packet:
            raise ValueError("compact packet changed canonical packet semantics")
        reports.append(
            {
                "budget_bytes": budget,
                "wire_bytes": _packet_size(encoded),
                "included_records": len(full_packet["items"]),
                "considered_records": considered,
                "omitted_records": full_packet["omitted_count"],
                "within_full_envelope_budget": _packet_size(encoded) <= budget,
                "round_trip_equal": decoded == full_packet,
                "references_preserved": [
                    {
                        "id": item["id"],
                        "source": item["source"],
                        "citation": item["citation"],
                        "attribution": item["attribution"],
                        "equal_after_decode": decoded["items"][index] == item,
                    }
                    for index, item in enumerate(full_packet["items"])
                ],
            }
        )
    return reports


@contextmanager
def _stable_ids():
    counter = iter(range(1, 1000))
    with patch(
        "uuid.uuid4",
        side_effect=lambda: uuid.uuid5(
            uuid.NAMESPACE_URL, f"context-compression-v1:{next(counter)}"
        ),
    ):
        yield


def run_experiment(fixture_path: Path = FIXTURE_PATH) -> dict:
    raw = fixture_path.read_bytes()
    if len(raw) > MAX_FIXTURE_BYTES:
        raise ValueError("compression fixture exceeds byte limit")
    fixture = json.loads(raw)
    if (
        fixture.get("schema_version") != FIXTURE_VERSION
        or not isinstance(fixture.get("query"), str)
        or not 1 <= len(fixture.get("records", [])) <= 20
        or not isinstance(fixture.get("budgets_bytes"), list)
        or len(fixture["budgets_bytes"]) > MAX_BUDGETS
        or any(
            type(value) is not int or value < 1 for value in fixture["budgets_bytes"]
        )
    ):
        raise ValueError("invalid context compression fixture")

    with (
        tempfile.TemporaryDirectory(prefix="context-compression-") as directory,
        _stable_ids(),
    ):
        store = Store(
            Path(directory) / "memory.sqlite3",
            namespace="compression",
            workspace="fixture",
        )
        for content in fixture["records"]:
            row = store.remember(content, fixture["source"])
            repair = store.provenance_repair(
                row["id"],
                user_confirmed=True,
                source_ref="synthetic context compression fixture",
            )
            if not repair["repair_applied"]:
                raise ValueError("fixture provenance setup failed")
        principal = Identity("benchmark", "fixture", "fixture")
        service = Service(store, require_principal=True)
        packet = service.dispatch(
            "context_packet",
            {"query": fixture["query"], "budget": LARGE_BUDGET},
            principal=principal,
        )
        if not packet["items"] or packet["omitted_count"]:
            raise ValueError(
                "large reference packet did not retain all eligible fixtures"
            )

        # Shared evidence bytes are measured outside the packing comparison.
        same_evidence_sizes = {}
        for encoding in ENCODINGS:
            encoded = (
                packet
                if encoding == "json-utf8-v1"
                else _compact_packet(packet, encoding)
            )
            if encoding != "json-utf8-v1":
                if decode_packet(encoded) != packet:
                    raise ValueError(
                        "same-evidence round trip differs from canonical packet"
                    )
            same_evidence_sizes[encoding] = _packet_size(encoded)

        results = {
            encoding: _admit(packet, fixture["budgets_bytes"], encoding)
            for encoding in ENCODINGS
        }
    return {
        "schema_version": "context-compression-report-v1",
        "benchmark_id": "context-compression-v1",
        "fixture_sha256": hashlib.sha256(raw).hexdigest(),
        "fixture_record_count": len(fixture["records"]),
        "authorized_evidence_count": len(packet["items"]),
        "fixture_identity_policy": "stable memory IDs; runtime event UUIDs retain their production shape",
        "envelope_contract": "complete context_packet object; json-utf8-v1 settings",
        "same_evidence_wire_bytes": same_evidence_sizes,
        "budget_comparison": results,
        "token_cost": {
            "measured": False,
            "value": None,
            "reason": "no exact model tokenizer is selected; UTF-8 bytes are not converted into tokens",
        },
        "model_task_quality": {
            "measured": False,
            "value": None,
            "reason": "no model task is run; serialization round-trip is not task-quality evidence",
        },
        "lossy_quality_claim": False,
        "limits": "Synthetic authorized local fixtures only; no live model, production data, task-quality, or semantic-compression claim.",
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    report = run_experiment()
    rendered = json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered)
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
