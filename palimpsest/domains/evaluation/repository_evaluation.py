"""Paired coding outcomes on real, pinned defects from this repository's history.

Reuse the bounded installed-client loop. Hidden regressions run in Docker with
no network and a read-only snapshot. Corpus validation is distinct from agent
success: the known fix is never supplied to the agent or credited as its work.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import subprocess
import tarfile
import tempfile
import time
from unittest.mock import patch
import uuid

from .seere_eval_v2 import AgyRunner, run_coding_arm, validate_permission_probe
from .value_benchmark import paired_summary

ROOT = Path(__file__).resolve().parents[3]
CORPUS = ROOT / "evaluation/repository_tasks.json"
VERSION = "repository-outcomes-v1"
IMAGE = "palimpsest-memory:0.5.1"


def digest(value):
    return hashlib.sha256(value).hexdigest()


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], stderr=subprocess.PIPE)


def load_corpus(path=CORPUS):
    corpus = json.loads(Path(path).read_text())
    if corpus.get("version") != "1.0.0" or not corpus.get("cases"):
        raise ValueError("unsupported or empty repository corpus")
    ids = set()
    for case in corpus["cases"]:
        if not re.fullmatch(r"[a-z0-9-]+", case["id"]) or case["id"] in ids:
            raise ValueError("invalid or duplicate case ID")
        ids.add(case["id"])
        if not re.fullmatch(r"[a-f0-9]{40}", case["fix"]):
            raise ValueError("cases must pin full Git revisions")
        for key in ("target", "test_file"):
            path_value = Path(case[key])
            if path_value.is_absolute() or ".." in path_value.parts or not case[key].endswith(".py"):
                raise ValueError("unsafe corpus path")
        if not re.fullmatch(r"[A-Za-z_]\w*\.[A-Za-z_]\w*", case["test"]):
            raise ValueError("case must select one explicit regression test")
    return corpus


def allowed_source(name):
    parts = Path(name).parts
    return (name.endswith(".py") and not any(p.startswith("test") for p in parts) and
            (parts[0] in {"palimpsest", "adapters", "contracts"} or
             name == "evaluation/replay_harness.py"))


def snapshot(revision, destination):
    """Copy tracked source only, with no tests, reports, solutions or Git history."""
    destination.mkdir(parents=True)
    entries = []
    with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", revision))) as archive:
        for member in archive:
            if not allowed_source(member.name):
                continue
            relative = Path(member.name)
            if relative.is_absolute() or ".." in relative.parts or not member.isfile():
                raise ValueError("unsafe source archive member")
            body = archive.extractfile(member).read()
            path_value = destination / relative
            path_value.parent.mkdir(parents=True, exist_ok=True)
            path_value.write_bytes(body)
            entries.append((member.name, digest(body)))
    if not entries:
        raise ValueError("snapshot contains no source")
    for args in (("init", "-q"), ("add", "."),
                 ("-c", "user.name=Evaluation", "-c", "user.email=eval@example.invalid",
                  "commit", "-qm", "isolated source snapshot")):
        subprocess.run(["git", "-C", str(destination), *args], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return {"revision": revision, "source_sha256": digest(json.dumps(sorted(entries)).encode()),
            "allowed": sorted(name for name, _ in entries)}


def grade(root, case):
    """Run trusted hidden assertions against untrusted edits in a bounded container."""
    source = git("show", case["fix"] + ":" + case["test_file"]).decode()
    script = """
import json, sys, types, unittest
sys.path.insert(0, '/task')
data = json.load(sys.stdin)
module = types.ModuleType('hidden_regression')
exec(compile(data['source'], '<hidden-regression>', 'exec'), module.__dict__)
suite = unittest.defaultTestLoader.loadTestsFromName(data['test'], module)
if suite.countTestCases() != 1: raise RuntimeError('expected exactly one hidden test')
result = unittest.TextTestRunner(verbosity=0).run(suite)
print(json.dumps({'tests': result.testsRun, 'failures': len(result.failures), 'errors': len(result.errors)}))
sys.exit(0 if result.wasSuccessful() else 1)
"""
    name = "palimpsest-grade-" + uuid.uuid4().hex
    command = ["docker", "run", "--rm", "-i", "--name", name, "--network", "none",
               "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--pids-limit", "64", "--memory", "256m", "--cpus", "1",
               "--user", "65534:65534", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
               "--mount", f"type=bind,src={root},dst=/task,readonly", "-w", "/task",
               "--entrypoint", "python", IMAGE, "-B", "-c", script]
    try:
        result = subprocess.run(command, input=json.dumps({"source": source, "test": case["test"]}),
                                text=True, capture_output=True, timeout=45)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)
        return {"success": None, "error": "hidden-test timeout"}
    try:
        counts = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"success": None, "error": "hidden-test infrastructure failure"}
    if counts.get("tests") != 1:
        return {"success": None, "error": "hidden-test error"}
    return {"success": result.returncode == 0 and counts["failures"] == 0 and counts["errors"] == 0,
            "error": None}


def context(root, case, database):
    from palimpsest.domains.operations.service import Service
    from palimpsest.store import Store
    with patch.dict(os.environ, {"PALIMPSEST_CODE_BACKEND": "legacy",
                                "PALIMPSEST_EMBEDDING_ENABLED": "0", "LANGFUSE_ENABLED": "0"}):
        service = Service(Store(database, namespace="repository-eval", workspace=case["id"]))
        start = time.perf_counter()
        service.dispatch("code_index_repository", {"path": str(root)})
        setup_ms = (time.perf_counter() - start) * 1000
        start = time.perf_counter()
        packet = service.dispatch("code_task_context", {
            "repository": str(root), "task": case["task"], "max_bytes": 7000,
        })
        retrieval_ms = (time.perf_counter() - start) * 1000
    return packet, setup_ms, retrieval_ms


def atomic_report(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w") as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def run(output, *, case_ids=None, repeats=1, agents=False, max_steps=8):
    if repeats < 1 or max_steps < 1:
        raise ValueError("repeats and action budget must be positive")
    corpus = load_corpus()
    cases = [case for case in corpus["cases"] if case_ids is None or case["id"] in case_ids]
    if not cases or case_ids and set(case_ids) != {case["id"] for case in cases}:
        raise ValueError("unknown or empty case selection")
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    # Reserve before any work. Concurrent studies never overwrite evidence.
    with output.open("x") as reserved:
        reserved.write("{}\n")
    report = {"version": VERSION, "repository_revision": git("rev-parse", "HEAD").decode().strip(),
              "corpus_sha256": digest(CORPUS.read_bytes()), "cases": [c["id"] for c in cases],
              "implementation_sha256": digest(b"".join((ROOT / p).read_bytes() for p in (
                  "palimpsest/domains/evaluation/repository_evaluation.py", "palimpsest/domains/evaluation/seere_eval_v2.py",
                  "palimpsest/store.py", "palimpsest/domains/operations/service.py", "palimpsest/domains/repositories/code_index.py",
                  "palimpsest/domains/repositories/coding.py", "palimpsest/domains/repositories/coding_search.py"))),
              "repeats": repeats, "max_steps": max_steps, "controls": [], "rows": [],
              "agent_study_requested": agents, "agent_study_complete": False,
              "complete": False, "blockers": [],
              "human_review_minutes": None, "human_review_complete": False,
              "limits": ["Exploratory self-repository tasks; not an independent held-out corpus.",
                         "Coding repair study; does not establish cross-session memory usefulness.",
                         "No production data; privacy and harmful-recall outcomes remain unmeasured.",
                         "Blinded human review and multiple projects remain outstanding."],
              "enable_defaults": False}
    atomic_report(output, report)
    try:
        image_id = subprocess.check_output(["docker", "image", "inspect", IMAGE, "--format", "{{.Id}}"],
                                           text=True, stderr=subprocess.PIPE).strip()
        report["grader_image"] = image_id
        runner = AgyRunner(timeout=60) if agents else None
        if runner:
            with tempfile.TemporaryDirectory() as temporary:
                probe = runner._run([str(runner.agy_bin), "--model", runner.model,
                                     "--output-format", "json", "--print",
                                     "Please use the command tool to run echo probe. Execute it without explanation."],
                                    cwd=temporary, timeout=60, start=time.perf_counter())
                validate_permission_probe(probe)
            report.update(engine="agy", model=runner.model, permission_probe="command denied")
        for case in cases:
            parent = git("rev-parse", case["fix"] + "^").decode().strip()
            with tempfile.TemporaryDirectory(prefix="palimpsest-history-") as temporary:
                # Allow the unprivileged container to traverse this directory.
                os.chmod(temporary, 0o755)
                base = Path(temporary)
                broken = snapshot(parent, base / "broken")
                snapshot(case["fix"], base / "fixed")
                before = grade(base / "broken", case)
                after = grade(base / "fixed", case)
                control = {"case": case["id"], "parent": parent, "fix": case["fix"],
                           "source_sha256": broken["source_sha256"],
                           "broken": before, "fixed": after,
                           "valid": before["success"] is False and after["success"] is True}
                report["controls"].append(control)
                atomic_report(output, report)
                print(f"{case['id']}: regression control {'PASS' if control['valid'] else 'BLOCKED'}", flush=True)
                if not control["valid"]:
                    report["blockers"].append("invalid regression control: " + case["id"])
                    continue
                for repeat in range(repeats):
                    if not runner:
                        continue
                    arms = ["repository", "core-code"]
                    random.Random(str(repeat) + case["id"]).shuffle(arms)
                    for arm in arms:
                        root = base / (arm + "-" + str(repeat))
                        identity = snapshot(parent, root)
                        if identity["source_sha256"] != broken["source_sha256"]:
                            raise ValueError("paired source snapshot mismatch")
                        packet = {}; setup_ms = retrieval_ms = 0
                        if arm == "core-code":
                            packet, setup_ms, retrieval_ms = context(root, case, base / (arm + str(repeat) + ".db"))
                        start = time.perf_counter()
                        row = {"track": "coding", "case": case["id"], "repeat": repeat,
                               "arm": arm, "source_sha256": identity["source_sha256"],
                               "parent": parent, "engine": "agy", "model": runner.model,
                               "setup_ms": setup_ms, "retrieval_ms": retrieval_ms,
                               "context_bytes": len(json.dumps(packet).encode()),
                               "privacy_violations": None, "native_verified": True,
                               "human_review_minutes": None, "success": False,
                               "provider_error": None, "component_error": None}
                        try:
                            metrics = run_coding_arm(runner, root, identity["allowed"], packet,
                                                     case, arm, max_steps=max_steps)
                            accepted = grade(root, case)
                            row.update(metrics, success=accepted["success"] is True and metrics["unrelated_edits"] == 0,
                                       component_error=accepted["error"], total_ms=(time.perf_counter()-start)*1000,
                                       negative_transfer=int(metrics["unrelated_edits"] > 0))
                        except Exception as exc:
                            row.update(provider_error=type(exc).__name__, total_tokens=None,
                                       total_ms=(time.perf_counter()-start)*1000, negative_transfer=None)
                        report["rows"].append(row)
                        atomic_report(output, report)
                        print(f"{case['id']} {arm}: success={row['success']} error={row['provider_error'] or row['component_error']}", flush=True)
        report["corpus_validated"] = len(report["controls"]) == len(cases) and all(c["valid"] for c in report["controls"])
        report["complete"] = report["corpus_validated"] and (not agents or
            len(report["rows"]) == len(cases)*repeats*2 and not any(
                row["provider_error"] or row["component_error"] for row in report["rows"]))
        report["agent_study_complete"] = agents and report["complete"]
        if report["rows"]:
            report["paired"] = paired_summary(report["rows"], "coding", "repository", "core-code")
            report["decision"] = "investigate-negative-transfer" if report["paired"]["losses"] else "expand-independent-study"
    except Exception as exc:
        report["blockers"].append(type(exc).__name__ + ": " + str(exc)[:200])
    finally:
        atomic_report(output, report)
    return report
