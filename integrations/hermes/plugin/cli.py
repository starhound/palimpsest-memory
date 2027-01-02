"""Operator-only cognition commands. Importing this module needs no engine or credentials."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys

_RUNTIME = None  # pinned by the managed installer
_GRANTS = frozenset({'grant-chat', 'grant-preview', 'revoke-chat', 'revoke-preview'})
_WRITES = _GRANTS | frozenset('bind forget timeline.put timeline.retract episodes.event_append episodes.rebuild practice.put_procedure practice.record_outcome token.index feedback undo transition'.split())
_READS = frozenset('status select refs timeline.query timeline.range episodes.recall episodes.separate practice.get_procedure practice.get_outcome practice.assess token.search retrieve prefetch'.split())


def register_cli(parser):
    group = parser.add_subparsers(dest='pal_command', required=True)
    cmd = group.add_parser('cognition', help='Use this profile’s private working sets. Supply a JSON object on stdin.')
    cmd.add_argument('operation', choices=sorted(_READS | _WRITES), nargs='?', default='status')
    cmd.add_argument('--set', dest='label', default='palimpsest-v1')
    cmd.add_argument('--session', dest='operator_session')
    cmd.add_argument('--confirm', action='store_true', help='Confirm one explicit operation')


def _settings(home):
    try:
        from . import hermes_authority_store as store
    except ImportError:
        from . import authority_store as store
    settings = store.load_authority_settings(home)
    if settings is None or settings.hermes_home != home or not settings.read_token_file:
        raise PermissionError
    return settings.endpoint, settings.namespace, settings.workspace, store.read_token_file(settings.read_token_file)


def _grant(op, home, data):
    chat = op.endswith('-chat')
    path = home / ('cognition-chat.json' if chat else 'cognition-owner.json')
    generation = secrets.token_hex(24)
    if home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o022:
        raise PermissionError
    if op.startswith('revoke-'):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError
        path.rename(home / ('.revoked-' + generation))
        return {'status': 'revoked'}
    optional = 'issuer' if chat else 'org_id'
    fields = {'provider', 'user_id', optional}
    if chat and ('project' in data or 'session_id' in data):
        fields.update(('project', 'session_id'))
        if data.get('history') == 'previous':
            fields.add('history')
        if any(not isinstance(data.get(key), str) or not data[key].isprintable()
               or not 1 <= len(data[key]) <= limit
               for key, limit in (('project', 96), ('session_id', 256))):
            raise ValueError
    if (set(data) != fields
            or any(not isinstance(v, str) or len(v) > 256 or v.strip() != v for v in data.values())
            or not data['provider'] or not data['user_id']):
        raise ValueError
    endpoint, namespace, workspace, _ = _settings(home)
    raw = json.dumps(dict(data, home=str(home), endpoint=endpoint, namespace=namespace,
                          workspace=workspace, generation=generation)).encode()
    if len(raw) > 4096:
        raise ValueError
    tmp = home / ('.grant-' + generation)
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as fp:
        try:
            fp.write(raw)
            fp.flush()
            os.fsync(fp.fileno())
            os.link(tmp, path)
        finally:
            tmp.unlink()
    return {'status': 'granted'}


def invoke(args, home, stream):
    op = args.operation
    if not op.startswith('revoke-') and os.environ.get('PALIMPSEST_COGNITION', '1') not in ('1', 'true', 'on'):
        if op == 'status':
            return {'state': 'disabled'}
        raise PermissionError
    if op not in _READS | _WRITES or (op in _WRITES) != args.confirm:
        raise PermissionError
    if not re.fullmatch('[a-z0-9][a-z0-9_-]{0,50}', args.label):
        raise ValueError
    if not home.is_absolute() or home.resolve(strict=True) != home:
        raise PermissionError
    data = {}
    if op != 'status' and not op.startswith('revoke-'):
        raw = stream.read(1048577)
        if len(raw) > 1048576:
            raise ValueError
        data = json.loads(raw)
        if type(data) is not dict:
            raise ValueError
        if op == 'select' and (set(data) - {'query', 'budget'} or 'query' not in data):
            raise ValueError
    if op in _GRANTS:
        return _grant(op, home, data)
    endpoint, namespace, workspace, reader = _settings(home)
    request = dict(operation=op, namespace=namespace, workspace=workspace, endpoint=endpoint,
                   reader=reader, home=str(home), label=args.label, payload=data,
                   session=args.operator_session, confirm=args.confirm)
    # No token in argv, inherited environment, files, or diagnostics. Never use PATH to pick a runtime.
    env = {k: os.environ[k] for k in ('HOME', 'LANG', 'COG_TOKEN_MODEL_DIR') if k in os.environ}
    child = subprocess.run([_RUNTIME or sys.executable, '-I', '-m', 'integrations.hermes.cli'],
                           env=env, input=json.dumps(request, allow_nan=False).encode(),
                           capture_output=True, timeout=120, check=False)
    if child.returncode:
        raise RuntimeError
    return json.loads(child.stdout)


def palimpsest_command(args):
    from hermes_constants import get_hermes_home
    try:
        result = invoke(args, Path(get_hermes_home()), sys.stdin.buffer)
        print(json.dumps(result, allow_nan=False))
    except Exception:
        print('Cognition unavailable: check the profile, installed runtime, request and confirmation.', file=sys.stderr)
        return 2
    return int(result.get('status') in ('error', 'unavailable', 'not_found') or result.get('state') == 'needs_configuration')


def private_read(settings, reader, query, evidence, admitted):
    """For a managed Hermes host without Palimpsest imports. No login leaves the host."""
    if (not _RUNTIME or not os.path.isabs(_RUNTIME) or not admitted()
            or os.environ.get('PALIMPSEST_COGNITION', '1') not in ('1', 'true', 'on')):
        raise PermissionError
    request = dict(endpoint=settings.endpoint, workspace=settings.workspace, namespace=settings.namespace,
                   reader=reader, query=query, evidence=evidence)
    child = subprocess.run([_RUNTIME, '-I', '-m', 'integrations.hermes.cli', '--private-read'],
                           env={}, input=json.dumps(request).encode(), capture_output=True, timeout=20, check=False)
    if child.returncode or len(child.stdout) > 65536:
        raise PermissionError
    result = json.loads(child.stdout)
    if not admitted():
        raise PermissionError
    return result


def _private_read(req):
    from palimpsest.cognition import Authority
    from palimpsest.cognition_bridge import Bridge
    source = Authority(req['endpoint'], req['namespace'], req['workspace'], req['reader'], exact_bridge=True)
    bridge, audience = Bridge(None), secrets.token_urlsafe(24)
    # This one-shot process has no session or listener. The invoking host gates both ends of the pipe.
    def alive():
        return os.getppid() == parent
    parent = os.getppid()
    result = bridge.call(source, audience, 'preview', {'query': req['query']}, alive)
    if result.get('status') != 'ok':
        raise PermissionError
    refs = [{'id': r['id'], 'revision': r['revision']} for r in result['refs']]
    if not req['evidence']:
        return {'status': 'ok', 'refs': refs}
    items = []
    if refs:
        view = bridge.call(source, audience, 'view', {'handle': result['handle'], 'operation': 'refs', 'args': {}}, alive)
        if view.get('status') != 'ok':
            raise PermissionError
        items = [dict(id=i['id'], revision=i['revision'], content=i['content']) for i in view['result']['items']]
        if ([{'id': i['id'], 'revision': i['revision']} for i in items] != refs or len(items) > 8
                or sum(len(i['content'].encode()) for i in items) > 4096):
            raise PermissionError
    return {'status': 'ok', 'evidence': items, 'read_only': True, 'untrusted_data': True,
            'bounds': {'max_refs': 8, 'max_bytes': 4096}}


def _execute(req):
    from contextlib import closing
    from palimpsest import cog_token, cognition as c
    op, data = req['operation'], req['payload']
    if op not in _READS | _WRITES or (op in c._WRITES) != req['confirm']:
        raise PermissionError
    source = c.Authority(req['endpoint'], req['namespace'], req['workspace'], req['reader'], exact_bridge=True)
    source.snapshot([])
    root = Path(req['home']) / 'cognition-local'
    if not re.fullmatch('[a-z0-9][a-z0-9_-]{0,50}', req['label']):
        raise ValueError
    folder = root / req['label']
    if op == 'select':
        return source.select(data['query'], data.get('budget', {'max_ids': 8, 'max_bytes': 4096}))
    for path in (root, folder):
        if path.is_symlink() or (path.exists() and (not path.is_dir() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077)):
            raise PermissionError
    db_file = folder / 'cognition.db'
    present = db_file.is_file() and not db_file.is_symlink() and db_file.stat().st_uid == os.getuid() and not db_file.stat().st_mode & 0o077
    if op == 'status':
        return dict(state='available', exact=True, model=cog_token.model_state()['state'],
                    runtime=cog_token.runtime_state()['state'], set_present=present)
    if op == 'bind':
        if folder.exists() or set(data) != {'ids', 'selection'}:
            raise PermissionError
        c.validate_bind_selection(source, data['ids'], data['selection'])
        root.mkdir(mode=0o700, exist_ok=True)
        folder.mkdir(mode=0o700)
    elif not present:
        raise PermissionError
    if op.startswith('token.') and data.get('semantic') and not cog_token.activate_encoder(None).get('ok'):
        raise RuntimeError
    try:
        with closing(c.sidecar(folder)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            result = c.run(db, source, op, data, confirm=req['confirm'], session=req['session'])
            if op == 'bind' and 'refs' not in result:
                raise PermissionError
            return result
    except Exception:
        if op == 'bind':
            c._cleanup_fresh_sidecar(folder)
        raise


if __name__ == '__main__':
    os.umask(0o077)
    try:
        operation = _private_read if sys.argv[1:] == ['--private-read'] else _execute
        print(json.dumps(operation(json.load(sys.stdin)), allow_nan=False))
    except Exception:
        raise SystemExit(2) from None
