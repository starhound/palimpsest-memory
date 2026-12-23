"""Bound detached CLI jobs to their initiating server and elapsed-time budget."""
import math
import os
import subprocess
import sys

_SUPERVISOR = r"""
import os,signal,subprocess,sys,time
parent=int(sys.argv[1]); deadline=time.monotonic()+float(sys.argv[2])
def stop():
 os.killpg(os.getpgrp(),signal.SIGKILL)
if os.getppid()!=parent: stop()
try:
 child=subprocess.Popen(sys.argv[3:])
except OSError:
 raise SystemExit(127)
while True:
 if os.getppid()!=parent or time.monotonic()>=deadline: stop()
 code=child.poll()
 if code is not None:
  raise SystemExit(code if code>=0 else min(255,128-code))
 time.sleep(0.05)
"""


def spawn_owned_command(command, *, timeout, popen_factory=None, **kwargs):
    """Own exactly one new process group; never search for unrelated processes.

    A separate supervisor avoids unsafe pre-exec callbacks in threaded servers.
    It inherits the caller's already-filtered environment and forwards command
    output unchanged. The initiating server remains responsible for polling and
    reaping its direct supervisor child during normal operation.
    """
    if os.name != 'posix':
        raise OSError('owned provider jobs require POSIX process groups')
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise ValueError('invalid owned command deadline')
    if not command or any(not isinstance(arg, str) for arg in command):
        raise ValueError('invalid owned command')
    factory = popen_factory or subprocess.Popen
    kwargs['start_new_session'] = True
    return factory(
        [sys.executable, '-I', '-c', _SUPERVISOR, str(os.getpid()), str(timeout), *command],
        **kwargs,
    )
