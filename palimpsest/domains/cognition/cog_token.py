"""Opt-in contextual token late interaction (ColBERT-style MaxSim) for Palimpsest.

This module is a derived, disposable index over records that the integration
layer has *already authorized*.  It never reads another store, never commits,
never calls ``executescript`` and never executes recalled text: record content
is only ever tokenized and embedded.

Public surface: :func:`dispatch` plus the small encoder registry
(:func:`register_encoder`, :func:`get_encoder`).  See ``docs/cog_token.md``.

Design summary
--------------
* One encoder call embeds a *batch of whole texts*; every real (non padding,
  non special) token keeps its own contextual vector.  No pooling, no
  per-word calls.
* Vectors are L2 normalized, stored int8 (per-vector scale) in one blob per
  document, and scored with masked normalized MaxSim:
  ``score(q, d) = mean_i max_j cos(q_i, d_j)``.
* Every row carries (namespace, workspace, principal) and a model
  fingerprint; every derived reference is ``{"id", "revision"}`` and is
  rechecked against the live records supplied in ``payload["records"]``.
* The index is bounded per scope (documents, bytes, tokens per document).
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import os
import re
import stat
import struct
import sys
import threading
import time
from array import array
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = 1
PIPELINE_TAG = "ct1-l2-int8sym"

OPERATIONS = (
    "status",
    "index",
    "search",
    "search_bounded",
    "verify",
    "cleanup",
    "remove",
)

TABLE_META = "cog_token_meta"
TABLE_DOC = "cog_token_doc"
TABLE_VEC = "cog_token_vec"
TABLE_TERM = "cog_token_term"
TABLE_SEM = "cog_token_sem"  # one compact centered summary per document, keyed by partition cell
TABLE_SEMMETA = "cog_token_semmeta"  # per-scope partition model (mean + centroids)
# Opt-in nonlexical discovery constants (frozen before the evaluation reuse).
SEM_NPROBE = 3  # partition cells probed per query
SEM_MAX_ROWS = 192  # hard cap on summary rows read per query
SEM_SLOTS = 5  # of the <=10 candidates, at most this many come from semantic discovery
SEM_MIN_COS = 0.0  # a summary must have positive cosine to the centered query to take a slot
SEM_MAX_CELLS = 64
SEM_KMEANS_ITERS = 12
SEM_RETRAIN_FACTOR = 2  # retrain partitions once the corpus doubles
# Optional calibrated rejection (development data only; benchmarks/semantic_dev_calibrate.py):
# return results iff top1 MaxSim + SEM_ABSTAIN_W * top1 centered-summary cosine > SEM_ABSTAIN_TAU.
SEM_ABSTAIN_W = 4.0
SEM_ABSTAIN_TAU = 2.5134

# Defaults and hard ceilings.  Payload values may only tighten up to HARD_*.
DEFAULT_MAX_DOCS = 2000
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_TOKENS_PER_DOC = 128
HARD_MAX_DOCS = 20000
HARD_MAX_BYTES = 256 * 1024 * 1024
HARD_MAX_TOKENS_PER_DOC = 256
MAX_RECORDS_PER_CALL = 2000
MAX_CONTENT_CHARS = 20000
MAX_ID_CHARS = 256
MAX_SCOPE_PART_CHARS = 256
MAX_QUERY_CHARS = 2000
MAX_QUERY_TOKENS = 64
MAX_K = 50
BOUNDED_MAX_CANDIDATES = 10  # candidates selected by the inverted index
BOUNDED_MAX_RETURNS = 5
DEFAULT_K = 5
MAX_REPORT_ITEMS = 50
MAX_TOKEN_TEXT = 48
ENCODE_BATCH = 16
_IN_CHUNK = 400


class CogTokenError(Exception):
    """Validation or policy failure; surfaced as ``{"ok": False, ...}``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class EncoderUnavailable(Exception):
    """The configured encoder cannot be loaded (missing deps/weights)."""


# --------------------------------------------------------------------------
# Encoders
# --------------------------------------------------------------------------


@dataclass
class TokenEncoding:
    """Per-token output for one text, *including* padding/special positions.

    ``attention[i] == 0`` marks padding, ``special[i] == 1`` marks special
    tokens ([CLS]/[SEP]/...).  Both are masked by the library, not trusted to
    the encoder to drop.
    """

    tokens: list
    vectors: list
    attention: list
    special: list


class Encoder:
    """Contract for contextual token encoders."""

    name = "abstract"
    fingerprint = "abstract"
    dim = 0
    max_tokens = 0

    def encode(self, texts):  # pragma: no cover - interface
        raise NotImplementedError


_WORD = re.compile(r"\w+", re.UNICODE)


def _hash_vec(token: str, dim: int) -> list:
    out: list = []
    counter = 0
    while len(out) < dim:
        digest = hashlib.sha256(f"{counter}:{token}".encode()).digest()
        out.extend((b - 127.5) / 127.5 for b in digest)
        counter += 1
    return out[:dim]


class HashContextEncoder(Encoder):
    """Deterministic offline stand-in encoder (no model, no deps).

    Each token vector is its own hashed embedding plus half the mean of its
    +/-1 neighbours, so the same word gets different vectors in different
    contexts.  It exists for offline unit tests and dependency-free smoke
    runs.  It is lexical, NOT semantic: make no quality claims with it.  It
    pads each batch to the longest text with *non-zero garbage* padding
    vectors so that tests prove the masking works.
    """

    name = "hash-context-v1"
    dim = 32
    max_tokens = 256

    def __init__(self):
        self.fingerprint = f"hash-context-v1|dim={self.dim}"
        self.calls = 0

    def encode(self, texts):
        self.calls += 1
        seqs = []
        for text in texts:
            words = [w.lower() for w in _WORD.findall(text)][: self.max_tokens - 2]
            seqs.append(["[CLS]", *words, "[SEP]"])
        width = max((len(s) for s in seqs), default=0)
        out = []
        for toks in seqs:
            base = [_hash_vec(t, self.dim) for t in toks]
            vecs = []
            for i, b in enumerate(base):
                neigh = [base[j] for j in (i - 1, i + 1) if 0 <= j < len(base)]
                vec = [
                    x + 0.5 * sum(n[k] for n in neigh) / max(len(neigh), 1)
                    for k, x in enumerate(b)
                ]
                vecs.append(vec)
            pad = width - len(toks)
            tokens = toks + ["[PAD]"] * pad
            vecs += [_hash_vec("[PAD]", self.dim) for _ in range(pad)]
            attention = [1] * len(toks) + [0] * pad
            special = [1] + [0] * (len(toks) - 2) + [1] + [0] * pad
            out.append(TokenEncoding(tokens, vecs, attention, special))
        return out


# Pinned public, non-executable weights (ONNX protobuf + tokenizer JSON).
MINILM_REPO = "sentence-transformers/all-MiniLM-L6-v2"
MINILM_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
MINILM_MODEL_SHA256 = "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452"
MINILM_TOKENIZER_SHA256 = (
    "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037"
)

_DEPS_ADDED = False


def _ensure_deps_path() -> None:
    """Append operator-configured site-packages (env only, never payload)."""
    global _DEPS_ADDED
    if _DEPS_ADDED:
        return
    _DEPS_ADDED = True
    deps = os.environ.get("COG_TOKEN_DEPS")
    if deps and os.path.isdir(deps) and deps not in sys.path:
        sys.path.append(deps)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class OnnxMiniLMEncoder(Encoder):
    """all-MiniLM-L6-v2 contextual token states via onnxruntime.

    Needs ``numpy``, ``onnxruntime`` and ``tokenizers`` (isolated install,
    pointed at by ``COG_TOKEN_DEPS``) plus ``model.onnx``/``tokenizer.json`` in
    ``COG_TOKEN_MODEL_DIR``.  Both files are verified against pinned SHA-256
    values before use.  One ``session.run`` embeds a whole padded batch and
    returns the last hidden state of every token (no pooling).
    """

    name = "onnx-minilm-l6-v2"
    dim = 384
    max_tokens = 128

    _local = threading.local()

    def __init__(self, model_dir: str | None = None, *, reuse_session: bool = False):
        _ensure_deps_path()
        model_dir = (
            model_dir or os.environ.get("COG_TOKEN_MODEL_DIR") or default_model_dir()
        )
        model_path = os.path.join(model_dir, "model.onnx")
        tok_path = os.path.join(model_dir, "tokenizer.json")
        for p in (model_path, tok_path):
            if not os.path.isfile(p):
                raise EncoderUnavailable(
                    f"model not installed: missing {os.path.basename(p)}"
                )
        try:
            import numpy  # noqa: F401
            import onnxruntime
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise EncoderUnavailable(f"optional dependency missing: {exc.name}") from exc
        if _sha256_file(model_path) != MINILM_MODEL_SHA256:
            raise EncoderUnavailable("model.onnx sha256 does not match pinned value")
        if _sha256_file(tok_path) != MINILM_TOKENIZER_SHA256:
            raise EncoderUnavailable("tokenizer.json sha256 does not match pin")
        self._np = numpy
        self._tok = Tokenizer.from_file(tok_path)
        self._tok.enable_truncation(max_length=self.max_tokens)
        self._tok.enable_padding(pad_id=0, pad_token="[PAD]")
        opts = onnxruntime.SessionOptions()
        opts.intra_op_num_threads = int(os.environ.get("COG_TOKEN_THREADS", "4"))
        # Only fused retrieval opts in. Share the CPU session, never the tokenizer,
        # input texts, vectors or call counters. Both pins were checked above.
        key = (os.getpid(), os.path.realpath(model_path), MINILM_MODEL_SHA256,
               MINILM_TOKENIZER_SHA256, opts.intra_op_num_threads, onnxruntime.InferenceSession)
        cached = getattr(self._local, "session", None) if reuse_session else None
        if cached is not None and cached[0] == key:
            self._sess = cached[1]
        else:
            self._sess = onnxruntime.InferenceSession(
                model_path, opts, providers=["CPUExecutionProvider"]
            )
            if reuse_session:
                self._local.session = (key, self._sess)
        self._inputs = {i.name for i in self._sess.get_inputs()}
        self.fingerprint = (
            f"{self.name}|rev={MINILM_REVISION[:12]}|model={MINILM_MODEL_SHA256[:16]}"
            f"|tok={MINILM_TOKENIZER_SHA256[:16]}|dim={self.dim}|max={self.max_tokens}"
            f"|ort={onnxruntime.__version__}"
        )
        self.calls = 0

    def encode(self, texts):
        np = self._np
        self.calls += 1
        encs = self._tok.encode_batch(list(texts))
        ids = np.array([e.ids for e in encs], dtype=np.int64)
        att = np.array([e.attention_mask for e in encs], dtype=np.int64)
        feeds = {"input_ids": ids, "attention_mask": att}
        if "token_type_ids" in self._inputs:
            feeds["token_type_ids"] = np.zeros_like(ids)
        hidden = self._sess.run(None, feeds)[0]
        out = []
        for row, e in enumerate(encs):
            out.append(
                TokenEncoding(
                    list(e.tokens),
                    hidden[row],  # (seq, dim) ndarray; masked by the library
                    list(e.attention_mask),
                    list(e.special_tokens_mask),
                )
            )
        return out


_ENCODERS: dict = {}
_FACTORIES: dict = {
    HashContextEncoder.name: HashContextEncoder,
    OnnxMiniLMEncoder.name: OnnxMiniLMEncoder,
}


def register_encoder(name: str, encoder_or_factory) -> None:
    """Register an :class:`Encoder` instance or zero-arg factory by name."""
    if not isinstance(name, str) or not name:
        raise ValueError("encoder name must be a nonempty string")
    if isinstance(encoder_or_factory, Encoder):
        _ENCODERS[name] = encoder_or_factory
    else:
        _FACTORIES[name] = encoder_or_factory
        _ENCODERS.pop(name, None)


def get_encoder(name: str | None = None) -> Encoder:
    name = name or os.environ.get("COG_TOKEN_ENCODER") or HashContextEncoder.name
    if name in _ENCODERS:
        return _ENCODERS[name]
    factory = _FACTORIES.get(name)
    if factory is None:
        raise CogTokenError("unknown_encoder", "encoder is not registered")
    try:
        enc = factory()
    except EncoderUnavailable as exc:
        raise CogTokenError("encoder_unavailable", str(exc)) from exc
    _ENCODERS[name] = enc
    return enc


# --------------------------------------------------------------------------
# Numerics
# --------------------------------------------------------------------------

USE_NUMPY = True
_NP: Any = False  # False = not tried


def _numpy():
    global _NP
    if not USE_NUMPY:
        return None
    if _NP is False:
        _ensure_deps_path()
        try:
            import numpy

            _NP = numpy
        except ImportError:
            _NP = None
    return _NP


def _normalize_tokens(enc: TokenEncoding, max_tokens: int, dim: int):
    """Mask padding/special positions, L2-normalize, cap length.

    Returns (tokens, vectors, dropped_zero).  Raises CogTokenError on a
    malformed encoder output (wrong dim, non finite).
    """
    n = len(enc.tokens)
    if not (len(enc.vectors) == len(enc.attention) == len(enc.special) == n):
        raise CogTokenError("encoder_failed", "encoder output length mismatch")
    toks: list = []
    vecs: list = []
    dropped = 0
    for i in range(n):
        if not enc.attention[i] or enc.special[i]:
            continue
        v = [float(x) for x in enc.vectors[i]]
        if len(v) != dim:
            raise CogTokenError("encoder_failed", "encoder vector dim mismatch")
        norm = math.sqrt(sum(x * x for x in v))
        if not math.isfinite(norm):
            raise CogTokenError("encoder_failed", "non-finite encoder output")
        if norm < 1e-12:
            dropped += 1
            continue
        if len(vecs) >= max_tokens:
            break
        vecs.append([x / norm for x in v])
        toks.append(str(enc.tokens[i])[:MAX_TOKEN_TEXT])
    return toks, vecs, dropped


def _pack(vecs: list, dim: int) -> bytes:
    """int8 symmetric per-vector quantization: n*dim int8 then n float32 scales."""
    q = array("b")
    scales = []
    for v in vecs:
        peak = max(abs(x) for x in v) or 1.0
        scale = peak / 127.0
        q.extend(int(round(x / scale)) for x in v)
        scales.append(scale)
    return q.tobytes() + struct.pack(f"<{len(scales)}f", *scales)


def _unpack(blob: bytes, n: int, dim: int):
    """Return dequantized, re-normalized rows (numpy array or list of lists)."""
    body = n * dim
    if len(blob) != body + 4 * n:
        raise CogTokenError("corrupt_index", "vector blob has unexpected size")
    scales = struct.unpack(f"<{n}f", blob[body:])
    np = _numpy()
    if np is not None:
        q = np.frombuffer(blob, dtype=np.int8, count=body).reshape(n, dim)
        m = q.astype(np.float32) * np.asarray(scales, dtype=np.float32)[:, None]
        norms = np.linalg.norm(m, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return m / norms
    q = array("b")
    q.frombytes(blob[:body])
    rows = []
    for i in range(n):
        row = [x * scales[i] for x in q[i * dim : (i + 1) * dim]]
        norm = math.sqrt(sum(x * x for x in row)) or 1.0
        rows.append([x / norm for x in row])
    return rows


def maxsim(query_vecs, doc_rows, explain: bool = False):
    """Masked normalized MaxSim: mean over query tokens of max cosine.

    ``query_vecs`` are L2-normalized float rows; ``doc_rows`` come from
    :func:`_unpack`.  Returns ``(score, argmax_per_query_token, sims)``.
    """
    np = _numpy()
    if np is not None and not isinstance(doc_rows, list):
        q = np.asarray(query_vecs, dtype=np.float32)
        sim = q @ doc_rows.T
        best = sim.max(axis=1)
        score = float(best.mean())
        arg = sim.argmax(axis=1).tolist() if explain else None
        return score, arg, best.tolist() if explain else None
    best_vals = []
    args = []
    for qv in query_vecs:
        top = -2.0
        top_j = 0
        for j, dv in enumerate(doc_rows):
            s = sum(a * b for a, b in zip(qv, dv, strict=False))
            if s > top:
                top, top_j = s, j
        best_vals.append(top)
        args.append(top_j)
    score = sum(best_vals) / len(best_vals)
    return score, (args if explain else None), (best_vals if explain else None)


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------


def _bad(code: str, msg: str):
    raise CogTokenError(code, msg)


def _check_str(value, name: str, max_len: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _bad("invalid_argument", f"{name} must be a string")
    if not allow_empty and not value.strip():
        _bad("invalid_argument", f"{name} must be nonempty")
    if len(value) > max_len:
        _bad("invalid_argument", f"{name} exceeds {max_len} characters")
    if "\x00" in value:
        _bad("invalid_argument", f"{name} contains NUL")
    return value


def _check_int(value, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _bad("invalid_argument", f"{name} must be an integer")
    if not lo <= value <= hi:
        _bad("invalid_argument", f"{name} must be between {lo} and {hi}")
    return value


def _check_scope(scope) -> tuple:
    if not isinstance(scope, (tuple, list)) or len(scope) != 3:
        _bad("invalid_scope", "scope must be (namespace, workspace, principal)")
    parts = []
    for label, part in zip(("namespace", "workspace", "principal"), scope, strict=False):
        if not isinstance(part, str) or not part.strip():
            _bad("invalid_scope", f"scope {label} must be a nonempty string")
        if len(part) > MAX_SCOPE_PART_CHARS or "\x00" in part:
            _bad("invalid_scope", f"scope {label} is too long or contains NUL")
        parts.append(part)
    return tuple(parts)


def _check_ref(ref, name: str = "ref") -> tuple:
    if not isinstance(ref, dict) or set(ref) != {"id", "revision"}:
        _bad("invalid_ref", f"{name} must be exactly {{id, revision}}")
    return (
        _check_str(ref["id"], f"{name}.id", MAX_ID_CHARS),
        _check_str(ref["revision"], f"{name}.revision", MAX_ID_CHARS),
    )


def _content_sha(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _check_records(payload: dict, require_content: bool = True) -> dict:
    """Validate payload['records'] -> ordered {id: (revision, content, sha)}."""
    if "records" not in payload:
        _bad("invalid_argument", "payload.records is required")
    recs = payload["records"]
    if not isinstance(recs, list):
        _bad("invalid_argument", "payload.records must be a list")
    if len(recs) > MAX_RECORDS_PER_CALL:
        _bad("limit_exceeded", f"at most {MAX_RECORDS_PER_CALL} records per call")
    live: dict = {}
    for i, rec in enumerate(recs):
        if not isinstance(rec, dict):
            _bad("invalid_record", f"records[{i}] must be an object")
        extra = set(rec) - {"id", "revision", "content", "metadata"}
        if extra:
            _bad("invalid_record", f"records[{i}] has unknown keys")
        rid = _check_str(rec.get("id"), f"records[{i}].id", MAX_ID_CHARS)
        rev = _check_str(rec.get("revision"), f"records[{i}].revision", MAX_ID_CHARS)
        content = _check_str(
            rec.get("content"), f"records[{i}].content", MAX_CONTENT_CHARS, True
        )
        if "metadata" in rec and not isinstance(rec["metadata"], dict):
            _bad("invalid_record", f"records[{i}].metadata must be an object")
        if rid in live:
            _bad("invalid_record", "duplicate record id")
        live[rid] = (rev, content, _content_sha(content))
    return live


def _quota(payload: dict) -> tuple:
    docs = payload.get("max_docs", DEFAULT_MAX_DOCS)
    nbytes = payload.get("max_bytes", DEFAULT_MAX_BYTES)
    toks = payload.get("max_tokens_per_doc", DEFAULT_MAX_TOKENS_PER_DOC)
    return (
        _check_int(docs, "max_docs", 1, HARD_MAX_DOCS),
        _check_int(nbytes, "max_bytes", 1024, HARD_MAX_BYTES),
        _check_int(toks, "max_tokens_per_doc", 1, HARD_MAX_TOKENS_PER_DOC),
    )


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------


def ensure_schema(db) -> None:
    """Idempotently create tables.  Never commits."""
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE_META} ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE_DOC} ("
        "namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL,"
        " doc_id TEXT NOT NULL, revision TEXT NOT NULL, content_sha256 TEXT NOT NULL,"
        " fingerprint TEXT NOT NULL, dim INTEGER NOT NULL, n_tokens INTEGER NOT NULL,"
        " vec_bytes INTEGER NOT NULL, tok_bytes INTEGER NOT NULL,"
        " seq INTEGER NOT NULL,"
        " PRIMARY KEY (namespace, workspace, principal, doc_id))"
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS cog_token_doc_seq ON {TABLE_DOC}"
        " (namespace, workspace, principal, seq)"
    )
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE_VEC} ("
        "namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL,"
        " doc_id TEXT NOT NULL, vectors BLOB NOT NULL, tokens_json TEXT NOT NULL,"
        " PRIMARY KEY (namespace, workspace, principal, doc_id))"
    )
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE_TERM} ("
        "namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL,"
        " term TEXT NOT NULL, doc_id TEXT NOT NULL,"
        " PRIMARY KEY (namespace, workspace, principal, term, doc_id)) WITHOUT ROWID"
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS cog_token_term_doc ON {TABLE_TERM}"
        " (namespace, workspace, principal, doc_id)"
    )
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE_SEM} (\n"
        "namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL,"
        " cell INTEGER NOT NULL, doc_id TEXT NOT NULL, summary BLOB NOT NULL,"
        " PRIMARY KEY (namespace, workspace, principal, cell, doc_id)) WITHOUT ROWID"
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS cog_token_sem_doc ON {TABLE_SEM}"
        " (namespace, workspace, principal, doc_id)"
    )
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE_SEMMETA} ("
        "namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL,"
        " fingerprint TEXT NOT NULL, dim INTEGER NOT NULL, n_cells INTEGER NOT NULL,"
        " trained_docs INTEGER NOT NULL, mu BLOB NOT NULL, centroids BLOB NOT NULL,"
        " PRIMARY KEY (namespace, workspace, principal))"
    )
    db.execute(
        f"INSERT OR IGNORE INTO {TABLE_META}(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    row = db.execute(
        f"SELECT value FROM {TABLE_META} WHERE key='schema_version'"
    ).fetchone()
    if row is None or row[0] != str(SCHEMA_VERSION):
        _bad("schema_mismatch", "cog_token schema version is not supported")


def _chunks(items: list, size: int = _IN_CHUNK):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _fetch_docs(db, scope: tuple, ids: list) -> dict:
    out: dict = {}
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        rows = db.execute(
            "SELECT doc_id, revision, content_sha256, fingerprint, dim, n_tokens,"
            f" vec_bytes, tok_bytes, seq FROM {TABLE_DOC}"
            f" WHERE namespace=? AND workspace=? AND principal=? AND doc_id IN ({marks})",
            (*scope, *chunk),
        ).fetchall()
        for r in rows:
            out[r[0]] = {
                "revision": r[1],
                "sha": r[2],
                "fp": r[3],
                "dim": r[4],
                "n": r[5],
                "vec_bytes": r[6],
                "tok_bytes": r[7],
                "seq": r[8],
            }
    return out


def _terms_of(tokens: list) -> list:
    """Distinct, bounded wordpiece terms of one document (posting keys)."""
    return sorted({t[:MAX_TOKEN_TEXT] for t in tokens if isinstance(t, str) and t})


def _put_terms(db, scope: tuple, doc_id: str, tokens: list) -> None:
    for term in _terms_of(tokens):
        db.execute(
            f"INSERT OR IGNORE INTO {TABLE_TERM}(namespace, workspace, principal,"
            " term, doc_id) VALUES (?,?,?,?,?)",
            (*scope, term, doc_id),
        )


def _delete_terms(db, scope: tuple, ids: list) -> None:
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        db.execute(
            f"DELETE FROM {TABLE_TERM} WHERE namespace=? AND workspace=?"
            f" AND principal=? AND doc_id IN ({marks})",
            (*scope, *chunk),
        )


def _backfill_terms(db, scope: tuple, ids: list) -> int:
    """Postings for already-indexed docs that predate the term table (no re-encode)."""
    done = 0
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        rows = db.execute(
            f"SELECT v.doc_id, v.tokens_json FROM {TABLE_VEC} v"
            " WHERE v.namespace=? AND v.workspace=? AND v.principal=?"
            f" AND v.doc_id IN ({marks}) AND NOT EXISTS (SELECT 1 FROM {TABLE_TERM} t"
            " WHERE t.namespace=v.namespace AND t.workspace=v.workspace"
            " AND t.principal=v.principal AND t.doc_id=v.doc_id)",
            (*scope, *chunk),
        ).fetchall()
        for rid, tok_json in rows:
            try:
                toks = json.loads(tok_json)
            except ValueError:
                continue
            _put_terms(db, scope, rid, toks)
            done += 1
    return done


def _delete_ids(db, scope: tuple, ids: list) -> int:
    removed = 0
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        args = (*scope, *chunk)
        cur = db.execute(
            f"DELETE FROM {TABLE_DOC} WHERE namespace=? AND workspace=?"
            f" AND principal=? AND doc_id IN ({marks})",
            args,
        )
        removed += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        db.execute(
            f"DELETE FROM {TABLE_VEC} WHERE namespace=? AND workspace=?"
            f" AND principal=? AND doc_id IN ({marks})",
            args,
        )
        db.execute(
            f"DELETE FROM {TABLE_TERM} WHERE namespace=? AND workspace=?"
            f" AND principal=? AND doc_id IN ({marks})",
            args,
        )
        db.execute(
            f"DELETE FROM {TABLE_SEM} WHERE namespace=? AND workspace=?"
            f" AND principal=? AND doc_id IN ({marks})",
            args,
        )
    if removed and not db.execute(
        f"SELECT 1 FROM {TABLE_DOC} WHERE namespace=? AND workspace=? AND principal=? LIMIT 1",
        scope,
    ).fetchone():
        db.execute(
            f"DELETE FROM {TABLE_SEMMETA} WHERE namespace=? AND workspace=? AND principal=?",
            scope,
        )
    return removed


def _usage(db, scope: tuple) -> dict:
    row = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(n_tokens),0), COALESCE(SUM(vec_bytes),0),"
        f" COALESCE(SUM(tok_bytes),0) FROM {TABLE_DOC}"
        " WHERE namespace=? AND workspace=? AND principal=?",
        scope,
    ).fetchone()
    return {
        "documents": row[0],
        "tokens": row[1],
        "vector_bytes": row[2],
        "token_text_bytes": row[3],
        "total_bytes": row[2] + row[3],
    }


def _short(items: list) -> list:
    return items[:MAX_REPORT_ITEMS]


def _ref(doc_id: str, revision: str) -> dict:
    return {"id": doc_id, "revision": revision}


def _full_fp(enc: Encoder) -> str:
    return f"{enc.fingerprint}|{PIPELINE_TAG}"


def _encode_texts(enc: Encoder, texts: list, max_tokens: int):
    """Embed texts in batches (one encoder call per batch) and mask."""
    out = []
    for chunk in _chunks(texts, ENCODE_BATCH):
        try:
            encs = enc.encode(chunk)
        except CogTokenError:
            raise
        except Exception as exc:  # fail closed, do not leak details
            raise CogTokenError(
                "encoder_failed", f"encoder raised {type(exc).__name__}"
            ) from exc
        if len(encs) != len(chunk):
            _bad("encoder_failed", "encoder returned wrong number of sequences")
        for e in encs:
            out.append(_normalize_tokens(e, max_tokens, enc.dim))
    return out


# --------------------------------------------------------------------------
# Opt-in nonlexical candidate discovery (centered summaries + k-means cells)
# --------------------------------------------------------------------------
#
# Each indexed document gets one centered, L2-normalized mean-of-token-vectors
# summary (dim int8 + one float32 scale), stored under the id of its nearest
# k-means cell.  A query probes the SEM_NPROBE closest cells, reads at most
# SEM_MAX_ROWS summaries (never token vectors), ranks them by cosine and takes
# at most SEM_SLOTS ids; the rest of the <=10 slots stay lexical.  Deterministic:
# sorted ids, farthest-point initialisation, fixed iteration count.


def _sem_flag(payload: dict) -> bool:
    flag = payload.get("semantic", False)
    if not isinstance(flag, bool):
        _bad("invalid_argument", "semantic must be a boolean")
    return flag


def _sem_mean(rows, dim: int) -> list:
    np = _numpy()
    if np is not None and not isinstance(rows, list):
        return [float(x) for x in rows.mean(axis=0)]
    n = len(rows) or 1
    return [sum(r[j] for r in rows) / n for j in range(dim)]


def _sem_unit(vec: list) -> list:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm > 1e-12 else [0.0] * len(vec)


def _sem_center(mean: list, mu: list) -> list:
    return _sem_unit([a - b for a, b in zip(mean, mu, strict=True)])


def _sem_dot(a: list, b: list) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _sem_pack(vec: list) -> bytes:
    peak = max((abs(x) for x in vec), default=0.0) or 1.0
    scale = peak / 127.0
    q = array("b", (round(x / scale) for x in vec))
    return q.tobytes() + struct.pack("<f", scale)


def _sem_unpack(blob: bytes, dim: int) -> list:
    if len(blob) != dim + 4:
        raise CogTokenError("corrupt_index", "semantic summary has unexpected size")
    scale = struct.unpack("<f", blob[dim:])[0]
    q = array("b")
    q.frombytes(blob[:dim])
    return [x * scale for x in q]


def _sem_floats(values: list) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)


def _sem_unfloats(blob: bytes, dim: int) -> list:
    n = len(blob) // 4
    if n * 4 != len(blob) or n % dim:
        raise CogTokenError("corrupt_index", "semantic model has unexpected size")
    flat = struct.unpack(f"<{n}f", blob)
    return [list(flat[i : i + dim]) for i in range(0, n, dim)]


def _sem_nearest(points: list, centroids: list) -> list:
    np = _numpy()
    if np is not None and points:
        sim = np.asarray(points, dtype=np.float32) @ np.asarray(centroids, dtype=np.float32).T
        return [int(i) for i in sim.argmax(axis=1)]
    return [
        max(range(len(centroids)), key=lambda c: (_sem_dot(p, centroids[c]), -c))
        for p in points
    ]


def _sem_train(means: list):
    """Deterministic mean + k-means cells over doc means (already in id order)."""
    n, dim = len(means), len(means[0])
    mu = [sum(m[j] for m in means) / n for j in range(dim)]
    pts = [_sem_center(m, mu) for m in means]
    k = 1 if n < 8 else min(SEM_MAX_CELLS, max(2, round(math.sqrt(n))))
    chosen = [0]
    best = [_sem_dot(p, pts[0]) for p in pts]
    while len(chosen) < k:  # farthest-point initialisation
        nxt = min(range(n), key=lambda i: (best[i], i))
        chosen.append(nxt)
        best = [max(b, _sem_dot(p, pts[nxt])) for b, p in zip(best, pts, strict=True)]
    cents = [list(pts[i]) for i in chosen]
    assign = _sem_nearest(pts, cents)
    for _ in range(SEM_KMEANS_ITERS):
        for c in range(k):
            members = [pts[i] for i in range(n) if assign[i] == c]
            if members:
                cents[c] = _sem_unit([sum(m[j] for m in members) for j in range(dim)])
        again = _sem_nearest(pts, cents)
        if again == assign:
            break
        assign = again
    return mu, cents, pts, assign


def _sem_doc_means(db, scope: tuple, ids: list, dim: int) -> dict:
    out: dict = {}
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        for rid, n, blob in db.execute(
            f"SELECT d.doc_id, d.n_tokens, v.vectors FROM {TABLE_DOC} d JOIN {TABLE_VEC} v"
            " ON v.namespace=d.namespace AND v.workspace=d.workspace"
            " AND v.principal=d.principal AND v.doc_id=d.doc_id"
            " WHERE d.namespace=? AND d.workspace=? AND d.principal=?"
            f" AND d.doc_id IN ({marks})",
            (*scope, *chunk),
        ).fetchall():
            out[rid] = _sem_mean(_unpack(bytes(blob), n, dim), dim)
    return out


def _sem_sync(db, scope: tuple, fp: str, dim: int) -> dict:
    """Make every document of this scope/model have one summary row.

    New documents join the stored partitions (no vector read besides their own);
    the model is retrained only when absent, for another encoder or after the
    corpus has grown ``SEM_RETRAIN_FACTOR``-fold (one-time read of the scope's
    vectors at index time, never on the query path).
    """
    ids = [
        r[0]
        for r in db.execute(
            f"SELECT doc_id FROM {TABLE_DOC} WHERE namespace=? AND workspace=?"
            " AND principal=? AND fingerprint=? ORDER BY doc_id",
            (*scope, fp),
        ).fetchall()
    ]
    meta = db.execute(
        "SELECT fingerprint, dim, n_cells, trained_docs, mu, centroids FROM "
        f"{TABLE_SEMMETA} WHERE namespace=? AND workspace=? AND principal=?",
        scope,
    ).fetchone()
    if not ids:
        return {"trained": False, "added": 0, "cells": 0}
    retrain = (
        meta is None
        or meta[0] != fp
        or meta[1] != dim
        or len(ids) >= SEM_RETRAIN_FACTOR * max(meta[3], 1)
    )
    if retrain:
        means = _sem_doc_means(db, scope, ids, dim)
        mu, cents, pts, assign = _sem_train([means[i] for i in ids])
        db.execute(
            f"DELETE FROM {TABLE_SEM} WHERE namespace=? AND workspace=? AND principal=?", scope
        )
        db.execute(
            f"INSERT OR REPLACE INTO {TABLE_SEMMETA}(namespace, workspace, principal,"
            " fingerprint, dim, n_cells, trained_docs, mu, centroids) VALUES (?,?,?,?,?,?,?,?,?)",
            (*scope, fp, dim, len(cents), len(ids), _sem_floats(mu),
             _sem_floats([x for c in cents for x in c])),
        )
        for rid, pt, cell in zip(ids, pts, assign, strict=True):
            db.execute(
                f"INSERT OR REPLACE INTO {TABLE_SEM}(namespace, workspace, principal, cell,"
                " doc_id, summary) VALUES (?,?,?,?,?,?)",
                (*scope, cell, rid, _sem_pack(pt)),
            )
        return {"trained": True, "added": len(ids), "cells": len(cents)}
    have = {
        r[0]
        for r in db.execute(
            f"SELECT doc_id FROM {TABLE_SEM} WHERE namespace=? AND workspace=? AND principal=?",
            scope,
        ).fetchall()
    }
    missing = [i for i in ids if i not in have]
    mu = _sem_unfloats(meta[4], dim)[0]
    cents = _sem_unfloats(meta[5], dim)
    means = _sem_doc_means(db, scope, missing, dim)
    pts = [_sem_center(means[i], mu) for i in missing if i in means]
    live = [i for i in missing if i in means]
    for rid, pt, cell in zip(live, pts, _sem_nearest(pts, cents) if pts else [], strict=True):
        db.execute(
            f"INSERT OR REPLACE INTO {TABLE_SEM}(namespace, workspace, principal, cell,"
            " doc_id, summary) VALUES (?,?,?,?,?,?)",
            (*scope, cell, rid, _sem_pack(pt)),
        )
    return {"trained": False, "added": len(live), "cells": len(cents)}


def _sem_candidates(db, scope: tuple, fp: str, qvecs, dim: int, gate: str, bindings: list, cap: int):
    """Discover <=cap nonlexical candidate ids from summaries (no token vectors read)."""
    info = {"status": "not_built", "cells_probed": 0, "summary_rows": 0,
            "summary_bytes": 0, "candidates": 0}
    meta = db.execute(
        f"SELECT fingerprint, dim, mu, centroids FROM {TABLE_SEMMETA}"
        " WHERE namespace=? AND workspace=? AND principal=?",
        scope,
    ).fetchone()
    if meta is None or meta[0] != fp or meta[1] != dim:
        return [], info, None
    mu = _sem_unfloats(meta[2], dim)[0]
    cents = _sem_unfloats(meta[3], dim)
    query = _sem_center(_sem_mean(qvecs, dim), mu)
    order = sorted(range(len(cents)), key=lambda c: (-_sem_dot(query, cents[c]), c))
    cells = order[:SEM_NPROBE]
    marks = ",".join("?" * len(cells))
    rows = db.execute(
        f"SELECT s.doc_id, s.summary FROM {TABLE_SEM} s JOIN {TABLE_DOC} dd"
        " ON dd.namespace=s.namespace AND dd.workspace=s.workspace"
        " AND dd.principal=s.principal AND dd.doc_id=s.doc_id AND dd.fingerprint=?"
        " WHERE s.namespace=? AND s.workspace=? AND s.principal=?"
        f" AND s.cell IN ({marks}){gate} ORDER BY s.cell, s.doc_id LIMIT ?",
        (fp, *scope, *cells, *bindings, SEM_MAX_ROWS),
    ).fetchall()
    scored = []
    for rid, blob in rows:
        cos = _sem_dot(query, _sem_unpack(bytes(blob), dim))
        if cos > SEM_MIN_COS:
            scored.append((-cos, rid))
    scored.sort()
    take = scored[: min(SEM_SLOTS, cap)]
    info.update(status="used", cells_probed=len(cells), summary_rows=len(rows),
                summary_bytes=sum(len(r[1]) for r in rows), candidates=len(take),
                best_cos=round(-take[0][0], 6) if take else None)
    return [rid for _, rid in take], info, query


def _sem_cosines(db, scope: tuple, ids: list, query, dim: int) -> dict:
    """Centered-summary cosine for (at most 5) returned ids: one tiny keyed read."""
    out: dict = {}
    if not ids or query is None:
        return out
    marks = ",".join("?" * len(ids))
    for rid, blob in db.execute(
        f"SELECT doc_id, summary FROM {TABLE_SEM} WHERE namespace=? AND workspace=?"
        f" AND principal=? AND doc_id IN ({marks})",
        (*scope, *ids),
    ).fetchall():
        out[rid] = round(_sem_dot(query, _sem_unpack(bytes(blob), dim)), 6)
    return out


# --------------------------------------------------------------------------
# Operations
# --------------------------------------------------------------------------


def _op_status(db, scope, payload) -> dict:
    enc_name = payload.get("encoder")
    usage = _usage(db, scope)
    rows = db.execute(
        f"SELECT fingerprint, COUNT(*), SUM(vec_bytes+tok_bytes) FROM {TABLE_DOC}"
        " WHERE namespace=? AND workspace=? AND principal=? GROUP BY fingerprint",
        scope,
    ).fetchall()
    out = {
        "schema_version": SCHEMA_VERSION,
        "pipeline": PIPELINE_TAG,
        "usage": usage,
        "posting_rows": db.execute(
            f"SELECT COUNT(*) FROM {TABLE_TERM}"
            " WHERE namespace=? AND workspace=? AND principal=?",
            scope,
        ).fetchone()[0],
        "by_fingerprint": [
            {"fingerprint": r[0], "documents": r[1], "bytes": r[2]} for r in rows
        ],
        "limits": {
            "default_max_docs": DEFAULT_MAX_DOCS,
            "default_max_bytes": DEFAULT_MAX_BYTES,
            "default_max_tokens_per_doc": DEFAULT_MAX_TOKENS_PER_DOC,
            "hard_max_docs": HARD_MAX_DOCS,
            "hard_max_bytes": HARD_MAX_BYTES,
            "hard_max_tokens_per_doc": HARD_MAX_TOKENS_PER_DOC,
        },
    }
    if enc_name is not None or os.environ.get("COG_TOKEN_ENCODER"):
        enc = get_encoder(enc_name)
        out["encoder"] = {
            "name": enc.name,
            "fingerprint": _full_fp(enc),
            "dim": enc.dim,
        }
    return out


def _op_index(db, scope, payload) -> dict:
    live = _check_records(payload)
    want_sem = _sem_flag(payload)
    max_docs, max_bytes, max_tokens = _quota(payload)
    enc = get_encoder(payload.get("encoder"))
    max_tokens = min(max_tokens, enc.max_tokens)
    fp = _full_fp(enc)
    existing = _fetch_docs(db, scope, list(live))

    unchanged, todo, rejected = [], [], []
    for rid, (rev, content, sha) in live.items():
        cur = existing.get(rid)
        if cur and cur["revision"] == rev and cur["sha"] == sha and cur["fp"] == fp:
            unchanged.append(_ref(rid, rev))
        elif not content.strip():
            rejected.append({"ref": _ref(rid, rev), "reason": "empty_content"})
        else:
            todo.append(rid)

    t0 = time.perf_counter()
    encoded = _encode_texts(enc, [live[r][1] for r in todo], max_tokens)
    encode_ms = (time.perf_counter() - t0) * 1000

    seq = db.execute(
        f"SELECT COALESCE(MAX(seq),0) FROM {TABLE_DOC}"
        " WHERE namespace=? AND workspace=? AND principal=?",
        scope,
    ).fetchone()[0]
    indexed = []
    for rid, (toks, vecs, _dropped) in zip(todo, encoded, strict=False):
        rev, _content, sha = live[rid]
        if not vecs:
            rejected.append({"ref": _ref(rid, rev), "reason": "no_tokens"})
            continue
        blob = _pack(vecs, enc.dim)
        tok_json = json.dumps(toks, ensure_ascii=False, separators=(",", ":"))
        size = len(blob) + len(tok_json.encode("utf-8"))
        if size > max_bytes:
            rejected.append({"ref": _ref(rid, rev), "reason": "too_large"})
            continue
        seq += 1
        _delete_terms(db, scope, [rid])
        db.execute(
            f"DELETE FROM {TABLE_SEM} WHERE namespace=? AND workspace=?"
            " AND principal=? AND doc_id=?",
            (*scope, rid),
        )
        db.execute(
            f"INSERT OR REPLACE INTO {TABLE_DOC}(namespace, workspace, principal,"
            " doc_id, revision, content_sha256, fingerprint, dim, n_tokens,"
            " vec_bytes, tok_bytes, seq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (*scope, rid, rev, sha, fp, enc.dim, len(vecs), len(blob),
             len(tok_json.encode("utf-8")), seq),
        )
        db.execute(
            f"INSERT OR REPLACE INTO {TABLE_VEC}(namespace, workspace, principal,"
            " doc_id, vectors, tokens_json) VALUES (?,?,?,?,?,?)",
            (*scope, rid, blob, tok_json),
        )
        _put_terms(db, scope, rid, toks)
        indexed.append(
            {"ref": _ref(rid, rev), "tokens": len(vecs), "bytes": size}
        )

    backfilled = _backfill_terms(db, scope, [u["id"] for u in unchanged])
    # A rejected replacement must not leave the previous text or vectors
    # behind. Do this before quota eviction so stale bytes cannot evict peers.
    _delete_ids(db, scope, [item['ref']['id'] for item in rejected])
    evicted = _enforce_quota(db, scope, max_docs, max_bytes)
    semantic = _sem_sync(db, scope, fp, enc.dim) if want_sem else None
    usage = _usage(db, scope)
    return {
        **({"semantic": semantic} if semantic is not None else {}),
        "indexed": indexed,
        "unchanged": _short(unchanged),
        "unchanged_count": len(unchanged),
        "rejected": _short(rejected),
        "rejected_count": len(rejected),
        "evicted": _short(evicted),
        "evicted_count": len(evicted),
        "usage": usage,
        "postings_backfilled": backfilled,
        "encoder_calls_batched": -(-len(todo) // ENCODE_BATCH) if todo else 0,
        "timing_ms": {"encode": round(encode_ms, 3)},
    }


def _enforce_quota(db, scope, max_docs: int, max_bytes: int) -> list:
    """Evict oldest-indexed documents (lowest seq) until within limits."""
    evicted: list = []
    while True:
        usage = _usage(db, scope)
        if usage["documents"] <= max_docs and usage["total_bytes"] <= max_bytes:
            return evicted
        row = db.execute(
            f"SELECT doc_id, revision FROM {TABLE_DOC}"
            " WHERE namespace=? AND workspace=? AND principal=?"
            " ORDER BY seq ASC LIMIT 1",
            scope,
        ).fetchone()
        if row is None:
            return evicted
        _delete_ids(db, scope, [row[0]])
        evicted.append(_ref(row[0], row[1]))


def _classify(live: dict, existing: dict, fp: str, doc_id: str) -> str:
    if doc_id not in live:
        return "missing"
    row = existing.get(doc_id)
    if row is None:
        return "unindexed"
    rev, _content, sha = live[doc_id]
    if row["revision"] != rev or row["sha"] != sha:
        return "stale"
    if row["fp"] != fp:
        return "model_mismatch"
    return "valid"


def _op_search(db, scope, payload) -> dict:
    live = _check_records(payload)
    query = _check_str(payload.get("query"), "query", MAX_QUERY_CHARS)
    k = _check_int(payload.get("k", DEFAULT_K), "k", 1, MAX_K)
    min_score = payload.get("min_score")
    if min_score is not None and (
        isinstance(min_score, bool)
        or not isinstance(min_score, (int, float))
        or not -1.0 <= min_score <= 1.0
    ):
        _bad("invalid_argument", "min_score must be a number in [-1, 1]")
    explain = payload.get("explain", False)
    if not isinstance(explain, bool):
        _bad("invalid_argument", "explain must be a boolean")
    enc = get_encoder(payload.get("encoder"))
    fp = _full_fp(enc)

    candidates = None
    outside: list = []
    if "candidates" in payload:
        raw = payload["candidates"]
        if not isinstance(raw, list) or len(raw) > MAX_RECORDS_PER_CALL:
            _bad("invalid_argument", "candidates must be a bounded list of refs")
        candidates = {}
        for i, ref in enumerate(raw):
            rid, rev = _check_ref(ref, f"candidates[{i}]")
            if rid not in live:
                outside.append(_ref(rid, rev))
            elif live[rid][0] != rev:
                outside.append(_ref(rid, rev))
            else:
                candidates[rid] = rev

    t0 = time.perf_counter()
    qenc = _encode_texts(enc, [query], MAX_QUERY_TOKENS)[0]
    _qtoks, qvecs, _ = qenc
    if not qvecs:
        _bad("empty_query", "query has no embeddable tokens after masking")
    encode_ms = (time.perf_counter() - t0) * 1000

    ids = list(candidates) if candidates is not None else list(live)
    existing = _fetch_docs(db, scope, ids)
    excluded = {"stale": [], "model_mismatch": [], "unindexed": []}
    ok_ids = []
    for rid in ids:
        status = _classify(live, existing, fp, rid)
        if status == "valid":
            ok_ids.append(rid)
        else:
            excluded[status].append(
                _ref(rid, live[rid][0]) if status != "unindexed" else rid
            )

    t1 = time.perf_counter()
    heap: list = []
    scanned_bytes = 0
    for chunk in _chunks(ok_ids):
        marks = ",".join("?" * len(chunk))
        rows = db.execute(
            f"SELECT doc_id, vectors, tokens_json FROM {TABLE_VEC}"
            f" WHERE namespace=? AND workspace=? AND principal=? AND doc_id IN ({marks})",
            (*scope, *chunk),
        ).fetchall()
        for rid, blob, tok_json in rows:
            meta = existing[rid]
            scanned_bytes += len(blob)
            rows_d = _unpack(bytes(blob), meta["n"], meta["dim"])
            score, arg, sims = maxsim(qvecs, rows_d, explain)
            if min_score is not None and score < min_score:
                continue
            entry = (score, rid, arg, sims, tok_json)
            # tie-break deterministically on id (smaller id ranks higher)
            key = (score, tuple(-ord(c) for c in rid))
            if len(heap) < k:
                heapq.heappush(heap, (key, entry))
            elif key > heap[0][0]:
                heapq.heapreplace(heap, (key, entry))
    score_ms = (time.perf_counter() - t1) * 1000

    results = []
    for _key, (score, rid, arg, sims, tok_json) in sorted(
        heap, key=lambda x: x[0], reverse=True
    ):
        item = {"ref": _ref(rid, live[rid][0]), "score": round(score, 6)}
        if explain:
            dtoks = json.loads(tok_json)
            item["matches"] = [
                {
                    "query_token": _qtoks[i],
                    "doc_token": dtoks[arg[i]],
                    "similarity": round(sims[i], 6),
                }
                for i in range(len(qvecs))
            ]
        results.append(item)

    return {
        "results": results,
        "scanned": len(ok_ids),
        "scanned_vector_bytes": scanned_bytes,
        "query_tokens": len(qvecs),
        "excluded": {
            "stale": _short(excluded["stale"]),
            "stale_count": len(excluded["stale"]),
            "model_mismatch": _short(excluded["model_mismatch"]),
            "model_mismatch_count": len(excluded["model_mismatch"]),
            "unindexed": _short(excluded["unindexed"]),
            "unindexed_count": len(excluded["unindexed"]),
            "candidates_not_live": _short(outside),
            "candidates_not_live_count": len(outside),
        },
        "timing_ms": {
            "encode_query": round(encode_ms, 3),
            "maxsim": round(score_ms, 3),
        },
    }


def _bounded_limits(payload: dict) -> tuple:
    """(k, max_candidates): callers may only tighten the frozen ceilings."""
    k = _check_int(payload.get("k", BOUNDED_MAX_RETURNS), "k", 1, BOUNDED_MAX_RETURNS)
    cap = _check_int(
        payload.get("max_candidates", BOUNDED_MAX_CANDIDATES),
        "max_candidates",
        1,
        BOUNDED_MAX_CANDIDATES,
    )
    return k, cap


def bounded_search(db, scope, payload: dict, resolve) -> dict:
    """Bounded retrieval: inverted index -> <=10 candidates -> MaxSim -> <=5.

    Callback-only API: stale postings can affect selection before resolution.
    Use dispatch with search_bounded and authorized records for prefiltering.
    Two logical reads, no scan of vectors outside the candidates:

    1. one SQL statement over this scope's posting lists selects the top
       ``max_candidates`` documents (sum of 1/df over matching query
       wordpieces; ties by id) and loads *only their* vectors;
    2. ``resolve(ids)`` is called once with those ids (never more than 10) and
       returns the live records ``{id, revision, content}`` for them.  A
       candidate that is absent, has another revision or other content is
       excluded (fail closed) and reported through ``needs_cleanup``.

    ``payload``: ``query``, ``k``<=5, ``max_candidates``<=10, ``min_score?``,
    ``encoder?``.  Policy failures return ``ok: false`` and never raise.
    """
    try:
        scope_t = _check_scope(scope)
        if not isinstance(payload, dict) or not callable(resolve):
            _bad("invalid_argument", "payload object and resolver required")
        ensure_schema(db)
        out = _bounded(db, scope_t, payload, resolve)
    except CogTokenError as exc:
        return {"ok": False, "op": "search_bounded", "error": exc.code, "message": exc.message}
    return {"ok": True, "op": "search_bounded", **out}


def _op_search_bounded(db, scope, payload) -> dict:
    live = _check_records(payload)

    def resolve(ids):
        return [
            {"id": i, "revision": live[i][0], "content": live[i][1]}
            for i in ids
            if i in live
        ]

    return _bounded(db, scope, payload, resolve, snapshot=live)


def _bounded(db, scope, payload, resolve, *, snapshot=None) -> dict:
    query = _check_str(payload.get("query"), "query", MAX_QUERY_CHARS)
    k, cap = _bounded_limits(payload)
    min_score = payload.get("min_score")
    if min_score is not None and (
        isinstance(min_score, bool)
        or not isinstance(min_score, (int, float))
        or not -1.0 <= min_score <= 1.0
    ):
        _bad("invalid_argument", "min_score must be a number in [-1, 1]")
    explain = payload.get("explain", False)
    if not isinstance(explain, bool):
        _bad("invalid_argument", "explain must be a boolean")
    want_sem = _sem_flag(payload)
    abstain = payload.get("abstain", False)
    if not isinstance(abstain, bool):
        _bad("invalid_argument", "abstain must be a boolean")
    if abstain and not want_sem:
        _bad("invalid_argument", "abstain requires semantic discovery")
    enc = get_encoder(payload.get("encoder"))
    fp = _full_fp(enc)

    t0 = time.perf_counter()
    qtoks, qvecs, _ = _encode_texts(enc, [query], MAX_QUERY_TOKENS)[0]
    if not qvecs:
        _bad("empty_query", "query has no embeddable tokens after masking")
    encode_ms = (time.perf_counter() - t0) * 1000
    terms = _terms_of(qtoks)

    # logical read 1: postings -> <=cap candidates -> their vectors only
    t1 = time.perf_counter()
    marks = ",".join("?" * len(terms))
    # Filter before the window count as well as the candidate limit. Bind
    # exact identities, never source text. No temp tables or writes during
    # speculative ranking: a later snapshot may invalidate this entire pass.
    gate = ""
    bindings = []
    if snapshot:
        triples = ",".join("(?,?,?)" for _ in snapshot)
        gate = f" AND (dd.doc_id, dd.revision, dd.content_sha256) IN (VALUES {triples})"
        for ident, (revision, _, sha) in snapshot.items():
            bindings.extend((ident, revision, sha))
    sem_ids: list = []
    sem_query = None
    sem_info = {"status": "off"}
    if want_sem and (snapshot is None or snapshot):
        sem_ids, sem_info, sem_query = _sem_candidates(
            db, scope, fp, qvecs, enc.dim, gate, bindings, cap
        )
    elif want_sem:
        sem_info = {"status": "used", "cells_probed": 0, "summary_rows": 0,
                    "summary_bytes": 0, "candidates": 0}
    lex_cap = cap - len(sem_ids)
    parts, args = [], []
    if terms and lex_cap > 0 and (snapshot is None or snapshot):
        skip = f" WHERE doc_id NOT IN ({','.join('?' * len(sem_ids))})" if sem_ids else ""
        parts.append(
            "SELECT doc_id, score FROM (SELECT doc_id, SUM(1.0 / df) AS score FROM ("
            "  SELECT t.doc_id, COUNT(*) OVER (PARTITION BY t.term) AS df FROM"
            f"  {TABLE_TERM} t JOIN {TABLE_DOC} dd ON dd.namespace=t.namespace"
            "   AND dd.workspace=t.workspace AND dd.principal=t.principal"
            "   AND dd.doc_id=t.doc_id AND dd.fingerprint=?"
            "  WHERE t.namespace=? AND t.workspace=? AND t.principal=?"
            f"  AND t.term IN ({marks}){gate}){skip}"
            "  GROUP BY doc_id ORDER BY score DESC, doc_id ASC LIMIT ?)"
        )
        args += [fp, *scope, *terms, *bindings, *sem_ids, lex_cap]
    if sem_ids:
        parts.append(
            "SELECT column1 AS doc_id, 1e9 AS score FROM (VALUES "
            + ",".join("(?)" for _ in sem_ids) + ")"
        )
        args += sem_ids
    rows = (
        db.execute(
            "SELECT d.doc_id, d.revision, d.content_sha256, d.dim, d.n_tokens,"
            f" v.vectors, {'v.tokens_json' if explain else 'NULL'} FROM ("
            + " UNION ALL ".join(parts)
            + f") c JOIN {TABLE_DOC} d ON d.namespace=? AND d.workspace=? AND d.principal=?"
            "  AND d.doc_id=c.doc_id"
            f" JOIN {TABLE_VEC} v ON v.namespace=d.namespace AND v.workspace=d.workspace"
            "  AND v.principal=d.principal AND v.doc_id=d.doc_id"
            " ORDER BY c.score DESC, c.doc_id ASC",
            (*args, *scope),
        ).fetchall()
        if parts
        else []
    )[:cap]

    # logical read 2: live resolution of exactly those candidates
    ids = [r[0] for r in rows]
    live: dict = {}
    if ids:
        for rec in resolve(list(ids)):
            if (
                isinstance(rec, dict)
                and rec.get("id") in ids
                and isinstance(rec.get("revision"), str)
                and isinstance(rec.get("content"), str)
            ):
                live[rec["id"]] = (rec["revision"], _content_sha(rec["content"]))

    stale = missing = scanned_bytes = 0
    scored: list = []
    for rid, rev, sha, dim, n, blob, tok_json in rows:
        scanned_bytes += len(blob)
        cur = live.get(rid)
        if cur is None:
            missing += 1
            continue
        if cur[0] != rev or cur[1] != sha:
            stale += 1
            continue
        score, arg, sims = maxsim(qvecs, _unpack(bytes(blob), n, dim), explain)
        if min_score is not None and score < min_score:
            continue
        scored.append((score, rid, rev, arg, sims, tok_json))
    scored.sort(key=lambda x: (-x[0], x[1]))
    results = []
    cosines = _sem_cosines(db, scope, [x[1] for x in scored[:k]], sem_query, enc.dim)
    for score, rid, rev, arg, sims, tok_json in scored[:k]:
        item = {"ref": _ref(rid, rev), "score": round(score, 6)}
        if rid in cosines:
            item["semantic_cos"] = cosines[rid]
        if explain:
            dtoks = json.loads(tok_json)
            item["matches"] = [
                {
                    "query_token": qtoks[i],
                    "doc_token": dtoks[arg[i]],
                    "similarity": round(sims[i], 6),
                }
                for i in range(len(qvecs))
            ]
        results.append(item)
    abstained = False
    if abstain:
        top = results[0] if results else None
        evidence = (
            top["score"] + SEM_ABSTAIN_W * top["semantic_cos"]
            if top is not None and "semantic_cos" in top
            else None
        )
        if evidence is None or not evidence > SEM_ABSTAIN_TAU:  # fail closed
            abstained = bool(results)
            results = []
    return {
        "results": results,
        **({"abstained": abstained} if abstain else {}),
        "candidates": len(ids),
        "logical_reads": 2 if ids else 1,
        "reads": [len(ids)],
        "scanned_vector_bytes": scanned_bytes,
        "query_tokens": len(qvecs),
        "query_terms": len(terms),
        "excluded": {"stale_count": stale, "not_live_count": missing},
        "needs_cleanup": bool(stale or missing),
        "semantic": sem_info,
        "timing_ms": {
            "encode_query": round(encode_ms, 3),
            "select_and_score": round((time.perf_counter() - t1) * 1000, 3),
        },
    }


def _op_verify(db, scope, payload) -> dict:
    live = _check_records(payload)
    raw = payload.get("refs")
    if not isinstance(raw, list) or len(raw) > MAX_RECORDS_PER_CALL:
        _bad("invalid_argument", "refs must be a bounded list")
    enc = get_encoder(payload.get("encoder"))
    fp = _full_fp(enc)
    refs = [_check_ref(r, f"refs[{i}]") for i, r in enumerate(raw)]
    existing = _fetch_docs(db, scope, sorted({rid for rid, _ in refs}))
    out = []
    for rid, rev in refs:
        if rid in live and live[rid][0] != rev:
            status = "stale"
        else:
            status = _classify(live, existing, fp, rid)
        out.append({"ref": _ref(rid, rev), "status": status})
    return {"results": out}


def _op_cleanup(db, scope, payload) -> dict:
    live = _check_records(payload)
    auth_full = payload.get("authoritative_full", False)
    purge_models = payload.get("purge_foreign_models", False)
    for name, val in (("authoritative_full", auth_full),
                      ("purge_foreign_models", purge_models)):
        if not isinstance(val, bool):
            _bad("invalid_argument", f"{name} must be a boolean")
    deleted_raw = payload.get("deleted", [])
    if not isinstance(deleted_raw, list) or len(deleted_raw) > MAX_RECORDS_PER_CALL:
        _bad("invalid_argument", "deleted must be a bounded list of ids")
    deleted = []
    for i, d in enumerate(deleted_raw):
        deleted.append(
            _check_ref(d, f"deleted[{i}]")[0]
            if isinstance(d, dict)
            else _check_str(d, f"deleted[{i}]", MAX_ID_CHARS)
        )
    fp = _full_fp(get_encoder(payload.get("encoder"))) if purge_models else None

    rows = db.execute(
        f"SELECT doc_id, revision, content_sha256, fingerprint FROM {TABLE_DOC}"
        " WHERE namespace=? AND workspace=? AND principal=?",
        scope,
    ).fetchall()
    doomed: dict = {}
    for rid, rev, sha, dfp in rows:
        if rid in deleted:
            doomed[rid] = (rev, "deleted")
        elif rid in live and (live[rid][0] != rev or live[rid][2] != sha):
            doomed[rid] = (rev, "stale")
        elif auth_full and rid not in live:
            doomed[rid] = (rev, "not_live")
        elif purge_models and dfp != fp:
            doomed[rid] = (rev, "model_mismatch")
    _delete_ids(db, scope, list(doomed))
    reasons: dict = {}
    for _rid, (_rev, why) in doomed.items():
        reasons[why] = reasons.get(why, 0) + 1
    return {
        "removed": _short([_ref(r, v[0]) for r, v in doomed.items()]),
        "removed_count": len(doomed),
        "reasons": reasons,
        "usage": _usage(db, scope),
    }


def _op_remove(db, scope, payload) -> dict:
    raw = payload.get("refs")
    if not isinstance(raw, list) or len(raw) > MAX_RECORDS_PER_CALL:
        _bad("invalid_argument", "refs must be a bounded list")
    ids = [_check_ref(r, f"refs[{i}]")[0] for i, r in enumerate(raw)]
    existing = _fetch_docs(db, scope, sorted(set(ids)))
    _delete_ids(db, scope, list(existing))
    return {
        "removed_count": len(existing),
        "not_found_count": len(set(ids)) - len(existing),
        "usage": _usage(db, scope),
    }


_HANDLERS: dict = {
    "status": _op_status,
    "index": _op_index,
    "search": _op_search,
    "search_bounded": _op_search_bounded,
    "verify": _op_verify,
    "cleanup": _op_cleanup,
    "remove": _op_remove,
}


def dispatch(db, scope, op, payload) -> dict:
    """Run one operation.  Returns a JSON-serializable dict.

    ``{"ok": True, "op": op, ...}`` on success, otherwise
    ``{"ok": False, "op": op, "error": code, "message": text}``.  Validation
    and policy failures never raise; nothing here commits.
    """
    op_name = op if isinstance(op, str) else None
    try:
        scope_t = _check_scope(scope)
        if op_name not in _HANDLERS:
            _bad("unknown_operation", f"operation must be one of {list(OPERATIONS)}")
        if not isinstance(payload, dict):
            _bad("invalid_argument", "payload must be an object")
        ensure_schema(db)
        result = _HANDLERS[op_name](db, scope_t, payload)
    except CogTokenError as exc:
        return {"ok": False, "op": op_name, "error": exc.code, "message": exc.message}
    out = {"ok": True, "op": op_name}
    out.update(result)
    return out


# --------------------------------------------------------------------------
# Managed MiniLM runtime, pinned model location and safe index activation
# --------------------------------------------------------------------------
#
# Installing Palimpsest never downloads weights: the ``semantic`` extra (part of
# ``all``) only supplies numpy, onnxruntime and tokenizers.  The weights are
# fetched by :func:`install_model` after a human confirms, into a private
# per-user directory, and are only ever used after both files match the pinned
# SHA-256 values.  :func:`stage_reindex` then rebuilds the index of the
# explicitly bound, still authorized sources into a separate staging database
# and swaps it in atomically, so a failure at any point leaves the prior index
# untouched.  None of this needs an environment variable; ``COG_TOKEN_MODEL_DIR``
# and ``COG_TOKEN_DEPS`` remain optional operator overrides.

MINILM_MODEL_BYTES = 90405214  # size of the pinned onnx/model.onnx
MINILM_TOKENIZER_BYTES = 466247  # size of the pinned tokenizer.json
MINILM_FILES = (
    ("model.onnx", "onnx/model.onnx", MINILM_MODEL_SHA256, MINILM_MODEL_BYTES),
    ("tokenizer.json", "tokenizer.json", MINILM_TOKENIZER_SHA256, MINILM_TOKENIZER_BYTES),
)
MODEL_FREE_MARGIN = 64 * 1024 * 1024  # bytes that must remain free after a download
REINDEX_DOC_BYTES = 128 * (384 + 4 + 64)  # conservative bytes per indexed document
REINDEX_FREE_MARGIN = 16 * 1024 * 1024
RUNTIME_PACKAGES = ("numpy", "onnxruntime", "tokenizers")
_TABLES = (TABLE_DOC, TABLE_VEC, TABLE_TERM, TABLE_SEM, TABLE_SEMMETA)


def data_root() -> str:
    """Per-user Palimpsest data directory (same root as the default database)."""
    return os.path.join(os.path.expanduser("~"), ".local", "share", "palimpsest")


def default_model_dir(root: str | None = None) -> str:
    """Pinned per-user model location: ``<data>/models/<encoder>/<revision[:12]>``."""
    return os.path.join(
        root or data_root(), "models", OnnxMiniLMEncoder.name, MINILM_REVISION[:12]
    )


def _private_dir(path: str) -> None:
    """Create ``path`` (and missing parents) private to the user and check it."""
    old = os.umask(0o077)
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    finally:
        os.umask(old)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or (
        hasattr(os, "geteuid") and info.st_uid != os.geteuid()
    ):
        raise OSError("model location must be a directory owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise OSError("model location must not be group or world writable")


def _platform_supported() -> bool:
    import platform

    machine = platform.machine()
    if machine not in ("x86_64", "AMD64", "aarch64", "arm64", "ARM64"):
        return False
    return sys.platform != "darwin" or machine == "arm64"


def runtime_state() -> dict:
    """State of the CPU runtime packages, without importing or loading them."""
    import importlib.metadata
    import importlib.util

    _ensure_deps_path()
    packages, missing = {}, []
    for name in RUNTIME_PACKAGES:
        try:
            found = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            found = False
        version = None
        if found:
            try:
                version = importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                pass
        packages[name] = version if found else None
        if not found:
            missing.append(name)
    if not _platform_supported():
        state = "unsupported_platform"
    else:
        state = "missing_dependencies" if missing else "ready"
    return {
        "state": state,
        "packages": packages,
        "missing": missing,
        "provider": "CPUExecutionProvider",
    }


def model_state(model_dir: str | None = None) -> dict:
    """Verify the pinned files; never loads them and never creates anything."""
    path = model_dir or os.environ.get("COG_TOKEN_MODEL_DIR") or default_model_dir()
    files, missing, bad = {}, 0, False
    for name, _remote, sha, size in MINILM_FILES:
        target = os.path.join(path, name)
        try:
            info = os.lstat(target)
        except OSError:
            files[name] = "missing"
            missing += 1
            continue
        if not stat.S_ISREG(info.st_mode):
            files[name], bad = "unsafe", True
        elif info.st_size != size:
            files[name], bad = "corrupt", True
        else:
            try:
                ok = _sha256_file(target) == sha
            except OSError:
                ok = False
            files[name] = "verified" if ok else "corrupt"
            bad = bad or not ok
    if missing == len(MINILM_FILES):
        state = "absent"
    elif bad:
        state = "corrupt"
    elif missing:
        state = "incomplete"
    else:
        state = "verified"
    return {
        "state": state,
        "path": path,
        "files": files,
        "repo": MINILM_REPO,
        "revision": MINILM_REVISION,
        "encoder": OnnxMiniLMEncoder.name,
    }


def _fp_prefix() -> str:
    return (
        f"{OnnxMiniLMEncoder.name}|rev={MINILM_REVISION[:12]}"
        f"|model={MINILM_MODEL_SHA256[:16]}|tok={MINILM_TOKENIZER_SHA256[:16]}|"
    )


def index_state(db, scope) -> dict:
    """Which model fingerprints the stored index of ``scope`` was built with."""
    scope = _check_scope(scope)
    has = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE_DOC,)
    ).fetchone()
    rows = (
        db.execute(
            f"SELECT fingerprint, COUNT(*) FROM {TABLE_DOC}"
            " WHERE namespace=? AND workspace=? AND principal=? GROUP BY fingerprint",
            scope,
        ).fetchall()
        if has
        else []
    )
    pinned = [r for r in rows if r[0].startswith(_fp_prefix())]
    if not rows:
        state = "empty"
    elif len(rows) > 1:
        state = "mixed"
    elif pinned:
        state = "current"
    else:
        state = "needs_rebuild"
    return {
        "state": state,
        "documents": sum(r[1] for r in rows),
        "fingerprints": [{"fingerprint": r[0], "documents": r[1]} for r in rows],
    }


def report(db=None, scope=None, model_dir: str | None = None) -> dict:
    """Runtime, model and index states in one JSON-able dict (read-only)."""
    out = {
        "runtime": runtime_state(),
        "model": model_state(model_dir),
        "encoder_active": OnnxMiniLMEncoder.name in _ENCODERS,
    }
    if db is not None and scope is not None:
        out["index"] = index_state(db, scope)
    return out


def _https_fetch(url: str, dest: str, max_bytes: int) -> None:
    """Default downloader: https to huggingface.co only, size-capped data bytes."""
    import urllib.parse
    import urllib.request

    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "huggingface.co":
        raise OSError("refusing a non-pinned download location")
    with urllib.request.urlopen(url, timeout=60) as response, open(dest, "wb") as out:  # noqa: S310
        total = 0
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                return
            total += len(chunk)
            if total > max_bytes:
                raise OSError("download exceeds the pinned size")
            out.write(chunk)


def _fail(error: str, message: str, **extra) -> dict:
    return {"ok": False, "error": error, "message": message, **extra}


def install_model(
    model_dir: str | None = None, *, confirmed: bool = False, fetch=None, disk_usage=None
) -> dict:
    """Fetch and verify the pinned weights into the private model directory.

    Downloads nothing unless ``confirmed is True``.  Files are staged in a
    sibling directory, checked against the pinned size and SHA-256, and moved
    into place only when both verify; any failure removes the staging area and
    leaves an existing directory untouched.  ``fetch(url, dest, max_bytes)`` and
    ``disk_usage(path)`` are injectable for tests.
    """
    import shutil
    import tempfile

    target = model_dir or default_model_dir()
    state = model_state(target)
    needed = sum(f[3] for f in MINILM_FILES)
    plan = {
        "files": [{"name": n, "bytes": s, "sha256": h} for n, _r, h, s in MINILM_FILES],
        "repo": MINILM_REPO,
        "revision": MINILM_REVISION,
        "destination": target,
        "download_bytes": needed,
    }
    if state["state"] == "verified":
        return {"ok": True, "downloaded": False, "model": state}
    if confirmed is not True:
        return _fail(
            "confirmation_required",
            "a human must confirm the model download",
            plan=plan,
            model=state,
        )
    parent = os.path.dirname(os.path.abspath(target))
    stage = None
    try:
        _private_dir(parent)
        free = (disk_usage or shutil.disk_usage)(parent).free
        if free < needed + MODEL_FREE_MARGIN:
            return _fail(
                "insufficient_space",
                "not enough free disk space for the model",
                free_bytes=free,
                required_bytes=needed + MODEL_FREE_MARGIN,
                plan=plan,
            )
        stage = tempfile.mkdtemp(prefix=".staging-", dir=parent)
        os.chmod(stage, 0o700)
        get = fetch or _https_fetch
        base = f"https://huggingface.co/{MINILM_REPO}/resolve/{MINILM_REVISION}/"
        for name, remote, sha, size in MINILM_FILES:
            dest = os.path.join(stage, name)
            get(base + remote, dest, size)
            if os.lstat(dest).st_size != size or _sha256_file(dest) != sha:
                return _fail(
                    "verification_failed", f"{name} does not match the pinned value"
                )
            os.chmod(dest, 0o600)
        aside = None
        if os.path.lexists(target):
            aside = tempfile.mkdtemp(prefix=".old-", dir=parent)
            os.rmdir(aside)
            os.replace(target, aside)
        try:
            os.replace(stage, target)
        except OSError:
            if aside:
                os.replace(aside, target)
            raise
        stage = None
        if aside:
            shutil.rmtree(aside, ignore_errors=True)
        return {"ok": True, "downloaded": True, "model": model_state(target)}
    except (OSError, ValueError) as exc:
        return _fail("download_failed", f"model install failed: {type(exc).__name__}")
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)


def activate_encoder(model_dir: str | None = None) -> dict:
    """Verify the weights and make ``onnx-minilm-l6-v2`` usable in this process.

    Fails closed (and forgets any cached instance) when the runtime is missing
    or the files do not verify; it never falls back to another encoder.
    """
    name = OnnxMiniLMEncoder.name
    try:
        enc = OnnxMiniLMEncoder(model_dir)
    except EncoderUnavailable as exc:
        _ENCODERS.pop(name, None)
        return _fail(
            "encoder_unavailable",
            str(exc),
            runtime=runtime_state(),
            model=model_state(model_dir),
        )
    _ENCODERS[name] = enc
    return {"ok": True, "encoder": name, "fingerprint": _full_fp(enc), "dim": enc.dim}


def _stage_rows(sdb, scope: tuple) -> dict:
    return {
        t: sdb.execute(
            f"SELECT * FROM {t} WHERE namespace=? AND workspace=? AND principal=?", scope
        ).fetchall()
        for t in _TABLES
    }


def _db_dir(db) -> str | None:
    for _seq, name, path in db.execute("PRAGMA database_list"):
        if name == "main" and path:
            return os.path.dirname(os.path.abspath(path))
    return None


def _signature(records: list) -> list:
    return sorted((r["id"], r["revision"], _content_sha(r["content"])) for r in records)


def _authorized(snapshot, ids: list, scope: tuple) -> list:
    got_scope, records = snapshot(list(ids))
    if tuple(got_scope) != scope:
        raise CogTokenError("scope_mismatch", "source snapshot belongs to a different scope")
    bound = set(ids)
    return [r for r in records if r["id"] in bound]


def stage_reindex(
    db,
    scope,
    *,
    bound_ids,
    snapshot,
    confirmed: bool = False,
    model_dir: str | None = None,
    fetch=None,
    disk_usage=None,
    semantic: bool | None = None,
) -> dict:
    """Rebuild the index of explicitly bound, still authorized sources with real MiniLM.

    ``snapshot(ids) -> (scope, [{"id", "revision", "content"}, ...])`` is the
    caller's authorization oracle and returns only records that are still
    authorized (the Hermes bridge passes ``lambda ids: source.snapshot(ids,
    partial=True)``).  Nothing is downloaded or rebuilt unless ``confirmed is
    True`` (the human accepted the model download and the rebuild); otherwise
    the call returns the plan and the current states.  The new index is built in
    a separate private staging database; the live one changes only in one
    savepoint that consults ``snapshot`` again before and after the write.  Any
    change, revocation, corruption, low disk or error rolls back and keeps the
    prior index.  The swap replaces every row of ``scope``, so one fingerprint
    only.  Commits only when the caller has no open transaction.
    """
    import shutil
    import sqlite3
    import tempfile

    scope = _check_scope(scope)
    ids = list(bound_ids) if isinstance(bound_ids, (list, tuple)) else None
    if (
        not ids
        or len(ids) > MAX_RECORDS_PER_CALL
        or len(set(ids)) != len(ids)
        or not all(isinstance(i, str) and 0 < len(i) <= MAX_ID_CHARS for i in ids)
    ):
        return _fail("invalid_argument", "bound_ids must be a bounded list of distinct ids")
    before = report(db, scope, model_dir)
    if confirmed is not True:
        return _fail(
            "confirmation_required",
            "confirm the model download and the index rebuild to proceed",
            plan={
                "download_model": before["model"]["state"] != "verified",
                "rebuild_bound_sources": len(ids),
                "replaces_documents": before["index"]["documents"],
            },
            before=before,
        )
    if before["runtime"]["state"] != "ready":
        return _fail("runtime_unavailable", "the CPU runtime is not installed", before=before)
    if before["model"]["state"] != "verified":
        got = install_model(model_dir, confirmed=True, fetch=fetch, disk_usage=disk_usage)
        if not got["ok"]:
            return {**got, "before": before}
    activated = activate_encoder(model_dir)
    if not activated["ok"]:
        return {**activated, "before": before}
    enc = _ENCODERS[OnnxMiniLMEncoder.name]
    fp = _full_fp(enc)

    workdir = None
    try:
        records = _authorized(snapshot, ids, scope)
        if not records:
            return _fail(
                "no_authorized_sources", "no bound source is still authorized", before=before
            )
        ensure_schema(db)
        if semantic is None:
            semantic = (
                db.execute(
                    f"SELECT 1 FROM {TABLE_SEMMETA} WHERE namespace=? AND workspace=?"
                    " AND principal=?",
                    scope,
                ).fetchone()
                is not None
            )
        need = 2 * len(records) * REINDEX_DOC_BYTES + REINDEX_FREE_MARGIN
        home = _db_dir(db) or tempfile.gettempdir()
        free = (disk_usage or shutil.disk_usage)(home).free
        if free < need:
            return _fail(
                "insufficient_space",
                "not enough free disk space to stage the index",
                free_bytes=free,
                required_bytes=need,
                before=before,
            )
        workdir = tempfile.mkdtemp(prefix=".cog-token-stage-", dir=home)
        os.chmod(workdir, 0o700)
        sdb = sqlite3.connect(os.path.join(workdir, "stage.sqlite3"))
        try:
            staged = dispatch(
                sdb,
                scope,
                "index",
                {
                    "records": records,
                    "encoder": OnnxMiniLMEncoder.name,
                    "semantic": bool(semantic),
                    "max_docs": min(HARD_MAX_DOCS, max(len(records), 1)),
                },
            )
            if not staged["ok"]:
                return _fail(
                    "stage_failed",
                    staged.get("message", "staging failed"),
                    stage_error=staged.get("error"),
                    before=before,
                )
            if not staged["indexed"] or staged["evicted_count"]:
                return _fail(
                    "stage_failed", "staging did not index the authorized sources", before=before
                )
            fps = {r[0] for r in sdb.execute(f"SELECT DISTINCT fingerprint FROM {TABLE_DOC}")}
            if fps != {fp}:
                return _fail(
                    "fingerprint_mixed", "staged index is not a single fingerprint", before=before
                )
            rows = _stage_rows(sdb, scope)
        finally:
            sdb.close()
        expect = {(r["id"], r["revision"]) for r in records}
        if not {(r[3], r[4]) for r in rows[TABLE_DOC]} <= expect:
            return _fail(
                "stage_failed", "staged documents differ from the authorized set", before=before
            )

        db.execute("SAVEPOINT cog_token_swap")
        try:

            def unchanged(when: str) -> None:
                if _signature(_authorized(snapshot, ids, scope)) != _signature(records):
                    raise CogTokenError(
                        "source_changed",
                        f"a bound source was revoked or changed ({when}); prior index kept",
                    )

            unchanged("before the swap")
            for t in _TABLES:
                db.execute(
                    f"DELETE FROM {t} WHERE namespace=? AND workspace=? AND principal=?",
                    scope,
                )
            for t, data in rows.items():
                if data:
                    marks = ",".join("?" * len(data[0]))
                    db.executemany(f"INSERT INTO {t} VALUES ({marks})", data)
            unchanged("during the swap")
            live = index_state(db, scope)
            if (
                live["state"] != "current"
                or [f["fingerprint"] for f in live["fingerprints"]] != [fp]
                or live["documents"] != len(rows[TABLE_DOC])
            ):
                raise CogTokenError(
                    "swap_verification_failed", "swapped index failed verification"
                )
            db.execute("RELEASE cog_token_swap")
        except BaseException:
            db.execute("ROLLBACK TO cog_token_swap")
            db.execute("RELEASE cog_token_swap")
            raise
        return {
            "ok": True,
            "swapped": True,
            "fingerprint": fp,
            "documents": len(rows[TABLE_DOC]),
            "rejected_count": staged["rejected_count"],
            "before": before,
            "after": report(db, scope, model_dir),
        }
    except CogTokenError as exc:
        return _fail(exc.code, exc.message, rolled_back=True, before=before)
    except Exception as exc:  # a failing snapshot or disk also fails closed
        return _fail(
            "reindex_failed", f"{type(exc).__name__}: prior index kept", rolled_back=True,
            before=before,
        )
    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)


HERMES_HELPERS = {
    "report": report,
    "install_model": install_model,
    "activate_encoder": activate_encoder,
    "stage_reindex": stage_reindex,
}


def helper_signatures() -> dict:
    """JSON-able name -> signature/summary map for the Hermes bridge."""
    import inspect

    return {
        name: {
            "signature": f"{name}{inspect.signature(fn, eval_str=True)}",
            "summary": (fn.__doc__ or "").strip().splitlines()[0],
        }
        for name, fn in HERMES_HELPERS.items()
    }


__all__: list = [
    "CogTokenError",
    "Encoder",
    "EncoderUnavailable",
    "HashContextEncoder",
    "OnnxMiniLMEncoder",
    "TokenEncoding",
    "activate_encoder",
    "bounded_search",
    "default_model_dir",
    "dispatch",
    "ensure_schema",
    "get_encoder",
    "helper_signatures",
    "index_state",
    "install_model",
    "maxsim",
    "model_state",
    "register_encoder",
    "report",
    "runtime_state",
    "stage_reindex",
]
