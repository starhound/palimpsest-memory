"""Safe, reversible installation and diagnostics for agent clients."""
from __future__ import annotations
import argparse, json, os, shutil, sys, tempfile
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

class HostInstallConflict(ValueError):
    """Installation would replace or conflict with an existing host integration."""


_HERMES_LEGACY_MANIFEST = b"name: palimpsest\nversion: 0.4.0\ndescription: Native Palimpsest memory provider\n"


def _install_legacy_hermes(home: Path) -> Path:
    """Copy only to an unclaimed profile; never take over its native authority."""
    plugins = home / 'plugins'
    target = plugins / 'palimpsest'
    control = home / 'palimpsest-native.enabled'
    if plugins.is_symlink() or target.is_symlink() or control.exists() or control.is_symlink():
        raise HostInstallConflict('Refusing to replace an existing Hermes memory integration.')
    files = {'__init__.py': (PROJECT / 'adapters' / 'hermes.py').read_bytes(),
             'plugin.yaml': _HERMES_LEGACY_MANIFEST}
    if target.exists():
        if target.is_dir() and all((target / name).is_file() and not (target / name).is_symlink()
                                   and (target / name).read_bytes() == content for name, content in files.items()):
            return target
        raise HostInstallConflict('Refusing to replace an existing Hermes Palimpsest plugin.')
    plugins.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.palimpsest-', dir=plugins) as tmp:
        staged = Path(tmp) / 'plugin'
        staged.mkdir(mode=0o700)
        for name, content in files.items():
            (staged / name).write_bytes(content)
        staged.rename(target)
    return target


def _legacy_install(client: str) -> Path:
    client = client.lower()
    if client == "claude": return _install_claude()
    if client == "codex": return _install_codex()
    if client == "opencode": return _install_opencode()
    if client == "hermes":
        home = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
        return _install_legacy_hermes(home)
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

def install(client, path=None, db=None, namespace=None, workspace=None, *, endpoint=None,
            hermes_home=None, read_token_file=None, write_token_file=None, host_command=None, legacy_hermes=False,
            hermes_ui=True, hermes_ui_report=None):
    if client == 'hermes' and legacy_hermes:
        if any(value is not None for value in (path, db, namespace, workspace, endpoint, read_token_file, write_token_file, host_command)):
            raise HostInstallConflict('Legacy Hermes install only accepts an optional --hermes-home.')
        home = hermes_home or Path(os.environ.get('HERMES_HOME', Path.home() / '.hermes'))
        return _install_legacy_hermes(home)
    if client in ('hermes', 'openclaw'):
        if legacy_hermes or db is not None or not endpoint or not namespace or not workspace:
            raise HostInstallConflict('Host installation requires --endpoint, --namespace, and --workspace for the OpenSearch authority.')
        if client == 'hermes':
            from .hermes_setup import HermesSetupError, install_hermes
            if path is not None or read_token_file is None or write_token_file is None:
                raise HostInstallConflict('Hermes uses --hermes-home and requires --read-token-file and --write-token-file.')
            home = hermes_home or Path(os.environ.get('HERMES_HOME', Path.home() / '.hermes'))
            try:
                with tempfile.TemporaryDirectory(prefix='palimpsest-hermes-') as temporary:
                    assets = Path(temporary)
                    provider = PROJECT / 'integrations' / 'hermes'
                    for source, name in ((provider / 'authority.py', 'hermes_authority.py'),
                                         (provider / 'authority_store.py', 'hermes_authority_store.py'),
                                         (PROJECT / 'palimpsest' / 'authority_client.py', 'authority_client.py')):
                        shutil.copyfile(source, assets / name)
                    return install_hermes(home=home, endpoint=endpoint, namespace=namespace, workspace=workspace,
                                          read_token_file=read_token_file, write_token_file=write_token_file,
                                          assets=assets, executable=host_command or 'hermes',
                                          ui=hermes_ui, ui_report=hermes_ui_report)
            except HermesSetupError as error:
                raise HostInstallConflict(str(error)) from None
        from .authority_client import AuthorityClient, AuthorityClientError
        from .openclaw_setup import OpenClawSetupError, install_openclaw
        if any(value is not None for value in (hermes_home, read_token_file, write_token_file)):
            raise HostInstallConflict('OpenClaw uses its own --config and PALIMPSEST_READ_TOKEN/PALIMPSEST_WRITE_TOKEN environment.')
        read_token = os.environ.get('PALIMPSEST_READ_TOKEN')
        write_token = os.environ.get('PALIMPSEST_WRITE_TOKEN')
        if not read_token or not write_token:
            raise HostInstallConflict('OpenClaw activation requires separate PALIMPSEST_READ_TOKEN and '
                                      'PALIMPSEST_WRITE_TOKEN credentials in the environment.')
        try:
            client_api = AuthorityClient(endpoint, namespace, workspace, read_token, write_token)
            client_api.health()
            client_api.health(write=True)
            return install_openclaw(plugin_dir=PROJECT / 'integrations' / 'openclaw', endpoint=endpoint,
                                    namespace=namespace, workspace=workspace, config_path=path,
                                    executable=host_command or 'openclaw')
        except (AuthorityClientError, OpenClawSetupError) as error:
            raise HostInstallConflict(str(error)) from None
    if legacy_hermes or any(value is not None for value in (endpoint, hermes_home, read_token_file, write_token_file, host_command)):
        raise HostInstallConflict('Authority host options apply to Hermes or OpenClaw only.')
    from .client_setup import install as setup
    return setup(client,path,db,namespace if namespace is not None else 'cloud-hermes/default',
                 workspace if workspace is not None else 'global')

def uninstall(client,path=None):
    from .client_setup import uninstall as remove
    return remove(client,path)

def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['setup']:
        from .setup_cli import main as setup
        return setup(argv[1:])
    if argv[:1] == ['migrate']:
        from .migrate_cli import main as migrate
        return migrate(argv[1:])
    ap=argparse.ArgumentParser(prog='palimpsest')
    sub=ap.add_subparsers(dest='command',required=True)
    sub.add_parser('setup', help='Start the interactive installation wizard')
    sub.add_parser('migrate', help='Plan or apply a storage migration')
    for op in ('install','uninstall'):
        p=sub.add_parser(op);p.add_argument('client',choices=['hermes','openclaw','claude','codex','opencode'] if op=='install' else ['claude','codex','opencode']);p.add_argument('--config',type=Path)
        if op=='install':
            p.add_argument('--db',type=Path);p.add_argument('--namespace');p.add_argument('--workspace')
            p.add_argument('--endpoint',help='Explicit loopback OpenSearch authority MCP URL')
            p.add_argument('--hermes-home',type=Path,help='Existing Hermes profile directory')
            p.add_argument('--read-token-file',type=Path,help='Absolute owner-private Hermes authority read token file')
            p.add_argument('--write-token-file',type=Path,help='Absolute owner-private Hermes authority write token file')
            p.add_argument('--host-command',help='Explicit Hermes or OpenClaw command (defaults to PATH)')
            p.add_argument('--legacy-hermes',action='store_true',help='Copy the old managed provider without activating it')
            p.add_argument('--no-ui',action='store_true',help='Hermes only: skip the dashboard panel and desktop plugin that are installed by default')
    p=sub.add_parser('doctor');p.add_argument('--client',choices=['claude','codex','opencode']);p.add_argument('--config',type=Path);p.add_argument('--probe',action='store_true',help='explicitly launch configured MCP command');p.add_argument('--timeout',type=float,default=15)
    p=sub.add_parser('repair',help='Verify the running venv and re-point the launcher target')
    p.add_argument('--state',type=Path,help='Absolute launcher state path (default: user launcher state)')
    p.add_argument('--timeout',type=float,default=5.0)
    p.add_argument('--rollback',action='store_true',help='Reactivate the previous shim after revalidating and reprobing it')
    p=sub.add_parser('prepare-hermes',help='Prepare an explicitly selected compatible Hermes source checkout')
    p.add_argument('--source',type=Path,required=True)
    p.add_argument('--check',action='store_true',help='Check whether the packaged patch can be applied without changing files')
    p=sub.add_parser('update', help='Check, stage, or apply the latest verified public wheel')
    mode=p.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Check the latest stable version without changing files')
    mode.add_argument('--stage-only', action='store_true', help='Stage verified release files without changing the runtime')
    p.add_argument('--cache-dir', type=Path, help='Directory for verified release files')
    args=ap.parse_args(argv)
    if args.command=='prepare-hermes':
        from .hermes_patch import HermesPatchError, prepare_hermes
        try:
            out=prepare_hermes(args.source,check=args.check)
        except HermesPatchError as exc:
            out={'ok':False,'error':str(exc)}
        print(json.dumps(out,indent=2))
        return 0 if out['ok'] else 1
    if args.command=='repair':
        from .launcher import LauncherError, repair, rollback
        try:
            out=rollback(args.state,args.timeout) if args.rollback else repair(args.state,args.timeout)
        except LauncherError as exc:
            out={'ok':False,'error':str(exc)}
        print(json.dumps(out,indent=2))
        return 0 if out['ok'] else 1
    if args.command=='update':
        from .updater import UpdateError, run_update
        try:
            out=run_update(check=args.check, stage_only=args.stage_only, cache_dir=args.cache_dir)
        except UpdateError as exc:
            out={'ok':False,'error':str(exc)}
        print(json.dumps(out,indent=2))
        return 0 if out['ok'] else 1
    try:
        if args.command=='doctor':
            out=diagnose(args.client,args.config,args.probe,args.timeout) if args.client else doctor()
        elif args.command=='install':
            ui_report={}
            result=install(args.client,args.config,args.db,args.namespace,args.workspace,
                           endpoint=args.endpoint,hermes_home=args.hermes_home,
                           read_token_file=args.read_token_file,write_token_file=args.write_token_file,
                           host_command=args.host_command,legacy_hermes=args.legacy_hermes,
                           hermes_ui=not args.no_ui,hermes_ui_report=ui_report)
            out={'installed':args.client,'ok':True}
            if ui_report: out['ui']=ui_report
            if isinstance(result,dict): out['setup']=result
            else: out['path']=str(result)
            if args.legacy_hermes: out['activated']=False
        else: out={'removed':args.client,'path':str(uninstall(args.client,args.config)),'ok':True}
    except HostInstallConflict as exc:
        out={'ok':False,'error':str(exc)}
    except (ValueError,RuntimeError,OSError):
        out={'ok':False,'error':'configuration operation refused; check config syntax, ownership receipt, and conflicting entry'}
    print(json.dumps(out,indent=2));return 0 if out['ok'] else 1

if __name__=='__main__': raise SystemExit(main())
