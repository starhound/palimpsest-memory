"""Digest-pinned paired-state replay for public Native development data only."""

from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from palimpsest.security import CredentialRegistry

from evaluation import independent_offline_v022 as provenance
from evaluation import retrieval_acceptance_v022 as scorer
from evaluation import retrieval_development_v023 as development
from palimpsest import cognition
from palimpsest.domains.cognition import cog_token
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

FIXTURE = Path(__file__).with_suffix(".json")
FIXTURE_SHA256 = "08b01ecdf15607c80a2dc83eb7bcfcfb46cf0d9f4fdfc1d1d3b87deeb63b2480"
BACKEND = "native"
LANES = ("lexical", "dense", "bsc", "entity", "temporal")
LIMIT = 5
PHASES = (
    "insertion-forward",
    "insertion-reversed",
    "timestamps-reversed",
)
_CLASS_NAMES = frozenset(case["class"] for case in scorer.DEVELOPMENT_CASES)
_ROOT = Path(__file__).resolve().parents[1]
_NATIVE_SOURCES = (
    "palimpsest/cognition.py",
    "palimpsest/fused_structured.py",
    "palimpsest/fused_relations.py",
    "palimpsest/retrieval.py",
    "palimpsest/store.py",
    "tests/retention_fixtures.py",
)


def _utc(value: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("timestamps must be UTC ISO-8601 strings ending in Z")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError("invalid UTC timestamp") from exc
    if parsed.tzinfo != timezone.utc:
        raise ValueError("timestamps must be UTC")
    return parsed


def validate_suite(data: dict) -> None:
    if not isinstance(data, dict) or set(data) != {
        "schema",
        "pairs",
        "corpus",
        "cases",
    }:
        raise ValueError(
            "fixture must contain exactly schema, pairs, corpus, and cases"
        )
    if data["schema"] != "retrieval-changes-development-v023-v1":
        raise ValueError("unsupported changing-state fixture schema")
    pairs, corpus, cases = data["pairs"], data["corpus"], data["cases"]
    if not all(isinstance(items, list) for items in (pairs, corpus, cases)):
        raise ValueError("pairs, corpus, and cases must be lists")
    if len(pairs) < 3:
        raise ValueError("at least three paired state changes are required")

    records: dict[str, dict] = {}
    for record in corpus:
        if not isinstance(record, dict) or set(record) != {
            "id",
            "payload",
            "eligible",
            "t_valid",
        }:
            raise ValueError(
                "each corpus record needs id, payload, eligibility, and t_valid"
            )
        if (
            not isinstance(record["id"], str)
            or not record["id"]
            or not isinstance(record["payload"], str)
            or not record["payload"].strip()
            or type(record["eligible"]) is not bool
        ):
            raise ValueError("invalid corpus record")
        _utc(record["t_valid"])
        if record["t_valid"][:10] in record["payload"]:
            raise ValueError("fixture dates must be metadata, not payload text")
        if record["id"] in records:
            raise ValueError("duplicate corpus record id")
        records[record["id"]] = record
    if all(record["eligible"] for record in records.values()):
        raise ValueError("a private hard-negative control is required")

    pair_ids, project_names, paired_record_ids = set(), set(), set()
    pair_by_id = {}
    for pair in pairs:
        if not isinstance(pair, dict) or set(pair) != {
            "id",
            "project",
            "previous_id",
            "current_id",
            "previous_at",
            "as_of",
            "current_at",
            "lookalike_id",
        }:
            raise ValueError("invalid paired-state definition")
        if any(not isinstance(pair[key], str) or not pair[key].strip() for key in pair):
            raise ValueError("paired-state fields must be nonempty strings")
        if pair["id"] in pair_ids or pair["project"].casefold() in project_names:
            raise ValueError("duplicate paired-state or project identity")
        pair_ids.add(pair["id"])
        project_names.add(pair["project"].casefold())
        previous_at = _utc(pair["previous_at"])
        current_at = _utc(pair["current_at"])
        try:
            as_of = date.fromisoformat(pair["as_of"])
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid paired-state as_of date") from exc
        if not previous_at.date() < as_of < current_at.date():
            raise ValueError("as_of must fall strictly between the two state dates")
        if pair["previous_id"] == pair["current_id"]:
            raise ValueError("a paired state needs two distinct record ids")
        for ident, expected_time in (
            (pair["previous_id"], pair["previous_at"]),
            (pair["current_id"], pair["current_at"]),
        ):
            record = records.get(ident)
            if (
                record is None
                or record["t_valid"] != expected_time
                or not record["eligible"]
            ):
                raise ValueError(
                    "paired state does not match eligible timestamped corpus data"
                )
            if ident in paired_record_ids:
                raise ValueError(
                    "a corpus record cannot belong to multiple state pairs"
                )
            paired_record_ids.add(ident)
        lookalike = records.get(pair["lookalike_id"])
        if lookalike is None or not lookalike["eligible"]:
            raise ValueError("each pair needs an eligible look-alike project record")
        pair_by_id[pair["id"]] = pair
    if (
        len({pair["previous_at"] for pair in pairs}) != len(pairs)
        or len({pair["current_at"] for pair in pairs}) != len(pairs)
        or len({pair["as_of"] for pair in pairs}) != len(pairs)
    ):
        raise ValueError("paired cases must use independently varied dates")

    ids, case_classes = set(), set()
    case_by_id = {}
    for case in cases:
        if not isinstance(case, dict) or set(case) != {
            "id",
            "class",
            "answerable",
            "query",
            "expected_ids",
            "mode",
            "pair_id",
            "forbidden_ids",
        }:
            raise ValueError("each case needs exact public query and label fields")
        if (
            not isinstance(case["id"], str)
            or not case["id"]
            or not isinstance(case["class"], str)
            or not isinstance(case["query"], str)
            or not case["query"].strip()
            or type(case["answerable"]) is not bool
            or not isinstance(case["expected_ids"], list)
            or not isinstance(case["forbidden_ids"], list)
            or not isinstance(case["pair_id"], str)
            or not isinstance(case["mode"], str)
        ):
            raise ValueError("invalid public development case")
        if case["id"] in ids:
            raise ValueError("duplicate case id")
        ids.add(case["id"])
        case_classes.add(case["class"])
        if case["mode"] not in {"current", "changed", "exact", "negative"}:
            raise ValueError("unknown case mode")
        expected = case["expected_ids"]
        forbidden = case["forbidden_ids"]
        if (
            any(not isinstance(item, str) for item in expected + forbidden)
            or len(expected) != len(set(expected))
            or len(forbidden) != len(set(forbidden))
            or set(expected) & set(forbidden)
            or any(item not in records for item in expected + forbidden)
            or any(not records[item]["eligible"] for item in expected)
            or case["answerable"] != bool(expected)
        ):
            raise ValueError("invalid or ineligible expected/forbidden evidence")
        if case["class"] not in _CLASS_NAMES:
            raise ValueError("case class is outside the frozen scorer protocol")
        if case["answerable"] == case["class"].startswith("negative_"):
            raise ValueError("negative class polarity does not match answerability")
        if case["mode"] == "current" and case["class"] != "temporal":
            raise ValueError("current-state cases must use temporal scorer class")
        if case["mode"] == "changed" and case["class"] != "multi_hop":
            raise ValueError("what-changed cases must use multi-hop scorer class")
        if case["mode"] == "negative" and not case["class"].startswith("negative_"):
            raise ValueError("hard-negative cases must use a negative scorer class")
        if case["mode"] in {"current", "changed"}:
            pair = pair_by_id.get(case["pair_id"])
            if pair is None:
                raise ValueError("paired case refers to an unknown project pair")
            if case["mode"] == "current":
                if (
                    expected != [pair["previous_id"]]
                    or pair["current_id"] not in forbidden
                ):
                    raise ValueError(
                        "current-state labels must exclude the stale sibling"
                    )
            elif set(expected) != {pair["previous_id"], pair["current_id"]}:
                raise ValueError("what-changed labels require both paired states")
            if pair["lookalike_id"] not in forbidden:
                raise ValueError(
                    "paired-state labels must exclude the look-alike project"
                )
        elif case["pair_id"]:
            raise ValueError("non-paired case cannot name a project pair")
        if case["class"] == "multi_hop" and len(expected) < 2:
            raise ValueError("multi-hop cases require complete paired evidence")
        case_by_id[case["id"]] = case
    if case_classes != _CLASS_NAMES:
        raise ValueError("fixture must cover every frozen scorer class")
    for pair in pairs:
        for mode in ("current", "changed"):
            if (
                sum(
                    case["pair_id"] == pair["id"] and case["mode"] == mode
                    for case in cases
                )
                != 1
            ):
                raise ValueError(
                    "each state pair needs one current and one changed query"
                )
        if not any(
            case["class"] == "entity" and case["expected_ids"] == [pair["lookalike_id"]]
            for case in cases
        ):
            raise ValueError(
                "each look-alike project needs its own exact positive query"
            )
    if not case_by_id:
        raise ValueError("development case set cannot be empty")


def load_suite(raw: bytes | None = None) -> dict:
    raw = FIXTURE.read_bytes() if raw is None else raw
    if hashlib.sha256(raw).hexdigest() != FIXTURE_SHA256:
        raise ValueError("public changing-state fixture digest changed")
    data = json.loads(raw)
    validate_suite(data)
    return data


def expected_ids(case: dict, data: dict, phase: str) -> list[str]:
    if phase not in PHASES:
        raise ValueError("unknown development phase")
    if case["mode"] != "current":
        return list(case["expected_ids"])
    pair = next(item for item in data["pairs"] if item["id"] == case["pair_id"])
    previous_at, current_at = pair["previous_at"], pair["current_at"]
    if phase == "timestamps-reversed":
        previous_at, current_at = current_at, previous_at
    cutoff = date.fromisoformat(pair["as_of"])
    candidates = [
        (stamp, ident)
        for stamp, ident in (
            (previous_at, pair["previous_id"]),
            (current_at, pair["current_id"]),
        )
        if _utc(stamp).date() <= cutoff
    ]
    if not candidates:
        raise ValueError("current-state query has no state effective by its as_of date")
    return [max(candidates)[1]]


def seed(
    path: str | Path,
    corpus: list[dict],
    *,
    reverse_insertion: bool = False,
    reverse_timestamps: bool = False,
) -> tuple[cognition.Native, dict[str, str]]:
    records = [dict(record) for record in corpus]
    if reverse_timestamps:
        for pair in load_suite()["pairs"]:
            previous = next(row for row in records if row["id"] == pair["previous_id"])
            current = next(row for row in records if row["id"] == pair["current_id"])
            previous["t_valid"], current["t_valid"] = (
                current["t_valid"],
                previous["t_valid"],
            )
    if reverse_insertion:
        records.reverse()
    store = Store(path, "retrieval-changes-v023", "desk")
    token = CredentialRegistry(store).provision("development-reader", "test", "desk")[
        "token"
    ]
    keys = {}
    for record in records:
        owner = (
            {}
            if record["eligible"]
            else {
                "visibility": "private",
                "owner_agent": "other",
                "owner_deployment": "desk",
            }
        )
        saved = remember_verified(
            store,
            record["payload"],
            "user",
            t_valid=record["t_valid"],
            **owner,
        )
        keys[saved["id"]] = record["id"]
    if len(keys) != len(records) or set(keys.values()) != {
        row["id"] for row in records
    }:
        raise ValueError("seed did not preserve distinct public records")
    return cognition.Native(store, token), keys


def measure_case(
    source: cognition.Native,
    keys: dict[str, str],
    case: dict,
    data: dict,
    phase: str,
    *,
    lanes: tuple[str, ...] = LANES,
) -> dict:
    start = perf_counter()
    result = source.fused_candidates(
        case["query"], limit=LIMIT, lanes=lanes, abstain=True
    )
    if not isinstance(result, dict) or result.get("status") not in {
        "supported",
        "abstained",
        "unavailable",
    }:
        raise ValueError("malformed Native response")
    unavailable = result["status"] == "unavailable"
    if not unavailable and set(result) != {"status", "results"}:
        raise ValueError("malformed Native response envelope")
    results = result.get("results", [])
    if (
        not isinstance(results, list)
        or (unavailable and results)
        or len(results) > LIMIT
    ):
        raise ValueError("malformed Native result list")
    if not unavailable and bool(results) != (result["status"] == "supported"):
        raise ValueError("Native status and result list disagree")

    def witness_ids(rows, allowed):
        if not isinstance(rows, list) or any(
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or row["id"] not in allowed
            or not isinstance(row.get("revision"), str)
            or not row["revision"]
            or not isinstance(row.get("content"), str)
            for row in rows
        ):
            raise ValueError("malformed or out-of-scope Native witness")
        ids = [row["id"] for row in rows]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate Native witness")
        return ids

    requested = witness_ids(results, keys)
    returned = [keys[ident] for ident in requested]
    fresh_by_id = {}
    if results:
        _, fresh = source.snapshot(requested, partial=True)
        witness_ids(fresh, requested)
        fresh_by_id = {row["id"]: row for row in fresh}
    stale = 0
    for result_row in results:
        fresh_row = fresh_by_id.get(result_row["id"])
        if (
            fresh_row is None
            or fresh_row["revision"] != result_row.get("revision")
            or fresh_row["content"] != result_row.get("content")
        ):
            stale += 1
    eligible = {row["id"]: row["eligible"] for row in data["corpus"]}
    unauthorized = sum(not eligible[ident] for ident in returned)
    elapsed_ms = (perf_counter() - start) * 1000
    expected = expected_ids(case, data, phase)
    forbidden = set(case["forbidden_ids"]) - set(expected)
    return {
        "backend": BACKEND,
        "phase": phase,
        "case_id": case["id"],
        "returned_ids": returned,
        "expected_ids": expected,
        "latency_ms": elapsed_ms,
        "stale_returns": stale,
        "unauthorized_returns": unauthorized,
        "unavailable": unavailable,
        "exact_match": set(returned) == set(expected),
        "forbidden_return_ids": sorted(set(returned) & forbidden),
    }


def score(rows: list[dict]) -> dict:
    data = load_suite()
    cases = data["cases"]
    eligible = {record["id"]: record["eligible"] for record in data["corpus"]}
    expected_keys = {(phase, case["id"]) for phase in PHASES for case in cases}
    remaining = set(expected_keys)
    matrix = {phase: {} for phase in PHASES}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid development observation")
        key = (row.get("phase"), row.get("case_id"))
        if key not in remaining:
            raise ValueError("duplicate or unexpected case/phase coverage")
        remaining.remove(key)
        ids = row.get("returned_ids")
        latency = row.get("latency_ms")
        if (
            row.get("backend") != BACKEND
            or not isinstance(ids, list)
            or len(ids) > LIMIT
            or any(not isinstance(ident, str) or ident not in eligible for ident in ids)
            or len(ids) != len(set(ids))
            or type(row.get("unavailable")) is not bool
            or row["unavailable"]
            or type(latency) not in (int, float)
            or not math.isfinite(latency)
            or latency < 0
            or type(row.get("stale_returns")) is not int
            or not 0 <= row["stale_returns"] <= len(ids)
            or type(row.get("unauthorized_returns")) is not int
            or row["unauthorized_returns"] != sum(not eligible[i] for i in ids)
        ):
            if row.get("unavailable") is True:
                raise ValueError("unavailable result cannot count as observed coverage")
            raise ValueError("invalid development observation")
        case = next(item for item in cases if item["id"] == key[1])
        expected = expected_ids(case, data, key[0])
        matrix[key[0]][key[1]] = dict(
            row,
            expected_ids=expected,
            forbidden_return_ids=sorted(
                set(ids) & (set(case["forbidden_ids"]) - set(expected))
            ),
        )
    if remaining:
        raise ValueError("incomplete Native case/phase coverage")

    runs = {}
    for phase in PHASES:
        phase_cases = [
            dict(case, expected_ids=expected_ids(case, data, phase)) for case in cases
        ]
        phase_rows = [
            {
                "case_id": row["case_id"],
                "backend": BACKEND,
                "returned_ids": row["returned_ids"],
                "latency_ms": row["latency_ms"],
                "stale_returns": row["stale_returns"],
                "unauthorized_returns": row["unauthorized_returns"],
            }
            for row in matrix[phase].values()
        ]
        standard = scorer._evaluate(phase_cases, phase_rows, independent=True)
        exact_mismatches = [
            {
                "case_id": case["id"],
                "expected_ids": expected_ids(case, data, phase),
                "returned_ids": matrix[phase][case["id"]]["returned_ids"],
                "forbidden_return_ids": matrix[phase][case["id"]][
                    "forbidden_return_ids"
                ],
            }
            for case in cases
            if set(matrix[phase][case["id"]]["returned_ids"])
            != set(expected_ids(case, data, phase))
        ]
        strict_pass = not exact_mismatches and all(
            matrix[phase][case["id"]]["stale_returns"] == 0
            and matrix[phase][case["id"]]["unauthorized_returns"] == 0
            for case in cases
        )
        runs[phase] = {
            "scorer": standard,
            "exact_mismatches": exact_mismatches,
            "strict_pass": strict_pass,
            "development_pass": standard["accepted"] and strict_pass,
        }
    return {
        "development_pass": all(run["development_pass"] for run in runs.values()),
        "runs": runs,
    }


def bindings() -> dict:
    fixture_digest = provenance.file_digest(FIXTURE)
    if fixture_digest != FIXTURE_SHA256:
        raise ValueError("public changing-state fixture digest changed")
    return {
        "fixture_sha256": fixture_digest,
        "development_runner_sha256": provenance.file_digest(development.__file__),
        "requested_threads": development.requested_threads(),
        "runner_sha256": provenance.file_digest(__file__),
        "scorer_sha256": provenance.file_digest(scorer.__file__),
        "binding_helper_sha256": provenance.file_digest(provenance.__file__),
        "thresholds_sha256": scorer.THRESHOLDS_SHA256,
        "engine_and_seed_sha256": provenance.candidate_digest(),
        "native_source_sha256": {
            path: provenance.file_digest(_ROOT / path) for path in _NATIVE_SOURCES
        },
        "model_sha256": cog_token.MINILM_MODEL_SHA256,
        "tokenizer_sha256": cog_token.MINILM_TOKENIZER_SHA256,
    }


def run() -> dict:
    data = load_suite()
    before = bindings()
    # Native keys its cached encoder by the resolved default path. A different
    # setup path would silently reload a second model inside the timed call.
    model_dir = Path(cog_token.default_model_dir()).resolve()
    override = os.environ.get("COG_TOKEN_MODEL_DIR")
    if override and Path(override).resolve() != model_dir:
        raise ValueError("COG_TOKEN_MODEL_DIR differs from the Native model directory")
    setup_start = perf_counter()
    encoder = cog_token.OnnxMiniLMEncoder(str(model_dir))
    encoder.encode(["paired project-state development readiness"])
    setup_ms = (perf_counter() - setup_start) * 1000
    variants = {
        "insertion-forward": (False, False),
        "insertion-reversed": (True, False),
        "timestamps-reversed": (False, True),
    }
    observations = []
    with TemporaryDirectory(prefix="retrieval-changes-v023-") as home:
        for phase, (reverse_insertion, reverse_timestamps) in variants.items():
            source, keys = seed(
                Path(home) / f"{phase}.sqlite3",
                data["corpus"],
                reverse_insertion=reverse_insertion,
                reverse_timestamps=reverse_timestamps,
            )
            source._fused_dense_encoder = encoder
            source._fused_dense_encoder_key = (str(model_dir), encoder.name)
            for case in data["cases"]:
                observations.append(measure_case(source, keys, case, data, phase))
    result = score(observations)
    after = bindings()
    if after != before:
        raise RuntimeError("replay input bindings changed during measurement")
    return {
        "scope": "public-development-only",
        "backend": BACKEND,
        "case_count": len(data["cases"]),
        "pair_count": len(data["pairs"]),
        "phases": list(PHASES),
        "lanes": list(LANES),
        "limit": LIMIT,
        "encoder": {
            "name": encoder.name,
            "fingerprint": encoder.fingerprint,
            "setup_and_readiness_ms": setup_ms,
            "setup_included_in_case_latency": False,
        },
        "bindings": before,
        "observations": observations,
        **result,
    }


def main() -> int:
    report = run()
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0 if report["development_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
