"""Run inside the disposable installed interpreter, never the source checkout."""
import json
import os
from pathlib import Path
import sys

from palimpsest import cognition
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store


def main(phase):
    os.umask(0o077)
    root = Path.home()
    store = Store(root / 'memory.db', 'demo', 'desk')
    fixture = root / 'fixture.json'
    db = cognition.sidecar(root / 'private')
    try:
        db.execute('BEGIN IMMEDIATE')
        if phase == 'seed':
            ident = store.remember('Synthetic continuity note.', 'user')['id']
            store.provenance_repair(ident, source_ref='upgrade-fixture')
            token = CredentialRegistry(store).provision('one', 'test', 'desk')['token']
            native = cognition.Native(store, token)
            refs = cognition.run(db, native, 'bind', {'ids': [ident]}, confirm=True, session='one')['refs']
            assert [ref['id'] for ref in refs] == [ident]
            db.commit()
            fixture.write_text(json.dumps([ident, token, refs]))
        elif phase == 'verify':
            ident, token, refs = json.loads(fixture.read_text())
            native = cognition.Native(store, token)
            assert store.inspect(ident)['content'] == 'Synthetic continuity note.'
            assert cognition.run(db, native, 'refs', {}, confirm=True, session='one')['refs'] == refs
            store.forget(ident)
            assert cognition.run(db, native, 'refs', {}, confirm=True, session='one') == {'status': 'unavailable'}
        else:
            raise ValueError('unknown phase')
    finally:
        db.close()


if __name__ == '__main__':
    main(sys.argv[1])
