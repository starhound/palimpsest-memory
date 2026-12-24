# Durable keyed raw-content binding, separate from the SQLite disclosure surface.
import fcntl
import hashlib
import hmac
import os
import stat


def content_commitment(store, content, sensitive):
    if not sensitive:
        return hashlib.sha256(content.encode()).hexdigest()
    # No process-only key: exact receipt replay must survive Store reconstruction.
    # DB-only backups are insufficient: preserve this sidecar separately, or fail
    # closed. A database+sidecar reader can still guess low-entropy inputs.
    path = store._path + ".capture-key"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+b") as keyfile:
            fcntl.flock(keyfile, fcntl.LOCK_EX)
            info = os.fstat(keyfile.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise ValueError()
            key = keyfile.read(33)
            if not key:
                with store._connection() as db:
                    if db.execute("SELECT 1 FROM source_turns WHERE content_hash LIKE ? LIMIT 1", ("hmac-sha256-v1:%",)).fetchone():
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
        raise ValueError("capture commitment key unavailable; explicit operator reconciliation required") from None
    return "hmac-sha256-v1:" + hmac.new(key, b"palimpsest-capture-v1\0" + content.encode(), hashlib.sha256).hexdigest()
