#!/usr/bin/env python3
"""Check the repository's tagged-release CI contract without GitHub Actions."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release-gates.yml"


def fail(message):
    print(f"release contract: {message}", file=sys.stderr)
    return 1


def main():
    # This script is also invoked directly, outside package import execution.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts.check_ci_boundaries import main as check_boundaries
    check_boundaries()
    if not WORKFLOW.is_file():
        return fail(f"missing {WORKFLOW.relative_to(ROOT)}")
    text = WORKFLOW.read_text()
    trigger = text.split("jobs:", 1)[0]
    trigger_lines = [line.strip() for line in trigger.splitlines()]
    tag_lines = [line.strip().strip("- \"'") for line in trigger.splitlines()]
    if not ("on:" in trigger_lines and "push:" in trigger_lines and "tags:" in trigger_lines and "v*" in tag_lines):
        return fail("workflow must trigger push tags matching v*")
    for forbidden in ("branches:", "pull_request", "schedule:", "workflow_dispatch"):
        if forbidden in trigger:
            return fail(f"forbidden trigger entry {forbidden!r}")
    required_workflow_text = (
        "git diff --check",
        "unittest discover",
        "scripts/evaluate.py",
        "scripts/index_self.py",
        "docker compose config",
        "docker compose build",
        "scripts/check_release_contract.py",
    )
    for fragment in required_workflow_text:
        if fragment not in text:
            return fail(f"workflow missing gate command {fragment!r}")
    for relative in ("compose.yaml", "Dockerfile", "evaluation/manifest.json", "scripts/evaluate.py", "scripts/index_self.py"):
        if not (ROOT / relative).is_file():
            return fail(f"missing release input {relative}")
    compose = (ROOT / "compose.yaml").read_text()
    for fragment in ("build:", "healthcheck:", "PALIMPSEST_TOKEN"):
        if fragment not in compose:
            return fail(f"compose missing {fragment!r}")
    print("release contract: OK (tag-only trigger and all gates present)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
