"""Isolated stdlib-only worker for bounded native TLS inspection."""

from __future__ import annotations

import json
import socket
import ssl
import sys
import time
from datetime import datetime, timezone


def _utc_window(value: str) -> str:
    parsed = datetime.strptime(value, "%b %d %H:%M:%S %Y %Z").replace(
        tzinfo=timezone.utc
    )
    return parsed.isoformat(timespec="seconds").replace("+00:00", "Z")


def _verification_status(exc: ssl.SSLCertVerificationError) -> str:
    code = getattr(exc, "verify_code", None)
    message = str(getattr(exc, "verify_message", "")).lower()
    if code == 62 or "mismatch" in message or "doesn't match" in message:
        return "hostname_mismatch"
    if code == 10 or "expired" in message:
        return "expired_certificate"
    if code == 9 or "not yet valid" in message:
        return "not_yet_valid"
    if (
        code in {18, 19, 20, 21, 27}
        or "self-signed" in message
        or "issuer certificate" in message
    ):
        return "untrusted_certificate"
    return "certificate_verification_failed"


def inspect(host: str, port: int, ca_file: str | None, timeout: float) -> dict:
    """Resolve, connect, and verify under one monotonic deadline.

    Resolver calls cannot be interrupted within Python. The parent enforces
    this same deadline by killing and reaping this isolated process.
    """
    deadline = time.monotonic() + timeout
    try:
        context = ssl.create_default_context(cafile=ca_file)
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
    except (OSError, ssl.SSLError, ValueError):
        return {"verification_result": "trust_configuration_error"}

    try:
        addresses = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except TimeoutError:
        return {"verification_result": "timeout"}
    except OSError:
        return {"verification_result": "unreachable"}

    raw = None
    last_error = "unreachable"
    for family, socktype, protocol, _canonname, address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"verification_result": "timeout"}
        candidate = socket.socket(family, socktype, protocol)
        candidate.settimeout(remaining)
        try:
            candidate.connect(address)
            raw = candidate
            break
        except TimeoutError:
            candidate.close()
            return {"verification_result": "timeout"}
        except OSError:
            candidate.close()
            last_error = "unreachable"
    if raw is None:
        if time.monotonic() >= deadline:
            return {"verification_result": "timeout"}
        return {"verification_result": last_error}

    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"verification_result": "timeout"}
        raw.settimeout(remaining)
        with context.wrap_socket(
            raw, server_hostname=host, do_handshake_on_connect=False
        ) as peer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"verification_result": "timeout"}
            peer.settimeout(remaining)
            peer.do_handshake()
            certificate = peer.getpeercert()
        return {
            "verification_result": "verified",
            "valid_from": _utc_window(certificate["notBefore"]),
            "valid_until": _utc_window(certificate["notAfter"]),
            "days_until_expiry": max(
                0,
                int(
                    (
                        ssl.cert_time_to_seconds(certificate["notAfter"])
                        - datetime.now(timezone.utc).timestamp()
                    )
                    // 86400
                ),
            ),
        }
    except ssl.SSLCertVerificationError as exc:
        return {"verification_result": _verification_status(exc)}
    except TimeoutError:
        return {"verification_result": "timeout"}
    except (OSError, ssl.SSLError, ValueError, KeyError):
        return {"verification_result": "unreachable"}
    finally:
        raw.close()


def main() -> None:
    try:
        request = json.loads(sys.stdin.read(4096))
        if (
            not isinstance(request, dict)
            or set(request) != {"host", "port", "ca_file", "timeout"}
            or not isinstance(request["host"], str)
            or type(request["port"]) is not int
            or request["port"] < 1
            or request["port"] > 65535
            or (request["ca_file"] is not None and not isinstance(request["ca_file"], str))
            or type(request["timeout"]) not in {int, float}
            or not 0 < request["timeout"] <= 5
        ):
            raise ValueError("invalid request")
        result = inspect(
            request["host"],
            request["port"],
            request["ca_file"],
            float(request["timeout"]),
        )
    except Exception:
        result = {"verification_result": "unreachable"}
    encoded = json.dumps(result, separators=(",", ":"))
    if len(encoded) > 1024:
        encoded = '{"verification_result":"unreachable"}'
    sys.stdout.write(encoded)


if __name__ == "__main__":
    main()
