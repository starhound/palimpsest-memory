"""Local-browser OAuth companion for the source connection dashboard.

The CLI keeps rclone's temporary configuration and OAuth token in a private
throwaway directory, then forwards the token directly to the dashboard over
HTTPS. It never displays or logs credential material.
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

PAIRING_PATH = "/api/source-cli-pairing"
MAX_HTTP_BODY = 16_384
MAX_PROCESS_OUTPUT = 262_144
MAX_CREDENTIAL_BYTES = 8_192
MAX_AUTH_SECONDS = 600
_PROVIDER_SCOPES = {
    "google_drive": (
        frozenset(("drive.readonly",)),
        frozenset(("https://www.googleapis.com/auth/drive.readonly",)),
    ),
    "onedrive": (frozenset(("Files.Read", "offline_access")),),
}
_PROVIDER_RCLONE = {"google_drive": "drive", "onedrive": "onedrive"}
_DESKTOP_ENV = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_CURRENT_DESKTOP",
    "DESKTOP_SESSION",
)
_WINDOWS_ENV = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE")
_CREDENTIAL_KEYS = frozenset(
    {
        "access_token",
        "token_type",
        "refresh_token",
        "expiry",
        "expires_in",
        "scope",
        "scopes",
    }
)
_CREDENTIAL_SCOPES = {
    "google_drive": frozenset(
        ("https://www.googleapis.com/auth/drive.readonly", "drive.readonly")
    ),
    "onedrive": frozenset(("Files.Read", "offline_access")),
}


class SourceConnectError(Exception):
    """Safe-to-display failure without provider or credential response data."""


def _json_without_duplicate_keys(data: bytes | str):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    return json.loads(data, object_pairs_hook=unique_pairs)


def _validate_dashboard(value: str) -> tuple[str, str, int | None]:
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise SourceConnectError("Dashboard URL is invalid.") from exc
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or any(ord(ch) < 33 for ch in value)
    ):
        raise SourceConnectError("Dashboard must be an HTTPS origin URL.")
    host = parsed.hostname
    if not host or any(ch in host for ch in "\\/%"):
        raise SourceConnectError("Dashboard host is invalid.")
    # Keep the authority exactly as parsed (including IPv6 brackets and port).
    authority = parsed.netloc
    return f"https://{authority}{PAIRING_PATH}", host, port


def _validate_opaque(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise SourceConnectError(f"{label} is invalid.")
    return value


def _post_json(url: str, payload: dict, timeout: float = 15.0) -> dict:
    """POST JSON to one fixed same-origin endpoint; redirects are never followed."""
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.path != PAIRING_PATH
        or parsed.query
        or parsed.fragment
    ):
        raise SourceConnectError("Dashboard endpoint is invalid.")
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    if len(body) > MAX_HTTP_BODY:
        raise SourceConnectError("Dashboard request is too large.")
    connection = http.client.HTTPSConnection(
        parsed.hostname, parsed.port or 443, timeout=timeout
    )
    try:
        connection.request(
            "POST",
            PAIRING_PATH,
            body=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Palimpsest-UI": "1",
            },
        )
        response = connection.getresponse()
        if response.status != 200:
            raise SourceConnectError("Dashboard pairing request was refused.")
        raw = response.read(MAX_HTTP_BODY + 1)
        if len(raw) > MAX_HTTP_BODY:
            raise SourceConnectError("Dashboard response is too large.")
    except SourceConnectError:
        raise
    except (OSError, http.client.HTTPException, TimeoutError) as exc:
        raise SourceConnectError("Dashboard could not be reached securely.") from exc
    finally:
        connection.close()
    try:
        result = _json_without_duplicate_keys(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise SourceConnectError("Dashboard returned an invalid response.") from exc
    if not isinstance(result, dict):
        raise SourceConnectError("Dashboard returned an invalid response.")
    return result


def _read_description(response: dict) -> tuple[str, int]:
    provider = response.get("provider")
    if provider not in _PROVIDER_SCOPES:
        raise SourceConnectError(
            "This source provider is not supported by the companion CLI."
        )
    scopes = response.get("scopes")
    allowed = _PROVIDER_SCOPES[provider]
    if (
        not isinstance(scopes, list)
        or any(not isinstance(scope, str) for scope in scopes)
        or frozenset(scopes) not in allowed
        or len(scopes) != len(set(scopes))
    ):
        raise SourceConnectError(
            "The requested provider permissions do not match the read-only policy."
        )
    expires_in = response.get("expires_in")
    if (
        isinstance(expires_in, bool)
        or not isinstance(expires_in, int)
        or not 1 <= expires_in <= MAX_AUTH_SECONDS
    ):
        raise SourceConnectError("The pairing request has expired or is invalid.")
    return provider, expires_in


def _resolve_rclone(explicit: str | None) -> str:
    candidate = explicit or shutil.which("rclone")
    if not candidate:
        raise SourceConnectError("rclone was not found. Install rclone and try again.")
    path = shutil.which(candidate) if os.sep not in candidate else candidate
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise SourceConnectError("The selected rclone executable is unavailable.")
    return str(Path(path).resolve())


def _stop_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=0.5)
        return
    except (subprocess.TimeoutExpired, AttributeError):
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=1)
    except (subprocess.TimeoutExpired, AttributeError):
        pass


def _capture_process(
    proc: subprocess.Popen, deadline: float
) -> tuple[int, bytes, bytes]:
    outputs = {"stdout": bytearray(), "stderr": bytearray()}
    overflow = threading.Event()

    def drain(name: str, pipe) -> None:
        try:
            while True:
                chunk = pipe.read(8192)
                if not chunk:
                    return
                room = MAX_PROCESS_OUTPUT - len(outputs[name])
                if room > 0:
                    outputs[name].extend(chunk[:room])
                if len(chunk) > room:
                    overflow.set()
        except (OSError, ValueError):
            return

    readers = []
    for name in ("stdout", "stderr"):
        pipe = getattr(proc, name, None)
        if pipe is not None:
            thread = threading.Thread(target=drain, args=(name, pipe), daemon=True)
            thread.start()
            readers.append(thread)

    timed_out = False
    output_overflow = False
    while proc.poll() is None:
        if overflow.is_set():
            output_overflow = True
            _stop_process(proc)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _stop_process(proc)
            break
        time.sleep(0.05)
    for thread in readers:
        thread.join(timeout=2)
    for name in ("stdout", "stderr"):
        pipe = getattr(proc, name, None)
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
    if timed_out:
        raise SourceConnectError(
            "Provider authorization timed out; start a new pairing from the dashboard."
        )
    if output_overflow:
        raise SourceConnectError(
            "rclone returned too much output; authorization was stopped."
        )
    if any(thread.is_alive() for thread in readers):
        _stop_process(proc)
        raise SourceConnectError("rclone output could not be closed safely.")
    return int(proc.returncode or 0), bytes(outputs["stdout"]), bytes(outputs["stderr"])


def _private_child_environment(
    home: str, provider: str, parent: dict[str, str]
) -> dict[str, str]:
    env = {
        "PATH": os.defpath,
        "HOME": home,
        "XDG_CONFIG_HOME": home,
        "RCLONE_CONFIG": str(Path(home) / "rclone.conf"),
        "TMPDIR": home,
        "LANG": parent.get("LANG", "C.UTF-8"),
    }
    for key in _DESKTOP_ENV + _WINDOWS_ENV:
        if parent.get(key):
            env[key] = parent[key]
    if provider == "google_drive":
        env["RCLONE_DRIVE_SCOPE"] = "drive.readonly"
    else:
        env["RCLONE_ONEDRIVE_ACCESS_SCOPES"] = "Files.Read offline_access"
    return env


def _extract_credential(stdout: bytes, provider: str) -> str:
    if len(stdout) > MAX_PROCESS_OUTPUT:
        raise SourceConnectError(
            "rclone returned too much output; authorization was stopped."
        )
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceConnectError(
            "rclone returned an invalid credential response."
        ) from exc
    candidates = []
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)
    marker = "Paste the following into your remote machine --->"
    if marker in text:
        block = text.split(marker, 1)[1].split("<---End paste", 1)[0].strip()
        if block:
            candidates.append(block)
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            candidates.append(line)
    seen = set()
    valid_credentials = []
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            value = _json_without_duplicate_keys(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        access = value.get("access_token")
        refresh = value.get("refresh_token")
        token_type = value.get("token_type")
        expiry = value.get("expiry")
        expires_in = value.get("expires_in")
        if set(value) - _CREDENTIAL_KEYS:
            continue
        tokens = (access, refresh, token_type)
        if (
            any(
                not isinstance(token, str)
                or not token
                or len(token) > 4096
                or not token.isascii()
                or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token)
                for token in tokens
            )
            or token_type.lower() != "bearer"
        ):
            continue
        if expires_in is not None and (
            type(expires_in) is not int or expires_in < 0 or expires_in > 31_536_000
        ):
            continue
        if expiry is not None:
            if not isinstance(expiry, str) or len(expiry) > 64:
                continue
            try:
                parsed_expiry = dt.datetime.fromisoformat(expiry.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed_expiry.tzinfo is None or parsed_expiry.utcoffset() is None:
                continue
        elif expires_in is None:
            continue
        scope_keys = [key for key in ("scope", "scopes") if key in value]
        if len(scope_keys) > 1:
            continue
        if scope_keys:
            scope_claim = value[scope_keys[0]]
            if scope_claim is None:
                continue
            values = (
                scope_claim.split() if isinstance(scope_claim, str) else scope_claim
            )
            if (
                not isinstance(values, list)
                or not values
                or any(not isinstance(scope, str) for scope in values)
                or len(values) != len(set(values))
                or set(values) - _CREDENTIAL_SCOPES[provider]
            ):
                continue
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        if len(encoded.encode("utf-8")) <= MAX_CREDENTIAL_BYTES:
            valid_credentials.append(encoded)
    if len(valid_credentials) == 1:
        return valid_credentials[0]
    raise SourceConnectError(
        "rclone did not return one complete refreshable credential."
    )


def _authorize(
    rclone: str,
    provider: str,
    parent_env: dict[str, str],
    deadline: float,
    popen_factory=subprocess.Popen,
) -> str:
    backend = _PROVIDER_RCLONE[provider]
    with tempfile.TemporaryDirectory(prefix="palimpsest-source-auth-") as home:
        os.chmod(home, 0o700)
        config = Path(home) / "rclone.conf"
        descriptor = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
        env = _private_child_environment(home, provider, parent_env)
        command = [rclone, "authorize", backend]
        try:
            proc = popen_factory(
                command,
                cwd=home,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            raise SourceConnectError("rclone could not be started.") from exc
        try:
            code, stdout, _stderr = _capture_process(proc, deadline)
            if code != 0:
                raise SourceConnectError("Provider authorization did not complete.")
            return _extract_credential(stdout, provider)
        finally:
            _stop_process(proc)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass


def run(
    argv: list[str] | None = None,
    *,
    post_json=None,
    rclone_path: str | None = None,
    popen_factory=subprocess.Popen,
    parent_env: dict[str, str] | None = None,
    getpass_fn=getpass.getpass,
) -> int:
    parser = argparse.ArgumentParser(
        prog="palimpsest-source-connect",
        description="Authorize a source account in a browser on this computer.",
    )
    parser.add_argument("--dashboard", required=True, help="HTTPS dashboard origin")
    parser.add_argument("--pairing-id", required=True)
    parser.add_argument(
        "--pairing-code",
        help="short-lived code shown by the dashboard (prompted securely if omitted)",
    )
    parser.add_argument(
        "--rclone", help="rclone executable path (default: find rclone on PATH)"
    )
    args = parser.parse_args(argv)
    try:
        endpoint, _host, _port = _validate_dashboard(args.dashboard)
        pairing_id = _validate_opaque(args.pairing_id, "Pairing ID")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", pairing_id):
            raise SourceConnectError("Pairing ID is invalid.")
        raw_code = (
            args.pairing_code
            if args.pairing_code is not None
            else getpass_fn("Pairing code: ")
        )
        pairing_code = _validate_opaque(raw_code, "Pairing code")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", pairing_code):
            raise SourceConnectError("Pairing code is invalid.")
        started = time.monotonic()
        post = post_json or _post_json
        description = post(
            endpoint,
            {"action": "describe", "pairing_id": pairing_id, "code": pairing_code},
            timeout=15.0,
        )
        provider, expires_in = _read_description(description)
        deadline = started + min(MAX_AUTH_SECONDS, expires_in)
        if time.monotonic() >= deadline:
            raise SourceConnectError(
                "The pairing request expired before authorization began."
            )
        executable = _resolve_rclone(args.rclone or rclone_path)
        print(
            f"A {provider.replace('_', ' ')} sign-in will open in your browser on this computer."
        )
        credential = _authorize(
            executable,
            provider,
            dict(os.environ if parent_env is None else parent_env),
            deadline,
            popen_factory=popen_factory,
        )
        if time.monotonic() >= deadline:
            raise SourceConnectError(
                "The pairing request expired before it could be completed."
            )
        completed = post(
            endpoint,
            {
                "action": "complete",
                "pairing_id": pairing_id,
                "code": pairing_code,
                "credential_json": credential,
            },
            timeout=min(15.0, max(0.1, deadline - time.monotonic())),
        )
        account_id = completed.get("account_id")
        if (
            completed.get("state") != "connected"
            or not isinstance(account_id, str)
            or not account_id
        ):
            raise SourceConnectError("Dashboard did not confirm the connection.")
        print("Source account connected. Return to the dashboard to continue.")
        return 0
    except SourceConnectError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception:
        # Never surface transport, child-process, JSON, or provider response details.
        print("Source authorization could not be completed safely.", file=sys.stderr)
        return 2


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
