"""Safe, reversible installation and diagnostics for agent clients."""
from __future__ import annotations
import argparse, json, os, shutil, sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
MCP_COMMAND = [sys.executable, "-m", "adapters.palimpsest_mcp", "--db", str(Path.home() / ".local" / "share" / "palimpsest" / "memory.sqlite3")]

def _backup(path: Path) -> None:
    if path.exists():
        backup = path.with_name(path.name + ".palimpsest-backup")
        if not backup.exists(): shutil.copy2(path, backup)

def _read_json(path: Path) -> dict:
    if not path.exists(): return {}
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot parse {path}: {exc}")

def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _backup(path)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")

def _mcp_entry() -> dict:
    return {"command": MCP_COMMAND[0], "args": MCP_COMMAND[1:]}

def _install_claude(path: Path | None = None) -> Path:
    path = path or (Path.home() / ".config" / "Claude" / "claude_desktop_config.json")
    data = _read_json(path); servers = data.setdefault("mcpServers", {})
    servers["palimpsest"] = _mcp_entry(); _write_json(path, data); return path

def _install_opencode(path: Path | None = None) -> Path:
    path = path or (Path.home() / ".config" / "opencode" / "opencode.json")
    data = _read_json(path); servers = data.setdefault("mcp", {})
    servers["palimpsest"] = {"type": "local", "command": MCP_COMMAND}; _write_json(path, data); return path

def _install_codex(path: Path | None = None) -> Path:
    path = path or (Path.home() / ".codex" / "config.toml")
    path.parent.mkdir(parents=True, exist_ok=True); _backup(path)
    text = path.read_text() if path.exists() else ""
    marker = "[mcp_servers.palimpsest]"
    if marker not in text:
        if text and not text.endswith("\n"): text += "\n"
        text += f"\n{marker}\ncommand = {json.dumps(MCP_COMMAND[0])}\nargs = {json.dumps(MCP_COMMAND[1:])}\n"
        path.write_text(text)
    return path

def _legacy_install(client: str) -> Path:
    client = client.lower()
    if client == "claude": return _install_claude()
    if client == "codex": return _install_codex()
    if client == "opencode": return _install_opencode()
    if client == "hermes":
        home = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
        target = home / "plugins" / "palimpsest"; target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(PROJECT / "adapters" / "hermes.py", target / "__init__.py")
        (target / "plugin.yaml").write_text("name: palimpsest\nversion: 0.4.0\ndescription: Native Palimpsest memory provider\n")
        return target
    raise ValueError("client must be one of: hermes, claude, codex, opencode")

def doctor() -> dict:
    checks = {
        "project": PROJECT.exists(),
        "mcp_stdio": (PROJECT / "adapters" / "palimpsest_mcp.py").exists(),
        "hermes_adapter": (PROJECT / "adapters" / "hermes.py").exists(),
        "sqlite_local_default": not str(Path.home()).startswith("/mnt"),
    }
    return {"ok": all(checks.values()), "checks": checks, "mcp_command": MCP_COMMAND}

from .client_setup import config_path, probe_mcp, diagnose

def install(client, path=None, db=None, namespace='cloud-hermes/default', workspace='global'):
    if client=='hermes': return _legacy_install(client)
    from .client_setup import install as setup
    return setup(client,path,db,namespace,workspace)

def uninstall(client,path=None):
    from .client_setup import uninstall as remove
    return remove(client,path)

def main(argv=None) -> int:
    ap=argparse.ArgumentParser(prog='palimpsest')
    sub=ap.add_subparsers(dest='command',required=True)
    for op in ('install','uninstall'):
        p=sub.add_parser(op);p.add_argument('client',choices=['hermes','claude','codex','opencode']);p.add_argument('--config',type=Path)
        if op=='install':
            p.add_argument('--db',type=Path);p.add_argument('--namespace',default='cloud-hermes/default');p.add_argument('--workspace',default='global')
    p=sub.add_parser('doctor');p.add_argument('--client',choices=['claude','codex','opencode']);p.add_argument('--config',type=Path);p.add_argument('--probe',action='store_true',help='explicitly launch configured MCP command');p.add_argument('--timeout',type=float,default=15)
    args=ap.parse_args(argv)
    try:
        if args.command=='doctor':
            out=diagnose(args.client,args.config,args.probe,args.timeout) if args.client else doctor()
        elif args.command=='install': out={'installed':args.client,'path':str(install(args.client,args.config,args.db,args.namespace,args.workspace)),'ok':True}
        else: out={'removed':args.client,'path':str(uninstall(args.client,args.config)),'ok':True}
    except (ValueError,RuntimeError,OSError):
        out={'ok':False,'error':'configuration operation refused; check config syntax, ownership receipt, and conflicting entry'}
    print(json.dumps(out,indent=2));return 0 if out['ok'] else 1

if __name__=='__main__': raise SystemExit(main())
