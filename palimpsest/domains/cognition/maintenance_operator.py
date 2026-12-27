"""Operator package for unattended, owner-authorized cognition maintenance of configured profiles.

This layers deployment, policy bounds, per-profile isolation and monitoring over
``remote_maintenance`` (which owns the engine, review ledger and commit intents):

* ``generate``  writes one private (0600) deployment file per profile plus a manifest and a
  credential *template* of variable names. No value, token or endpoint secret is ever written.
* The policy is bounded: ``authorized_by`` names the owner, ``expires_at`` is at most 90 days
  out, ``max_items`` and ``interval_s`` are capped. An absent or expired policy runs nothing.
* ``tick`` is one pass over the profiles. Each profile is its own failure domain (own file,
  lock, state directory, credentials, health record). A protected-review authority, a profile
  with pre-cutover work pending, a scope outside the private allowlist, or a policy outside
  its bounds is *held* and read nothing.
* ``status`` / ``health`` print content-free JSON from local files only and alert (exit 2, or 1
  for a renewal warning) on an expired policy, an approaching expiry, or no successful tick
  within three intervals.
* ``install-dry-run`` renders the systemd *user* units into a directory the operator names. It
  never runs ``systemctl`` and refuses live systemd directories.

Nothing here reads a credential except ``tick`` (from the variables the deployment file names).
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from typing import Any

from palimpsest.authority_client import AuthorityClient, AuthorityClientError
from palimpsest.domains.cognition import remote_maintenance as rm

MAX_POLICY_DAYS = 90
RENEWAL_WARN_DAYS = 14
STALE_INTERVALS = 3
MIN_INTERVAL_S, MAX_INTERVAL_S, MAX_ITEMS_CAP = 60, 3600, 32
DEFAULT_INTERVAL_S, DEFAULT_MAX_ITEMS = 300, 8
MANIFEST_VERSION = "cognition-maintenance-operator-v1"
HEALTH_VERSION = "cognition-maintenance-health-v1"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def env_names(profile: str) -> tuple[str, str]:
    base = "PAL_COG_" + profile.upper().replace("-", "_")
    return base + "_READ", base + "_WRITE"


class OperatorError(ValueError):
    """Fixed, content-free message."""


# --------------------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------------------
def _private_dir(path: Path) -> Path:
    return rm._private_dir(path)


def _write_private(path: Path, data: str, *, overwrite: bool) -> None:
    """Create ``path`` mode 0600 atomically; refuse an existing file unless asked to replace."""
    if path.is_symlink() or (path.exists() and not overwrite):
        raise OperatorError("refusing to overwrite an existing file")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise OperatorError("duplicate JSON key")
    return result


def _read_json(path: Path, limit: int = 65536) -> Any:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 \
                or info.st_size > limit:
            raise OperatorError("private file required")
        return json.loads(os.read(fd, limit + 1), object_pairs_hook=_unique_object)
    finally:
        os.close(fd)


# --------------------------------------------------------------------------------------
# Generator
# --------------------------------------------------------------------------------------
def authorized_scopes(path: str | os.PathLike | None = None) -> dict[str, dict[str, str]]:
    """Read independent operator authorization, never the writable deployment manifest."""
    source = Path(path) if path is not None else Path.home() / ".config/palimpsest/maintenance-scopes.json"
    try:
        table = _read_json(source)
        if not isinstance(table, dict):
            raise OperatorError("scope map required")
        entries = []
        for name, row in table.items():
            if not isinstance(row, dict) or set(row) != {"endpoint", "namespace", "workspace"}:
                raise OperatorError("invalid scope")
            if not isinstance(row["endpoint"], str) or not re.fullmatch(
                    r"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}/mcp", row["endpoint"]):
                raise OperatorError("loopback authority required")
            read, write = env_names(name)
            entries.append(dict(row, profile=name, read_token_env=read, write_token_env=write))
        rm.parse_deployment({"version": rm.DEPLOYMENT_VERSION, "scopes": entries})
        return table
    except (OSError, ValueError) as exc:
        raise OperatorError("private scope allowlist missing or invalid") from exc


def build_scope(profile: str, *, authorized_by: str, personal_owner: str, now: float,
                days: int = MAX_POLICY_DAYS, interval_s: int = DEFAULT_INTERVAL_S,
                max_items: int = DEFAULT_MAX_ITEMS, table: dict | None = None) -> dict[str, Any]:
    table = authorized_scopes() if table is None else table
    if profile not in table:
        raise OperatorError("profile is not authorized")
    if not isinstance(authorized_by, str) or not _NAME.fullmatch(authorized_by):
        raise OperatorError("authorized_by must name the owner")
    if not isinstance(personal_owner, str) or not _NAME.fullmatch(personal_owner):
        raise OperatorError("personal_owner must name the capture principal")
    if type(days) is not int or not 1 <= days <= MAX_POLICY_DAYS:
        raise OperatorError("policy window must be 1 through 90 days")
    if type(interval_s) is not int or not MIN_INTERVAL_S <= interval_s <= MAX_INTERVAL_S:
        raise OperatorError("interval_s out of bounds")
    if type(max_items) is not int or not 1 <= max_items <= MAX_ITEMS_CAP:
        raise OperatorError("max_items out of bounds")
    read_env, write_env = env_names(profile)
    return {**table[profile], "profile": profile, "read_token_env": read_env, "write_token_env": write_env,
            "policy": {
                "authorized_by": authorized_by,
                # Personal-scope features only. Time-ordered derivations are refused for remote scopes.
                "recheck": True, "adjudicate": True, "approve_unique": True,
                "consolidate_duplicates": True, "personal_owner": personal_owner, "practice": True,
                "max_items": max_items, "interval_s": interval_s,
                "expires_at": int(now) + days * 86400}}


def generate(root: str | os.PathLike, *, authorized_by: str, personal_owner: str,
             now: float | None = None, profiles: tuple[str, ...] | list[str] | None = None,
             days: int = MAX_POLICY_DAYS, interval_s: int = DEFAULT_INTERVAL_S,
             max_items: int = DEFAULT_MAX_ITEMS, overwrite: bool = False,
             table: dict | None = None) -> dict[str, Any]:
    """Write ``<root>/profiles/<p>.json`` (0600) for each profile; renewal is ``overwrite=True``."""
    now = time.time() if now is None else now
    table = authorized_scopes() if table is None else table
    chosen = tuple(table if profiles is None else profiles)
    if not chosen:
        raise OperatorError("profile required")
    if len(set(chosen)) != len(chosen):
        raise OperatorError("duplicate profile")
    entries = {p: build_scope(p, authorized_by=authorized_by, personal_owner=personal_owner, now=now,
                              days=days, interval_s=interval_s, max_items=max_items, table=table)
               for p in chosen}
    documents = {p: {"version": rm.DEPLOYMENT_VERSION, "scopes": [e]} for p, e in entries.items()}
    for document in documents.values():  # the same parser the runner uses; before anything is written
        try:
            rm.parse_deployment(document)
        except rm.DeploymentError:
            raise OperatorError("generated scope is invalid") from None
    base = _private_dir(Path(root))
    profiles_dir = _private_dir(base / "profiles")
    for sub in ("state", "health"):
        _private_dir(base / sub)
    if not overwrite and any((profiles_dir / f"{p}.json").exists() for p in chosen):
        raise OperatorError("refusing to overwrite an existing file")
    for profile, document in documents.items():
        _write_private(profiles_dir / f"{profile}.json", json.dumps(document, indent=2, sort_keys=True) + "\n",
                       overwrite=overwrite)
    expires = {p: e["policy"]["expires_at"] for p, e in entries.items()}
    manifest = {"version": MANIFEST_VERSION, "generated_at": int(now), "profiles": list(chosen),
                "expires_at": expires, "interval_s": interval_s}
    _write_private(base / "manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n", overwrite=True)
    template = ["# Variable NAMES only. Provision the values in the service environment file",
                "# (mode 0600, outside any repository). Dedicated maintenance credentials; never a",
                "# reviewer capability and never a profile's capture credential."]
    for profile in chosen:
        template += [f"# {name}=" for name in env_names(profile)]
    _write_private(base / "maintenance.env.example", "\n".join(template) + "\n", overwrite=True)
    return {"status": "generated", "profiles": list(chosen), "expires_at": expires}


# --------------------------------------------------------------------------------------
# Policy checks (pure; shared by tick and health)
# --------------------------------------------------------------------------------------
def policy_problem(scope: rm.ScopeConfig, now: float) -> str | None:
    policy = scope.policy
    if policy is None:
        return "policy_absent"
    if policy.expires_at is None:
        return "policy_unbounded"
    if not policy.active(now):
        return "policy_expired"
    if (policy.expires_at > now + MAX_POLICY_DAYS * 86400 + 60
            or not MIN_INTERVAL_S <= policy.interval_s <= MAX_INTERVAL_S
            or policy.max_items > MAX_ITEMS_CAP):
        return "policy_out_of_bounds"
    return None


def scope_authorized(scope: rm.ScopeConfig, table: dict) -> bool:
    row = table.get(scope.profile)
    if row is None or (scope.read_token_env, scope.write_token_env) != env_names(scope.profile):
        return False
    return (row["endpoint"], row["namespace"], row["workspace"]) == (
        scope.endpoint, scope.namespace, scope.workspace)


def precutover_held(profile: str, directory: Path | None) -> bool:
    """A pending pre-cutover request for the profile (an entry named for it) leaves it untouched."""
    if directory is None or not directory.is_dir():
        return False
    stem = re.compile(re.escape(profile) + r"(?![A-Za-z0-9])")
    return any(stem.match(entry.name) for entry in directory.iterdir())


# --------------------------------------------------------------------------------------
# Tick
# --------------------------------------------------------------------------------------
def _failed(result: dict[str, Any]) -> bool:
    if result.get("status") != "ok" or result.get("recheck_status") == "unavailable":
        return True
    return any(str(key).startswith("error") or key in ("credential_missing", "unavailable")
               for stage in ("recheck", "adjudicate", "materialize") for key in result.get(stage, {}))


def _load_health(root: Path, profile: str) -> dict[str, Any]:
    try:
        data = _read_json(root / "health" / f"{profile}.json", 8192)
    except (OSError, ValueError, OperatorError):
        return {}
    return data if isinstance(data, dict) and data.get("version") == HEALTH_VERSION else {}


def _record(root: Path, profile: str, outcome: str, reason: str | None, counts: dict, now: float,
            expires_at: Any) -> None:
    previous = _load_health(root, profile)
    success = outcome in ("ok", "held")
    record = {"version": HEALTH_VERSION, "profile": profile, "last_attempt": int(now), "outcome": outcome,
              "reason": reason, "counts": counts,
              "last_success": int(now) if success else previous.get("last_success"),
              "consecutive_failures": 0 if success else int(previous.get("consecutive_failures", 0)) + 1,
              "policy_expires_at": expires_at if type(expires_at) in (int, float) else None}
    _write_private(root / "health" / f"{profile}.json", json.dumps(record, sort_keys=True), overwrite=True)


def tick_profile(root: Path, profile: str, env: dict[str, str] | None = None, *, clock=time.time,
                 table: dict | None = None, precutover_dir: Path | None = None) -> dict[str, Any]:
    """One isolated pass for one profile. Never raises; every outcome is a fixed code."""
    environ = os.environ if env is None else env
    out: dict[str, Any] = {"profile": profile, "outcome": "failed", "reason": "error"}
    scope = None
    lock_fd = None
    try:
        now = clock()
        table = authorized_scopes() if table is None else table
        try:
            scope = rm.load_deployment(root / "profiles" / f"{profile}.json")[0]
            if scope.profile != profile:
                raise rm.DeploymentError("profile mismatch")
        except (OSError, rm.DeploymentError, ValueError, IndexError):
            out["reason"] = "config_invalid"
            return out
        expires = scope.policy.expires_at if scope.policy else None
        if not scope_authorized(scope, table):
            out["reason"] = "scope_not_authorized"
            return out
        problem = policy_problem(scope, now)
        if problem:
            out["reason"] = problem  # nothing runs; health raises the alert
            return out
        if precutover_held(profile, precutover_dir):
            out.update(outcome="held", reason="precutover_pending")
            return out
        state_root = _private_dir(root / "state")
        lock_fd = os.open(state_root / f"{profile}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            out.update(outcome="locked", reason="another_tick_running")
            return out  # the running instance owns this profile's record
        read = environ.get(scope.read_token_env)
        if not read:
            out["reason"] = "credential_missing"
            return out
        try:
            health = AuthorityClient(scope.endpoint, scope.namespace, scope.workspace, read).health()
        except (AuthorityClientError, ValueError):
            out["reason"] = "authority_unavailable"  # an outage proves nothing and changes nothing
            return out
        if health.get("protected_review") is not False:
            out.update(outcome="held", reason="protected_scope_refused")
            return out
        result = rm.tick_scope(scope, state_root, env, clock=clock)
        counts = {k: v for k, v in result.items() if k not in ("profile", "scope")}
        failed = _failed(result)
        out.update(outcome="failed" if failed else "ok", reason=result.get("reason") or
                   ("degraded" if failed else None), counts=counts)
        return out
    except Exception as exc:  # one profile never stops the others; the class only
        out["reason"] = type(exc).__name__
        return out
    finally:
        if lock_fd is not None:
            os.close(lock_fd)  # releases the flock
        if out["outcome"] != "locked":
            try:
                _record(root, profile, out["outcome"], out.get("reason"), out.get("counts", {}), clock(),
                        scope.policy.expires_at if scope and scope.policy else None)
            except Exception:
                pass


def tick_all(root: str | os.PathLike, env: dict[str, str] | None = None, *, clock=time.time,
             profiles: list[str] | None = None, table: dict | None = None,
             precutover_dir: str | os.PathLike | None = None) -> dict[str, Any]:
    base = Path(root).absolute()
    table = authorized_scopes() if table is None else table
    manifest = _read_json(base / "manifest.json")
    names = list(profiles or manifest["profiles"])
    if not set(names) <= set(manifest["profiles"]):
        raise OperatorError("unknown profile")
    _private_dir(base / "health")
    results = [tick_profile(base, p, env, clock=clock, table=table,
                            precutover_dir=Path(precutover_dir) if precutover_dir else None) for p in names]
    ok = all(r["outcome"] in ("ok", "held", "locked") for r in results)
    return {"status": "ok" if ok else "degraded", "profiles": results}


# --------------------------------------------------------------------------------------
# Status and health
# --------------------------------------------------------------------------------------
def profile_health(root: Path, profile: str, now: float) -> dict[str, Any]:
    out: dict[str, Any] = {"profile": profile, "level": "ok", "alerts": [], "warnings": []}
    path = root / "profiles" / f"{profile}.json"
    try:
        scope = rm.load_deployment(path)[0]
    except (OSError, rm.DeploymentError, ValueError, IndexError):
        out.update(level="alert", alerts=["config_invalid"])
        return out
    policy = scope.policy
    interval = policy.interval_s if policy else DEFAULT_INTERVAL_S
    problem = policy_problem(scope, now)
    if problem:
        out["alerts"].append(problem)
    elif policy is not None and policy.expires_at is not None and policy.expires_at - now <= RENEWAL_WARN_DAYS * 86400:
        out["warnings"].append("renewal_due")
    if policy and policy.expires_at is not None:
        out["policy_expires_in_s"] = int(policy.expires_at - now)
    record = _load_health(root, profile)
    if record:
        out.update(last_outcome=record.get("outcome"), reason=record.get("reason"),
                   consecutive_failures=record.get("consecutive_failures"), counts=record.get("counts", {}))
        out["last_success_age_s"] = (None if record.get("last_success") is None
                                     else max(0, int(now - record["last_success"])))
        baseline = record.get("last_success")
    else:
        out["last_success_age_s"] = None
        try:
            baseline = path.stat().st_mtime
        except OSError:
            baseline = None
    if baseline is None or now - baseline > STALE_INTERVALS * interval:
        out["alerts"].append("stale" if record else "never_succeeded")
    out["level"] = "alert" if out["alerts"] else "warn" if out["warnings"] else "ok"
    return out


def health(root: str | os.PathLike, *, clock=time.time, profiles: list[str] | None = None) -> dict[str, Any]:
    """Content-free health from local files only: no credential, no network, no state database."""
    base = Path(root).absolute()
    now = clock()
    try:
        manifest = _read_json(base / "manifest.json")
        names = list(profiles or manifest["profiles"])
    except (OSError, ValueError, KeyError, OperatorError):
        return {"ok": False, "level": "alert", "failure_type": "manifest_unavailable", "profiles": []}
    rows = [profile_health(base, p, now) for p in names]
    level = "alert" if any(r["level"] == "alert" for r in rows) else \
        "warn" if any(r["level"] == "warn" for r in rows) else "ok"
    return {"ok": level == "ok", "level": level, "checked_at": int(now), "profiles": rows}


# --------------------------------------------------------------------------------------
# systemd user units and the dry-run installer
# --------------------------------------------------------------------------------------
DEFAULT_PYTHON = "%h/.local/share/palimpsest/venv/bin/python"
DEFAULT_ROOT = "%h/.local/state/palimpsest/maintenance"
DEFAULT_ENV_FILE = "%h/.config/palimpsest/palimpsest-cognition-maintenance.env"
DEFAULT_SCOPES = "%h/.config/palimpsest/maintenance-scopes.json"

_SERVICE = """[Unit]
Description=Maintain Palimpsest memories for configured profiles under the owner's policy
ConditionPathExists=@ROOT@/manifest.json
StartLimitIntervalSec=30min
StartLimitBurst=10

[Service]
Type=oneshot
UMask=0077
NoNewPrivileges=true
TimeoutStartSec=8min
EnvironmentFile=@ENV_FILE@
UnsetEnvironment=PYTHONPATH PYTHONHOME VIRTUAL_ENV
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=@ROOT@
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
LockPersonality=true
ExecStart=@PYTHON@ -I -m palimpsest.domains.cognition.maintenance_operator tick --root @ROOT@ --scopes @SCOPES@
"""

_TIMER = """[Unit]
Description=Run Palimpsest cognition maintenance every @MINUTES@ minutes

[Timer]
OnStartupSec=3min
OnUnitInactiveSec=@INTERVAL@s
AccuracySec=30s

[Install]
WantedBy=timers.target
"""

_HEALTH_SERVICE = """[Unit]
Description=Alert when Palimpsest cognition maintenance is stale, failing or near expiry (read only)
After=palimpsest-cognition-maintenance.service

[Service]
Type=oneshot
UMask=0077
NoNewPrivileges=true
TimeoutStartSec=60
PrivateTmp=true
ProtectSystem=strict
ReadOnlyPaths=@ROOT@
ExecStart=@PYTHON@ -I -m palimpsest.domains.cognition.maintenance_operator health --root @ROOT@
"""

_HEALTH_TIMER = """[Unit]
Description=Recheck Palimpsest cognition maintenance health every 10 minutes

[Timer]
OnStartupSec=6min
OnUnitInactiveSec=10min

[Install]
WantedBy=timers.target
"""

UNIT_NAMES = ("palimpsest-cognition-maintenance.service", "palimpsest-cognition-maintenance.timer",
              "palimpsest-cognition-maintenance-health.service", "palimpsest-cognition-maintenance-health.timer")


def render_units(*, python: str = DEFAULT_PYTHON, root: str = DEFAULT_ROOT, env_file: str = DEFAULT_ENV_FILE,
                 interval_s: int = DEFAULT_INTERVAL_S, scopes: str = DEFAULT_SCOPES) -> dict[str, str]:
    if type(interval_s) is not int or not MIN_INTERVAL_S <= interval_s <= MAX_INTERVAL_S:
        raise OperatorError("interval_s out of bounds")
    for value in (python, root, env_file, scopes):
        if not re.fullmatch(r"[A-Za-z0-9_%./-]+", value) or ".." in value:
            raise OperatorError("unsafe path")
    subst = {"@SCOPES@": scopes, "@ROOT@": root, "@ENV_FILE@": env_file, "@PYTHON@": python,
             "@INTERVAL@": str(interval_s), "@MINUTES@": f"{interval_s / 60:g}"}
    out = {}
    for name, text in zip(UNIT_NAMES, (_SERVICE, _TIMER, _HEALTH_SERVICE, _HEALTH_TIMER), strict=True):
        for key, value in subst.items():
            text = text.replace(key, value)
        out[name] = text
    return out


def _live_systemd_dirs() -> list[Path]:
    home = Path.home()
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    return [home / ".config/systemd", config / "systemd", Path("/etc/systemd"), Path("/usr/lib/systemd"),
            Path("/lib/systemd"), Path("/run/systemd")]


def install_dry_run(target: str | os.PathLike, *, overwrite: bool = False, **render: Any) -> dict[str, Any]:
    """Write the units and an install plan under ``target`` only. Nothing is installed or started."""
    path = Path(target).absolute()
    resolved = path.resolve()
    for live in _live_systemd_dirs():
        live = live.resolve()
        if resolved == live or live in resolved.parents:
            raise OperatorError("target is a live systemd directory")
    units = render_units(**render)
    dest = path / "systemd" / "user"
    if not overwrite and any((dest / name).exists() for name in units):
        raise OperatorError("refusing to overwrite an existing file")
    dest.mkdir(parents=True, exist_ok=True)
    for name, text in units.items():
        (dest / name).write_text(text)
    plan = ("# Operator plan (NOT executed by this tool). Review first; nothing here has been run.\n"
            "# 1. Review the private --scopes map in ExecStart. Provision credentials in ~/.config/palimpsest/palimpsest-cognition-maintenance.env (0600).\n"
            "# 2. python -I -m palimpsest.domains.cognition.maintenance_operator generate --root ROOT ...\n"
            "# 3. Copy the units to ~/.config/systemd/user/, then:\n"
            "#      systemctl --user daemon-reload\n"
            "#      systemctl --user enable --now palimpsest-cognition-maintenance.timer "
            "palimpsest-cognition-maintenance-health.timer\n")
    (path / "INSTALL-PLAN.txt").write_text(plan)
    return {"status": "written", "target": str(path), "files": sorted(units) + ["INSTALL-PLAN.txt"]}


# --------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("generate", "tick", "status", "health", "install-dry-run"))
    parser.add_argument("--root", help="maintenance root (profiles/, state/, health/, manifest.json)")
    parser.add_argument("--target", help="install-dry-run: the only directory written")
    parser.add_argument("--scopes", help="private scope map (default: ~/.config/palimpsest/maintenance-scopes.json)")
    parser.add_argument("--profile", action="append")
    parser.add_argument("--authorized-by", help="generate: the owner's name")
    parser.add_argument("--personal-owner", help="generate: capture principal whose candidates are covered")
    parser.add_argument("--days", type=int, default=MAX_POLICY_DAYS)
    parser.add_argument("--interval-s", type=int, default=DEFAULT_INTERVAL_S)
    parser.add_argument("--max-items", type=int, default=DEFAULT_MAX_ITEMS)
    parser.add_argument("--overwrite", action="store_true", help="generate/install-dry-run: renew in place")
    parser.add_argument("--precutover-dir", help="tick: directory of pending pre-cutover requests")
    parser.add_argument("--python", default=DEFAULT_PYTHON, help="install-dry-run: interpreter path in units")
    args = parser.parse_args(argv)
    try:
        if args.command == "install-dry-run":
            if not args.target:
                raise OperatorError("--target required")
            result = install_dry_run(args.target, overwrite=args.overwrite, python=args.python,
                                     root=args.root or DEFAULT_ROOT, scopes=args.scopes or DEFAULT_SCOPES,
                                     interval_s=args.interval_s)
            code = 0
        else:
            if not args.root:
                raise OperatorError("--root required")
            if args.command == "generate":
                result = generate(args.root, table=authorized_scopes(args.scopes),
                                  authorized_by=args.authorized_by or "",
                                  personal_owner=args.personal_owner or "", profiles=args.profile,
                                  days=args.days, interval_s=args.interval_s, max_items=args.max_items,
                                  overwrite=args.overwrite)
                code = 0
            elif args.command == "tick":
                result = tick_all(args.root, profiles=args.profile, precutover_dir=args.precutover_dir,
                                  table=authorized_scopes(args.scopes), clock=time.time)
                code = 0 if result["status"] == "ok" else 1
            else:
                result = health(args.root, profiles=args.profile, clock=time.time)
                code = 0 if args.command == "status" else {"ok": 0, "warn": 1}.get(result["level"], 2)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return code
    except Exception:  # paths, names and inputs may be private
        print(json.dumps({"ok": False, "failure_type": "refused"}))
        print("Maintenance operator refused: check the arguments, root and files.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())