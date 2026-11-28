"""Install the exact CI lock, retrying without the cache if it is corrupt."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    from .check_ci_dependency_lock import LOCK, ROOT, check_lock
except ImportError:  # Direct `python scripts/install_ci_dependencies.py` invocation.
    from check_ci_dependency_lock import LOCK, ROOT, check_lock


def lint_requirements(lock: Path) -> str:
    """Select the exact reviewed lint pins and hashes from the complete lock."""
    content = lock.read_text(encoding="utf-8")
    starts = list(re.finditer(r"^([A-Za-z0-9_.-]+)==", content, re.MULTILINE))
    blocks = {
        match.group(1).lower().replace("_", "-"): content[
            match.start():starts[index + 1].start() if index + 1 < len(starts) else len(content)
        ]
        for index, match in enumerate(starts)
    }
    selected = []
    for line in (ROOT / "requirements-lint.txt").read_text().splitlines():
        pin = line.strip()
        if not pin or pin.startswith("#"):
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+!-]+", pin):
            raise ValueError("lint requirements must be exact reviewed pins")
        name = pin.split("==", 1)[0].lower().replace("_", "-")
        block = blocks.get(name, "")
        if (not block or block.splitlines()[0].rstrip(" \\") != pin
                or not re.search(r"--hash=sha256:[0-9a-f]{64}", block)):
            raise ValueError("lint pin does not match the hashed CI lock")
        selected.append(block.rstrip())
    if not selected:
        raise ValueError("lint requirements cannot be empty")
    return "\n".join(selected) + "\n"


def install(lock: Path, extras: str, cache_dir: Path | None,
            runner=subprocess.run, *, lint_only=False) -> tuple[float, bool]:
    check_lock(ROOT, lock)
    if lint_only and extras:
        raise ValueError("lint-only installation cannot include project extras")
    started = time.monotonic()
    cache_retry = False
    with tempfile.TemporaryDirectory(prefix="palimpsest-ci-dependencies-") as temporary:
        install_lock = ROOT / lock
        if lint_only:
            subset = lint_requirements(install_lock)
            install_lock = Path(temporary) / "lint.lock"
            install_lock.write_text(subset, encoding="utf-8")
        base = [sys.executable, "-m", "pip", "install", "--require-hashes"]
        if lint_only:
            base.append("--no-deps")
        base.extend(["-r", str(install_lock)])
        first = runner(base, cwd=ROOT, check=False)
        if first.returncode:
            cache_retry = True
            if cache_dir is not None and cache_dir.exists() and not cache_dir.is_symlink():
                shutil.rmtree(cache_dir)
            retry = runner([*base[:4], "--no-cache-dir", *base[4:]], cwd=ROOT, check=False)
            if retry.returncode:
                raise subprocess.CalledProcessError(retry.returncode, retry.args)
        if not lint_only:
            project = "." if not extras else f".[{extras}]"
            # The project itself comes from the checkout only: --no-deps keeps
            # every runtime dependency on the hash lock, --no-build-isolation
            # keeps the build backend on the locked setuptools pin, and
            # --no-index prevents any unpinned package from the index.
            installed = runner(
                [sys.executable, "-m", "pip", "install", "--no-deps", "--no-build-isolation",
                 "--no-index", project],
                cwd=ROOT, check=False,
            )
            if installed.returncode:
                raise subprocess.CalledProcessError(installed.returncode, installed.args)
    return time.monotonic() - started, cache_retry


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, default=LOCK)
    parser.add_argument("--extras", default="", help="comma-separated project extras to install without resolving")
    parser.add_argument("--lint-only", action="store_true", help="install only reviewed lint pins from the hash lock; no project")
    parser.add_argument("--cache-dir", type=Path, default=Path(os.environ["PIP_CACHE_DIR"]) if os.environ.get("PIP_CACHE_DIR") else None)
    parser.add_argument("--cache-result", choices=("hit", "miss", "unknown"), default="unknown")
    args = parser.parse_args(argv)
    extras = [part.strip() for part in args.extras.split(",") if part.strip()]
    if len(extras) != len(set(extras)) or any(not part.replace("-", "").isalnum() for part in extras):
        parser.error("invalid --extras list")
    try:
        elapsed, retried = install(args.lock, ",".join(extras), args.cache_dir, lint_only=args.lint_only)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"locked dependency installation failed: {exc}\n")
    disposition = "clean-network-retry" if retried else "cache-or-index"
    print(f"dependency_install_seconds={elapsed:.3f} cache={args.cache_result} path={disposition}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"\nCI dependencies: {elapsed:.3f}s; cache `{args.cache_result}`; install path `{disposition}`.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
