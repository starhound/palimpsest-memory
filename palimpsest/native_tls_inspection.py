"""Bounded, administrator-only TLS certificate status for configured HTTP backends."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from contracts.operations import ContractError

_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_MAX_PROBE_SECONDS = 5.0
_WORKER = Path(__file__).with_name("native_tls_probe_worker.py")
_RESULTS = {
    "verified",
    "hostname_mismatch",
    "expired_certificate",
    "not_yet_valid",
    "untrusted_certificate",
    "certificate_verification_failed",
    "timeout",
    "unreachable",
    "trust_configuration_error",
}


def inspect_tls_endpoint(
    endpoint: str,
    *,
    alias: str,
    backend: str,
    ca_file: str | None = None,
    timeout: float = 5.0,
) -> dict:
    """Perform one TLS-only handshake under a hard subprocess deadline.

    The response deliberately excludes the URL, hostname, certificate subject,
    issuer, serial number, key material and resolver/socket exceptions. Resolver
    APIs can block outside socket timeouts, so the probe runs in an isolated
    child that is killed and reaped when its total deadline expires.
    """
    if not isinstance(alias, str) or _ALIAS.fullmatch(alias) is None:
        raise ContractError("invalid TLS endpoint alias")
    parsed = urlparse(endpoint)
    if parsed.scheme != "https":
        return {
            "endpoint_alias": alias,
            "backend": backend,
            "verification_result": "tls_not_configured",
            "verified": False,
            "valid_from": None,
            "valid_until": None,
            "days_until_expiry": None,
        }
    host = parsed.hostname
    if not host or len(host) > 253:
        raise ContractError("invalid TLS endpoint configuration")
    try:
        port = parsed.port or 443
    except ValueError:
        raise ContractError("invalid TLS endpoint configuration") from None
    budget = min(_MAX_PROBE_SECONDS, max(0.1, float(timeout)))
    result = {
        "endpoint_alias": alias,
        "backend": backend,
        "verification_result": "unreachable",
        "verified": False,
        "valid_from": None,
        "valid_until": None,
        "days_until_expiry": None,
        "probe_timeout_seconds": budget,
    }
    if ca_file is not None and (not isinstance(ca_file, str) or len(ca_file) > 3500):
        result["verification_result"] = "trust_configuration_error"
        return result
    request = json.dumps(
        {"host": host, "port": port, "ca_file": ca_file, "timeout": budget},
        separators=(",", ":"),
    )
    deadline = time.monotonic() + budget
    child_env = {"LC_ALL": "C.UTF-8"}
    # setup-python shared ELF builds need their own libpython directory to
    # start. Derive it from the running interpreter, never an ambient loader
    # path (which could inject libraries or expose application configuration).
    if sys.platform == "linux":
        child_env["LD_LIBRARY_PATH"] = str(Path(sys.base_prefix).resolve() / "lib")
    # Preserve only the platform trust-store overrides understood by
    # create_default_context; never inherit token, key-log, or app settings.
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        value = os.environ.get(name)
        if isinstance(value, str) and len(value) <= 4096:
            child_env[name] = value
    try:
        completed = subprocess.run(
            [sys.executable, "-I", str(_WORKER)],
            input=request,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            close_fds=True,
            cwd="/",
            env=child_env,
            timeout=max(0.01, deadline - time.monotonic()),
        )
        if completed.returncode != 0 or len(completed.stdout) > 2048:
            return result
        observed = json.loads(completed.stdout)
        if not isinstance(observed, dict):
            return result
        status = observed.get("verification_result")
        if status not in _RESULTS:
            return result
        if status == "verified":
            valid_from = observed.get("valid_from")
            valid_until = observed.get("valid_until")
            days_until_expiry = observed.get("days_until_expiry")
            if (
                not isinstance(valid_from, str)
                or len(valid_from) > 32
                or not isinstance(valid_until, str)
                or len(valid_until) > 32
                or type(days_until_expiry) is not int
                or days_until_expiry < 0
            ):
                return result
            result.update(
                verification_result="verified",
                verified=True,
                valid_from=valid_from,
                valid_until=valid_until,
                days_until_expiry=days_until_expiry,
            )
        else:
            result["verification_result"] = status
    except subprocess.TimeoutExpired:
        result["verification_result"] = "timeout"
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        result["verification_result"] = "unreachable"
    return result


def inspect_configured_native_tls(environ=None) -> dict:
    """Inspect the one explicitly configured native HTTP vector endpoint, if any."""
    env = os.environ if environ is None else environ
    selected = env.get("PALIMPSEST_NATIVE_VECTOR_BACKEND")
    if selected is None:
        return {"state": "not_configured", "endpoints": []}
    if selected not in {"elasticsearch", "opensearch"}:
        return {"state": "unsupported_backend", "endpoints": []}
    from .native_search_backends import native_vector_backend_from_environment

    backend = native_vector_backend_from_environment(env)
    name = getattr(backend, "backend", None)
    if name not in {"elasticsearch", "opensearch"}:
        return {"state": "unsupported_backend", "endpoints": []}
    alias = env.get("PALIMPSEST_NATIVE_VECTOR_ALIAS", "native-vector")
    if not isinstance(alias, str) or _ALIAS.fullmatch(alias) is None:
        raise ContractError("invalid TLS endpoint alias")
    status = inspect_tls_endpoint(
        backend.base_url,
        alias=alias,
        backend=name,
        ca_file=getattr(backend, "_ca_file", None),
        timeout=getattr(backend, "timeout", _MAX_PROBE_SECONDS),
    )
    return {"state": "inspected", "endpoints": [status]}
