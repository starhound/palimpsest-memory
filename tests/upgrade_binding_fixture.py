"""Run inside the disposable installed interpreter, never the source checkout."""
import json
import os
from pathlib import Path
import sys

from palimpsest import cognition
from palimpsest.security import AuthenticationError, CredentialRegistry
from palimpsest.store import Store


def main(phase):
    os.umask(0o077)
    root = Path.home()
    store = Store(root / 'memory.db', 'demo', 'desk')
    fixture = root / 'fixture.json'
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
