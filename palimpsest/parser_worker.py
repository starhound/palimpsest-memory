"""Scope-owned resource boundary for optional tree-sitter parsing."""

from __future__ import annotations

import base64
import json
import os
import selectors
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

MAX_INPUT_BYTES = 2_000_000
MAX_OUTPUT_BYTES = 2_000_000
MAX_OUTPUT_ROWS = 5_000
WORKER_MEMORY_BYTES = 512 * 1024 * 1024
WORKER_JOB_CPU_SECONDS = 4
WORKER_JOB_WALL_SECONDS = 8.0
WORKER_STARTUP_CPU_SECONDS = 60
_MAX_REQUEST_FRAME = 3_000_000

_STATUSES = {
    "declarations",
    "no_declarations",
    "syntax_error",
    "unsupported_grammar",
    "parser_unavailable",
    "parser_failed",
    "parser_resource_limit",
}

_WORKER = r"""import base64,json,os,signal,struct,sys
try:
 import ctypes,resource
 resource.setrlimit(resource.RLIMIT_AS,(536870912,536870912))
 cpu=int(os.environ["PALIMPSEST_PARSER_CPU_LIMIT"])
 resource.setrlimit(resource.RLIMIT_CPU,(cpu,cpu))
 if not hasattr(signal,"SIGPROF") or not hasattr(signal,"SIGALRM") or not hasattr(signal,"setitimer"):
  raise RuntimeError("per-job parser timers unavailable")
 if sys.platform.startswith("linux"):
  parent=int(os.environ["PALIMPSEST_PARSER_PARENT_PID"])
  if os.getppid()!=parent or ctypes.CDLL(None).prctl(1,signal.SIGKILL,0,0,0)!=0 or os.getppid()!=parent:
   raise RuntimeError("parent death signal unavailable")
except BaseException:
 raise SystemExit(70)
protocol=os.fdopen(os.dup(1),"wb",buffering=0)
os.dup2(os.open(os.devnull,os.O_WRONLY),1)
sys.path.insert(0,__ROOT__)
def read_exact(n):
 chunks=[]
 while n:
  block=sys.stdin.buffer.read(n)
  if not block:return None
  chunks.append(block);n-=len(block)
 return b"".join(chunks)
def write_frame(value):
 raw=json.dumps(value,ensure_ascii=False,separators=(",",":")).encode("utf-8")
 if len(raw)>2000000:raw=b'{"status":"parser_resource_limit","symbols":[],"edges":[]}'
 protocol.write(struct.pack(">I",len(raw))+raw)
while True:
 h=read_exact(4)
 if h is None:break
 size=struct.unpack(">I",h)[0]
 if size==0:break
 if size>3000000:
  write_frame({"status":"parser_resource_limit","symbols":[],"edges":[]});break
 raw=read_exact(size)
 if raw is None:break
 try:
  job=json.loads(raw)
  lang=job["language"];suffix=job["suffix"];encoded=job["source"]
  if (not isinstance(lang,str) or lang not in ("javascript","typescript","go","rust","java")
      or not isinstance(suffix,str) or suffix not in ("js","jsx","ts","tsx","go","rs","java")
      or not isinstance(encoded,str)):
   raise ValueError("invalid parser job")
  source=base64.b64decode(encoded,validate=True)
  if len(source)>2000000:
   write_frame({"status":"parser_resource_limit","symbols":[],"edges":[]});break
  signal.signal(signal.SIGPROF,signal.SIG_DFL)
  signal.signal(signal.SIGALRM,signal.SIG_DFL)
  signal.setitimer(signal.ITIMER_PROF,4.0)
  signal.setitimer(signal.ITIMER_REAL,7.5)
  text=source.decode("utf-8")
  from palimpsest.parsers import _extract_tree_with_outcome_in_worker
  symbols,edges,status=_extract_tree_with_outcome_in_worker(text,"input."+suffix,lang)
  signal.setitimer(signal.ITIMER_PROF,0)
  signal.setitimer(signal.ITIMER_REAL,0)
  if status not in ("declarations","no_declarations","syntax_error","unsupported_grammar","parser_unavailable"):
   raise ValueError("invalid parser outcome")
  if len(symbols)>__MAX_OUTPUT_ROWS__ or len(edges)>__MAX_OUTPUT_ROWS__:
   status="parser_resource_limit";symbols=[];edges=[]
  result={"status":status,"symbols":symbols,"edges":edges}
 except ImportError:
  signal.setitimer(signal.ITIMER_PROF,0)
  signal.setitimer(signal.ITIMER_REAL,0)
  result={"status":"parser_unavailable","symbols":[],"edges":[]}
 except (TimeoutError,MemoryError,RecursionError):
  signal.setitimer(signal.ITIMER_PROF,0)
  signal.setitimer(signal.ITIMER_REAL,0)
  write_frame({"status":"parser_resource_limit","symbols":[],"edges":[]});break
 except BaseException:
  signal.setitimer(signal.ITIMER_PROF,0)
  signal.setitimer(signal.ITIMER_REAL,0)
  write_frame({"status":"parser_failed","symbols":[],"edges":[]});break
 try:
  encoded_result=json.dumps(result,ensure_ascii=False,separators=(",",":")).encode("utf-8")
 except BaseException:
  write_frame({"status":"parser_failed","symbols":[],"edges":[]});break
 if len(encoded_result)>2000000:
  write_frame({"status":"parser_resource_limit","symbols":[],"edges":[]});break
 protocol.write(struct.pack(">I",len(encoded_result))+encoded_result)
 del source,text,symbols,edges,result,encoded_result
"""


def _resource_limits_available() -> bool:
    if os.name != "posix":
        return False
    try:
        import resource
    except ImportError:
        return False
    return all(
        hasattr(resource, name) for name in ("RLIMIT_CPU", "RLIMIT_AS", "setrlimit")
    ) and all(hasattr(signal, name) for name in ("SIGPROF", "SIGALRM", "setitimer"))


def _inherited_cpu_hard_limit() -> int | None:
    """Return a finite inherited CPU ceiling that the worker must not raise."""
    try:
        import resource

        hard = resource.getrlimit(resource.RLIMIT_CPU)[1]
    except (ImportError, OSError, ValueError):
        return None
    if hard == resource.RLIM_INFINITY:
        return None
    return int(hard)


def _worker_environment(cpu_limit: int, parent_pid: int) -> dict[str, str]:
    env = {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PALIMPSEST_PARSER_CPU_LIMIT": str(cpu_limit),
        "PALIMPSEST_PARSER_PARENT_PID": str(parent_pid),
    }
    for name in (
        "LD_LIBRARY_PATH",
        "DYLD_LIBRARY_PATH",
        "DYLD_FALLBACK_LIBRARY_PATH",
    ):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


class ParserWorkerSession:
    """One unprivileged parser process owned by a single repository index."""

    def __init__(self, *, deadline: float, worker_script: str | None = None):
        self.deadline = deadline
        self.worker_script = worker_script or _WORKER
        self.process: subprocess.Popen | None = None
        self._exchange_resource_limit = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _start(self) -> bool:
        if self.process is not None:
            return self.process.poll() is None
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or not _resource_limits_available():
            return False
        cpu_limit = min(WORKER_STARTUP_CPU_SECONDS, max(1, int(remaining + 0.999)))
        inherited_cpu_limit = _inherited_cpu_hard_limit()
        if inherited_cpu_limit is not None:
            if inherited_cpu_limit < 1:
                return False
            cpu_limit = min(cpu_limit, inherited_cpu_limit)
        root = str(Path(__file__).resolve().parent.parent)
        script = self.worker_script.replace("__ROOT__", repr(root)).replace(
            "__MAX_OUTPUT_ROWS__", str(MAX_OUTPUT_ROWS)
        )
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-c", script],
                cwd=os.path.abspath(os.sep),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=_worker_environment(cpu_limit, os.getpid()),
                close_fds=True,
                start_new_session=True,
                bufsize=0,
            )
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
        except OSError:
            self.close()
            return False
        return True

    def _stop(self, *, kill: bool = False):
        process = self.process
        if process is None:
            return
        if kill and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
        if process.stdin and not process.stdin.closed:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.poll() is None:
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    process.kill()
                process.wait(timeout=2)
        if process.stdout and not process.stdout.closed:
            process.stdout.close()
        self.process = None

    def close(self):
        self._stop(kill=False)

    def _exchange(self, request: bytes) -> bytes | None:
        process = self.process
        assert process is not None and process.stdin and process.stdout
        deadline = min(self.deadline, time.monotonic() + WORKER_JOB_WALL_SECONDS)
        outbound = memoryview(struct.pack(">I", len(request)) + request)
        sent = 0
        inbound = bytearray()
        expected = None
        self._exchange_protocol_error = False
        selector = selectors.DefaultSelector()
        selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        try:
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._exchange_resource_limit = True
                    return None
                for key, _mask in selector.select(min(0.05, remaining)):
                    if key.data == "stdin":
                        if sent == len(outbound):
                            selector.unregister(key.fileobj)
                            continue
                        try:
                            sent += os.write(key.fd, outbound[sent : sent + 65536])
                        except BlockingIOError:
                            continue
                        except (BrokenPipeError, OSError):
                            return None
                    else:
                        cap = MAX_OUTPUT_BYTES + 4
                        remaining_output = cap - len(inbound)
                        if remaining_output <= 0:
                            self._exchange_resource_limit = True
                            return None
                        try:
                            block = os.read(key.fd, min(65536, remaining_output))
                        except BlockingIOError:
                            continue
                        except OSError:
                            return None
                        if not block:
                            return None
                        inbound.extend(block)
                        if expected is None and len(inbound) >= 4:
                            expected = struct.unpack(">I", inbound[:4])[0]
                            if expected == 0:
                                self._exchange_protocol_error = True
                                return None
                            if expected > MAX_OUTPUT_BYTES:
                                self._exchange_resource_limit = True
                                return None
                        if expected is not None and len(inbound) > expected + 4:
                            self._exchange_protocol_error = True
                            return None
                        if expected is not None and len(inbound) == expected + 4:
                            selector.unregister(key.fileobj)
                            if sent == len(outbound):
                                return bytes(inbound[4:])
        finally:
            selector.close()
        return None

    def parse(self, source: bytes, path: str, language: str) -> dict:
        if len(source) > MAX_INPUT_BYTES:
            return {"status": "parser_resource_limit", "symbols": [], "edges": []}
        if time.monotonic() >= self.deadline or not self._start():
            return {"status": "parser_resource_limit", "symbols": [], "edges": []}
        suffix = "tsx" if str(path).endswith(".tsx") else Path(path).suffix.lstrip(".")
        if suffix not in {"js", "jsx", "ts", "tsx", "go", "rs", "java"}:
            suffix = {
                "javascript": "js",
                "typescript": "ts",
                "go": "go",
                "rust": "rs",
                "java": "java",
            }[language]
        request = json.dumps(
            {
                "language": language,
                "suffix": suffix,
                "source": base64.b64encode(source).decode("ascii"),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        if len(request) > _MAX_REQUEST_FRAME:
            self._stop(kill=True)
            return {"status": "parser_resource_limit", "symbols": [], "edges": []}
        self._exchange_resource_limit = False
        response = self._exchange(request)
        if response is None:
            process = self.process
            returncode = process.poll() if process is not None else None
            self._stop(kill=True)
            status = (
                "parser_failed"
                if self._exchange_protocol_error
                else "parser_resource_limit"
                if time.monotonic() >= self.deadline
                or self._exchange_resource_limit
                or returncode
                in {
                    -signal.SIGPROF,
                    -signal.SIGALRM,
                    -getattr(signal, "SIGXCPU", signal.SIGPROF),
                    -signal.SIGKILL,
                    70,
                }
                else "parser_failed"
            )
            return {"status": status, "symbols": [], "edges": []}
        try:
            result = json.loads(response.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            self._stop(kill=True)
            return {"status": "parser_failed", "symbols": [], "edges": []}
        except MemoryError:
            self._stop(kill=True)
            return {"status": "parser_resource_limit", "symbols": [], "edges": []}
        if (
            not isinstance(result, dict)
            or set(result) != {"status", "symbols", "edges"}
            or not isinstance(result["status"], str)
            or result["status"] not in _STATUSES
            or not isinstance(result["symbols"], list)
            or not isinstance(result["edges"], list)
        ):
            self._stop(kill=True)
            return {"status": "parser_failed", "symbols": [], "edges": []}
        if result["status"] not in {"parser_failed", "parser_resource_limit"} and (
            len(result["symbols"]) > MAX_OUTPUT_ROWS
            or len(result["edges"]) > MAX_OUTPUT_ROWS
            or any(not _valid_symbol(item) for item in result["symbols"])
            or any(not _valid_edge(item) for item in result["edges"])
        ):
            self._stop(kill=True)
            return {"status": "parser_failed", "symbols": [], "edges": []}
        if result["status"] in {"parser_failed", "parser_resource_limit"}:
            self._stop(kill=True)
        return result


def _valid_symbol(value) -> bool:
    return (
        isinstance(value, dict)
        and set(value)
        == {"name", "qualified_name", "kind", "line", "end_line", "signature"}
        and isinstance(value["name"], str)
        and bool(value["name"])
        and isinstance(value["qualified_name"], str)
        and bool(value["qualified_name"])
        and isinstance(value["kind"], str)
        and value["kind"] in {"function", "class", "type"}
        and type(value["line"]) is int
        and value["line"] >= 1
        and type(value["end_line"]) is int
        and value["end_line"] >= value["line"]
        and (value["signature"] is None or isinstance(value["signature"], str))
    )


def _valid_edge(value) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"target_name", "kind", "line"}
        and isinstance(value["target_name"], str)
        and bool(value["target_name"])
        and isinstance(value["kind"], str)
        and value["kind"] in {"call", "import"}
        and type(value["line"]) is int
        and value["line"] >= 1
    )


def extract_tree_bounded(
    text: str,
    path: str,
    language: str,
    *,
    deadline: float | None = None,
    worker: ParserWorkerSession | None = None,
):
    """Return structural rows via a resource-limited, deadline-bound worker."""
    try:
        path = os.fspath(path)
    except TypeError:
        return [], [], "parser_failed"
    if (
        not isinstance(text, str)
        or not isinstance(path, str)
        or language
        not in {
            "javascript",
            "typescript",
            "go",
            "rust",
            "java",
        }
    ):
        return [], [], "parser_failed"
    source = text.encode("utf-8")
    if worker is not None:
        result = worker.parse(source, path, language)
    else:
        scoped_deadline = (
            deadline
            if deadline is not None
            else time.monotonic() + WORKER_JOB_WALL_SECONDS
        )
        with ParserWorkerSession(deadline=scoped_deadline) as temporary:
            result = temporary.parse(source, path, language)
    return result["symbols"], result["edges"], result["status"]
