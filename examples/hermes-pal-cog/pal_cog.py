"""Portable, opt-in Hermes operator CLI for Palimpsest.

No Hermes/model tools are registered here. Candidate operations use the public
AuthorityClient methods. Cognition operations are delegated to the real
``palimpsest.cognition`` CLI, preserving its validators and transaction rules.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Mapping

_LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,50}\Z")


class Refusal(ValueError):
    """Configuration or request was refused without fallback."""


# Test seam is intentionally a public client class, not a wire/RPC bypass.
AuthorityClient = None


def profile_for_home(home: Path, root: Path) -> str:
    home = home.resolve(strict=True)
    root = root.resolve(strict=True)
    if home == root:
        return "default"
    if home.parent == root / "profiles" and home.name != "default":
        return home.name
    raise Refusal("active Hermes home is outside the configured profile root")


def _owner_file(path: Path) -> str:
    try:
        info = path.lstat()
    except OSError as exc:
        raise Refusal("credential file missing") from exc
    if path.is_symlink() or not path.is_file() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refusal("credential file must be regular and owner-only")
    value = path.read_text(encoding="utf-8").strip()
    if not value or any(char.isspace() for char in value):
        raise Refusal("invalid credential file")
    return value


def _environment(env: Mapping[str, str]) -> tuple[dict[str, str], str, str]:
    required = ("PAL_COG_HERMES_HOME", "PAL_COG_HERMES_ROOT", "PAL_COG_NAMESPACE",
                "PAL_COG_WORKSPACE", "PAL_COG_READ_TOKEN_FILE", "PAL_COG_SIDECAR_ROOT")
    if any(not env.get(name) for name in required):
        raise Refusal("explicit Hermes profile, scope, token and sidecar configuration is required")
    profile = profile_for_home(Path(env["PAL_COG_HERMES_HOME"]), Path(env["PAL_COG_HERMES_ROOT"]))
    read_token = _owner_file(Path(env["PAL_COG_READ_TOKEN_FILE"]))
    native = env.get("PAL_COG_NATIVE_DB")
    authority = env.get("PAL_COG_AUTHORITY")
    if not native and not authority:
        raise Refusal("configure an existing native database or authority endpoint")
    return {**dict(env), "PALIMPSEST_COGNITION_TOKEN": read_token}, profile, read_token


def set_path(env: Mapping[str, str], label: str) -> Path:
    if not isinstance(label, str) or not _LABEL.fullmatch(label):
        raise Refusal("invalid working-set label")
    _merged, profile, _token = _environment(env)
    root = Path(env["PAL_COG_SIDECAR_ROOT"])
    if (not root.is_absolute() or root.is_symlink()
            or root.resolve(strict=True) != root):
        raise Refusal("sidecar root must be an explicit absolute non-symlink path")
    try:
        root_info = root.lstat()
    except OSError as exc:
        raise Refusal("private sidecar root must already exist") from exc
    if not root.is_dir() or root_info.st_uid != os.getuid() or root_info.st_mode & 0o077:
        raise Refusal("sidecar root must be an owner-only directory")
    target = root / f"{profile}.{label}"
    if target.exists():
        info = target.lstat()
        if target.is_symlink() or not target.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refusal("working set must be an owner-only directory")
    return target


def _client(env: Mapping[str, str], *, need_write: bool):
    merged, _profile, read_token = _environment(env)
    endpoint = env.get("PAL_COG_AUTHORITY")
    if not endpoint:
        raise Refusal("candidate operations require an existing scoped authority")
    write_token = None
    if need_write:
        path = env.get("PAL_COG_WRITE_TOKEN_FILE")
        if not path:
            raise Refusal("candidate operations require the scoped proposal credential")
        write_token = _owner_file(Path(path))
    cls = AuthorityClient
    if cls is None:
        from palimpsest.authority_client import AuthorityClient as cls
    return cls(endpoint, env["PAL_COG_NAMESPACE"], env["PAL_COG_WORKSPACE"], read_token, write_token)


def status(env: Mapping[str, str] | None = None) -> dict[str, object]:
    current = dict(os.environ if env is None else env)
    client = _client(current, need_write=False)
    health = client.health()
    return {"profile": profile_for_home(Path(current["PAL_COG_HERMES_HOME"]),
                                         Path(current["PAL_COG_HERMES_ROOT"])),
            "authority_checked": True, "status": health.get("status"),
            "namespace": health.get("namespace"), "workspace": health.get("workspace"),
            "credential_role": health.get("credential_role")}


def _json_object(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise Refusal("request must be a JSON object")
    return payload


def operator_call(operation: str, payload: object, *, confirm: bool = False,
                  env: Mapping[str, str] | None = None):
    current = dict(os.environ if env is None else env)
    data = _json_object(payload)
    if operation in ("pending", "inspect", "propose"):
        if operation == "propose" and not confirm:
            raise Refusal("propose requires --confirm")
        if operation != "propose" and confirm:
            raise Refusal("--confirm is only valid for propose and bind")
        client = _client(current, need_write=True)
        client.health(write=True)
        if operation == "pending":
            if set(data) - {"state", "limit", "after"}:
                raise Refusal("pending accepts only state, limit and after")
            return client.candidate_list(state=data.get("state", "pending"),
                                         limit=data.get("limit", 20), after=data.get("after"))
        if operation == "inspect":
            if set(data) != {"id"} or not isinstance(data["id"], str) or not data["id"]:
                raise Refusal("inspect requires one candidate id")
            return client.candidate_inspect(data["id"])
        expected = {"operation", "intent", "content", "source", "request_id"}
        optional = {"category"}
        if set(data) - (expected | optional) or not expected.issubset(data):
            raise Refusal("propose requires operation, intent, content, source and request_id")
        if data["operation"] != "add":
            raise Refusal("this example supports explicit add proposals only")
        consent = client.capture_consent_inspect()
        if (consent.get("explicit") is not True or consent.get("state") != "active"
                or consent.get("retention") != "durable" or consent.get("denied_categories") != []):
            raise Refusal("explicit active durable capture consent is required")
        result = client.submit_memory_proposal(
            operation="add", intent=data["intent"], request_id=data["request_id"],
            content=data["content"], source=data["source"], category=data.get("category", "general"))
        if not isinstance(result, dict) or result.get("status") != "pending" or result.get("applied") is not False:
            raise Refusal("authority did not confirm a pending, unapplied proposal")
        return result
    raise Refusal("unsupported operator operation")


def _read_request_file(path: str) -> dict:
    target = Path(path)
    try:
        info = target.lstat()
    except OSError as exc:
        raise Refusal("request file unavailable") from exc
    if (target.is_symlink() or not target.is_file() or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_size > 1_048_576):
        raise Refusal("request file must be bounded, regular and owner-only")
    return _json_object(json.loads(target.read_text(encoding="utf-8")))


def _cognition_argv(operation: str, env: Mapping[str, str], label: str, *, confirm: bool) -> tuple[list[str], dict[str, str]]:
    merged, _profile, _token = _environment(env)
    target = set_path(env, label)
    source = "--native" if env.get("PAL_COG_NATIVE_DB") else "--authority"
    source_value = env.get("PAL_COG_NATIVE_DB") or env.get("PAL_COG_AUTHORITY")
    if not source_value:
        raise Refusal("configured cognition source is unavailable")
    argv = [sys.executable, "-m", "palimpsest.cognition", operation, source, source_value,
            "--namespace", env["PAL_COG_NAMESPACE"], "--workspace", env["PAL_COG_WORKSPACE"]]
    if operation != "select":
        if operation == "bind" and not confirm:
            raise Refusal("bind requires --confirm")
        if operation != "bind" and confirm:
            raise Refusal("--confirm is only valid for bind")
        if operation in ("bind", "refs"):
            if operation == "bind":
                argv.extend(("--sidecar", str(target), "--confirm"))
            else:
                db_file = target / "cognition.db"
                if (not target.is_dir() or target.is_symlink() or not db_file.is_file()
                        or db_file.is_symlink() or db_file.stat().st_uid != os.getuid()
                        or db_file.stat().st_mode & 0o077):
                    raise Refusal("refs requires an existing owner-only working set")
                argv.extend(("--sidecar", str(target)))
        else:
            raise Refusal("unsupported cognition operation")
    elif confirm:
        raise Refusal("select is read-only")
    return argv, merged


def _run_cognition(operation: str, payload: dict, *, env: Mapping[str, str], label: str,
                   confirm: bool, runner=subprocess.run):
    argv, child_env = _cognition_argv(operation, env, label, confirm=confirm)
    return runner(argv, input=json.dumps(payload, allow_nan=False), text=True,
                  capture_output=True, check=False, env=child_env)


def main(argv=None, *, env: Mapping[str, str] | None = None, runner=subprocess.run,
         stdout=None, stderr=None) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    parser = argparse.ArgumentParser(prog="pal-cog-example", allow_abbrev=False,
        description="Opt-in profile-scoped operator CLI; no model-facing tools are registered.")
    parser.add_argument("--set", default="working-set", help="private working-set label")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="check scoped authority health and active profile")
    select = commands.add_parser("select", help="read-only bounded selection")
    select.add_argument("--query", required=True)
    select.add_argument("--max-ids", type=int, default=8)
    select.add_argument("--max-bytes", type=int, default=4096)
    bind = commands.add_parser("bind", help="bind exact selected revisions (requires confirmation)")
    bind.add_argument("--confirm", action="store_true", required=True)
    bind.add_argument("--request-file", required=True, help="owner-controlled JSON request file")
    refs = commands.add_parser("refs", help="read existing working-set refs")
    pending = commands.add_parser("pending", help="list operator-visible candidate metadata")
    pending.add_argument("--limit", type=int, default=20)
    pending.add_argument("--after")
    pending.add_argument("--state", choices=("pending", "approved", "rejected", "failed", "expired"), default="pending")
    inspect = commands.add_parser("inspect", help="inspect a candidate using the scoped proposal credential")
    inspect.add_argument("candidate_id")
    propose = commands.add_parser("propose", help="submit an explicit consent-checked add proposal")
    propose.add_argument("--intent", required=True)
    propose.add_argument("--content", required=True)
    propose.add_argument("--source", required=True)
    propose.add_argument("--request-id", required=True)
    propose.add_argument("--category", default="general")
    propose.add_argument("--confirm", action="store_true", required=True)
    args = parser.parse_args(argv)
    current = dict(os.environ if env is None else env)
    try:
        if args.command == "status":
            result = status(current)
        elif args.command == "select":
            result = _run_cognition("select", {"query": args.query,
                "budget": {"max_ids": args.max_ids, "max_bytes": args.max_bytes}},
                env=current, label=args.set, confirm=False, runner=runner)
            out.write(result.stdout)
            if result.returncode:
                err.write(result.stderr)
            return result.returncode
        elif args.command == "bind":
            request = _read_request_file(args.request_file)
            result = _run_cognition("bind", _json_object(request), env=current,
                                    label=args.set, confirm=True, runner=runner)
            out.write(result.stdout)
            if result.returncode:
                err.write(result.stderr)
            return result.returncode
        elif args.command == "refs":
            result = _run_cognition("refs", {}, env=current, label=args.set,
                                    confirm=False, runner=runner)
            out.write(result.stdout)
            if result.returncode:
                err.write(result.stderr)
            return result.returncode
        elif args.command == "pending":
            result = operator_call("pending", {"state": args.state, "limit": args.limit, "after": args.after}, env=current)
        elif args.command == "inspect":
            result = operator_call("inspect", {"id": args.candidate_id}, env=current)
        else:
            result = operator_call("propose", {"operation": "add", "intent": args.intent,
                "content": args.content, "source": args.source, "request_id": args.request_id,
                "category": args.category}, confirm=True, env=current)
        out.write(json.dumps(result, allow_nan=False) + "\n")
        return 0
    except (Refusal, OSError, ValueError, TypeError, KeyError, RuntimeError, json.JSONDecodeError):
        err.write("pal-cog: operation refused; check profile, scope, owner-only credentials, consent and authority status\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
