#!/usr/bin/env python3
"""Create a private, backup-first snapshot for an authority engine cutover.

Run only after reviewing the script's discovery rules and confirming that its
inputs describe the intended host and authorities. It reads OpenSearch index
mappings, settings, counts and documents, plus selected user-unit files,
environment files and Hermes profile bindings. It may contact every endpoint
named by the discovered service configuration; this is not a dry-run or a
portable inventory of arbitrary deployments. Do not use it against live
systems unless the operator has authorized the read and has established the
required writer fence for a final recovery snapshot.

The script creates a new owner-private output directory (0700, files 0600),
refuses to reuse one, and copies credential-bearing configuration into it.
Protect the entire output as secret material; never attach it to a ticket or
share it as ordinary diagnostics. Verify the resulting manifest and checklist
before relying on the backup. A successful export does not itself establish a
consistent snapshot unless writers were fenced.

  python3 -I -B scripts/authority_upgrade_backup.py --out-root PATH

Exit status 0 means all implemented checks passed; the directory then includes
MANIFEST.json (sha256 of files) and CHECKLIST.json. It is not a migration,
restore, compatibility, or cutover authorization.

Testing without live data: ``--home`` points at a synthetic home directory and
``--skip-systemctl`` skips the read-only ``systemctl --user show`` calls. Use
only synthetic service configuration and disposable endpoints in tests.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PREFIX = "PALIMPSEST_OPENSEARCH_AUTHORITY_"
UNIT_GLOB = "palimpsest-*"
PROFILE_ITEMS = ("config.yaml", "memories", "pending/memory", "plugins/palimpsest", "palimpsest",
                 "palimpsest-native.enabled", "palimpsest-read.token", "palimpsest-write.token")
SECRET = re.compile(r"(?im)^(\s*[A-Za-z0-9_]*(?:TOKEN|PASSWORD|SECRET|API_KEY)[A-Za-z0-9_]*\s*=).*$")
CANDIDATE = re.compile(r"--authority-candidate-index[ =](\S+)")
checks: list[dict] = []


def check(name: str, ok: bool, detail: object = "") -> bool:
    checks.append({"check": name, "ok": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + name + ("" if detail == "" else f" -- {detail}"), flush=True)
    return bool(ok)


def parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, raw = line.split("=", 1)
            parts = shlex.split(raw)
            values[key.strip()] = parts[0] if parts else ""
    return values


class Cluster:
    def __init__(self, env: dict[str, str]):
        self.base = env[PREFIX + "URL"].rstrip("/")
        mode = env.get(PREFIX + "AUTH_MODE", "")
        self.auth = None
        if mode == "basic" or (PREFIX + "USERNAME") in env:
            raw = f"{env.get(PREFIX + 'USERNAME', '')}:{env.get(PREFIX + 'PASSWORD', '')}"
            self.auth = "Basic " + base64.b64encode(raw.encode()).decode()
        ca = env.get(PREFIX + "CA_FILE")
        self.ctx = ssl.create_default_context(cafile=ca) if ca and self.base.startswith("https") else None
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                  urllib.request.HTTPSHandler(context=self.ctx))

    def call(self, method: str, path: str, body: dict | None = None):
        headers = {"Content-Type": "application/json"}
        if self.auth:
            headers["Authorization"] = self.auth
        request = urllib.request.Request(self.base + path, method=method, headers=headers,
                                         data=None if body is None else json.dumps(body).encode())
        with self.opener.open(request, timeout=60) as response:
            return json.load(response)


def private_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(data)


def copy_private(src: Path, dest: Path) -> int:
    """Copy a file to ``dest`` or a directory tree under ``dest`` with owner-only modes."""
    if src.is_file():
        private_write(dest, src.read_bytes())
        return 1
    count = 0
    for item in sorted(p for p in src.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        private_write(dest / item.relative_to(src), item.read_bytes())
        count += 1
    return count


def export_index(cluster: Cluster, index: str, out: Path) -> dict:
    mapping = cluster.call("GET", f"/{index}/_mapping")
    settings = cluster.call("GET", f"/{index}/_settings")
    def checked(response):
        if response.get('timed_out', False) or response.get('_shards', {}).get('failed') != 0:
            raise ValueError('incomplete index response')
        return response

    # Read-only: never require an administrative refresh privilege. Fence writers
    # and wait for the configured refresh interval before a cutover snapshot.
    count = checked(cluster.call("GET", f"/{index}/_count"))["count"]
    private_write(out / f"{index}.mapping.json", json.dumps(mapping, sort_keys=True).encode())
    private_write(out / f"{index}.settings.json", json.dumps(settings, sort_keys=True).encode())
    rows = []
    page = cluster.call("POST", f"/{index}/_search?scroll=2m", {"size": 500, "track_total_hits": True, "sort": ["_doc"], "query": {"match_all": {}}})
    while True:
        checked(page)
        if page['hits']['total'] != {'value': count, 'relation': 'eq'}:
            raise ValueError('inexact index total')
        if not page['hits']['hits']:
            break
        if any(h.get('_index') != index or not isinstance(h.get('_source'), dict) for h in page['hits']['hits']):
            raise ValueError('missing source or mismatched index')
        rows += [{"_id": h["_id"], "_source": h["_source"]} for h in page["hits"]["hits"]]
        page = cluster.call("POST", "/_search/scroll", {"scroll": "2m", "scroll_id": page["_scroll_id"]})
    ids = [row["_id"] for row in rows]
    private_write(out / f"{index}.documents.ndjson", ("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n").encode())
    again = checked(cluster.call("GET", f"/{index}/_count"))["count"]
    return {"index": index, "documents_exported": len(rows), "count_before": count, "count_after": again,
            "unique_ids": len(set(ids)),
            # Same definition the rehearsal prints: sha256 of the sorted "mappings" object only.
            "mappings_sha256": hashlib.sha256(
                json.dumps(mapping[index]["mappings"], sort_keys=True).encode()).hexdigest()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out-root", required=True, type=Path)
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--skip-systemctl", action="store_true")
    parser.add_argument("--runtime", action="append", default=[], type=Path,
                        help="runtime directories whose installed distribution RECORD is hashed")
    args = parser.parse_args()
    os.umask(0o077)
    home: Path = args.home
    out = args.out_root / time.strftime("authority-upgrade-%Y%m%d-%H%M%S")
    args.out_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        out.mkdir(mode=0o700)
    except FileExistsError:
        print(f"refusing to reuse {out}; wait a second and rerun", file=sys.stderr)
        return 2
    check("backup directory is new, owner-private", out.stat().st_mode & 0o777 == 0o700, str(out))

    # 1. units, drop-ins, environment files (copied, secrets stay inside the 0700 directory)
    unit_dir = home / ".config/systemd/user"
    units = sorted(unit_dir.glob(UNIT_GLOB)) if unit_dir.is_dir() else []
    copied = sum(copy_private(p, out / "systemd-user" / p.name) for p in units)
    check("palimpsest unit files and drop-in directories copied", copied > 0, f"{copied} files")
    env_dir = home / ".config/palimpsest"
    env_count = copy_private(env_dir, out / "config-palimpsest") if env_dir.is_dir() else 0
    check("environment files and CA copied", env_count > 0, f"{env_count} files")

    # 2. which indexes does each authority service use? (effective = unit file + drop-ins in order)
    scopes = []
    for unit in units:
        if not (unit.is_file() and re.fullmatch(r"palimpsest-(authority|profile-[a-z0-9]+)\.service", unit.name)):
            continue
        drop = unit.parent / (unit.name + ".d")
        full = "\n".join([unit.read_text(), *(f.read_text() for f in sorted(drop.glob("*.conf")))])
        files = re.findall(r"^EnvironmentFile=-?(\S+)", full, re.M)
        candidates = CANDIDATE.findall(full)
        scopes.append({"unit": unit.name, "candidate_index": candidates[-1] if candidates else None,
                       "env": Path(files[-1].replace("%h", str(home))) if files else None})
    check("services located", len(scopes) >= 1, [s["unit"] for s in scopes])

    # 3. documents / mapping / settings / counts for every authority and candidate index
    exported, seen = [], set()
    for scope in scopes:
        if scope["env"] is None or not scope["env"].is_file():
            check(f"{scope['unit']}: environment file readable", False)
            continue
        env = parse_env(scope["env"])
        try:
            cluster = Cluster(env)
            cluster.call("GET", "/")  # the least-privilege role cannot read cluster health
        except (OSError, KeyError, urllib.error.URLError, ValueError) as exc:
            check(f"{scope['unit']}: cluster reachable", False, type(exc).__name__)
            continue
        for index in (env[PREFIX + "INDEX"], scope["candidate_index"]):
            if not index or (cluster.base, index) in seen:
                continue
            seen.add((cluster.base, index))
            try:
                info = export_index(cluster, index, out / "indexes")
            except (OSError, urllib.error.URLError, ValueError, KeyError) as exc:
                check(f"{index}: exported", False, type(exc).__name__ + " (needs a role that can read it, or take a snapshot)")
                continue
            exported.append(info)
            check(f"{index}: documents exported and counted", info["documents_exported"] == info["count_before"]
                  == info["count_after"] and info["unique_ids"] == info["documents_exported"], info)
    # 4. profile bindings
    hermes = home / ".hermes"
    homes = [hermes, *sorted(p.parent for p in (hermes / "profiles").glob("*/config.yaml"))]
    bound = 0
    for h in homes:
        for item in PROFILE_ITEMS:
            src = h / item
            if src.exists():
                bound += copy_private(src, out / "hermes" / h.relative_to(home) / item)
    check("Hermes default/profile bindings copied", bound > 0, f"{bound} files across {len(homes)} homes")

    # 5. live process state (read-only systemctl) and installed distribution identity
    if not args.skip_systemctl:
        state = {}
        for scope in scopes:
            shown = subprocess.run(["systemctl", "--user", "show", scope["unit"], "-p", "ActiveState", "-p", "SubState",
                                    "-p", "MainPID", "-p", "FragmentPath", "-p", "DropInPaths", "-p", "ExecStart"],
                                   capture_output=True, text=True, timeout=30, check=False)
            state[scope["unit"]] = SECRET.sub(r"\1<redacted>", shown.stdout)
        private_write(out / "systemd-state.json", json.dumps(state, indent=1).encode())
        check("services reported active before cutover", all("ActiveState=active" in v for v in state.values()),
              {k: re.search(r"ActiveState=(\S+)", v).group(1) for k, v in state.items() if re.search(r"ActiveState=(\S+)", v)})
    identities = {}
    for runtime in args.runtime:
        records = sorted(runtime.glob("lib/python3*/site-packages/palimpsest_memory-*.dist-info/RECORD"))
        identities[str(runtime)] = [hashlib.sha256(r.read_bytes()).hexdigest() for r in records]
    private_write(out / "runtime-identities.json", json.dumps(identities, indent=1).encode())
    check("runtime identities recorded", all(identities.values()) if identities else True, identities)

    # 6. manifest last, then verify what was written
    private_write(out / "CHECKLIST.json", json.dumps(checks, indent=1).encode())
    manifest = {str(p.relative_to(out)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(out.rglob("*")) if p.is_file()}
    private_write(out / "MANIFEST.json", json.dumps(manifest, indent=1, sort_keys=True).encode())
    check("backup hashes verified", all(hashlib.sha256((out / name).read_bytes()).hexdigest() == digest
                                        for name, digest in manifest.items()))
    modes = {p for p in out.rglob("*") if p.is_file() and p.stat().st_mode & 0o077}
    dirs = {p for p in out.rglob("*") if p.is_dir() and p.stat().st_mode & 0o077}
    ok = check("every backup file is owner-private", not modes and not dirs)
    ok = all(c["ok"] for c in checks) and ok
    print(f"{'BACKUP COMPLETE' if ok else 'BACKUP INCOMPLETE - do not cut over'}: {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
