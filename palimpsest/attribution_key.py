"""Durable server-keyed attribution pseudonyms, outside the SQLite payload.

Not anonymization: a key+DB reader can still guess low-entropy queries. The
operator must preserve the sidecar separately; missing keys fail closed once
v2 records exist. No legacy rows or schema are rewritten.
"""
import fcntl
import hashlib
import hmac
import json
import os
import stat


def query_commitment(store, query, principal=None):
    path = store._path + '.attribution-key'
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'r+b') as keyfile:
            fcntl.flock(keyfile, fcntl.LOCK_EX)
            info = os.fstat(keyfile.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_uid != os.geteuid()):
                raise ValueError()
            key = keyfile.read(33)
            if not key:
                with store._connection() as db:
                    if db.execute("SELECT 1 FROM attribution_events WHERE query LIKE ? LIMIT 1",
                                  ('%retrieval-attribution-v2%',)).fetchone():
                        raise ValueError()
                key = os.urandom(32)
                keyfile.write(key)
                keyfile.flush()
                os.fsync(keyfile.fileno())
                directory = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            if len(key) != 32:
                raise ValueError()
    except (OSError, ValueError):
        raise ValueError('attribution key unavailable; explicit operator reconciliation required') from None
    payload = json.dumps(['retrieval-attribution-v2', store.namespace, store.workspace,
                          [getattr(principal, k, None) for k in ('agent', 'deployment', 'workspace')],
                          query], ensure_ascii=True, separators=(',', ':')).encode()
    return 'hmac-sha256-v1:' + hmac.new(key, payload, hashlib.sha256).hexdigest()
