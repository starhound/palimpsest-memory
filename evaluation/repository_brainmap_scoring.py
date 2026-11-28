"""Structural checks and arm-blind source packets for the brain-map study.

Automated checks validate response shape, expected rubric vocabulary, and
whether citations point to the pinned, task-relevant implementation/test spans.
They do not determine whether a claim is true. Factual correctness and
unsupported-claim judgments remain explicitly pending independent source review.
"""

from __future__ import annotations

import json
import re
import uuid

from evaluation.repository_brainmap_study import SOURCE_REVISION, git_show, load_tasks

SCHEMA_VERSION = "repository-brainmap-structural-review-v1"
MAX_WORDS = 120
MAX_CITATIONS = 12
_CITATION = re.compile(r"^([A-Za-z0-9._/-]+):([1-9][0-9]*)$")

# Fixed evidence anchors in SOURCE_REVISION. The narrow ranges make the
# citation check reject unrelated lines from the right file; passing this
# check is only a citation-structure proxy, never a factual-correctness score.
_RELEVANT_LINES = {
    "invalid-turn-role": {
        "evaluation/replay_harness.py": ((48, 54),),
        "evaluation/test_replay_harness.py": ((467, 473),),
    },
    "duplicate-corpus-keys": {
        "evaluation/replay_harness.py": ((55, 68),),
        "evaluation/test_replay_harness.py": ((10, 16),),
    },
    "nonfinite-usage": {
        "evaluation/replay_harness.py": ((114, 125),),
        "evaluation/test_replay_harness.py": ((490, 495),),
    },
    "integral-usage": {
        "evaluation/replay_harness.py": ((114, 125),),
        "evaluation/test_replay_harness.py": ((497, 501),),
    },
    "positive-timeout": {
        "evaluation/replay_harness.py": ((141, 147),),
        "evaluation/test_replay_harness.py": ((503, 509),),
    },
    "preserve-config": {
        "evaluation/replay_harness.py": ((168, 175),),
        "evaluation/test_replay_harness.py": ((512, 523),),
    },
    "completion-report": {
        "evaluation/replay_harness.py": ((213, 219),),
        "evaluation/test_replay_harness.py": ((525, 535),),
    },
    "concurrent-report": {
        "evaluation/replay_harness.py": ((13, 25),),
        "evaluation/test_replay_harness.py": ((536, 548),),
    },
    "usage-symlink-race": {
        "evaluation/replay_harness.py": ((193, 212),),
        "evaluation/test_replay_harness.py": ((551, 565),),
    },
    "corpus-preflight": {
        "evaluation/replay_harness.py": ((65, 76), (151, 160)),
        "evaluation/test_replay_harness.py": ((476, 488),),
    },
    "budget-abstention": {
        "palimpsest/improvements.py": ((278, 298),),
        "tests/test_p1_memory_semantics.py": ((46, 54),),
    },
    "remote-search-envelope": {
        "palimpsest/client.py": ((87, 89),),
        "tests/test_global_server.py": ((52, 62),),
    },
}


class EvaluationInputError(ValueError):
    """A run does not match the frozen task/output contract."""


def _case(task_id: str) -> dict:
    for case in load_tasks()["cases"]:
        if case["id"] == task_id:
            if task_id not in _RELEVANT_LINES:
                raise EvaluationInputError("task has no frozen citation anchors")
            return case
    raise EvaluationInputError("unknown task")


def _decode_payload(payload) -> tuple[dict | None, str | None]:
    if isinstance(payload, dict):
        return payload, None
    if not isinstance(payload, str):
        return None, "response must be a JSON object or JSON string"
    try:
        value = json.loads(payload, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, ValueError):
        return None, "response is not valid JSON"
    if not isinstance(value, dict):
        return None, "response JSON must be an object"
    return value, None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response key")
        result[key] = value
    return result


def _in_ranges(line: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    return any(start <= line <= end for start, end in ranges)


def _pinned_lines(path: str) -> list[str]:
    return git_show(path).decode("utf-8").splitlines()


def evaluate_response(task_id: str, payload) -> dict:
    """Return non-factual structural proxies; factual outcomes remain null.

    `payload` is the model's JSON-only `{answer, citations}` response. Citation
    strings use `repository/path.py:line`. No arm, elapsed time, or provider
    metadata is accepted or copied into this result.
    """
    case = _case(task_id)
    response, parse_error = _decode_payload(payload)
    result = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "source_revision": SOURCE_REVISION,
        "automated_factual_correctness": None,
        "reviewed_correctness": {"status": "pending", "value": None},
        "unsupported_claims": {"status": "pending", "value": None},
        "proxy_limit": (
            "Structural checks cannot establish truth or support for claims; a passing result is not task correctness."
        ),
    }
    checks = {
        "json_valid": parse_error is None,
        "json_shape": False,
        "answer_word_limit": False,
        "expected_symbol_present": False,
        "contract_term_coverage": {},
        "citations_are_strings": False,
        "citation_count_within_limit": False,
        "citation_syntax_and_bounds": False,
        "implementation_cited": False,
        "test_cited": False,
        "task_relevant_line_coverage": False,
    }
    errors = [parse_error] if parse_error else []
    citations = []

    if response is not None:
        answer = response.get("answer")
        citation_values = response.get("citations")
        checks["json_shape"] = (
            set(response) == {"answer", "citations"}
            and isinstance(answer, str)
            and isinstance(citation_values, list)
        )
        if not checks["json_shape"]:
            errors.append("response must contain only string answer and citations list")
        if isinstance(answer, str):
            checks["answer_word_limit"] = len(answer.split()) <= MAX_WORDS
            lowered = answer.casefold()
            checks["expected_symbol_present"] = str(case["symbol"]).casefold() in lowered
            checks["contract_term_coverage"] = {
                term: term.casefold() in lowered for term in case["contract_terms"]
            }
            if not checks["answer_word_limit"]:
                errors.append("answer exceeds the 120-word limit")
            if not checks["expected_symbol_present"]:
                errors.append("expected implementation symbol is absent")
            if not all(checks["contract_term_coverage"].values()):
                errors.append("one or more expected rubric terms are absent")

        if isinstance(citation_values, list):
            checks["citations_are_strings"] = all(isinstance(item, str) for item in citation_values)
            checks["citation_count_within_limit"] = len(citation_values) <= MAX_CITATIONS
            if not checks["citations_are_strings"]:
                errors.append("each citation must be a path:line string")
            if not checks["citation_count_within_limit"]:
                errors.append("citation count exceeds the bounded review limit")
            relevant = _RELEVANT_LINES[task_id]
            pinned_cache = {}
            for raw in citation_values[:MAX_CITATIONS]:
                if not isinstance(raw, str):
                    continue
                match = _CITATION.fullmatch(raw)
                if not match:
                    citations.append({"citation": raw, "valid": False, "reason": "invalid syntax"})
                    continue
                path, number_text = match.groups()
                line_number = int(number_text)
                if path not in (case["target"], case["test_file"]):
                    citations.append({"citation": raw, "valid": False, "reason": "wrong task path"})
                    continue
                if path not in pinned_cache:
                    pinned_cache[path] = _pinned_lines(path)
                lines = pinned_cache[path]
                in_bounds = line_number <= len(lines)
                if not in_bounds:
                    citations.append({"citation": raw, "valid": False, "reason": "line outside pinned file"})
                    continue
                relevant_line = _in_ranges(line_number, relevant[path])
                citations.append({
                    "citation": raw,
                    "valid": True,
                    "task_relevant_line_proxy": relevant_line,
                })
            checks["citation_syntax_and_bounds"] = bool(citation_values) and all(
                item.get("valid", False) for item in citations
            )
            checks["implementation_cited"] = any(
                item.get("valid") and item["citation"].rsplit(":", 1)[0] == case["target"]
                for item in citations
            )
            checks["test_cited"] = any(
                item.get("valid") and item["citation"].rsplit(":", 1)[0] == case["test_file"]
                for item in citations
            )
            checks["task_relevant_line_coverage"] = all(
                any(
                    item.get("valid")
                    and item.get("task_relevant_line_proxy")
                    and item["citation"].rsplit(":", 1)[0] == path
                    for item in citations
                )
                for path in (case["target"], case["test_file"])
            )
            if not checks["citation_syntax_and_bounds"]:
                errors.append("one or more citations are malformed, out of scope, or out of bounds")
            if not checks["implementation_cited"] or not checks["test_cited"]:
                errors.append("both implementation and regression-test paths must be cited")
            if not checks["task_relevant_line_coverage"]:
                errors.append("citations do not cover both frozen task-relevant source spans")

    required = (
        "json_valid",
        "json_shape",
        "answer_word_limit",
        "expected_symbol_present",
        "citations_are_strings",
        "citation_count_within_limit",
        "citation_syntax_and_bounds",
        "implementation_cited",
        "test_cited",
        "task_relevant_line_coverage",
    )
    result["structural_proxy_status"] = "pass" if all(checks[name] for name in required) and all(
        checks["contract_term_coverage"].values()
    ) else "fail"
    result["checks"] = checks
    result["citations"] = citations
    result["errors"] = errors
    return result


def build_review_packet(task_id: str, payload) -> dict:
    """Build source packet with arm/time omitted and source review pending."""
    case = _case(task_id)
    response, parse_error = _decode_payload(payload)
    answer = response.get("answer") if response and isinstance(response.get("answer"), str) else None
    cited_lines = []
    citation_values = response.get("citations", []) if response else []
    citation_count_exceeded = isinstance(citation_values, list) and len(citation_values) > MAX_CITATIONS
    if isinstance(citation_values, list):
        for raw in citation_values[:MAX_CITATIONS]:
            if not isinstance(raw, str):
                continue
            match = _CITATION.fullmatch(raw)
            if not match:
                cited_lines.append({"citation": raw, "source_line": None, "status": "invalid syntax"})
                continue
            path, number_text = match.groups()
            line_number = int(number_text)
            if path not in (case["target"], case["test_file"]):
                cited_lines.append({"citation": raw, "source_line": None, "status": "wrong task path"})
                continue
            lines = _pinned_lines(path)
            if line_number > len(lines):
                cited_lines.append({"citation": raw, "source_line": None, "status": "line outside pinned file"})
                continue
            context_start = max(1, line_number - 2)
            context_end = min(len(lines), line_number + 2)
            cited_lines.append({
                "citation": raw,
                "source_revision": SOURCE_REVISION,
                "source_context": [
                    {"line": index, "text": lines[index - 1]}
                    for index in range(context_start, context_end + 1)
                ],
            })
    packet = {
        "schema_version": "repository-brainmap-blind-source-review-v1",
        # Random IDs cannot accidentally encode task arm, repeat, or latency.
        "blind_id": uuid.uuid4().hex,
        "task_id": task_id,
        "query": case["query"],
        "answer": answer,
        "citations_and_pinned_source_lines": cited_lines,
        "citation_count_exceeded": citation_count_exceeded,
        "reviewer_guidance": (
            "Judge factual correctness and unsupported claims against the pinned source lines. "
            "The structural proxy is intentionally omitted. Arm and timing fields are omitted; "
            "the answer itself may contain cues about its input. Record reviewer_id and "
            "reviewer_type=agent_source_review in the returned ballot."
        ),
        "reviewer_id": None,
        "reviewer_type": None,
        "reviewed_correctness": {"status": "pending", "value": None},
        "unsupported_claims": {"status": "pending", "value": None},
    }
    if parse_error:
        packet["response_parse_status"] = "invalid"
    return packet
