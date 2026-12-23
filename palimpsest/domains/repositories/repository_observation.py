"""Read-only startup-bound directory admission; no repository parsing or writes."""

import os
import re
import selectors
import signal
import subprocess
import time
from pathlib import PurePath


def directory_identity(path):
    """Pin every path component using no-follow directory descriptors.

    This is a point-in-time preview, not a reservation or later-write authority.
    Close every descriptor even when a child open or access check fails.
    """
    parts = PurePath(path).parts
    if not parts or parts[0] != "/" or ".." in parts:
        raise ValueError("absolute literal directory required")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open("/", flags)
    identity = []
    try:
        for part in parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            info = os.fstat(descriptor)
            identity.append((info.st_dev, info.st_ino))
        if not os.access(".", os.R_OK | os.X_OK, dir_fd=descriptor, effective_ids=True):
            raise PermissionError("directory unreadable")
        return tuple(identity)
    finally:
        os.close(descriptor)


def repository_head(path, timeout=1.0):
    """Observe only an exact Git root's HEAD; never bind worktree contents.

    Fixed read-only Git argv/environment; one wall deadline and 128 output bytes.
    A non-repository, unborn HEAD or nested directory has no revision observation.
    """
    deadline = time.monotonic() + timeout
    child = subprocess.Popen(
        [
            "git",
            "--no-optional-locks",
            "-C",
            path,
            "rev-parse",
            "--show-prefix",
            "HEAD",
        ],
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        bufsize=0,
    )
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
                    raise ValueError("repository preview unavailable")
                try:
                    chunk = os.read(descriptor, 129 - len(output))
                except BlockingIOError:
                    continue
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > 128:
                    raise ValueError("repository preview unavailable")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("repository preview unavailable")
        status = child.wait(timeout=remaining)
        if time.monotonic() >= deadline:
            raise ValueError("repository preview unavailable")
        completed = True
        if status:
            return None
        match = re.fullmatch(rb"\n([0-9a-f]{40}|[0-9a-f]{64})\n", output)
        return match.group(1).decode("ascii") if match else None
    finally:
        if not completed:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait()
        child.stdout.close()
