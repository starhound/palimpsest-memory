"""Backend-neutral vector storage with SQLite as the safe default.

The protocol deliberately keeps vector persistence separate from memory semantics.
SQLiteVectorStore is complete and dependency-free; remote databases can implement
VectorStore without changing Palimpsest retrieval or provenance rules.
"""
from __future__ import annotations
import ctypes, hashlib, json, math, os, sqlite3, stat, struct, sys, uuid
from contextlib import contextmanager
from pathlib import Path
from dataclasses import dataclass
from typing import Iterable, Protocol
from .vector_identity import unit_vector, validate_record

@dataclass(frozen=True)
class VectorMatch:
    key: str
    score: float
    metadata: dict

class VectorStore(Protocol):
    """Lookup-capable derived backend; optional write/erasure proofs are separate."""
    def get(self, key: str) -> tuple[list[float], dict] | None: ...
    def upsert(self, key: str, vector: Iterable[float], metadata: dict | None = None) -> None: ...
    def delete(self, key: str) -> None: ...
    def search(self, vector: Iterable[float], limit: int = 10) -> list[VectorMatch]: ...
    def close(self) -> None: ...


def _file_instance(fd):
    """Conservative Linux, boot/mount-scoped file fence, never inode alone.

    statx birth time distinguishes inode reuse; the boot and mount IDs prevent
    treating device/inode numbers as globally durable. Unsupported filesystems
    or platforms return unknown. This is not a hostile-OS/snapshot-clone lease.
    """
    try:
        if sys.platform != 'linux' or not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        statx = ctypes.CDLL(None, use_errno=True).statx
        statx.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                          ctypes.c_uint, ctypes.c_void_p]
        statx.restype = ctypes.c_int
        # Linux UAPI struct statx is 256 bytes. Only fixed, published offsets
        # are decoded; no native struct stat layout assumptions are involved.
        buf = ctypes.create_string_buffer(256)
        required = 0x100 | 0x800 | 0x4000  # INO, BTIME, MNT_ID_UNIQUE (no reuse this boot)
        if statx(fd, b'', 0x1000, required, buf) != 0:  # AT_EMPTY_PATH
            return None
        if struct.unpack_from('=I', buf, 0)[0] & required != required:
            return None
        inode = struct.unpack_from('=Q', buf, 32)[0]
        birth = struct.unpack_from('=qI', buf, 80)
        device = struct.unpack_from('=II', buf, 136)
        mount = struct.unpack_from('=Q', buf, 144)[0]
        boot = str(uuid.UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip()))
        if not inode or not mount or birth == (0, 0):
            return None
        return (boot, mount, device, inode, birth)
    except (OSError, AttributeError, ValueError, TypeError, struct.error):
        return None


class SQLiteVectorStore:
    """Rebuildable cosine index stored on a local SQLite database."""
    backend = "sqlite3"
    def __init__(self, path: str, *, table: str = "palimpsest_vectors", read_only=False, existing_only=False):
        if not table.replace("_", "").isalnum(): raise ValueError("invalid table name")
        self._retention_fd = None
        self._retention_instance = None
        self._retention_path = None
        # Pin the file before opening SQLite and fence the pathname after open.
        # Keeping the descriptor open also prevents reuse of its live inode.
        if str(path) != ':memory:':
            self._retention_path = Path(path).resolve()
            try:
                self._retention_fd = os.open(self._retention_path,
                    os.O_RDONLY if read_only else (os.O_RDWR if existing_only else os.O_RDWR | os.O_CREAT), 0o600)
                self._retention_instance = _file_instance(self._retention_fd)
            except OSError:
                pass  # SQLite supplies the ordinary admission error, if any.
        target = (Path(path).resolve().as_uri() + ('?mode=ro' if read_only else '?mode=rw')) if (read_only or existing_only) else path
        try:
            self.db = sqlite3.connect(target, uri=read_only or existing_only)
            self.table = table
            self._atomic = False
            if not read_only and not existing_only:
                self.db.execute(f"CREATE TABLE IF NOT EXISTS {table} (key TEXT PRIMARY KEY, vector TEXT NOT NULL, metadata TEXT NOT NULL)")
                self.db.execute('CREATE TABLE IF NOT EXISTS palimpsest_vector_identity (table_name TEXT PRIMARY KEY, storage_uuid TEXT NOT NULL UNIQUE)')
                self.db.execute('INSERT OR IGNORE INTO palimpsest_vector_identity VALUES(?,?)',
                                (table, str(uuid.uuid4())))
                self.db.commit()
            else:
                self.db.execute(f"SELECT key,vector,metadata FROM {table} LIMIT 0")
        except BaseException:
            if hasattr(self, 'db'):
                self.db.close()
            self._close_retention_fd()
            raise

    def _close_retention_fd(self):
        if self._retention_fd is not None:
            os.close(self._retention_fd)
            self._retention_fd = None

    def _instance_matches(self):
        if self._retention_instance is None or self._retention_fd is None:
            return False
        fd = None
        try:
            fd = os.open(self._retention_path, os.O_RDONLY)
            return (_file_instance(fd) == self._retention_instance
                    == _file_instance(self._retention_fd))
        except OSError:
            return False
        finally:
            if fd is not None:
                os.close(fd)

    def retention_identity(self):
        """Opaque table/location/instance binding; uncertain files stay unknown."""
        try:
            if not self._instance_matches():
                return None
            row = self.db.execute('SELECT storage_uuid FROM palimpsest_vector_identity WHERE table_name=?',
                                  (self.table,)).fetchone()
            value = str(uuid.UUID(row[0])) if row else None
            path = next(r[2] for r in self.db.execute('PRAGMA database_list') if r[1] == 'main')
            if not path:
                return None  # Anonymous storage cannot be reopened for retry.
            if Path(path).resolve() != self._retention_path or not self._instance_matches():
                return None
            location = hashlib.sha256(json.dumps(
                [str(self._retention_path), self._retention_instance],
                separators=(',', ':')).encode()).hexdigest()
        except (sqlite3.Error, ValueError, TypeError, AttributeError, OSError, StopIteration):
            return None
        return 'sqlite3-instance-v2:' + value + ':' + location if value else None

    def retention_delete(self, key, target_id):
        """Commit a standalone delete before the source may acknowledge it.

        Never commit or join a caller-owned transaction. Reentrant delete hooks
        must also leave a committed delete and the very same file instance.
        """
        if self._atomic or self.db.in_transaction:
            raise RuntimeError('vector_backend_transaction_active')
        if not target_id or self.retention_identity() != target_id:
            raise RuntimeError('vector_backend_identity_mismatch')
        self.delete(key)
        return (not self._atomic and not self.db.in_transaction
                and self.get(key) is None
                and self.retention_identity() == target_id)

    @contextmanager
    def transaction(self):
        """Local atomic batch; deliberately not part of the remote protocol."""
        if self._atomic or self.db.in_transaction:
            raise RuntimeError('vector transaction already active')
        self.db.execute('BEGIN IMMEDIATE')
        self._atomic = True
        try:
            yield self
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self._atomic = False
    @staticmethod
    def _key(key):
        if (not isinstance(key, str) or not key or len(key) > 512
                or any(ord(c) < 32 or ord(c) == 127 for c in key)):
            raise ValueError("invalid SQLite vector key")
        return key
    def upsert(self, key, vector, metadata=None):
        key = self._key(key)
        values = validate_record(vector, {} if metadata is None else metadata)
        normalized = [round(x, 8) for x in values]
        self.db.execute(f"INSERT INTO {self.table}(key,vector,metadata) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET vector=excluded.vector, metadata=excluded.metadata", (key, json.dumps(normalized), json.dumps(metadata or {}, sort_keys=True)))
        if not self._atomic:
            self.db.commit()
    def get(self, key):
        """Return a stored normalized vector and metadata, or None."""
        key = self._key(key)
        row = self.db.execute(
            f"SELECT vector,metadata FROM {self.table} WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            return None
        return self._decode(row[0], row[1])
    @staticmethod
    def _decode(raw, meta):
        try:
            vector, metadata = json.loads(raw), json.loads(meta)
            validate_record(vector, metadata)
            if 'generation_policy' in metadata and not math.isclose(math.hypot(*vector), 1., rel_tol=1e-6, abs_tol=1e-6):
                raise ValueError
            return vector, metadata
        except (TypeError, ValueError, OverflowError):
            raise ValueError("invalid SQLite vector record") from None
    def delete(self, key):
        key = self._key(key)
        self.db.execute(f"DELETE FROM {self.table} WHERE key=?", (key,))
        if not self._atomic:
            self.db.commit()
    def search(self, vector, limit=10):
        if type(limit) is not int or limit > 1000:
            raise ValueError("limit must be an integer at most 1000")
        q=unit_vector(vector)
        if limit < 1: return []
        out=[]
        for key, raw, meta in self.db.execute(f"SELECT key,vector,metadata FROM {self.table}"):
            try:
                vector, metadata = self._decode(raw, meta)
                row = validate_record(vector, metadata)
                if len(row) != len(q): continue
                score=sum(a*b for a,b in zip(q,row))
                out.append(VectorMatch(key, round(score,8), metadata))
            except (TypeError, ValueError, OverflowError):
                continue
        return sorted(out, key=lambda x:(-x.score,x.key))[:limit]
    def close(self):
        try:
            self.db.close()
        finally:
            self._close_retention_fd()

def available_backends() -> tuple[str, ...]:
    """Names supported by the adapter boundary, with SQLite always available."""
    return ("sqlite3", "pgvector", "qdrant", "weaviate", "milvus", "chroma", "lancedb", "pinecone", "opensearch", "elasticsearch", "redis_vector", "mongo_atlas_vector")
