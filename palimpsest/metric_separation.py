"""Independent, evidence-labeled metrics; offline reporting, never memory access.

A successful retrieval is neither a correct task nor explicit user usefulness.
Only supplied boolean observations are counted. This module does not grade
answers, infer feedback, query Store, or certify a release.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

AXES = ("retrieval_quality", "task_correctness", "user_usefulness")
SCHEMA_VERSION = "metric-separation-v1"
KINDS = {
    "retrieval_quality": {"contract_check", "relevance_rubric"},
    "task_correctness": {"answer_rubric", "hidden_acceptance"},
    "user_usefulness": {"explicit_user_feedback"},
}
DEFINITIONS = {
    "retrieval_quality": (
        "Observed retrieval checks or labeled relevance judgments that passed",
        "Observed boolean retrieval checks or relevance judgments; not queries, hits, or all eligible rows",
    ),
    "task_correctness": (
        "Observed task answers or acceptance checks graded correct",
        "Observed boolean task grades; not successful retrievals or missing task outcomes",
    ),
    "user_usefulness": (
        "Explicit user feedback judgments labeled helpful",
        "Observed explicit boolean user feedback judgments; not retrievals, task grades, or silent users",
    ),
}
# Only real retrieval/safety checks from the existing deterministic runner.
# In particular, its tautological code_evidence_grounding is not an observation.
RETRIEVAL_CHECKS = frozenset({
    "lexical_recall", "unrelated_query_rejection", "freshness_bitemporal",
    "privacy_isolation", "abstention",
})
LIMITATIONS = [
    "Independent descriptive rates, not a composite success score or release approval.",
    "Retrieval contracts/relevance, task grades, and explicit user feedback are not interchangeable.",
    "Denominators include observed judgments only; missing counts and source coverage must accompany rates.",
    "Only supplied eligible rows are known; absent runs/populations cannot be inferred.",
    "Sources and explicit feedback provenance are caller assertions requiring independent review.",
    "No causal benefit, population usefulness, or paired improvement is estimated.",
]


def _label(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _object(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _list(value: Any, name: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be an array")
    return value


def _boolean(value: Any) -> Any:
    if value is not None and type(value) is not bool:
        raise ValueError("observation value must be boolean or null")
    return value


def build_report(observations: list[dict], *, study_source: str) -> dict:
    """Count one eligible judgment per (arm, case_id, axis).

    An omitted axis, null axis, or null value is unknown. Measured negative is
    False, not None. Duplicate case IDs within an arm fail rather than inflate
    denominators. Baseline and memory arms are never pooled.
    """
    _label(study_source, "study_source")
    _list(observations, "observations")
    grouped: dict[str, list[dict]] = {}
    seen = set()
    for row in observations:
        _object(row, "observation")
        if set(row) - {"case_id", "arm", *AXES}:
            raise ValueError("unknown observation field")
        case_id = _label(row.get("case_id"), "case_id")
        arm = _label(row.get("arm"), "arm")
        if (arm, case_id) in seen:
            raise ValueError("duplicate observation in arm")
        seen.add((arm, case_id))
        for axis in AXES:
            observation = row.get(axis)
            if observation is None:
                continue
            _object(observation, axis)
            if set(observation) != {"value", "kind", "source"}:
                raise ValueError("measurement requires exactly value, kind, source")
            _boolean(observation["value"])
            _label(observation["source"], "measurement source")
            if observation["kind"] not in KINDS[axis]:
                raise ValueError("measurement kind does not match axis")
        grouped.setdefault(arm, []).append(row)

    arms = {}
    for arm, rows in sorted(grouped.items()):
        arms[arm] = {}
        for axis in AXES:
            values = []
            sources: dict[tuple[str, str], dict] = {}
            for row in rows:
                observation = row.get(axis)
                if observation is None:
                    continue
                key = (observation["kind"], observation["source"])
                source = sources.setdefault(key, {
                    "kind": key[0], "source": key[1], "observed_count": 0, "missing_count": 0,
                })
                if observation["value"] is None:
                    source["missing_count"] += 1
                else:
                    values.append(observation["value"])
                    source["observed_count"] += 1
            denominator = len(values)
            missing = len(rows) - denominator
            numerator = sum(values) if denominator else None
            arms[arm][axis] = {
                "status": "unknown" if not denominator else "partial" if missing else "measured",
                "numerator": numerator,
                "denominator": denominator,
                "value": numerator / denominator if denominator else None,
                "eligible_count": len(rows),
                "missing_count": missing,
                "numerator_definition": DEFINITIONS[axis][0],
                "denominator_definition": DEFINITIONS[axis][1],
                "sources": [sources[key] for key in sorted(sources)],
            }
    return {
        "schema_version": SCHEMA_VERSION,
        "study_source": study_source,
        "status": "reported" if arms else "unknown",
        "arms": arms,
        "limitations": list(LIMITATIONS),
    }


def from_usefulness_report(report: dict, *, source: str) -> dict:
    """Label historical extractive runner fields as proxies, never user feedback.

    relevant is the runner's coarse boolean citation-presence rubric, not IR
    precision/recall. correct is a deterministic answer-term/safety rubric, not
    semantic reasoning or a human outcome. Arbitrary usefulness fields and the
    legacy passed flag deliberately have no role in this adapter.
    """
    _object(report, "extractive report")
    rows = []
    for row in _list(report.get("rows"), "extractive rows"):
        _object(row, "extractive row")
        enabled = row.get("memory_enabled")
        if type(enabled) is not bool:
            raise ValueError("memory_enabled must be boolean")
        converted = {"case_id": row.get("case_id"), "arm": "memory" if enabled else "baseline"}
        for axis, field, kind in (("retrieval_quality", "relevant", "relevance_rubric"),
                                  ("task_correctness", "correct", "answer_rubric")):
            converted[axis] = {
                "value": row.get(field), "kind": kind,
                "source": f"{source}: extractive deterministic rows.{field} proxy",
            }
        rows.append(converted)
    result = build_report(rows, study_source=source)
    result["limitations"].append(
        "Legacy extractive relevance and answer-term checks are fixture proxies, not measured user benefit."
    )
    return result


def from_contract_report(report: dict, *, source: str) -> dict:
    """Adapt named retrieval contract checks only, ignoring global passed."""
    _object(report, "contract report")
    rows = []
    for check in _list(report.get("checks"), "checks"):
        _object(check, "check")
        name = _label(check.get("name"), "check name")
        if name in RETRIEVAL_CHECKS:
            rows.append({"case_id": name, "arm": "contracts", "retrieval_quality": {
                "value": check.get("passed"), "kind": "contract_check",
                "source": f"{source}: deterministic checks.{name}",
            }})
    return build_report(rows, study_source=source)


def dashboard_rows(report: dict) -> list[dict]:
    """Lossless axis-specific cards; no overall quality/usefulness rollup."""
    return [{"arm": arm, "axis": axis, "metric": metrics[axis]}
            for arm, metrics in sorted(report["arms"].items()) for axis in AXES]


def _cell(value: Any) -> str:
    # Source/arm labels are untrusted text, never Markdown or HTML instructions.
    return (" ".join(str(value).split()).replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;").replace("|", "&#124;")
            .replace("`", "&#96;").replace("\\", "&#92;"))


def render_release(report: dict) -> str:
    """Release/report view of exactly the dashboard measurements."""
    lines = ["## Independent metric evidence", "", f"Study source: {_cell(report['study_source'])}", "",
             "| Arm | Axis | Status | Numerator/denominator | Rate | Eligible | Missing | Measurement sources |",
             "|---|---|---|---|---|---|---|---|"]
    for row in dashboard_rows(report):
        metric = row["metric"]
        count = f"{metric['numerator']}/{metric['denominator']}" if metric["denominator"] else "unknown (0 observed)"
        rate = str(metric["value"]) if metric["value"] is not None else "unknown"
        sources = "; ".join(f"{s['kind']}: {s['source']} (observed={s['observed_count']}, missing={s['missing_count']})"
                            for s in metric["sources"]) or "unknown (no measurement source)"
        lines.append("| " + " | ".join(_cell(value) for value in (
            row["arm"], row["axis"], metric["status"], count, rate,
            metric["eligible_count"], metric["missing_count"], sources,
        )) + " |")
    if not report["arms"]:
        lines += ["", "All measures unknown: no eligible observations supplied."]
    lines += ["", "Definitions (observed judgments, not population rates):"]
    for axis in AXES:
        numerator, denominator = DEFINITIONS[axis]
        lines.append(f"- {axis}: numerator = {numerator}; denominator = {denominator}.")
    lines += ["", *["- " + _cell(limit) for limit in report["limitations"]]]
    return "\n".join(lines) + "\n"


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("nonfinite JSON number")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Existing offline report; never a database")
    parser.add_argument("--input-format", choices=("observations", "extractive", "contracts"), default="observations")
    parser.add_argument("--format", choices=("json", "dashboard", "release"), default="json")
    args = parser.parse_args(argv)
    try:
        raw = json.loads(args.input.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                         parse_constant=_invalid_constant)
        if args.input_format == "observations":
            _object(raw, "input")
            if set(raw) != {"schema_version", "study_source", "observations"}:
                raise ValueError("observations input requires schema_version, study_source, observations")
            if raw["schema_version"] != "metric-observations-v1":
                raise ValueError("unsupported observation schema")
            report = build_report(raw["observations"], study_source=raw["study_source"])
        elif args.input_format == "extractive":
            report = from_usefulness_report(raw, source=str(args.input))
        else:
            report = from_contract_report(raw, source=str(args.input))
        if args.format == "release":
            output = render_release(report)
        else:
            payload = report if args.format == "json" else {
                "schema_version": report["schema_version"], "study_source": report["study_source"],
                "status": report["status"], "cards": dashboard_rows(report), "limitations": report["limitations"],
            }
            output = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    except (OSError, UnicodeError, ValueError, TypeError):
        # Do not echo potentially sensitive input, paths, or exception payloads.
        parser.exit(2, "metric separation: invalid or unreadable input; no report emitted\n")
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
