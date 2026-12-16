"""Disposable Linux CLI qualification; run as root only inside the documented sandbox."""
import http.client
import json
import os
from pathlib import Path
import re
import select
import shutil
import ssl
import subprocess
import sys
import tempfile

from tests.test_protected_review_dashboard_authority import _count, _propose
from tests.test_protected_review_dashboard_browser import search

AGENT, REVIEWER = 60001, 60002
NAMESPACE, WORKSPACE = 'dashboard/isolated', 'review-project'


def service_for(private):
    from palimpsest.service import Service
    from palimpsest.store import Store

    return Service(Store(private / 'authority.sqlite3', NAMESPACE, WORKSPACE),
                   require_principal=True, protected_review=True)


def seed(private):
    os.umask(0o077)
    service = service_for(private)
    registry = service.security
    reviewer = registry.provision_protected('human-reviewer', 'synthetic', WORKSPACE, 'proposal_review')
    agent = registry.provision_protected('proposer', 'synthetic', WORKSPACE, 'proposal_submit')
    reader = registry.provision('reader', 'synthetic', WORKSPACE, role='agent')
    (private / 'reviewer-credentials.json').write_text(json.dumps([reviewer['token']]))
    (private / 'fixture-agent.json').write_text(json.dumps({'proposer': agent, 'reader': reader}))
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                    '-keyout', str(private / 'tls.key'), '-out', str(private / 'tls.crt')],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Only the proposer grant is passed to the root supervisor over a private pipe.
    print(agent['token'], flush=True)


def agent_probe(private, origin, id_):
    assert os.geteuid() == AGENT
    for name, mode in (('reviewer-credentials.json', os.O_RDONLY), ('review-signin-codes.json', os.O_RDONLY),
                       ('tls.key', os.O_RDONLY), ('authority.sqlite3', os.O_RDWR),
                       ('authority.sqlite3-wal', os.O_RDWR), ('authority.sqlite3-shm', os.O_RDWR)):
        try:
            os.close(os.open(private / name, mode))
        except PermissionError:
            pass
        else:
            raise AssertionError('agent unexpectedly reached reviewer private path')
    try:
        list(private.iterdir())
    except PermissionError:
        pass
    else:
        raise AssertionError('agent listed reviewer private directory')
    token = (Path.home() / 'agent-token').read_text()
    ctx = ssl.create_default_context(cafile=str(Path.home() / 'trust.crt'))
    port = int(origin.rsplit(':', 1)[1].rstrip('/'))
    for path in (f'/review/{id_}', '/review/cbaaf554-e840-4a29-9493-d11f10b3e14e'):
        conn = http.client.HTTPSConnection('127.0.0.1', port, timeout=8, context=ctx)
        try:
            conn.request('POST', path + '/decision', '{"decision":"approve","review_token":"AAAAAAAAAAAAAAAA"}',
                         {'Authorization': 'Bearer ' + token, 'Origin': origin.rstrip('/'),
                          'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json',
                          'Idempotency-Key': 'CCCCCCCCCCCCCCCC'})
            res = conn.getresponse()
            assert (res.status, res.read()) == (401, b'{"error": "unauthenticated"}')
        finally:
            conn.close()
    print('agent UID: credential, sign-in code, TLS key, SQLite/WAL/SHM and directory denied; HTTP existing/missing denied identically')


def proposal(private):
    service = service_for(private)
    records = json.loads((private / 'fixture-agent.json').read_text())
    f = {'service': service, 'records': records, 'namespace': NAMESPACE, 'workspace': WORKSPACE}
    text = 'The turquoise compass is approved on the isolated launcher.'
    id_ = _propose(f, text)[0]['id']
    assert search(f, 'turquoise compass') == []
    print(id_, flush=True)


def browser(private, origin, id_):
    from playwright.sync_api import sync_playwright, expect

    assert os.geteuid() == REVIEWER
    code = json.loads((private / 'review-signin-codes.json').read_text())[0]
    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path='/usr/bin/google-chrome-stable')
        context = b.new_context(ignore_https_errors=True, viewport={'width': 1366, 'height': 900})
        notes = []
        context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
        page = context.new_page()
        page.on('pageerror', lambda err: notes.append(str(err)))
        page.goto(origin)
        page.get_by_label('Review code').fill(code)
        page.get_by_label('Review code').press('Enter')
        expect(page.get_by_label('Proposal ID')).to_be_focused()
        page.get_by_label('Proposal ID').fill(id_)
        page.get_by_label('Proposal ID').press('Enter')
        expect(page.get_by_role('button', name='Approve', exact=True)).to_be_enabled()
        page.get_by_role('button', name='Approve', exact=True).click()
        expect(page.locator('#status')).to_contain_text('Decision recorded: approved')
        assert not notes
        context.close()
        b.close()
    f = {'service': service_for(private), 'records': json.loads((private / 'fixture-agent.json').read_text()),
         'workspace': WORKSPACE}
    assert [hit['content'] for hit in search(f, 'turquoise compass')] == [
        'The turquoise compass is approved on the isolated launcher.']
    assert tuple(_count(private / 'authority.sqlite3', table) for table in (
        'memories', 'promotion_events', 'candidate_review_events')) == (1, 1, 1)
    print('reviewer UID: real TLS CLI, Chromium approval and authorized search; one event, one promotion, one memory')


def run():
    assert os.geteuid() == 0 and Path('/app').resolve() == Path.cwd() and os.environ.get('PALIMPSEST_DISPOSABLE_NAMESPACE') == '1'
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        parent = Path(tmp)
        parent.chmod(0o711)
        private, agent = parent / 'reviewer', parent / 'agent'
        for directory, uid in ((private, REVIEWER), (agent, AGENT)):
            directory.mkdir(mode=0o700)
            os.chown(directory, uid, uid)

        def role(uid, *args):
            home = private if uid == REVIEWER else agent
            return ['/usr/bin/setpriv', f'--reuid={uid}', f'--regid={uid}', '--clear-groups', '--no-new-privs',
                    '/usr/bin/env', '-i', 'PATH=/usr/bin:/bin', f'HOME={home}', f'TMPDIR={home}',
                    'PYTHONPATH=/pw:/app', 'PYTHONDONTWRITEBYTECODE=1', sys.executable, '-m', *map(str, args)]

        module = 'tests.protected_review_dashboard_isolated'
        token = subprocess.check_output(role(REVIEWER, module, 'seed', private), text=True, timeout=20).strip()
        agent_token = agent / 'agent-token'
        agent_token.write_text(token)
        agent_token.chmod(0o600)
        os.chown(agent_token, AGENT, AGENT)
        shutil.copyfile(private / 'tls.crt', agent / 'trust.crt')
        cli = ('adapters.protected_review_dashboard', '--agent-uid', AGENT,
               '--private-dir', private, '--port', '0', '--namespace', NAMESPACE,
               '--workspace', WORKSPACE, '--project', 'isolation-qa', '--authority-id', 'synthetic-sqlite')
        shared = subprocess.run(role(AGENT, *cli), capture_output=True, text=True, timeout=8)
        assert shared.returncode == 1 and shared.stdout == '' and 'refused to start' in shared.stderr
        assert not (private / 'review-signin-codes.json').exists()
        parent.chmod(0o777)
        try:
            untrusted = subprocess.Popen(role(REVIEWER, *cli), text=True,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert untrusted.stdout is not None
            try:
                assert select.select([untrusted.stdout], [], [], 8)[0]
                assert untrusted.stdout.readline() == '', 'CLI admitted an agent-writable ancestor'
                _, err = untrusted.communicate(timeout=8)
                assert untrusted.returncode == 1 and 'refused to start' in err
            finally:
                if untrusted.poll() is None:
                    untrusted.kill()
                    untrusted.communicate(timeout=8)
        finally:
            parent.chmod(0o711)
        assert not (private / 'review-signin-codes.json').exists()
        id_ = subprocess.check_output(role(REVIEWER, module, 'proposal', private), text=True, timeout=15).strip()
        process = subprocess.Popen(role(REVIEWER, *cli), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            assert process.stdout is not None
            assert select.select([process.stdout], [], [], 12)[0], 'review CLI readiness timeout'
            origin = process.stdout.readline().strip()
            assert re.fullmatch(r'https://127\.0\.0\.1:[1-9][0-9]{0,4}/review/', origin), 'review CLI did not report a loopback origin'
            subprocess.run(role(AGENT, module, 'agent', private, origin.removesuffix('/review/') + '/', id_),
                           check=True, timeout=15)
            subprocess.run(role(REVIEWER, module, 'browser', private, origin, id_), check=True, timeout=40)
        finally:
            process.terminate()
            try:
                stdout, stderr = process.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate(timeout=8)
            assert process.poll() is not None
            assert stdout == '' and stderr == '', 'unexpected CLI logging (not emitted)'
    assert not parent.exists()
    print('same-UID and writable-ancestor CLI launches refused before code issuance; isolated CLI logs empty; listener reaped and fixture data removed')


if __name__ == '__main__':
    mode, *args = sys.argv[1:]
    if mode == 'run':
        run()
    else:
        {'seed': seed, 'agent': agent_probe, 'proposal': proposal, 'browser': browser}[mode](Path(args[0]), *args[1:])
