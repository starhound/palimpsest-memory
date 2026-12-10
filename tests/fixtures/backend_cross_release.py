"""Test driver mounted in a private Bubblewrap tmpfs, never an operator tool."""
import hashlib
import http.client
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

_ROOT = Path('/tmp/fixture')
_PORT = 15400  # Only this test owns the sandbox loopback namespace.
_CONTENT = 'Cedar budget uses copper tokens'
_REVIEW_REF = 'synthetic fixture review'
_KEYS = (('.capture-key', 'capture_key'), ('.attribution-key', 'attribution_key'))
_JOURNALS = ('-wal', '-shm', '-journal')


def _request(credential, path, body=None):
    with closing(http.client.HTTPConnection('127.0.0.1', _PORT, timeout=2)) as conn:
        conn.request('GET' if body is None else 'POST', path, body, {
            'Authorization': f'Bearer {credential}', 'Content-Type': 'application/json',
        })
        response = conn.getresponse()
        return response.status, json.loads(response.read(1_000_000))


def _dispatch(credential, operation, **args):
    status, data = _request(credential, '/v1/dispatch', json.dumps({'operation': operation, 'args': args}))
    assert status == 200, (operation, status, data)
    return data['result']


@contextmanager
def _serve(release, db, credential):
    command = [sys.executable, '-I', '-S', '-B', '-c',
               'import runpy,sys;sys.path.insert(0,sys.argv.pop(1));'
               'runpy.run_module("adapters.global_http",run_name="__main__")', release,
               '--db', str(db), '--host', '127.0.0.1', '--port', str(_PORT), '--shutdown-timeout', '1']
    with subprocess.Popen(command, env={**os.environ, 'PALIMPSEST_TOKEN': credential},
                          stdout=subprocess.DEVNULL) as server:
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                assert server.poll() is None, f'{release} exited before listener readiness: {server.returncode}'
                try:
                    # Poll the listener without sending a request or writing an audit event.
                    with socket.create_connection(('127.0.0.1', _PORT), timeout=0.3):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                raise AssertionError(f'{release} did not bind its loopback listener')
            yield
        finally:
            if server.poll() is None:
                server.terminate()
            try:
                status = server.wait(timeout=4)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=2)
                raise AssertionError(f'{release} did not shut down cleanly') from None
        assert status == 0, (release, 'unclean shutdown', status)


def _contents(directory):
    # Each directory is private and contains only this test's files.
    return {path.name: (path.stat().st_mode, hashlib.sha256(path.read_bytes()).hexdigest())
            for path in sorted(directory.iterdir())}


def _logical_state(db):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
        connection.execute('BEGIN')
        schema = tuple(connection.execute('SELECT type, name, sql FROM sqlite_schema ORDER BY type, name'))
        dump = hashlib.sha256('\n'.join(connection.iterdump()).encode()).hexdigest()
        audits = connection.execute('SELECT count(*) FROM audit_events').fetchone()[0]
        return schema, dump, audits


def _require_record(credential, record_id):
    inspected = _dispatch(credential, 'inspect', id=record_id)
    assert (inspected['id'], inspected['content']) == (record_id, _CONTENT)
    review = _dispatch(credential, 'provenance_inspect', id=record_id)
    assert (review['id'], review['classification'], review['complete']) == (record_id, 'verified', True), review


def main():
    assert not Path('/home').exists()
    sys.path.insert(0, '/old')
    from palimpsest import recovery_drill

    assert Path(recovery_drill.__file__).parent == Path('/old/palimpsest')
    _ROOT.mkdir(mode=0o700)
    for name in ('source', 'backup', 'restore'):
        (_ROOT / name).mkdir(mode=0o700)
    source = _ROOT / 'source' / 'authority.db'
    backup = _ROOT / 'backup' / 'authority.db'
    restored = _ROOT / 'restore' / 'authority.db'
    evidence = backup.with_name('evidence.json')
    credential = secrets.token_urlsafe(32)
    with _serve('/old', source, credential):
        assert _request(credential, '/v1/health')[0] == 200
        row = _dispatch(credential, 'remember', content=_CONTENT, source='synthetic-fixture',
                        visibility='private')
        record_id = row['id']
        assert isinstance(record_id, str) and record_id
        review = _dispatch(credential, 'provenance_repair', id=record_id, user_confirmed=True,
                           source_ref=_REVIEW_REF)
        assert review['repair_applied'] is True
        attribution = _dispatch(credential, 'retrieval_attribution', query=_CONTENT)
        assert attribution['attributions'][0]['id'] == record_id
        # Let the old authority create and populate its own keyed turn-capture history.
        _dispatch(credential, 'ingest_turn', conversation_id='fixture', session_id='fixture',
                  turn_id='fixture', content='remember that password=' + secrets.token_urlsafe(16))
        _require_record(credential, record_id)
        # Capture identity from the producing authority, not from backup evidence or restore.
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as connection:
            identity, = connection.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()
        assert identity

    assert not any(Path(str(source) + suffix).exists() for suffix in _JOURNALS), 'source did not quiesce'
    source_before = _contents(source.parent)
    saved = recovery_drill.backup(source, backup, evidence, expected_database_id=identity, timeout=5)
    assert saved['status'] == 'verified' and saved['database_id'] == identity
    for _, field in _KEYS:
        assert saved[field]['state'] == 'included', field
    backup_before = _contents(backup.parent)

    def admit_and_probe(expected_identity):
        recovered = recovery_drill.restore_drill(backup, restored, evidence,
                                                 expected_database_id=expected_identity, timeout=5)
        assert recovered['status'] == 'verified' and recovered['database_id'] == identity
        assert recovered['snapshot'] == saved['snapshot']
        assert len({path.stat().st_ino for path in (source, backup, restored)}) == 3
        assert not any(Path(str(restored) + suffix).exists() for suffix in _JOURNALS)
        restored_keys = {}
        for suffix, field in _KEYS:
            original_key, backup_key, restored_key = (Path(str(path) + suffix) for path in (source, backup, restored))
            restored_keys[restored_key] = restored_key.read_bytes()
            assert restored_keys[restored_key] == backup_key.read_bytes() == original_key.read_bytes()
            assert restored_key.stat().st_mode & 0o777 == 0o600
            assert len({path.stat().st_ino for path in (original_key, backup_key, restored_key)}) == 3
            assert recovered[field] == saved[field]

        before = _logical_state(restored)
        assert before == _logical_state(source), 'restore changed logical fixture state'
        with _serve('/new', restored, credential):
            started = _logical_state(restored)
            if started[0] != before[0]:
                missing = sorted({(t, n) for t, n, _ in before[0]} - {(t, n) for t, n, _ in started[0]})
                added = sorted({(t, n) for t, n, _ in started[0]} - {(t, n) for t, n, _ in before[0]})
                raise AssertionError(f'candidate startup changed schema before HTTP; added={added}, removed={missing}')
            assert started == before, 'candidate startup changed logical rows before HTTP'
            health, payload = _request(credential, '/v1/health')
            assert health == 200 and payload['engine'] == 'Palimpsest'
            _require_record(credential, record_id)
            assert _logical_state(restored)[2] > started[2], 'no post-startup protocol audit writes observed'
        assert {key: key.read_bytes() for key in restored_keys} == restored_keys, 'candidate changed a required key'
        return health

    with patch.object(subprocess, 'Popen', wraps=subprocess.Popen) as launch:
        try:
            admit_and_probe('not-' + identity)
        except ValueError as error:
            assert str(error) == 'backup evidence identity/version mismatch'
        else:
            raise AssertionError('restore accepted a wrong database identity')
        launch.assert_not_called()
        assert not list(restored.parent.iterdir())
        assert _contents(source.parent) == source_before and _contents(backup.parent) == backup_before

        try:
            health = admit_and_probe(identity)
        finally:
            assert _contents(source.parent) == source_before and _contents(backup.parent) == backup_before
        launch.assert_called_once()
        args = launch.call_args.args[0]
        db_option = args.index('--db')
        assert args[db_option - 1:db_option + 2] == ['/new', '--db', str(restored)]
    print(json.dumps({
        'identity_refusal_before_launch': True,
        'startup_logical_state_unchanged': True,
        'authenticated_health': health,
        'exact_retained_record': True,
        'source_and_backup_unchanged': True,
        'required_key_sidecars_preserved': True,
    }))


if __name__ == '__main__':
    main()
