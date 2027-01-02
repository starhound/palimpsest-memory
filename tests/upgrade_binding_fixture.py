"""Run inside the disposable installed interpreter, never the source checkout."""
import json
import os
import sys
from pathlib import Path

from palimpsest.security import AuthenticationError, CredentialRegistry

from palimpsest import cognition
from palimpsest.store import Store


def main(phase):
    os.umask(0o077)
    root = Path.home()
    if phase not in {'seed', 'verify'} and (root != Path.cwd() or not root.name.startswith('case-')):
        raise ValueError('release phases require an isolated rehearsal home')
    on_restore = phase in {'check-restore', 'revoke-restored', 'check-restored-after-switch'}
    path = root / ('restored.db' if on_restore else 'memory.db')
    if phase != 'seed' and not path.is_file():
        raise ValueError('missing rehearsal database')
    fixture = root / 'fixture.json'
    identity = root / 'seed-identity'
    if phase == 'backup':
        from palimpsest.recovery_drill import backup, restore_drill

        # The seeding process has exited. Use its ID, not one inferred from
        # the backup or supplied by the runtime being tested.
        expected = identity.read_text()
        archive, evidence = root / 'backup.db', root / 'backup.json'
        saved = backup(path, archive, evidence, expected_database_id=expected)
        try:
            restore_drill(archive, root / 'wrong.db', evidence,
                          expected_database_id='not-the-original')
        except ValueError:
            assert not (root / 'wrong.db').exists()
        else:
            raise AssertionError('accepted a different database identity')
        restored = restore_drill(archive, root / 'restored.db', evidence,
                                 expected_database_id=expected)
        assert saved['status'] == restored['status'] == 'verified'
        assert saved['snapshot'] == restored['snapshot']
        return
    store = Store(path, 'demo', 'desk')
    health = store.health()
    assert health['status'] == 'ok' and health['database_identity']
    if phase == 'seed':
        identity.write_text(health['database_identity'])
    else:
        assert health['database_identity'] == identity.read_text()
    if phase == 'check-restore':
        ident, token, refs, _, _ = json.loads(fixture.read_text())
        source = cognition.Native(store, token)
        _, records = source.snapshot([ident])
        assert [(r['id'], r['revision']) for r in records] == [
            (r['id'], r['revision']) for r in refs]
        assert records[0]['content'] == 'Synthetic continuity note.'
        return
    if phase == 'write-after-switch':
        note = store.remember('Synthetic post-switch witness.', 'user')
        store.provenance_repair(note['id'], source_ref='upgrade-witness')
        (root / 'witness').write_text(note['id'])
        return
    if phase == 'revoke-restored':
        _, token, _, credential_id, admin = json.loads(fixture.read_text())
        registry = CredentialRegistry(store)
        registry.authenticate(token)
        registry.revoke(credential_id, actor=registry.authenticate(admin))
        return
    if phase in {'check-after-switch', 'check-restored-after-switch'}:
        ident, revoked, _, _, admin = json.loads(fixture.read_text())
        registry = CredentialRegistry(store)
        try:
            registry.authenticate(revoked)
        except AuthenticationError:
            pass
        else:
            raise AssertionError('revocation was lost on restart')
        actor = registry.authenticate(admin)
        assert not [r for r in store.search('Synthetic continuity note', principal=actor)
                    if r['id'] == ident]
        assert store.inspect(ident, principal=actor)['status'] == 'deleted'
        witness = (root / 'witness').read_text()
        hits = store.search('Synthetic post-switch witness', principal=actor)
        assert [r['citation']['fact_id'] for r in hits if r['id'] == witness] == [witness]
        return
    db = cognition.sidecar(root / 'private')
    second_db = None
    try:
        db.execute('BEGIN IMMEDIATE')
        if phase == 'seed':
            ident = store.remember('Synthetic continuity note.', 'user')['id']
            store.provenance_repair(ident, source_ref='upgrade-fixture')
            registry = CredentialRegistry(store)
            reader = registry.provision('one', 'test', 'desk')
            token = reader['token']
            native = cognition.Native(store, token)
            refs = cognition.run(db, native, 'bind', {'ids': [ident]}, confirm=True, session='one')['refs']
            assert [ref['id'] for ref in refs] == [ident]
            citations = [row['citation'] for row in store.search('Synthetic continuity note', limit=5)
                         if row['id'] == ident]
            assert len(citations) == 1
            assert citations[0]['version'] == 'citation-v1'
            assert citations[0]['fact_id'] == ident
            assert citations[0]['revision_id'] == ident
            admin = CredentialRegistry(store).provision('admin', 'test', 'desk', 'admin')
            db.commit()
            fixture.write_text(json.dumps([ident, token, refs, reader['credential_id'], admin['token']]))
        elif phase == 'verify':
            ident, token, refs, credential_id, admin_token = json.loads(fixture.read_text())
            native = cognition.Native(store, token)
            assert store.inspect(ident)['content'] == 'Synthetic continuity note.'
            assert cognition.run(db, native, 'refs', {}, confirm=True, session='one')['refs'] == refs
            citations = [row['citation'] for row in store.search('Synthetic continuity note', limit=5)
                         if row['id'] == ident]
            assert len(citations) == 1
            assert citations[0]['fact_id'] == ident and citations[0]['revision_id'] == ident
            registry = CredentialRegistry(store)
            other = registry.provision('second', 'test', 'desk')
            second = cognition.Native(store, other['token'])
            second_db = cognition.sidecar(root / 'separate')
            second_db.execute('BEGIN IMMEDIATE')
            second_refs = cognition.run(second_db, second, 'bind', {'ids': [ident]}, confirm=True, session='two')['refs']
            assert [ref['id'] for ref in second_refs] == [ident]
            registry.revoke(credential_id, actor=registry.authenticate(admin_token))
            try:
                registry.authenticate(token)
            except AuthenticationError:
                pass
            else:
                raise AssertionError('revoked upgrade credential authenticated')
            assert cognition.run(db, native, 'refs', {}, confirm=True, session='one') == {'status': 'unavailable'}
            assert cognition.run(second_db, second, 'refs', {}, confirm=True, session='two')['refs'] == second_refs
            store.forget(ident)
            assert cognition.run(second_db, second, 'refs', {}, confirm=True, session='two') == {'status': 'unavailable'}
            assert not [row for row in store.search('Synthetic continuity note', limit=5)
                        if row['id'] == ident]
        else:
            raise ValueError('unknown phase')
    finally:
        if second_db is not None:
            second_db.close()
        db.close()


if __name__ == '__main__':
    main(sys.argv[1])
