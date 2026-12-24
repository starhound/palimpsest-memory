"""Run exhaustive unittest discovery with bounded whole-module work claims.

Canonical serial discovery remains the release gate. This PR runner preserves
its complete test inventory and within-module order, including duplicate executions.
"""

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

# Script execution puts scripts/, not the checkout, on sys.path. Both the
# coordinator and fresh worker interpreters must discover this exact source.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.affected_tests import select_affected_tests


def leaves(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from leaves(item)
        else:
            yield item


def discover(start):
    sys.path.insert(0, str(start))
    loader = unittest.TestLoader()
    suite = loader.discover(str(start), pattern="test_*.py")
    if loader.errors:
        raise RuntimeError("\n".join(loader.errors))
    return list(leaves(suite))


def worker(start, manifest, index):
    plan = json.loads(manifest.read_text())
    cases = discover(start)
    if [case.id() for case in cases] != plan["all_ids"]:
        raise RuntimeError("incomplete or changed worker discovery inventory")
    selected_ids = plan["selected_ids"]
    selected_set = set(selected_ids)
    cases = [case for case in cases if case.id() in selected_set]
    if [case.id() for case in cases] != selected_ids:
        raise RuntimeError("incomplete or changed selected worker inventory")
    receipt = {
        "ids": [],
        "modules": [],
        "tests_run": 0,
        "skipped": 0,
        "failures": 0,
        "errors": 0,
        "expected_failures": 0,
        "unexpected_successes": 0,
        "passed": True,
    }
    # Atomic directory creation gives each whole module exactly one owner.
    # The next free worker claims the next unowned module, not a static cohort.
    for position, module in enumerate(plan["modules"]):
        try:
            manifest.with_name(f"claim-{position}").mkdir()
        except FileExistsError:
            continue
        selected = [case for case in cases if case.__class__.__module__ == module]
        ids = [case.id() for case in selected]
        if ids != plan["ids"][position]:
            raise RuntimeError("incomplete or changed worker discovery inventory")
        started = time.monotonic()
        result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(selected))
        if result.testsRun != len(ids):
            raise RuntimeError("incomplete worker execution")
        receipt["ids"].extend(ids)
        receipt["modules"].append(
            {"position": position, "seconds": time.monotonic() - started}
        )
        receipt["tests_run"] += result.testsRun
        for key, values in (
            ("skipped", result.skipped),
            ("failures", result.failures),
            ("errors", result.errors),
            ("expected_failures", result.expectedFailures),
            ("unexpected_successes", result.unexpectedSuccesses),
        ):
            receipt[key] += len(values)
        receipt["passed"] = receipt["passed"] and result.wasSuccessful()
    manifest.with_name(f"worker-{index}.json").write_text(json.dumps(receipt))
    return 0 if receipt["passed"] else 1


def coordinate(start, workers, deadline, report, base_sha=None, head_sha=None):
    expires = time.monotonic() + deadline
    all_cases = discover(start)
    if not all_cases:
        raise RuntimeError("empty discovery cannot certify success")
    decision = None
    cases = all_cases
    if base_sha is not None:
        decision = select_affected_tests(base_sha, head_sha, cwd=start.parent)
        if decision["mode"] == "subset":
            # discover(start_dir=tests) imports test_x, not tests.test_x.
            selected = {name.removeprefix("tests.") for name in decision["tests"]}
            if selected and selected <= {case.__class__.__module__ for case in all_cases}:
                cases = [case for case in all_cases if case.__class__.__module__ in selected]
            else:
                decision = {"mode": "full", "reason": "unmatched test module"}
    modules = {}
    for case in cases:
        modules.setdefault(case.__class__.__module__, []).append(case.id())
    count = min(workers, len(modules))
    # Case count chooses initial priority only, never fixed worker occupancy.
    # Whole-module claims retain module fixture/lifecycle semantics.
    ordered = sorted(modules, key=lambda name: (-len(modules[name]), name))
    ids = [modules[name] for name in ordered]
    children = []
    with tempfile.TemporaryDirectory(prefix="palimpsest-discovery-") as directory:
        manifest = Path(directory) / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "modules": ordered,
                    "ids": ids,
                    "all_ids": [case.id() for case in all_cases],
                    "selected_ids": [case.id() for case in cases],
                    "selection": decision or {"mode": "full", "reason": "default exhaustive"},
                }
            )
        )
        try:
            for index in range(count):
                if time.monotonic() >= expires:
                    raise RuntimeError(
                        "discovery deadline exceeded before worker launch"
                    )
                children.append(
                    subprocess.Popen(
                        [
                            sys.executable,
                            str(Path(__file__).resolve()),
                            "--start",
                            str(start),
                            "--manifest",
                            str(manifest),
                            "--worker-index",
                            str(index),
                        ],
                        start_new_session=True,
                    )
                )
            for child in children:
                remaining = expires - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("discovery deadline exceeded")
                try:
                    child.wait(timeout=remaining)
                except subprocess.TimeoutExpired as exc:
                    raise RuntimeError("discovery deadline exceeded") from exc
            receipts = []
            claimed = set()
            for index, child in enumerate(children):
                path = manifest.with_name(f"worker-{index}.json")
                if not path.is_file():
                    raise RuntimeError("incomplete worker: no execution receipt")
                receipt = json.loads(path.read_text())
                positions = [row["position"] for row in receipt["modules"]]
                if (
                    any(
                        type(position) is not int or not 0 <= position < len(ordered)
                        for position in positions
                    )
                    or len(set(positions)) != len(positions)
                    or claimed.intersection(positions)
                ):
                    raise RuntimeError("incomplete or duplicate module execution")
                expected = [
                    identifier for position in positions for identifier in ids[position]
                ]
                if (
                    receipt["ids"] != expected
                    or receipt["tests_run"] != len(expected)
                    or child.returncode != (0 if receipt["passed"] else 1)
                ):
                    raise RuntimeError("incomplete or inconsistent worker result")
                claimed.update(positions)
                receipts.append(receipt)
            if claimed != set(range(len(ordered))):
                raise RuntimeError("incomplete aggregate module execution")
            result = {
                "schema": "palimpsest-complete-discovery-v1",
                "complete": True,
                "passed": all(row["passed"] for row in receipts),
                "discovered": len(all_cases),
                "selected": len(cases),
                "selection": decision or {"mode": "full", "reason": "default exhaustive"},
                "workers": count,
                "executed_ids": [
                    identifier for row in receipts for identifier in row["ids"]
                ],
                "scheduling": "whole-module-claims-v1",
                "worker_results": receipts,
                "seconds": deadline - (expires - time.monotonic()),
            }
            for key in (
                "tests_run",
                "skipped",
                "failures",
                "errors",
                "expected_failures",
                "unexpected_successes",
            ):
                result[key] = sum(row[key] for row in receipts)
            if result["tests_run"] != len(cases):
                raise RuntimeError("incomplete aggregate execution")
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(json.dumps(result, indent=2) + "\n")
            print(
                json.dumps(
                    {
                        key: value
                        for key, value in result.items()
                        if key not in {"executed_ids", "worker_results"}
                    }
                ),
                flush=True,
            )
            return 0 if result["passed"] else 1
        finally:
            for child in children:
                if child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=Path, default=Path("tests"))
    parser.add_argument("--workers", type=int, choices=(1, 2), default=2)
    parser.add_argument("--deadline", type=float, default=870)
    parser.add_argument("--report", type=Path, default=Path("discovery-result.json"))
    parser.add_argument("--manifest", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--worker-index", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--base-sha")
    parser.add_argument("--head-sha")
    args = parser.parse_args(argv)
    if (args.base_sha is None) != (args.head_sha is None):
        parser.error("--base-sha and --head-sha must be supplied together")
    if not math.isfinite(args.deadline) or args.deadline <= 0 or args.deadline > 870:
        parser.error("deadline must be finite and within (0,870]")
    if args.manifest is not None:
        return worker(args.start.resolve(), args.manifest, args.worker_index)
    if args.report.exists():
        parser.error("report already exists; preserve previous evidence")
    try:
        return coordinate(
            args.start.resolve(), args.workers, args.deadline, args.report,
            args.base_sha, args.head_sha,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
