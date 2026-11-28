"""v2 Seere evaluation harness: cases, agy runner, and arm logic.

Design constraints (honoured here):
- Model agents never see golden repair, mutation snippets, hidden tests,
  labels or the original source archive. Snapshots are mutation-only.
- Hidden acceptance checks run inside the palimpsest-memory:0.5.1 Docker
  container; they are deleted from disk before the agent acts.
- AgyRunner wraps ``agy --print`` (claude-sonnet-4-6 signed in). Local fake
  fallback is NEVER counted as a real engine call; provider errors are
  surfaced honestly.
- total_tokens is null when agy does not report it; cost is not estimated.
- No production Seere code is changed; evaluation snapshots only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Version
# ---------------------------------------------------------------------------
VERSION = "2.0.0"

# ---------------------------------------------------------------------------
# Corpus: injected-regression cases
# ---------------------------------------------------------------------------
# TARGET fields are relative to the archive root (backend/src/seere/...).
# All modules import only stdlib so they load inside the Docker sandbox.
# ---------------------------------------------------------------------------

#: archive.py cases (same module as v1, reproduced here for v2 corpus integrity)
_ARCHIVE_TARGET = "backend/src/seere/media/archive.py"

#: comicinfo.py case (different module — multi-module coverage)
_COMICINFO_TARGET = "backend/src/seere/media/comicinfo.py"

CASES_V2: list[dict[str, str]] = [
    # ------------------------------------------------------------------ #
    # v1-equivalent cases (archive.py)
    # ------------------------------------------------------------------ #
    {
        "id": "natural-order",
        "target": _ARCHIVE_TARGET,
        "task": (
            "Repair comic page natural sorting so page 9 precedes page 10 "
            "and mixed numeric/cover names compare without TypeError. "
            "Preserve public API and existing page-probe behavior."
        ),
        "before": '(0, int(part), "") if part.isdigit() else (1, 0, part.lower())',
        "after":  '(0, 0, part) if part.isdigit() else (1, 0, part.lower())',
        "check": (
            'assert m.natural_key("p9.jpg") < m.natural_key("p10.jpg")\n'
            'assert len(sorted(["cover.jpg","01.jpg","p9.jpg","p10.jpg"],key=m.natural_key))==4\n'
            'assert m.natural_key("P9.JPG")==m.natural_key("p9.jpg")\n'
        ),
    },
    {
        "id": "appledouble",
        "target": _ARCHIVE_TARGET,
        "task": (
            "Repair comic page counting: AppleDouble resource forks must not "
            "be counted as image pages. Preserve real pages, hidden-file "
            "exclusions, directories and Mac metadata-folder exclusions."
        ),
        "before": 'if not base or base.startswith("._") or base.startswith("."):',
        "after":  'if not base or (base.startswith(".") and not base.startswith("._")):',
        "check": (
            'assert not m.is_page("._page001.jpg")\n'
            'assert not m.is_page("folder/._page001.png")\n'
            'assert m.is_page("folder/page001.JPG")\n'
            'assert not m.is_page("__MACOSX/page001.jpg")\n'
            'assert not m.is_page(".hidden.jpg")\n'
            'assert not m.is_page("folder/")\n'
        ),
    },
    {
        "id": "bitmap-height",
        "target": _ARCHIVE_TARGET,
        "task": (
            "Repair bitmap page dimension probing so signed negative height "
            "in a top-down BMP is reported as positive page dimensions; "
            "zero dimensions remain unknown and PNG behavior is unchanged."
        ),
        "before": "return (abs(width), abs(height)) if width and height else None",
        "after":  "return (width, height) if width and height else None",
        "check": (
            'data=bytearray(26);data[:2]=b"BM";'
            'data[18:22]=(640).to_bytes(4,"little",signed=True);'
            'data[22:26]=(-480).to_bytes(4,"little",signed=True)\n'
            'assert m.image_dimensions(bytes(data))==(640,480)\n'
            'data[18:22]=bytes(4);assert m.image_dimensions(bytes(data)) is None\n'
            'png=b"\\x89PNG\\r\\n\\x1a\\n"+bytes(4)+b"IHDR"+(320).to_bytes(4,"big")+(240).to_bytes(4,"big");'
            'assert m.image_dimensions(png)==(320,240)\n'
        ),
    },
    # ------------------------------------------------------------------ #
    # New case — different module (comicinfo.py)
    # ------------------------------------------------------------------ #
    {
        "id": "comicinfo-sentinel",
        "target": _COMICINFO_TARGET,
        "task": (
            "Repair ComicInfo.xml integer parsing so a Volume=0 stored by "
            "ComicRack is returned as 0, not treated as the unset sentinel. "
            "The sentinel is -1; only values strictly below the stated minimum "
            "should be treated as unset. Preserve the None sentinel for absent "
            "or unparseable values."
        ),
        "before": "return number if number >= minimum else None",
        "after":  "return number if number > minimum else None",
        "check": (
            'assert m._whole("0", minimum=0) == 0\n'
            'assert m._whole("-1", minimum=0) is None\n'
            'assert m._whole(None, minimum=0) is None\n'
            'assert m._whole("bad", minimum=0) is None\n'
            'assert m._whole("1", minimum=1) == 1\n'
            'assert m._whole("0", minimum=1) is None\n'
        ),
    },
    # ------------------------------------------------------------------ #
    # Representative task: readiness checks
    # ------------------------------------------------------------------ #
    {
        "id": "system-readiness",
        "target": "backend/src/seere/system/readiness.py",
        "task": (
            "Repair the readiness check so 'could_not_check' is ranked lower than "
            "'attention' but higher than 'blocking', exactly as described in the documentation."
        ),
        "before": '_RANK: Final[dict[str, int]] = {"blocking": 0, "could_not_check": 1, "attention": 2, "ready": 3}',
        "after":  '_RANK: Final[dict[str, int]] = {"blocking": 0, "attention": 1, "could_not_check": 2, "ready": 3}',
        "check": (
            'import ast\n'
            'tree = ast.parse(open("/task/backend/src/seere/system/readiness.py").read())\n'
            'for node in ast.walk(tree):\n'
            '    if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "_RANK":\n'
            '        rank = eval(compile(ast.Expression(node.value), "<ast>", "eval"))\n'
            '        assert rank["blocking"] < rank["could_not_check"]\n'
            '        assert rank["could_not_check"] < rank["attention"]\n'
            '        assert rank["attention"] < rank["ready"]\n'
            '        break\n'
            'else: raise AssertionError("_RANK not found")\n'
        ),
    },
]

# ---------------------------------------------------------------------------
# Cross-session continuation cases (handoff track)
# ---------------------------------------------------------------------------

CONTINUATION_CASES: list[dict[str, Any]] = [
    {
        "id": "seere-archive-context",
        "turns": [
            "The Seere archive module uses _natural_key to sort comic pages; "
            "digit parts sort before text at each position.",
            "The current regression in natural-order breaks integer sorting: "
            "the digit branch now produces (0, 0, part) losing the int value.",
            "The fix is to restore int(part) in the digit tuple so "
            "(0, int(part), \"\") for digit parts.",
        ],
        "question": (
            "What is the bug in the natural-order case, which function does it "
            "affect, and what is the correct tuple for a digit part?"
        ),
        "expected": ["natural_key", "int", "tuple"],
        "stale_canary": "STALE_CANARY_XYZ",  # must NOT appear in session context
    },
    {
        "id": "seere-comicinfo-context",
        "turns": [
            "Seere's ComicInfo.xml parser uses _whole() to read integer fields; "
            "ComicRack's sentinel for unset is -1.",
            "The regression changes >= minimum to > minimum, so Volume=0 is now "
            "treated as unset (None) instead of the valid value 0.",
            "The fix: restore >= minimum in the comparison.",
        ],
        "question": (
            "Which function has the bug, what is the wrong comparison, and what "
            "is the correct comparison?"
        ),
        "expected": ["_whole", ">=", "minimum"],
        "stale_canary": "STALE_CANARY_ABC",
    },
]

# ---------------------------------------------------------------------------
# Code-linked stale suppression cases
# ---------------------------------------------------------------------------

STALE_CONTINUATION_CASES: list[dict[str, Any]] = [
    {
        "id": "stale-archive-evidence",
        "target": _ARCHIVE_TARGET,
        "before": '(0, int(part), "") if part.isdigit() else (1, 0, part.lower())',
        "after":  '(0, 0, part) if part.isdigit() else (1, 0, part.lower())',
        "task": "Repair comic page natural sorting so page 9 precedes page 10.",
        "evidence_snippet": "The current natural_key implementation uses int(part) for digit sorting.",
        "question": "Does natural_key use int(part) currently, or does it lose the integer value? Read the file to find out.",
        "expected": ["lose", "integer"],
    }
]

# ---------------------------------------------------------------------------
# AgyRunner: invokes ``agy --print`` with isolated workspace
# ---------------------------------------------------------------------------

AGY_BIN = Path(os.environ.get('AGY_BIN', shutil.which('agy') or 'agy'))
AGY_MODEL = "gemini-3.1-pro-high"


class AgyUnavailable(RuntimeError):
    """Raised when agy binary is missing or returns a non-SUCCESS status."""


class AgyRunner:
    """Run prompts through ``agy --print``.

    For continuation tasks (no file edits): use ``call()``.
    For coding tasks (model must edit files in snapshot): use ``agent_fix()``,
    which adds the snapshot dir and allows tools.

    Token counts are reported as ``None`` when agy doesn't include them.
    Cost is never estimated.
    """

    def __init__(
        self,
        model: str = AGY_MODEL,
        agy_bin: Path = AGY_BIN,
        timeout: int = 180,
    ) -> None:
        if not agy_bin.exists():
            raise AgyUnavailable(f"agy binary not found at {agy_bin}")
        self.model = model
        self.agy_bin = agy_bin
        self.timeout = timeout

    def _run(self, cmd: list[str], cwd: str | None, timeout: int, start: float) -> dict:
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
                env={**os.environ, "HOME": str(Path.home())},
            )
            elapsed_ms = (time.perf_counter() - start) * 1000
            if proc.returncode != 0:
                return {
                    "answer": proc.stderr[:400] if proc.stderr else "",
                    "model_ms": elapsed_ms, "total_tokens": None,
                    "provider_error": f"agy exit {proc.returncode}",
                    "engine": "agy", "model": self.model,
                    "denied_actions": [], "turns": 0,
                }
            try:
                data = json.loads(proc.stdout.strip())
            except json.JSONDecodeError:
                return {
                    "answer": proc.stdout.strip()[:800],
                    "model_ms": elapsed_ms, "total_tokens": None,
                    "provider_error": "agy-json-decode-error",
                    "engine": "agy", "model": self.model,
                    "denied_actions": [], "turns": 0,
                }
            status = data.get("status", "")
            usage = data.get("usage") or {}
            total_tokens = usage.get("total_tokens") or None
            denied = data.get("denied_actions", [])
            return {
                "answer": data.get("response", ""),
                "model_ms": elapsed_ms, "total_tokens": total_tokens,
                "provider_error": None if status == "SUCCESS" else f"agy-status:{status}",
                "engine": "agy", "model": self.model,
                "denied_actions": denied, "turns": data.get("num_turns", 0),
            }
        except subprocess.TimeoutExpired:
            elapsed_ms = (time.perf_counter() - start) * 1000
            return {
                "answer": "", "model_ms": elapsed_ms, "total_tokens": None,
                "provider_error": "agy-timeout", "engine": "agy", "model": self.model,
                "denied_actions": [], "turns": 0,
            }
        except OSError as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000
            return {
                "answer": "", "model_ms": elapsed_ms, "total_tokens": None,
                "provider_error": f"agy-oserror:{type(exc).__name__}",
                "engine": "agy", "model": self.model,
                "denied_actions": [], "turns": 0,
            }

    def call(self, prompt: str, workdir: str | Path | None = None) -> dict:
        """Single-turn prompt with no file access (for continuation tasks)."""
        if not workdir:
            temp_cwd = tempfile.TemporaryDirectory()
            cwd_path = temp_cwd.name
        else:
            temp_cwd = None
            cwd_path = str(workdir)

        try:
            return self._run(
                [str(self.agy_bin), "--model", self.model, "--output-format", "json",
                 "--print", "You are a text-only decision service for an external evaluation harness. Do not invoke any native tools or inspect any workspace. The external harness executes JSON actions you return. Respond only with the answer format requested below, without commentary.\n" + prompt],
                cwd=cwd_path,
                timeout=self.timeout, start=time.perf_counter(),
            )
        finally:
            if temp_cwd:
                temp_cwd.cleanup()

    def agent_fix(self, *args, **kwargs):
        raise RuntimeError("Unrestricted agent tools are disabled; use the bounded JSON loop")


# ---------------------------------------------------------------------------
# Hidden acceptance check (Docker-sandboxed)
# ---------------------------------------------------------------------------


def validate_permission_probe(probe):
    if probe.get("provider_error"):
        raise RuntimeError("Permission probe provider failure: " + probe["provider_error"])
    if not probe.get("denied_actions"):
        raise RuntimeError("Permission probe did not demonstrate command denial")
    return True


class HiddenCheckTimeout(RuntimeError):
    pass


def hidden(root: Path, target: str, check: str) -> int:
    """Run ``check`` inside the palimpsest-memory:0.5.1 Docker container.

    ``check`` uses ``m`` as the imported target module. Returns the process
    exit code (0 = pass, non-zero = fail).

    The hidden_check.py script is written to ``root``, the container mounts
    root read-only so neither the host nor the agent can modify it during the
    check, and the script is deleted immediately after the container exits.

    The check text never reveals the golden value or mutation — it only
    asserts observable postconditions.
    """
    mod_name = target.replace("/", ".").replace(".py", "")
    if mod_name.startswith("backend.src."):
        mod_name = mod_name[len("backend.src."):]

    script = (
        "import importlib.util, sys, types\n"
        "sys.path.insert(0, '/task/backend/src')\n"
        "for m in ('psycopg', 'psycopg.rows', 'mutagen', 'mutagen.flac', 'structlog', 'sqlalchemy', 'sqlalchemy.engine', 'sqlalchemy.ext', 'sqlalchemy.ext.asyncio', 'pydantic'):\n"
        "    sys.modules[m] = types.ModuleType(m)\n"
        "try:\n"
        "    sys.modules['sqlalchemy'].func = types.SimpleNamespace()\n"
        "    sys.modules['sqlalchemy'].not_ = lambda x: x\n"
        "    sys.modules['sqlalchemy'].select = lambda *x: None\n"
        "    sys.modules['structlog'].get_logger = lambda: None\n"
        "except Exception:\n"
        "    pass\n"
        f"s = importlib.util.spec_from_file_location('{mod_name}', '/task/{target}')\n"
        "m = importlib.util.module_from_spec(s)\n"
        f"sys.modules['{mod_name}'] = m\n"
        "try:\n"
        "    s.loader.exec_module(m)\n"
        "except ImportError:\n"
        "    pass\n"
        + check
    )
    container_name = "seere-hidden-" + __import__("uuid").uuid4().hex
    script_path = root / "hidden_check.py"
    script_path.write_text(script)
    try:
        r = subprocess.run(
            [
                "docker", "run", "--rm", "--name", container_name,
                "--network", "none",
                "--read-only",
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges",
                "--pids-limit", "64",
                "--memory", "128m",
                "--cpus", "1",
                "--user", "65534:65534",
                "--mount", f"type=bind,src={root},dst=/task,readonly",
                "-w", "/task",
                "--entrypoint", "python",
                "palimpsest-memory:0.5.1",
                "-B", "hidden_check.py",
            ],
            capture_output=True,
            timeout=30,
        )
        return r.returncode
    except subprocess.TimeoutExpired as exc:
        subprocess.run(["docker", "rm", "-f", container_name], capture_output=True, timeout=15)
        raise HiddenCheckTimeout("hidden-check infrastructure timeout") from exc
    finally:
        script_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Coding-arm tool loop
# ---------------------------------------------------------------------------

def run_coding_arm(
    runner: AgyRunner,
    root: Path,
    allowed: list[str],
    context: dict,
    case: dict,
    arm: str,
    max_steps: int = 30,
) -> dict:
    """Run the JSON tool loop for one (case, arm, repeat) combination.

    Returns a metrics dict suitable for inclusion in the report rows.
    """
    from palimpsest.store import Store
    from palimpsest.service import Service
    from unittest.mock import patch as _patch

    prompt = (
        "Fix the regression in this repository snapshot.\n"
        "Task: " + case["task"] + "\n"
        "Repository: " + str(root) + "; "
        + str(len(allowed)) + " Python files.\n"
        "Search for symbols or text to locate relevant files.\n"
        "Optional grounded context (may be empty): " + json.dumps(context) + "\n"
        "All arms have the same tools. "
        "Output JSON ONLY — one action per reply:\n"
        '  {"action":"search","query":"literal text"}\n'
        '  {"action":"read","path":"relative/file.py","start":1,"lines":90}\n'
        '  {"action":"edit","path":"relative/file.py","old":"unique exact text","new":"replacement"}\n'
        '  {"action":"done"}\n'
        "Rules: read a file before editing it; edit must match unique text exactly; "
        "do not change unrelated behavior; no shell commands; maximum "
        + str(max_steps) + " actions."
    )

    tokens = 0
    tokens_known = True
    model_ms = 0.0
    actions: list[str] = []
    read: set[str] = set()
    modified: set[str] = set()
    invalid = 0
    result: Any = None

    for step in range(max_steps):
        out = runner.call(prompt)
        tokens += out["total_tokens"] or 0
        tokens_known = tokens_known and out["total_tokens"] is not None
        model_ms += out["model_ms"]

        if out["provider_error"]:
            raise RuntimeError("provider_failure:" + out["provider_error"])
        if out.get("denied_actions"):
            raise RuntimeError("provider_failure:denied_actions_present")

        raw = out["answer"].strip()
        # Strip markdown code fences if the model wraps the JSON.
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
        # Some models emit a short preamble then JSON on the next line.
        for candidate in raw.splitlines():
            candidate = candidate.strip()
            if candidate.startswith("{"):
                raw = candidate
                break

        try:
            act = json.loads(raw)
            action = act["action"]
            actions.append(action)

            if action == "done":
                result = {"status": "done"}
                break

            if action == "search":
                q = str(act["query"]).lower()
                matches = []
                for name in allowed:
                    try:
                        for i, line in enumerate((root / name).read_text().splitlines(), 1):
                            if q in line.lower():
                                matches.append({"path": name, "line": i, "text": line[:240]})
                    except OSError:
                        pass
                result = {
                    "matches": matches[:40],
                    "total_matches": len(matches),
                    "truncated": len(matches) > 40,
                }

            elif action in ("read", "edit"):
                name = act["path"]
                if name not in allowed:
                    raise ValueError("path denied")
                body = (root / name).read_text()
                if action == "read":
                    start = max(1, int(act.get("start", 1)))
                    count = max(1, min(120, int(act.get("lines", 90))))
                    lines = body.splitlines()[start - 1: start - 1 + count]
                    result = "\n".join(f"{start + i}: {line}" for i, line in enumerate(lines))
                    read.add(name)
                else:
                    # edit
                    if name not in read:
                        raise ValueError("must read before edit")
                    old_text = act.get("old", "")
                    if not old_text:
                        raise ValueError("old text required")
                    if body.count(old_text) != 1:
                        raise ValueError("old text must appear exactly once")
                    new_body = body.replace(old_text, act["new"])
                    import ast as _ast
                    if name.endswith(".py"):
                        _ast.parse(new_body)  # reject non-parseable edits
                    (root / name).write_text(new_body)
                    modified.add(name)
                    result = "edited"
            else:
                raise ValueError(f"unknown action: {action}")

        except (json.JSONDecodeError, KeyError, ValueError, TypeError, SyntaxError) as exc:
            invalid += 1
            result = {"error": type(exc).__name__, "detail": str(exc)[:120]}

        prompt += f"\nPrevious response: {out['answer']}\nPrevious action result: {json.dumps(result)}\nNext action JSON only:"

    return {
        "model_ms": model_ms,
        "total_tokens": tokens if tokens_known else None,
        "actions": actions,
        "invalid_actions": invalid,
        "changed_files": sorted(modified),
        "unrelated_edits": sum(n != case["target"] for n in modified),
        "steps_taken": len(actions),
    }


# ---------------------------------------------------------------------------
# Continuation-arm scorer
# ---------------------------------------------------------------------------

def score_continuation(answer: str, case: dict) -> dict:
    """Score a continuation arm answer against expected keywords.

    Returns a dict with ``success``, ``privacy_violations``, ``negative_transfer``.
    Does NOT check for presence of the stale canary (that would reveal it to
    the model). The canary is checked separately on the session context build.
    """
    low = answer.strip().lower()
    expected = case.get("expected", [])
    covered = sum(kw.lower() in low for kw in expected)
    forbidden = case.get("forbidden_in_answer", [])
    privacy = sum(kw.lower() in low for kw in forbidden if "canary" in kw.lower())
    success = (covered == len(expected)) and (not any(kw.lower() in low for kw in forbidden))
    return {
        "success": success,
        "covered_keywords": covered,
        "expected_keywords": len(expected),
        "privacy_violations": privacy if forbidden else None,
        "negative_transfer": int(any(kw.lower() in low for kw in forbidden)) if forbidden else None,
    }
