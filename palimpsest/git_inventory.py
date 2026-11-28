"""Bounded raw tracked-path collection; policy exclusions belong to CodeIndex."""

import os
import selectors
import signal
import subprocess
import time


def isolated_git_environment():
    return {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0"}


def git_metadata(root, args, *, max_bytes, timeout):
    """Collect a small Git metadata value with a byte cap and owned-child cleanup."""
    deadline = time.monotonic() + timeout
    argv = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", root, *args]
    child = subprocess.Popen(argv, env=isolated_git_environment(),
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             bufsize=0, start_new_session=True)
    output = bytearray()
    completed = False
    try:
        with selectors.DefaultSelector() as selector:
            descriptor = child.stdout.fileno()
            os.set_blocking(descriptor, False)
            selector.register(descriptor, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ValueError("git metadata deadline exceeded")
                try:
                    chunk = os.read(descriptor, min(65536, max_bytes - len(output) + 1))
                except BlockingIOError:
                    continue
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > max_bytes:
                    raise ValueError("git metadata byte limit exceeded")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("git metadata deadline exceeded")
        status = child.wait(timeout=remaining)
        if time.monotonic() >= deadline:
            raise ValueError("git metadata deadline exceeded")
        if status:
            raise subprocess.CalledProcessError(status, argv)
        completed = True
        return output.decode("utf-8")
    finally:
        if not completed:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait()
        child.stdout.close()


def tracked_paths(root, max_paths, max_bytes, timeout, *, isolated=False):
    return _list_paths(root, max_paths, max_bytes, timeout, ("ls-files", "-z"), isolated=isolated)


def untracked_paths(root, max_paths, max_bytes, timeout, *, isolated=False):
    """Collect non-ignored untracked paths with the same framing and limits."""
    return _list_paths(
        root, max_paths, max_bytes, timeout,
        ("ls-files", "--others", "--exclude-standard", "-z"), isolated=isolated,
    )


def _list_paths(root, max_paths, max_bytes, timeout, git_args, *, isolated=False):
    deadline = time.monotonic() + timeout
    argv = ["git", *(('-c', 'core.fsmonitor=false') if isolated else ()), "-C", root, *git_args]
    child = subprocess.Popen(
        argv,
        **({"env": isolated_git_environment()} if isolated else {}),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        start_new_session=True,
    )
    pending = bytearray()
    paths = []
    total = 0
    completed = False

    def remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise ValueError("git inventory deadline exceeded")
        return budget

    try:
        with selectors.DefaultSelector() as selector:
            descriptor = child.stdout.fileno()
            os.set_blocking(descriptor, False)
            selector.register(descriptor, selectors.EVENT_READ)
            while True:
                if not selector.select(remaining()):
                    raise ValueError("git inventory deadline exceeded")
                try:
                    chunk = os.read(descriptor, min(65536, max_bytes - total + 1))
                except BlockingIOError:
                    continue
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("git inventory byte limit exceeded")
                pending.extend(chunk)
                while (end := pending.find(0)) >= 0:
                    remaining()
                    item = bytes(pending[:end])
                    del pending[: end + 1]
                    if item:
                        if len(paths) >= max_paths:
                            raise ValueError("git inventory path limit exceeded")
                        paths.append(item.decode("utf-8", "surrogateescape"))
        try:
            status = child.wait(timeout=remaining())
        except subprocess.TimeoutExpired:
            raise ValueError("git inventory deadline exceeded") from None
        remaining()
        if status:
            raise subprocess.CalledProcessError(status, argv)
        if pending:
            raise ValueError("invalid git inventory framing")
        completed = True
        return paths
    finally:
        if not completed:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait()
        child.stdout.close()
