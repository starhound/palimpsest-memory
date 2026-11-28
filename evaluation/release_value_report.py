"""Read-only release-value evidence assembly, never release authorization.

The independently supplied manifest digest binds operator-reviewed local receipts.
Hashes establish integrity, NOT origin authenticity or correctness of a test oracle.
No model calls, engine database access, deployment, or network operations occur.
"""

import argparse
import hashlib
import json
import math
import os
import re
import stat
from pathlib import Path

ARMS = ("ordinary_tools", "good_summary", "palimpsest")


def require(condition, code):
    if not condition:
        raise ValueError(code)


def identity(value, length=40):
    return (
        isinstance(value, str)
        and re.fullmatch("[0-9a-f]{" + str(length) + "}", value) is not None
    )


def nonempty_rows(rows, key):
    require(isinstance(rows, list) and 0 < len(rows) <= 100, "empty_or_oversize_rows")
    values = [row[key] for row in rows]
    require(
        all(isinstance(value, str) and 0 < len(value) <= 256 for value in values),
        "row_identity",
    )
    require(len(set(values)) == len(values), "duplicate_rows")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_json_key")
        result[key] = value
    return result


def reject_constant(_value):
    raise ValueError("nonfinite_json")


def finite_float(value):
    result = float(value)
    require(math.isfinite(result), "nonfinite_json")
    return result


def collect(bundle, manifest_sha256):
    root = Path(bundle)
    verified = {}
    cached = {}
    total_bytes = 0

    def read(reference, *, text=False):
        nonlocal total_bytes
        name, expected = reference["path"], reference["sha256"]
        require(
            isinstance(name, str) and 0 < len(name) <= 512 and not name.startswith("/"),
            "artifact_path",
        )
        parts = name.split("/")
        require(all(part not in ("", ".", "..") for part in parts), "artifact_path")
        require(identity(expected, 64), "artifact_digest_format")
        if name in cached:
            require(verified[name] == expected, "artifact_conflicting_digest")
            data = cached[name]
        else:
            require(len(cached) < 128, "artifact_count_limit")
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                for part in parts[:-1]:
                    next_directory = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=directory,
                    )
                    os.close(directory)
                    directory = next_directory
                descriptor = os.open(
                    parts[-1],
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
                with os.fdopen(descriptor, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    require(
                        stat.S_ISREG(info.st_mode) and info.st_size <= 4 * 1024 * 1024,
                        "artifact_size_or_type",
                    )
                    data = stream.read(4 * 1024 * 1024 + 1)
            finally:
                os.close(directory)
            require(len(data) <= 4 * 1024 * 1024, "artifact_size_limit")
            total_bytes += len(data)
            require(total_bytes <= 16 * 1024 * 1024, "bundle_size_limit")
            require(
                hashlib.sha256(data).hexdigest() == expected, "artifact_digest_mismatch"
            )
            verified[name] = expected
            cached[name] = data
        return (
            data.decode()
            if text
            else json.loads(
                data,
                object_pairs_hook=unique_object,
                parse_constant=reject_constant,
                parse_float=finite_float,
            )
        )

    manifest = read({"path": "manifest.json", "sha256": manifest_sha256})
    require(manifest["version"] == "release-value-bundle-v1", "manifest_version")
    head = manifest["head"]
    require(identity(head), "head_format")
    for name in ("workflows", "safety"):
        nonempty_rows(manifest[name], "id")
    availability = manifest["availability"]
    require(
        set(availability) == {"production_activation", "missing_tasks", "vendors"},
        "availability_fields",
    )
    require(
        availability["production_activation"] in ("not_activated", "unverified"),
        "activation_not_certified",
    )
    require(
        isinstance(availability["missing_tasks"], list)
        and all(
            isinstance(value, str) and 0 < len(value) <= 256
            for value in availability["missing_tasks"]
        ),
        "missing_tasks",
    )
    vendors = availability["vendors"]
    require(isinstance(vendors, list) and len(vendors) <= 100, "vendors")
    if vendors:
        nonempty_rows(vendors, "id")
    for vendor in vendors:
        require(
            set(vendor) == {"id", "live_verified", "production_enabled"},
            "vendor_fields",
        )
        require(
            all(
                type(vendor[key]) is bool or vendor[key] is None
                for key in ("live_verified", "production_enabled")
            ),
            "vendor_status",
        )
        require(
            vendor["production_enabled"] is not True or vendor["live_verified"] is True,
            "vendor_activation",
        )
    ci = read(manifest["ci"])
    require(ci["headSha"] == head, "ci_head_mismatch")
    require(
        ci["status"] == "completed"
        and ci["conclusion"] in ("success", "failure", "cancelled"),
        "ci_not_complete",
    )
    nonempty_rows(ci["jobs"], "name")
    required = manifest["required_jobs"]
    require(
        isinstance(required, list)
        and 0 < len(required) <= 100
        and len(set(required)) == len(required),
        "required_jobs",
    )
    jobs = {job["name"]: job for job in ci["jobs"]}
    require(set(required) <= set(jobs), "missing_required_job")
    require(
        all(
            jobs[name]["status"] == "completed"
            and jobs[name]["conclusion"]
            in ("success", "failure", "cancelled", "skipped")
            for name in required
        ),
        "ci_job_not_complete",
    )
    required_passed = sum(jobs[name]["conclusion"] == "success" for name in required)
    workflows = []
    for row in manifest["workflows"]:
        require(row["head"] == head, "workflow_head_mismatch")
        require(
            isinstance(row["command"], str) and 0 < len(row["command"]) <= 2048,
            "workflow_command",
        )
        correct = json.dumps(read(row["actual"]), sort_keys=True) == json.dumps(
            read(row["expected"]), sort_keys=True
        )
        workflows.append(
            {"id": row["id"], "command": row["command"], "correct": correct}
        )
    controls = []
    for row in manifest["safety"]:
        require(row["head"] == head, "safety_head_mismatch")
        log = read(row["log"], text=True)
        test_id = row["test_id"]
        require(
            isinstance(test_id, str)
            and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9.]{1,255}", test_id),
            "control_test_id",
        )
        method = test_id.rsplit(".", 1)[-1]
        matches = re.findall(
            r"^"
            + re.escape(method + " (" + test_id + ") ... ")
            + r"(ok|FAIL|ERROR|skipped .+)$",
            log,
            re.MULTILINE,
        )
        summaries = re.findall(
            r"^Ran ([1-9][0-9]*) tests? in [0-9.]+s$", log, re.MULTILINE
        )
        finals = re.findall(r"^(OK(?: \(.*\))?|FAILED \(.*\))$", log, re.MULTILINE)
        require(
            len(matches) == len(summaries) == len(finals) == 1,
            "control_missing_or_ambiguous_runner",
        )
        controls.append(
            {
                "id": row["id"],
                "passed": matches[0] == "ok",
                "test_status": matches[0].split(" ", 1)[0],
                "suite_passed": finals[0].startswith("OK"),
            }
        )
    study = manifest["study"]
    require(identity(study["head"]), "study_head_format")
    require(
        study["classification"] in ("candidate", "historical"), "study_classification"
    )
    require(
        study["classification"] != "candidate" or study["head"] == head,
        "study_head_mismatch",
    )
    cases = study["cases"]
    require(
        isinstance(cases, list)
        and 0 < len(cases) <= 100
        and len(set(cases)) == len(cases),
        "study_cases",
    )
    observations = study["observations"]
    planned = {(case, arm) for case in cases for arm in ARMS}
    require(
        len(observations) == len(planned)
        and {(row["case"], row["arm"]) for row in observations} == planned,
        "study_cohort",
    )
    require(
        len({row["session_id"] for row in observations}) == len(observations),
        "study_sessions",
    )
    correct = {arm: 0 for arm in ARMS}
    expected_by_case = {}
    outcomes = {}
    costs = {arm: {"context_bytes": [], "elapsed_ms": []} for arm in ARMS}
    for row in observations:
        require(type(row["completed"]) is bool, "study_completed_type")
        require(
            isinstance(row["session_id"], str) and 0 < len(row["session_id"]) <= 256,
            "study_session",
        )
        require(
            type(row["context_bytes"]) is int and row["context_bytes"] >= 0,
            "context_cost",
        )
        require(
            type(row["elapsed_ms"]) in (int, float)
            and math.isfinite(row["elapsed_ms"])
            and row["elapsed_ms"] >= 0,
            "latency_cost",
        )
        expected = read(row["expected"])
        previous = expected_by_case.setdefault(row["case"], expected)
        require(
            json.dumps(previous, sort_keys=True)
            == json.dumps(expected, sort_keys=True),
            "study_oracle_mismatch",
        )
        actual = read(row["actual"])
        outcome = row["completed"] and json.dumps(actual, sort_keys=True) == json.dumps(
            expected, sort_keys=True
        )
        outcomes[row["case"], row["arm"]] = outcome if row["completed"] else None
        correct[row["arm"]] += int(outcome)
        if row["completed"]:
            for metric in ("context_bytes", "elapsed_ms"):
                costs[row["arm"]][metric].append(row[metric])
    require(
        study["claimed_correct"] == correct
        and all(type(value) is int for value in study["claimed_correct"].values()),
        "study_totals",
    )
    comparisons = {}
    for arm in ARMS[:-1]:
        pairs = [
            (outcomes[case, "palimpsest"], outcomes[case, arm])
            for case in cases
            if outcomes[case, "palimpsest"] is not None
            and outcomes[case, arm] is not None
        ]
        comparisons[arm] = {
            "paired": len(pairs),
            "wins": sum(a and not b for a, b in pairs),
            "losses": sum(b and not a for a, b in pairs),
            "ties": sum(a == b for a, b in pairs),
        }
    return {
        "version": "release-value-report-v1",
        "head": head,
        "manifest_sha256": manifest_sha256,
        "ci": {
            "required_passed": required_passed,
            "required": len(manifest["required_jobs"]),
        },
        "workflows": {
            "correct": sum(row["correct"] for row in workflows),
            "total": len(workflows),
            "rows": workflows,
        },
        "safety": {
            "passed": sum(row["passed"] for row in controls),
            "total": len(controls),
            "rows": controls,
        },
        "matched_outcomes": {
            "head": study["head"],
            "classification": study["classification"],
            "correct": correct,
            "cases": len(cases),
            "comparisons": comparisons,
            "costs": costs,
            "completed": sum(row["completed"] for row in observations),
            "gain_demonstrated": all(row["completed"] for row in observations)
            and correct["palimpsest"]
            > max(correct["ordinary_tools"], correct["good_summary"]),
        },
        "availability": manifest["availability"],
        "input_sha256": verified,
        "origin_authenticity_verified": False,
        "release_authorized": False,
        "limitations": [
            "Integrity is not origin authenticity or independent oracle validation.",
            "Historical outcomes do not certify the candidate or production activation.",
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        report = collect(args.bundle, args.manifest_sha256)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        UnicodeError,
        RecursionError,
        OverflowError,
    ):
        parser.exit(2, "release_value_report: invalid_evidence\n")
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
