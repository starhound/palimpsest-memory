"""Revisioned, ACL-aware document knowledge lane.

This module stores imported evidence separately from durable memories. Source
evidence is never promoted implicitly: a reviewer must approve a proposal that
is bound to exact active source revisions.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import subprocess
import sys
import uuid
import zipfile
from datetime import datetime, timezone
from html.parser import HTMLParser

from contracts.operations import ContractError

SCHEMA_VERSION = 1
PINNED_KNOWLEDGE_SCHEMA_SHA256 = (
    "63d4b43fb3b07898f121c88384dd815abf8f6bec127e0ce8a2a9689456db7065"
)
MAX_BYTES = 12 * 1024 * 1024
MAX_TEXT = 2_000_000
MAX_UPLOAD_PREVIEW_CHARS = 2_000
MAX_CHUNKS = 1000
MAX_PAGE = 200
MAX_SYNC_ITEMS = 5000
MAX_SYNC_BYTES = 64 * 1024 * 1024
MAX_SYNC_CHUNKS = 10000
CHUNKER_VERSION = "paragraph-window-v1"
PARSER_VERSION = "bounded-docs-v1"


class KnowledgeError(ValueError):
    pass


class KnowledgeInputFailure(KnowledgeError):
    """A single source input failed a known local parsing boundary."""

    def __init__(self, *, external_id, path, reason_code):
        super().__init__("source document could not be parsed")
        self.stage = "document_parsing"
        self.reason_code = reason_code
        self.external_id = external_id
        self.path = path


class AccessDenied(PermissionError):
    pass


class KnowledgeConflict(ContractError):
    code = "source_conflict"
    status = 409


def schema_fingerprint(db):
    """Fingerprint the pinned knowledge schema objects for Store's compatibility barrier."""
    rows = db.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE lower(name) GLOB 'knowledge_*' AND sql IS NOT NULL ORDER BY type,name"
    ).fetchall()
    if not rows:
        raise KnowledgeError("knowledge schema is missing")
    payload = [
        (r["type"], r["name"], re.sub(r"\s+", " ", r["sql"]).strip()) for r in rows
    ]
    digest = hashlib.sha256(_json(payload).encode()).hexdigest()
    if digest != PINNED_KNOWLEDGE_SCHEMA_SHA256:
        raise KnowledgeError("knowledge schema DDL differs from pinned version")
    return digest


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _provider_modified_at(metadata_json):
    try:
        value = json.loads(metadata_json)
    except (TypeError, ValueError):
        return None
    modified_at = value.get("provider_modified_at") if isinstance(value, dict) else None
    if (
        not isinstance(modified_at, str)
        or len(modified_at) > 128
        or any(ord(char) < 32 or ord(char) == 127 for char in modified_at)
    ):
        return None
    return modified_at


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _citation(path, title, revision, ordinal, content_hash, content=None):
    result = {
        "path": path,
        "title": title,
        "revision": revision,
        "chunk": ordinal,
        "content_hash": content_hash,
    }
    page = re.search(r"\[Page\s+(\d+)\]", content or "")
    if page:
        result["page"] = int(page.group(1))
    return result


def _principal_key(principal):
    if principal is None:
        return None
    return {
        "agent": getattr(principal, "agent", None),
        "deployment": getattr(principal, "deployment", None),
        "workspace": getattr(principal, "workspace", None),
    }


def _normalize_acl(acl):
    grants = acl
    if not isinstance(grants, list) or len(grants) > 256:
        raise KnowledgeError("acl must contain at most 256 grants")
    clean = []
    for grant in grants:
        if not isinstance(grant, dict):
            raise KnowledgeError("acl grants must be objects")
        if set(grant) - {"workspace", "agent", "deployment"}:
            raise KnowledgeError("acl grant contains unsupported fields")
        if "workspace" not in grant or ("agent" in grant) != ("deployment" in grant):
            raise KnowledgeError(
                "grant requires workspace or agent/deployment plus workspace"
            )
        if any(
            not isinstance(value, str) or not value.strip() or len(value) > 128
            for value in grant.values()
        ):
            raise KnowledgeError(
                "acl grant values must be non-empty strings of at most 128 characters"
            )
        row = {
            k: grant[k].strip()
            for k in ("workspace", "agent", "deployment")
            if k in grant
        }
        clean.append(row)
    return sorted(clean, key=_json)


def _acl_subset(child, parent):
    return all(
        any(
            parent_grant.get("workspace") == grant.get("workspace")
            and (
                "agent" not in parent_grant
                or (
                    parent_grant.get("agent") == grant.get("agent")
                    and parent_grant.get("deployment") == grant.get("deployment")
                )
            )
            for parent_grant in parent
        )
        for grant in child
    )


def _allowed(acl_json, principal):
    key = _principal_key(principal)
    if key is None:
        return False
    for grant in json.loads(acl_json):
        if (
            grant.get("workspace")
            and grant["workspace"] == key["workspace"]
            and "agent" not in grant
        ):
            return True
        if (
            grant.get("agent") == key["agent"]
            and grant.get("deployment") == key["deployment"]
        ):
            return not grant.get("workspace") or grant["workspace"] == key["workspace"]
    return False


def source_collection_fingerprint(db, namespace, workspace, principal):
    """Bounded authorized metadata for graph resyncs, without document text."""
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='knowledge_schema'"
    ).fetchone():
        return None
    allowed, params = _acl_sql("s", principal)
    where = f"s.namespace=? AND s.workspace=? AND ({allowed})"
    totals = db.execute(
        f"SELECT count(*),COALESCE(sum(generation),0) FROM knowledge_sources s WHERE {where}",
        (namespace, workspace, *params),
    ).fetchone()
    rows = db.execute(
        f"SELECT id,generation,state FROM knowledge_sources s WHERE {where} ORDER BY id LIMIT 2000",
        (namespace, workspace, *params),
    ).fetchall()
    return {
        "sources": totals[0],
        "generation_sum": totals[1],
        "window": [tuple(row) for row in rows],
    }


def _acl_sql(alias, principal):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias):
        raise ValueError("invalid ACL SQL alias")
    if principal is None:
        return "1=1", ()
    workspace = getattr(principal, "workspace", "") or ""
    agent = getattr(principal, "agent", "") or ""
    deployment = getattr(principal, "deployment", "") or ""
    return (
        f"EXISTS (SELECT 1 FROM json_each({alias}.acl_json) grant_acl WHERE "
        "(json_extract(grant_acl.value,'$.workspace')=? AND json_extract(grant_acl.value,'$.agent') IS NULL) "
        "OR (json_extract(grant_acl.value,'$.agent')=? AND json_extract(grant_acl.value,'$.deployment')=? AND json_extract(grant_acl.value,'$.workspace')=?))",
        (workspace, agent, deployment, workspace),
    )


def memory_access_clause(db, principal, *, memory_alias="m", require_current=True):
    """SQL predicate for source-derived memories; no schema creation or read writes.

    It admits ordinary memories unchanged. A knowledge-provenance memory must
    have at least one valid source support row, and every support must retain
    active source/document authorization. `require_current=False` permits a
    retained stale revision for inspection, while disconnect/revocation still
    denies access.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", memory_alias):
        raise ValueError("invalid SQL alias")
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_schema'"
    ).fetchone()
    if not exists:
        return (
            f"COALESCE({memory_alias}.provenance_ref,'') NOT LIKE 'knowledge-proposal:%'",
            (),
        )
    principal_key = _principal_key(principal) or {}
    workspace = principal_key.get("workspace") or ""
    agent = principal_key.get("agent") or ""
    deployment = principal_key.get("deployment") or ""
    revision_state = "kr.state!='active' OR " if require_current else ""
    revision_matches = "doc.revision!=kr.revision OR " if require_current else ""
    if principal is None:
        acl = "0"
        values = ()
    else:
        acl = """NOT (
          EXISTS (SELECT 1 FROM json_each(src.acl_json) g WHERE
            (json_extract(g.value,'$.workspace')=? AND json_extract(g.value,'$.agent') IS NULL)
            OR (json_extract(g.value,'$.agent')=? AND json_extract(g.value,'$.deployment')=? AND
                json_extract(g.value,'$.workspace')=?))
          AND EXISTS (SELECT 1 FROM json_each(doc.acl_json) g WHERE
            (json_extract(g.value,'$.workspace')=? AND json_extract(g.value,'$.agent') IS NULL)
            OR (json_extract(g.value,'$.agent')=? AND json_extract(g.value,'$.deployment')=? AND
                json_extract(g.value,'$.workspace')=?))
        )"""
        values = (
            workspace,
            agent,
            deployment,
            workspace,
            workspace,
            agent,
            deployment,
            workspace,
        )
    predicate = f"""(
      COALESCE({memory_alias}.provenance_ref,'') NOT LIKE 'knowledge-proposal:%'
      OR (
        EXISTS (SELECT 1 FROM knowledge_schema WHERE version={SCHEMA_VERSION})
        AND EXISTS (
          SELECT 1 FROM knowledge_proposals kp
          WHERE kp.memory_id={memory_alias}.id AND kp.state='approved'
            AND kp.evidence_hash={memory_alias}.provenance_hash
            AND kp.statement={memory_alias}.content
            AND json_array_length(kp.evidence_json)=(SELECT count(*) FROM knowledge_memory_support ks0 WHERE ks0.memory_id={memory_alias}.id)
            AND NOT EXISTS (
              SELECT 1 FROM knowledge_memory_support ks
              LEFT JOIN knowledge_sources src ON src.id=ks.source_id
              LEFT JOIN knowledge_documents doc ON doc.id=ks.document_id
              LEFT JOIN knowledge_revisions kr ON kr.id=ks.revision_id
              LEFT JOIN knowledge_chunks ch ON ch.id=ks.chunk_id AND ch.revision_id=kr.id
              WHERE ks.memory_id={memory_alias}.id AND (
                src.id IS NULL OR src.state!='active' OR src.namespace!={memory_alias}.namespace OR src.workspace!={memory_alias}.workspace OR
                doc.id IS NULL OR doc.source_id!=src.id OR doc.state!='active' OR
                kr.id IS NULL OR kr.document_id!=doc.id OR {revision_state}
                {revision_matches}
                ch.id IS NULL OR {acl}
                OR NOT EXISTS (SELECT 1 FROM json_each(kp.evidence_json) e WHERE
                  json_extract(e.value,'$.chunk_id')=ks.chunk_id AND
                  json_extract(e.value,'$.content_hash')=ch.content_hash AND
                  json_extract(e.value,'$.revision_id')=kr.id AND
                  json_extract(e.value,'$.document_id')=doc.id AND
                  json_extract(e.value,'$.source_id')=src.id)
              )
            )
        )
      )
    )"""
    return predicate, values


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1
        elif (
            tag in {"p", "div", "li", "h1", "h2", "h3", "h4", "br", "tr"}
            and not self.hidden
        ):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1
        elif (
            tag in {"p", "div", "li", "h1", "h2", "h3", "h4", "tr"} and not self.hidden
        ):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def extract_document(content, mime):
    """Extract bounded plain text from txt/md/html/docx/pdf; never execute imports."""
    if isinstance(content, str):
        raw = content.encode("utf-8")
    elif isinstance(content, (bytes, bytearray)):
        raw = bytes(content)
    else:
        raise KnowledgeError("content must be text or bytes")
    if len(raw) > MAX_BYTES:
        raise KnowledgeError("document exceeds byte limit")
    kind = (mime or "text/plain").split(";")[0].strip().lower()
    if kind in {
        "text/plain",
        "text/markdown",
        "text/x-markdown",
        "text/csv",
        "application/json",
    }:
        text = raw.decode("utf-8-sig")
    elif kind in {"text/html", "application/xhtml+xml"}:
        parser = _HTMLText()
        parser.feed(raw.decode("utf-8-sig", errors="replace"))
        text = html.unescape("".join(parser.parts))
    elif (
        kind
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ):
        try:
            with zipfile.ZipFile(__import__("io").BytesIO(raw)) as archive:
                infos = archive.infolist()
                if (
                    len(infos) > 1000
                    or sum(info.file_size for info in infos) > MAX_TEXT * 2
                ):
                    raise KnowledgeError("docx archive expansion limit exceeded")
                if "word/document.xml" not in {info.filename for info in infos}:
                    raise KnowledgeError("docx document body missing")
                info = archive.getinfo("word/document.xml")
                if info.file_size > MAX_TEXT or (
                    info.compress_size and info.file_size / info.compress_size > 100
                ):
                    raise KnowledgeError("docx expansion limit exceeded")
                xml = archive.read("word/document.xml")
            text = html.unescape(
                re.sub(
                    r"</w:p>",
                    "\n",
                    re.sub(r"<[^>]+>", "", xml.decode("utf-8", errors="replace")),
                )
            )
        except (zipfile.BadZipFile, OSError):
            raise KnowledgeError("invalid docx document") from None
    elif kind == "application/pdf":
        try:
            import pypdf  # noqa: F401 - verify the optional parser before starting a worker
        except ImportError:
            raise KnowledgeError(
                "PDF extraction unavailable; install palimpsest-memory[documents]"
            ) from None
        worker = r"""import io,json,resource,sys
resource.setrlimit(resource.RLIMIT_CPU,(8,8))
resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
from pypdf import PdfReader
data=sys.stdin.buffer.read(12582913)
if len(data)>12582912: raise ValueError("bytes")
reader=PdfReader(io.BytesIO(data),strict=True)
if len(reader.pages)>500: raise ValueError("pages")
parts=[]; total=0
for i,page in enumerate(reader.pages):
 text=page.extract_text() or ""; total+=len(text)
 if total>2000000: raise ValueError("text")
 parts.append("[Page %d]\n%s"%(i+1,text))
sys.stdout.write(json.dumps("\n\n".join(parts),ensure_ascii=False))"""
        try:
            worker_env = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONIOENCODING": "utf-8",
            }
            # Standalone interpreters (including actions/setup-python) need
            # their loader search path. Keep this explicit allowlist so parser
            # children do not inherit engine/provider credentials.
            for name in (
                "PYTHONPATH",
                "LD_LIBRARY_PATH",
                "DYLD_LIBRARY_PATH",
                "DYLD_FALLBACK_LIBRARY_PATH",
            ):
                if name in os.environ:
                    worker_env[name] = os.environ[name]
            completed = subprocess.run(
                [sys.executable, "-c", worker],
                input=raw,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
                close_fds=True,
                env=worker_env,
            )
            if completed.returncode:
                raise KnowledgeError("PDF extraction failed within resource limits")
            text = json.loads(completed.stdout.decode("utf-8"))
        except subprocess.TimeoutExpired:
            raise KnowledgeError("PDF extraction time limit exceeded") from None
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise KnowledgeError(
                "PDF extraction failed within resource limits"
            ) from None
    else:
        raise KnowledgeError(f"unsupported document MIME type: {kind}")
    text = text.replace("\x00", "")
    if len(text) > MAX_TEXT:
        raise KnowledgeError("extracted text exceeds character limit")
    return re.sub(r"[ \t]+", " ", text).strip()


def preview_document(content, mime):
    """Return a bounded, non-persisting extraction preview and honest status."""
    kind = (mime or "text/plain").split(";")[0].strip().lower()
    try:
        text = extract_document(content, kind)
    except UnicodeError:
        return {
            "state": "unavailable",
            "reason_code": "invalid_text_encoding",
            "message": "The selected file's text encoding could not be read.",
            "format": kind,
            "preview_text": "",
            "preview_characters": 0,
            "extracted_characters": None,
            "truncated": False,
            "indexable": False,
            "page_count": None,
        }
    except KnowledgeError as exc:
        message = str(exc).lower()
        if "pdf extraction unavailable" in message:
            reason = "parser_unavailable"
            user_message = "PDF text extraction is unavailable in this engine."
        elif "time limit exceeded" in message:
            reason = "parser_timeout"
            user_message = "Text extraction exceeded the engine time limit."
        elif "unsupported document mime type" in message:
            reason = "unsupported_format"
            user_message = "This document format is not supported for extraction."
        elif "exceeds" in message or "limit" in message:
            reason = "document_limit"
            user_message = "The document exceeds the engine's extraction limits."
        elif "invalid" in message or "missing" in message:
            reason = "invalid_document"
            user_message = "The selected file is not a valid document of its reported type."
        else:
            reason = "parser_failed"
            user_message = "The engine could not extract readable text from this document."
        return {
            "state": "unavailable",
            "reason_code": reason,
            "message": user_message,
            "format": kind,
            "preview_text": "",
            "preview_characters": 0,
            "extracted_characters": None,
            "truncated": False,
            "indexable": False,
            "page_count": None,
        }

    if not text:
        return {
            "state": "empty",
            "reason_code": "no_extractable_text",
            "message": "No readable text was extracted. Image-only or scanned documents may need OCR before indexing.",
            "format": kind,
            "preview_text": "",
            "preview_characters": 0,
            "extracted_characters": 0,
            "truncated": False,
            "indexable": False,
            "page_count": None,
        }

    preview = text[:MAX_UPLOAD_PREVIEW_CHARS]
    return {
        "state": "ready",
        "reason_code": None,
        "message": None,
        "format": kind,
        "preview_text": preview,
        "preview_characters": len(preview),
        "extracted_characters": len(text),
        "extracted_text_sha256": _digest(text),
        "truncated": len(text) > len(preview),
        "indexable": True,
        # The current extractors don't return page metadata; never infer it.
        "page_count": None,
    }


def chunk_text(text):
    blocks = [x.strip() for x in re.split(r"\n\s*\n+", text) if x.strip()]
    chunks, current = [], ""
    for block in blocks:
        while len(block) > 1200:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(block[:1200])
            block = block[1200:]
        candidate = (current + "\n\n" + block).strip()
        if current and len(candidate) > 1200:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)
    if len(chunks) > MAX_CHUNKS:
        raise KnowledgeError("document chunk limit exceeded")
    return chunks


class KnowledgeSources:
    """Knowledge source operations for a Store. Call initialize explicitly on writable startup."""

    def __init__(self, store, embedding_provider=None):
        self.store = store
        self.embedding_provider = embedding_provider

    def initialize(self):
        if getattr(self.store, "read_only", False):
            raise KnowledgeError("cannot initialize source schema on read-only store")
        with self.store._connection(write=True) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS knowledge_schema(version INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS knowledge_sources(
              id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
              provider TEXT NOT NULL, label TEXT NOT NULL, acl_json TEXT NOT NULL,
              owner_json TEXT NOT NULL,
              authorization_json TEXT NOT NULL DEFAULT '{}',
              generation INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'active',
              created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
            CREATE TABLE IF NOT EXISTS knowledge_documents(
              id TEXT PRIMARY KEY, source_id TEXT NOT NULL, external_id TEXT NOT NULL,
              path TEXT NOT NULL, title TEXT NOT NULL, mime TEXT NOT NULL, revision TEXT NOT NULL,
              content_hash TEXT NOT NULL, acl_json TEXT NOT NULL, state TEXT NOT NULL,
              metadata_json TEXT NOT NULL, UNIQUE(source_id,external_id));
            CREATE TABLE IF NOT EXISTS knowledge_revisions(
              id TEXT PRIMARY KEY, document_id TEXT NOT NULL, revision TEXT NOT NULL,
              content_hash TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL,
              UNIQUE(document_id,revision));
            CREATE TABLE IF NOT EXISTS knowledge_chunks(
              id TEXT PRIMARY KEY, revision_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
              content TEXT NOT NULL, content_hash TEXT NOT NULL, parser_version TEXT NOT NULL,
              chunker_version TEXT NOT NULL, UNIQUE(revision_id,ordinal));
            CREATE TABLE IF NOT EXISTS knowledge_vectors(
              cache_key TEXT PRIMARY KEY, content_hash TEXT NOT NULL, model_id TEXT NOT NULL,
              dimension INTEGER NOT NULL, vector_json TEXT NOT NULL, scope_hash TEXT NOT NULL,
              parser_version TEXT NOT NULL, chunker_version TEXT NOT NULL, normalized INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS knowledge_vector_lookup ON knowledge_vectors(
              content_hash,model_id,scope_hash,parser_version,chunker_version,normalized);
            CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
              content,chunk_id UNINDEXED,source_id UNINDEXED,document_id UNINDEXED,revision_id UNINDEXED);
            CREATE TABLE IF NOT EXISTS knowledge_proposals(
              id TEXT PRIMARY KEY, statement TEXT NOT NULL, principal_id TEXT NOT NULL,
              state TEXT NOT NULL, evidence_json TEXT NOT NULL, evidence_hash TEXT NOT NULL,
              extractor TEXT NOT NULL, memory_id TEXT, created_at TEXT NOT NULL,
              reviewed_at TEXT, review_actor TEXT);
            CREATE TABLE IF NOT EXISTS knowledge_reviews(
              id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL, decision TEXT NOT NULL,
              reviewer_id TEXT NOT NULL, evidence_hash TEXT NOT NULL, memory_id TEXT,
              reviewed_at TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS knowledge_reviews_no_update BEFORE UPDATE ON knowledge_reviews
              BEGIN SELECT RAISE(ABORT,'knowledge review events are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS knowledge_reviews_no_delete BEFORE DELETE ON knowledge_reviews
              BEGIN SELECT RAISE(ABORT,'knowledge review events are immutable'); END;
            CREATE TABLE IF NOT EXISTS knowledge_memory_support(
              memory_id TEXT NOT NULL, source_id TEXT NOT NULL, document_id TEXT NOT NULL,
              revision_id TEXT NOT NULL, chunk_id TEXT NOT NULL, acl_json TEXT NOT NULL,
              PRIMARY KEY(memory_id,revision_id,chunk_id));
            CREATE INDEX IF NOT EXISTS knowledge_doc_source ON knowledge_documents(source_id,state);
            CREATE INDEX IF NOT EXISTS knowledge_chunk_revision ON knowledge_chunks(revision_id);
            CREATE INDEX IF NOT EXISTS knowledge_support_memory ON knowledge_memory_support(memory_id);
            """)
            row = db.execute("SELECT version FROM knowledge_schema LIMIT 1").fetchone()
            if row and row[0] != SCHEMA_VERSION:
                raise KnowledgeError("unsupported knowledge schema version")
            if not row:
                db.execute(
                    "INSERT INTO knowledge_schema(version) VALUES(?)", (SCHEMA_VERSION,)
                )
            from palimpsest.domains.storage.schema import seal_knowledge

            seal_knowledge(db)

    def _ready(self, db):
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_schema'"
        ).fetchone():
            raise KnowledgeError("knowledge source schema is not initialized")
        row = db.execute("SELECT version FROM knowledge_schema LIMIT 1").fetchone()
        if not row or row[0] != SCHEMA_VERSION:
            raise KnowledgeError("unsupported knowledge schema version")

    def _source(self, db, source_id, principal, write=False, *, allow_inactive=False):
        row = db.execute(
            "SELECT * FROM knowledge_sources WHERE id=? AND namespace=? AND workspace=?",
            (source_id, self.store.namespace, self.store.workspace),
        ).fetchone()
        workspace_admin = bool(
            row
            and write
            and getattr(principal, "role", "") == "admin"
            and principal.workspace == row["workspace"]
        )
        if not row or (
            not _allowed(row["acl_json"], principal) and not workspace_admin
        ):
            raise AccessDenied("source unavailable")
        owner = json.loads(row["owner_json"])
        is_owner = all(
            owner.get(k) == getattr(principal, k, None)
            for k in ("agent", "deployment", "workspace")
        )
        if write and (
            (row["state"] != "active" and not allow_inactive)
            or getattr(principal, "role", "") not in {"read-write", "admin"}
            or not (is_owner or workspace_admin)
        ):
            raise AccessDenied("source mutation unavailable")
        return row

    def dispatch(self, operation, args, principal=None):
        fn = getattr(self, "_op_" + operation, None)
        if fn is None:
            raise KnowledgeError("unknown knowledge operation")
        if principal is None:
            raise AccessDenied("authenticated principal required")
        if operation == "source_register":
            if getattr(principal, "role", "") not in {"read-write", "admin"}:
                raise AccessDenied("source registration unavailable")
            with self.store._connection() as db:
                initialized = bool(
                    db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_schema'"
                    ).fetchone()
                )
            if not initialized:
                self.initialize()
        return fn(args, principal)

    def preview_upload(
        self, *, content, filename, mime_type, principal, source_id=None,
        expected_generation=None,
    ):
        """Extract uploaded bytes without initializing or mutating the source store."""
        generation = None
        if source_id is not None:
            if type(expected_generation) is not int or expected_generation < 0:
                raise KnowledgeError("expected_generation must be a nonnegative integer")
            with self.store._connection() as db:
                self._ready(db)
                source = self._source(db, source_id, principal, True)
                if source["provider"] != "local":
                    raise KnowledgeError("uploads require a local source")
                if source["generation"] != expected_generation:
                    raise KnowledgeConflict("source generation conflict")
                generation = source["generation"]
        elif getattr(principal, "role", "") not in {"read-write", "admin"}:
            raise AccessDenied("source upload preview unavailable")

        result = preview_document(content, mime_type)
        extracted_text_sha256 = result.pop("extracted_text_sha256", None)
        if source_id is not None:
            # Recheck access and generation after potentially slow parsing. The
            # later source_upload CAS remains the final publication guard.
            with self.store._connection() as db:
                self._ready(db)
                source = self._source(db, source_id, principal, True)
                if source["provider"] != "local":
                    raise KnowledgeError("uploads require a local source")
                if source["generation"] != generation:
                    raise KnowledgeConflict("source generation conflict")
                if result.get("state") == "ready":
                    result["document_match"] = self._source_upload_document_match(
                        db,
                        source_id=source_id,
                        filename=filename,
                        principal=principal,
                        extracted_text_sha256=extracted_text_sha256,
                    )
        preview = {"filename": filename, **result}
        if source_id is not None:
            preview.update(source_id=source_id, generation=generation)
        return preview

    @staticmethod
    def _source_upload_document_match(
        db, *, source_id, filename, principal, extracted_text_sha256
    ):
        """Resolve one exact filename only when its document ACL allows disclosure."""
        document_acl, document_params = _acl_sql("d", principal)
        row = db.execute(
            "SELECT d.id,d.external_id,d.state,d.content_hash,r.id AS revision_id,"
            "r.revision,r.content_hash AS revision_content_hash,r.created_at "
            "FROM knowledge_documents d JOIN knowledge_sources s "
            "ON s.id=d.source_id LEFT JOIN knowledge_revisions r "
            "ON r.document_id=d.id AND r.state='active' "
            "WHERE d.source_id=? AND d.external_id=? AND s.state='active' "
            "AND d.state='active' AND "
            + document_acl
            + " ORDER BY r.created_at DESC LIMIT 1",
            (source_id, filename, *document_params),
        ).fetchone()
        if row is None:
            return {"state": "unresolved"}
        if (
            row["state"] != "active"
            or not isinstance(row["revision_id"], str)
            or not row["revision_id"]
            or not isinstance(row["revision"], str)
            or not row["revision"]
        ):
            # Do not distinguish an inaccessible/deleted match from an
            # unavailable identity; in particular, never disclose its revision.
            return {"state": "unresolved"}

        stored_hash = row["revision_content_hash"]
        if (
            isinstance(stored_hash, str)
            and re.fullmatch(r"[0-9a-f]{64}", stored_hash)
            and isinstance(extracted_text_sha256, str)
            and re.fullmatch(r"[0-9a-f]{64}", extracted_text_sha256)
        ):
            comparison = (
                "same_extracted_content"
                if hmac.compare_digest(stored_hash, extracted_text_sha256)
                else "different_extracted_content"
            )
        else:
            comparison = "unknown"
        return {
            "state": "matched",
            "document_id": row["id"],
            "revision_id": row["revision_id"],
            "revision": row["revision"],
            "indexed_at": row["created_at"],
            "content_comparison": comparison,
        }

    def _op_knowledge_status(self, args, principal):
        with self.store._connection() as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_schema'"
            ).fetchone():
                return {
                    "schema_version": None,
                    "sources": 0,
                    "documents": 0,
                    "chunks": 0,
                    "lexical_queries": "available",
                    "native_bsc": "available",
                    "embedding_provider": bool(self.embedding_provider),
                }
            self._ready(db)
            source_acl, source_params = _acl_sql("s", principal)
            base = (
                "FROM knowledge_sources s WHERE s.namespace=? AND s.workspace=? AND s.state='active' AND "
                + source_acl
            )
            source_count = db.execute(
                "SELECT count(*) " + base,
                (self.store.namespace, self.store.workspace, *source_params),
            ).fetchone()[0]
            doc_acl, doc_params = _acl_sql("d", principal)
            document_count = db.execute(
                "SELECT count(*) FROM knowledge_documents d JOIN knowledge_sources s ON s.id=d.source_id WHERE s.namespace=? AND s.workspace=? AND s.state='active' AND d.state='active' AND "
                + source_acl
                + " AND "
                + doc_acl,
                (
                    self.store.namespace,
                    self.store.workspace,
                    *source_params,
                    *doc_params,
                ),
            ).fetchone()[0]
            chunk_count = db.execute(
                "SELECT count(*) FROM knowledge_chunks c JOIN knowledge_revisions r ON r.id=c.revision_id JOIN knowledge_documents d ON d.id=r.document_id JOIN knowledge_sources s ON s.id=d.source_id WHERE s.namespace=? AND s.workspace=? AND s.state='active' AND d.state='active' AND r.state='active' AND d.revision=r.revision AND "
                + source_acl
                + " AND "
                + doc_acl,
                (
                    self.store.namespace,
                    self.store.workspace,
                    *source_params,
                    *doc_params,
                ),
            ).fetchone()[0]
            return {
                "schema_version": SCHEMA_VERSION,
                "sources": source_count,
                "documents": document_count,
                "chunks": chunk_count,
                "truncated": False,
                "lexical_queries": "available",
                "native_bsc": "available",
                "embedding_provider": bool(self.embedding_provider),
            }

    def _op_source_register(self, args, principal):
        provider = args.get("provider", "local")
        if provider != "local":
            raise KnowledgeError(
                "external providers require an authorized connector attachment"
            )
        label = args.get("label", "Imported source")
        if not isinstance(label, str) or not label.strip() or len(label) > 160:
            raise KnowledgeError("label must contain 1 to 160 characters")
        acl = _normalize_acl(args.get("acl", []))
        owner = {
            "agent": principal.agent,
            "deployment": principal.deployment,
            "workspace": principal.workspace,
        }
        acl = [owner] + [grant for grant in acl if grant != owner]
        if not _allowed(_json(acl), principal) or getattr(
            principal, "role", ""
        ) not in {"read-write", "admin"}:
            raise AccessDenied("source registration unavailable")
        source_id = str(uuid.uuid4())
        with self.store._connection(write=True) as db:
            self._ready(db)
            db.execute(
                "INSERT INTO knowledge_sources(id,namespace,workspace,provider,label,acl_json,owner_json) VALUES(?,?,?,?,?,?,?)",
                (
                    source_id,
                    self.store.namespace,
                    self.store.workspace,
                    provider,
                    label.strip(),
                    _json(acl),
                    _json(owner),
                ),
            )
        return {"source_id": source_id, "state": "active", "generation": 0}

    def register_attached_source(self, *, receipt, label, acl=None, principal):
        """Internal connector hook; receipt must come from the server-side consent broker."""
        if not isinstance(receipt, dict) or not isinstance(
            receipt.get("provider"), str
        ):
            raise AccessDenied("connector authorization receipt required")
        if getattr(principal, "role", "") not in {"read-write", "admin"}:
            raise AccessDenied("source attachment unavailable")
        identity = receipt.get("principal") or {}
        if any(
            identity.get(k) != getattr(principal, k, None)
            for k in ("agent", "deployment", "workspace")
        ):
            raise AccessDenied("connector receipt principal mismatch")
        provider = receipt["provider"]
        if provider not in {
            "google_drive",
            "onedrive",
            "github",
            "gitlab",
            "local_git",
            "rclone",
        }:
            raise KnowledgeError("unsupported connector provider")
        if (
            not receipt.get("external_account_id")
            or not receipt.get("authorized_at")
            or not receipt.get("method")
            or not receipt.get("credential_ref")
        ):
            raise KnowledgeError("incomplete connector authorization receipt")
        if not isinstance(label, str) or not label.strip() or len(label) > 160:
            raise KnowledgeError("label must contain 1 to 160 characters")
        grants = _normalize_acl(acl or [])
        owner = {
            "agent": principal.agent,
            "deployment": principal.deployment,
            "workspace": principal.workspace,
        }
        grants = [owner] + [grant for grant in grants if grant != owner]
        safe_receipt = {
            key: receipt[key]
            for key in ("external_account_id", "authorized_at", "method", "scopes")
            if key in receipt
        }
        source_id = str(uuid.uuid4())
        with self.store._connection(write=True) as db:
            self._ready(db)
            db.execute(
                "INSERT INTO knowledge_sources(id,namespace,workspace,provider,label,acl_json,owner_json,authorization_json) VALUES(?,?,?,?,?,?,?,?)",
                (
                    source_id,
                    self.store.namespace,
                    self.store.workspace,
                    provider,
                    label,
                    _json(grants),
                    _json(owner),
                    _json(safe_receipt),
                ),
            )
        return {"source_id": source_id, "state": "active", "generation": 0}

    def _op_source_disconnect(self, args, principal):
        with self.store._connection(write=True) as db:
            self._ready(db)
            source = self._source(
                db, args.get("source_id"), principal, True, allow_inactive=True
            )
            if source["state"] == "disconnected":
                return {"source_id": source["id"], "state": "disconnected"}
            db.execute(
                "UPDATE knowledge_sources SET state='disconnected',generation=generation+1 WHERE id=?",
                (source["id"],),
            )
        return {"source_id": source["id"], "state": "disconnected"}

    def _op_source_acl_update(self, args, principal):
        """Apply the legacy source ACL contract without widening existing grants."""
        return self._change_source_acl(args, principal, reviewed=False)

    def _op_source_access_apply(self, args, principal):
        """Apply an explicitly reviewed attached-source access change with CAS."""
        return self._change_source_acl(args, principal, reviewed=True)

    def _change_source_acl(self, args, principal, *, reviewed):
        acl = _normalize_acl(args.get("acl", []))
        with self.store._connection(write=True) as db:
            self._ready(db)
            source = self._source(db, args.get("source_id"), principal, True)
            owner = {
                "agent": principal.agent,
                "deployment": principal.deployment,
                "workspace": principal.workspace,
            }
            acl = [owner] + [grant for grant in acl if grant != owner]
            binding_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_account_bindings'"
            ).fetchone()
            binding = None
            if binding_table:
                owner_key = (
                    f"{principal.workspace}\x1f{principal.agent}\x1f{principal.deployment}"
                )
                binding = db.execute(
                    "SELECT binding_id,share_with_workspace,generation FROM source_account_bindings WHERE source_id=? AND owner_key=?",
                    (source["id"], owner_key),
                ).fetchone()

            if reviewed and not binding:
                raise AccessDenied("reviewed access changes require an attached source")

            expected_generation = args.get("expected_generation")
            if reviewed and (
                type(expected_generation) is not int or expected_generation < 0
            ):
                raise KnowledgeError(
                    "expected_generation is required for reviewed source access changes"
                )
            if expected_generation is not None:
                if type(expected_generation) is not int or expected_generation < 0:
                    raise KnowledgeError(
                        "expected_generation must be a non-negative integer"
                    )
                if expected_generation != source["generation"]:
                    raise KnowledgeConflict("source generation changed")

            workspace_grant = {"workspace": principal.workspace}
            current_acl = json.loads(source["acl_json"])
            if binding:
                if reviewed:
                    if any(grant not in (owner, workspace_grant) for grant in acl):
                        raise AccessDenied(
                            "attached source access is limited to its owner or workspace"
                        )
                elif (
                    any(grant not in (owner, workspace_grant) for grant in acl)
                    or not _acl_subset(acl, current_acl)
                ):
                    raise AccessDenied(
                        "legacy attached source access updates cannot widen grants"
                    )
                share_with_workspace = workspace_grant in acl
                desired_acl = [owner]
                if share_with_workspace:
                    desired_acl.append(workspace_grant)
                changed = desired_acl != current_acl
                if changed:
                    generation = source["generation"] + 1
                    db.execute(
                        "UPDATE knowledge_sources SET acl_json=?,generation=? WHERE id=? AND generation=?",
                        (_json(desired_acl), generation, source["id"], source["generation"]),
                    )
                    if db.execute("SELECT changes()").fetchone()[0] != 1:
                        raise KnowledgeConflict("source generation changed")
                    db.execute(
                        "UPDATE source_account_bindings SET share_with_workspace=?,generation=?,updated_at=? WHERE source_id=? AND owner_key=?",
                        (
                            int(share_with_workspace),
                            generation,
                            datetime.now(timezone.utc).isoformat(),
                            source["id"],
                            owner_key,
                        ),
                    )
                    if db.execute("SELECT changes()").fetchone()[0] != 1:
                        raise KnowledgeConflict("source account binding changed")
                else:
                    generation = source["generation"]
                acl = desired_acl
            else:
                if not _acl_subset(acl, current_acl):
                    raise AccessDenied("updated ACL cannot exceed current source grants")
                changed = acl != current_acl
                if changed:
                    generation = source["generation"] + 1
                    db.execute(
                        "UPDATE knowledge_sources SET acl_json=?,generation=? WHERE id=? AND generation=?",
                        (_json(acl), generation, source["id"], source["generation"]),
                    )
                    if db.execute("SELECT changes()").fetchone()[0] != 1:
                        raise KnowledgeConflict("source generation changed")
                else:
                    generation = source["generation"]

            doc_acl, doc_params = _acl_sql("d", principal)
            document_count = db.execute(
                "SELECT count(*) FROM knowledge_documents d WHERE d.source_id=? AND d.state='active' AND "
                + doc_acl,
                (source["id"], *doc_params),
            ).fetchone()[0]
        return {
            "source_id": source["id"],
            "generation": generation,
            "state": "active",
            "workspace_access": workspace_grant in acl if binding else None,
            "document_count": document_count,
            "applied": generation != source["generation"],
        }

    def sync_with_finalizer(
        self, args, principal, finalizer, *, internal_deletion_limit=None
    ):
        """Internal hook for connector cursor CAS in the source publication transaction."""
        if not callable(finalizer):
            raise TypeError("finalizer must be callable")
        return self._op_source_sync(
            args,
            principal,
            finalizer=finalizer,
            internal_deletion_limit=internal_deletion_limit,
        )

    def _attached_owner(self, db, source_id, expected_generation, principal):
        source = self._source(db, source_id, principal, True, allow_inactive=True)
        owner = json.loads(source["owner_json"])
        if source["provider"] == "local" or not all(
            owner.get(key) == getattr(principal, key, None)
            for key in ("agent", "deployment", "workspace")
        ):
            raise AccessDenied("attached source owner required")
        if type(expected_generation) is not int:
            raise KnowledgeError("expected_generation must be an integer")
        if (
            source["generation"] != expected_generation
            or source["state"] == "disconnected"
        ):
            raise KnowledgeConflict("attached source generation changed")
        return source

    def suspend_attached_source(self, source_id, expected_generation, principal):
        """Internal provider-denial hook; retain records but close every data gate."""
        with self.store._connection(write=True) as db:
            source = self._attached_owner(db, source_id, expected_generation, principal)
            generation = source["generation"]
            if source["state"] != "access_lost":
                generation += 1
                db.execute(
                    "UPDATE knowledge_sources SET state='access_lost',generation=? WHERE id=?",
                    (generation, source_id),
                )
            return {
                "source_id": source_id,
                "generation": generation,
                "state": "access_lost",
            }

    def resume_attached_source(self, db, source_id, expected_generation, principal):
        """Join successful verified fetch publication; never commit a resume alone."""
        if (
            not db.in_transaction
            or getattr(self.store._transaction_state, "connection", None) is not db
        ):
            raise KnowledgeError("source resume requires the publication transaction")
        source = self._attached_owner(db, source_id, expected_generation, principal)
        if source["state"] == "access_lost":
            db.execute(
                "UPDATE knowledge_sources SET state='active' WHERE id=?", (source_id,)
            )

    def _prepare_vectors(self, prepared):
        """Return cache entries keyed by exact scoped chunk input and truthful call counts."""
        if self.embedding_provider is None:
            return {}, 0, 0
        metadata = getattr(self.embedding_provider, "metadata", {})
        model_id = metadata.get("model_id") if isinstance(metadata, dict) else None
        dimension = metadata.get("dimension") if isinstance(metadata, dict) else None
        if not isinstance(model_id, str) or not model_id:
            raise KnowledgeError(
                "configured embedding provider must expose metadata.model_id"
            )
        from palimpsest.domains.vectors.vector_identity import batch_vectors

        scopes = {}
        for item, _, _, _, chunks in prepared:
            acl = item.get("acl_normalized", [])
            scope = _digest(
                _json(
                    {
                        "namespace": self.store.namespace,
                        "workspace": self.store.workspace,
                        "acl": acl,
                    }
                )
            )
            for chunk in chunks or []:
                content_hash = _digest(chunk)
                key = (content_hash, scope, PARSER_VERSION, CHUNKER_VERSION)
                scopes.setdefault(key, chunk)
        found, missing = {}, {}
        with self.store._connection() as db:
            for key, text in scopes.items():
                content_hash, scope, parser, chunker = key
                sql = "SELECT dimension,vector_json,cache_key FROM knowledge_vectors WHERE content_hash=? AND model_id=? AND scope_hash=? AND parser_version=? AND chunker_version=? AND normalized=1"
                params = [content_hash, model_id, scope, parser, chunker]
                if type(dimension) is int:
                    sql += " AND dimension=?"
                    params.append(dimension)
                row = db.execute(sql + " ORDER BY dimension LIMIT 1", params).fetchone()
                if row:
                    try:
                        vector = batch_vectors(
                            type(
                                "Batch",
                                (),
                                {
                                    "model_id": model_id,
                                    "dimension": row["dimension"],
                                    "vectors": [json.loads(row["vector_json"])],
                                    "normalized": True,
                                },
                            )(),
                            1,
                            model=model_id,
                            dimension=row["dimension"],
                        )[0]
                        found[key] = {
                            "cache_key": row["cache_key"],
                            "vector": vector,
                            "dimension": row["dimension"],
                            "model_id": model_id,
                            "content_hash": content_hash,
                            "scope_hash": scope,
                        }
                    except (ValueError, TypeError):
                        missing[key] = text
                else:
                    missing[key] = text
        calls = 0
        if missing:
            missing_items = list(missing.items())
            for start in range(0, len(missing_items), 1000):
                group = missing_items[start : start + 1000]
                batch = self.embedding_provider.embed([text for _, text in group])
                calls += 1
                vectors = batch_vectors(
                    batch, len(group), model=model_id, dimension=dimension
                )
                for (key, _), vector in zip(group, vectors, strict=False):
                    content_hash, scope, parser, chunker = key
                    identity = {
                        "namespace": self.store.namespace,
                        "workspace": self.store.workspace,
                        "content_hash": content_hash,
                        "scope_hash": scope,
                        "model_id": batch.model_id,
                        "dimension": batch.dimension,
                        "normalized": True,
                        "parser_version": parser,
                        "chunker_version": chunker,
                    }
                    cache_key = _digest(_json(identity))
                    found[key] = {
                        "cache_key": cache_key,
                        "vector": vector,
                        "dimension": batch.dimension,
                        "model_id": batch.model_id,
                        "content_hash": content_hash,
                        "scope_hash": scope,
                        "parser_version": parser,
                        "chunker_version": chunker,
                    }
        return found, calls, len(scopes) - len(missing)

    def _op_source_sync(
        self, args, principal, finalizer=None, internal_deletion_limit=None
    ):
        source_id = args.get("source_id")
        expected = args.get("expected_generation")
        with self.store._connection() as read_db:
            self._ready(read_db)
            source_check = self._source(read_db, source_id, principal, True)
            source_acl = source_check["acl_json"]
            if type(expected) is not int:
                raise KnowledgeError("expected_generation must be an integer")
            if expected != source_check["generation"]:
                raise KnowledgeConflict("source generation conflict")
        items = args.get("items")
        replace_missing = args.get("replace_missing", False)
        if type(replace_missing) is not bool:
            raise KnowledgeError("replace_missing must be boolean")
        if not isinstance(items, list):
            raise KnowledgeError("items must be a bounded list")
        item_limit = MAX_SYNC_ITEMS
        if internal_deletion_limit is not None:
            deletion_items = [
                item
                for item in items
                if isinstance(item, dict) and item.get("deleted") is True
            ]
            content_items = len(items) - len(deletion_items)
            if (
                type(internal_deletion_limit) is not int
                or internal_deletion_limit < MAX_SYNC_ITEMS
                or internal_deletion_limit > 20000
                or not callable(finalizer)
                or len(deletion_items) > internal_deletion_limit
                or content_items > MAX_SYNC_ITEMS
                or len(deletion_items) + content_items != len(items)
            ):
                raise KnowledgeError("internal deletion batch is invalid")
            item_limit = internal_deletion_limit + MAX_SYNC_ITEMS
        if len(items) > item_limit:
            raise KnowledgeError("items must be a bounded list")
        prepared = []
        total_bytes = 0
        total_chunks = 0
        for item in items:
            if not isinstance(item, dict):
                raise KnowledgeError("source item must be an object")
            external = item.get("external_id", item.get("source_key"))
            revision = item.get("revision")
            if not isinstance(external, str) or not external or len(external) > 1024:
                raise KnowledgeError("external_id is required and bounded")
            deleted = item.get("deleted", False)
            if type(deleted) is not bool:
                raise KnowledgeError("deleted must be boolean")
            if deleted:
                if revision is None:
                    revision = "deleted"
                if (
                    not isinstance(revision, str)
                    or not revision
                    or len(revision) > 4096
                ):
                    raise KnowledgeError("revision must be bounded")
                prepared.append((item, external, revision, None, None))
                continue
            if not isinstance(revision, str) or not revision or len(revision) > 4096:
                raise KnowledgeError("revision is required and bounded")
            content = item.get("content")
            if isinstance(content, str):
                total_bytes += len(content.encode("utf-8"))
            elif isinstance(content, (bytes, bytearray)):
                total_bytes += len(content)
            else:
                raise KnowledgeError("content must be text or bytes")
            if total_bytes > MAX_SYNC_BYTES:
                raise KnowledgeError("source sync exceeds total byte limit")
            acl = _normalize_acl(item.get("acl", []))
            if not acl:
                acl = json.loads(source_acl)
            elif not _acl_subset(acl, json.loads(source_acl)):
                raise AccessDenied("document ACL cannot exceed source grants")
            if not _allowed(_json(acl), principal):
                raise AccessDenied("document ACL excludes syncing principal")
            mime = item.get("mime", item.get("mime_type", "text/plain"))
            path = item.get("path", external)
            title = item.get("title", path)
            metadata_value = item.get("metadata", {})
            provider_modified_at = item.get("modified_at")
            if isinstance(metadata_value, dict):
                # This field is reserved for the connector's top-level timestamp;
                # arbitrary provider metadata cannot claim it on its own.
                metadata_value = {
                    key: value
                    for key, value in metadata_value.items()
                    if key != "provider_modified_at"
                }
            if (
                isinstance(metadata_value, dict)
                and isinstance(provider_modified_at, str)
                and len(provider_modified_at) <= 128
                and not any(ord(char) < 32 or ord(char) == 127 for char in provider_modified_at)
            ):
                metadata_value = {
                    **metadata_value,
                    "provider_modified_at": provider_modified_at,
                }
            try:
                metadata_size = len(_json(metadata_value))
            except (TypeError, ValueError):
                metadata_size = 32769
            if (
                not isinstance(path, str)
                or len(path) > 2048
                or not isinstance(title, str)
                or len(title) > 512
                or not isinstance(mime, str)
                or not mime.strip()
                or len(mime) > 128
                or not isinstance(metadata_value, dict)
                or metadata_size > 32768
            ):
                raise KnowledgeError("source metadata exceeds field limits")
            item["metadata_normalized"] = metadata_value
            try:
                text = extract_document(content, mime)
            except KnowledgeError as exc:
                message = str(exc).lower()
                if "pdf extraction unavailable" in message:
                    reason_code = "parser_unavailable"
                elif "time limit exceeded" in message:
                    reason_code = "parser_timeout"
                elif "pdf extraction failed" in message:
                    reason_code = "parser_failed"
                elif "unsupported document mime type" in message:
                    reason_code = "unsupported_format"
                elif "exceeds" in message or "limit" in message:
                    reason_code = "document_limit"
                elif "invalid" in message or "missing" in message:
                    reason_code = "invalid_document"
                else:
                    reason_code = "document_parse_failed"
                raise KnowledgeInputFailure(
                    external_id=external,
                    path=path,
                    reason_code=reason_code,
                ) from None
            except UnicodeError:
                raise KnowledgeInputFailure(
                    external_id=external,
                    path=path,
                    reason_code="invalid_text_encoding",
                ) from None
            chunks = chunk_text(text)
            total_chunks += len(chunks)
            if total_chunks > MAX_SYNC_CHUNKS:
                raise KnowledgeError("source sync exceeds total chunk limit")
            item["acl_normalized"] = acl
            prepared.append((item, external, revision, text, chunks))
        vector_cache, embedding_calls, reused_vectors = self._prepare_vectors(prepared)
        reused = created = withdrawn = 0
        with self.store._connection(write=True) as db:
            self._ready(db)
            source = self._source(db, source_id, principal, True)
            if type(expected) is not int:
                raise KnowledgeError("expected_generation must be an integer")
            if expected != source["generation"]:
                raise KnowledgeConflict("source generation conflict")
            # Fully prepare all payloads before the transaction; publish one generation atomically.
            present = {external for _, external, _, _, _ in prepared}
            if replace_missing:
                current = db.execute(
                    "SELECT id,external_id FROM knowledge_documents WHERE source_id=? AND state='active'",
                    (source_id,),
                ).fetchall()
                for old_doc in current:
                    if old_doc["external_id"] not in present:
                        db.execute(
                            "UPDATE knowledge_documents SET state='withdrawn' WHERE id=?",
                            (old_doc["id"],),
                        )
                        db.execute(
                            "UPDATE knowledge_revisions SET state='withdrawn' WHERE document_id=?",
                            (old_doc["id"],),
                        )
                        withdrawn += 1
            for item, external, revision, text, chunks in prepared:
                doc = db.execute(
                    "SELECT * FROM knowledge_documents WHERE source_id=? AND external_id=?",
                    (source_id, external),
                ).fetchone()
                if item.get("deleted"):
                    if doc:
                        db.execute(
                            "UPDATE knowledge_documents SET state='withdrawn' WHERE id=?",
                            (doc["id"],),
                        )
                        db.execute(
                            "UPDATE knowledge_revisions SET state='withdrawn' WHERE document_id=?",
                            (doc["id"],),
                        )
                        withdrawn += 1
                    continue
                item_acl = _normalize_acl(item.get("acl", []))
                if not item_acl:
                    item_acl = json.loads(source["acl_json"])
                elif not _acl_subset(item_acl, json.loads(source["acl_json"])):
                    raise AccessDenied("document ACL cannot exceed source grants")
                acl = _json(item_acl)
                digest = _digest(text)
                doc_id = doc["id"] if doc else str(uuid.uuid4())
                if doc:
                    prior = db.execute(
                        "SELECT content_hash FROM knowledge_revisions WHERE document_id=? AND revision=?",
                        (doc_id, revision),
                    ).fetchone()
                    if prior:
                        if prior["content_hash"] != digest:
                            raise KnowledgeConflict(
                                "source revision conflicts with indexed content"
                            )
                        db.execute(
                            "UPDATE knowledge_revisions SET state='stale' WHERE document_id=? AND state='active' AND revision!=?",
                            (doc_id, revision),
                        )
                        db.execute(
                            "UPDATE knowledge_revisions SET state='active' WHERE document_id=? AND revision=?",
                            (doc_id, revision),
                        )
                        db.execute(
                            "UPDATE knowledge_documents SET path=?,title=?,mime=?,revision=?,content_hash=?,acl_json=?,state='active',metadata_json=? WHERE id=?",
                            (
                                item.get("path", external),
                                item.get("title", item.get("path", external)),
                                item.get("mime", item.get("mime_type", "text/plain")),
                                revision,
                                digest,
                                acl,
                                _json(item.get("metadata_normalized", item.get("metadata", {}))),
                                doc_id,
                            ),
                        )
                        reused += len(chunks)
                        continue
                db.execute(
                    "INSERT INTO knowledge_documents(id,source_id,external_id,path,title,mime,revision,content_hash,acl_json,state,metadata_json) VALUES(?,?,?,?,?,?,?,?,?,'active',?) ON CONFLICT(source_id,external_id) DO UPDATE SET path=excluded.path,title=excluded.title,mime=excluded.mime,revision=excluded.revision,content_hash=excluded.content_hash,acl_json=excluded.acl_json,state='active',metadata_json=excluded.metadata_json",
                    (
                        doc_id,
                        source_id,
                        external,
                        item.get("path", external),
                        item.get("title", item.get("path", external)),
                        item.get("mime", item.get("mime_type", "text/plain")),
                        revision,
                        digest,
                        acl,
                        _json(item.get("metadata_normalized", item.get("metadata", {}))),
                    ),
                )
                db.execute(
                    "UPDATE knowledge_revisions SET state='stale' WHERE document_id=? AND state='active'",
                    (doc_id,),
                )
                rid = str(uuid.uuid4())
                db.execute(
                    "INSERT INTO knowledge_revisions(id,document_id,revision,content_hash,state,created_at) VALUES(?,?,?,?,'active',strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                    (rid, doc_id, revision, digest),
                )
                old = {
                    r["content_hash"]
                    for r in db.execute(
                        "SELECT c.content_hash FROM knowledge_chunks c JOIN knowledge_revisions r ON r.id=c.revision_id WHERE r.document_id=?",
                        (doc_id,),
                    )
                }
                for ordinal, content in enumerate(chunks):
                    ch = _digest(content)
                    cid = str(uuid.uuid4())
                    cursor = db.execute(
                        "INSERT INTO knowledge_chunks(id,revision_id,ordinal,content,content_hash,parser_version,chunker_version) VALUES(?,?,?,?,?,?,?)",
                        (
                            cid,
                            rid,
                            ordinal,
                            content,
                            ch,
                            PARSER_VERSION,
                            CHUNKER_VERSION,
                        ),
                    )
                    db.execute(
                        "INSERT INTO knowledge_fts(rowid,content,chunk_id,source_id,document_id,revision_id) VALUES(?,?,?,?,?,?)",
                        (cursor.lastrowid, content, cid, source_id, doc_id, rid),
                    )
                    cache = vector_cache.get(
                        (
                            ch,
                            _digest(
                                _json(
                                    {
                                        "namespace": self.store.namespace,
                                        "workspace": self.store.workspace,
                                        "acl": _normalize_acl(item.get("acl", []))
                                        or json.loads(source["acl_json"]),
                                    }
                                )
                            ),
                            PARSER_VERSION,
                            CHUNKER_VERSION,
                        )
                    )
                    if cache:
                        db.execute(
                            "INSERT OR IGNORE INTO knowledge_vectors(cache_key,content_hash,model_id,dimension,vector_json,scope_hash,parser_version,chunker_version,normalized) VALUES(?,?,?,?,?,?,?,?,1)",
                            (
                                cache["cache_key"],
                                cache["content_hash"],
                                cache["model_id"],
                                cache["dimension"],
                                _json(cache["vector"]),
                                cache["scope_hash"],
                                cache.get("parser_version", PARSER_VERSION),
                                cache.get("chunker_version", CHUNKER_VERSION),
                            ),
                        )
                    if ch in old:
                        reused += 1
                    else:
                        created += 1
                # Evidence-bound proposals tied to prior revision must be reviewed again.
                for proposal in db.execute(
                    "SELECT id,evidence_json FROM knowledge_proposals WHERE state='pending'"
                ).fetchall():
                    if any(
                        ev.get("document_id") == doc_id
                        for ev in json.loads(proposal["evidence_json"])
                    ):
                        db.execute(
                            "UPDATE knowledge_proposals SET state='stale' WHERE id=?",
                            (proposal["id"],),
                        )
            generation = source["generation"] + 1
            db.execute(
                "UPDATE knowledge_sources SET generation=? WHERE id=?",
                (generation, source_id),
            )
            result = {
                "source_id": source_id,
                "generation": generation,
                "documents": len(prepared),
                "new_chunks": created,
                "reused_chunks": reused,
                "reused_vectors": reused_vectors,
                "withdrawn_documents": withdrawn,
                "embedding_calls": embedding_calls,
                "native_bsc_computations": 0,
            }
            if finalizer is not None:
                finalizer(db, source, result)
        return result

    def _document_rows(self, db, source_id, principal):
        source_acl, source_params = _acl_sql("s", principal)
        doc_acl, doc_params = _acl_sql("d", principal)
        rows = db.execute(
            "SELECT d.* FROM knowledge_documents d JOIN knowledge_sources s ON s.id=d.source_id WHERE d.source_id=? AND d.state='active' AND s.state='active' AND "
            + source_acl
            + " AND "
            + doc_acl
            + " ORDER BY d.path,d.id LIMIT ?",
            (source_id, *source_params, *doc_params, MAX_PAGE + 1),
        ).fetchall()
        return rows[:MAX_PAGE]

    def _op_source_list(self, args, principal):
        with self.store._connection() as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_schema'"
            ).fetchone():
                return {"sources": [], "truncated": False}
            self._ready(db)
            source_acl, source_params = _acl_sql("s", principal)
            total = db.execute(
                "SELECT count(*) FROM knowledge_sources s WHERE s.namespace=? AND s.workspace=? AND "
                + source_acl,
                (self.store.namespace, self.store.workspace, *source_params),
            ).fetchone()[0]
            rows = db.execute(
                "SELECT * FROM knowledge_sources s WHERE s.namespace=? AND s.workspace=? AND "
                + source_acl
                + " ORDER BY s.label,s.id LIMIT ?",
                (
                    self.store.namespace,
                    self.store.workspace,
                    *source_params,
                    MAX_PAGE + 1,
                ),
            ).fetchall()
            output = []
            doc_acl, doc_params = _acl_sql("d", principal)
            for r in rows[:MAX_PAGE]:
                docs = (
                    db.execute(
                        "SELECT count(*) FROM knowledge_documents d WHERE d.source_id=? AND d.state='active' AND "
                        + doc_acl,
                        (r["id"], *doc_params),
                    ).fetchone()[0]
                    if r["state"] == "active"
                    else 0
                )
                output.append(
                    {
                        "source_id": r["id"],
                        "provider": r["provider"],
                        "label": r["label"][:160],
                        "state": r["state"],
                        "generation": r["generation"],
                        "documents": docs,
                        "documents_truncated": False,
                    }
                )
            return {
                "sources": output,
                "total_sources": total,
                "truncated": total > MAX_PAGE,
            }

    def _op_source_documents(self, args, principal):
        limit = args.get("limit", MAX_PAGE)
        offset = args.get("offset", 0)
        if (
            type(limit) is not int
            or not 1 <= limit <= MAX_PAGE
            or type(offset) is not int
            or not 0 <= offset <= 1_000_000
        ):
            raise KnowledgeError("invalid source document page")
        with self.store._connection() as db:
            self._ready(db)
            src = self._source(db, args.get("source_id"), principal)
            doc_acl, doc_params = _acl_sql("d", principal)
            rows = db.execute(
                "SELECT d.* FROM knowledge_documents d JOIN knowledge_sources s ON s.id=d.source_id WHERE d.source_id=? AND d.state='active' AND s.state='active' AND "
                + doc_acl
                + " ORDER BY d.path,d.id LIMIT ? OFFSET ?",
                (src["id"], *doc_params, limit + 1, offset),
            ).fetchall()
            selected = rows[:limit]
            document_count = db.execute(
                "SELECT count(*) FROM knowledge_documents d JOIN knowledge_sources s ON s.id=d.source_id WHERE d.source_id=? AND d.state='active' AND s.state='active' AND "
                + doc_acl,
                (src["id"], *doc_params),
            ).fetchone()[0]
            return {
                "source_id": src["id"],
                "document_count": document_count,
                "document_count_complete": True,
                "documents": [
                    {
                        "document_id": r["id"],
                        "index_status": r["state"],
                        "external_id": r["external_id"],
                        "path": r["path"][:512],
                        "title": r["title"][:160],
                        "mime": r["mime"],
                        "revision": r["revision"],
                        "content_hash": r["content_hash"],
                        "modified_at": _provider_modified_at(r["metadata_json"]),
                    }
                    for r in selected
                ],
                "offset": offset,
                "next_offset": offset + limit if len(rows) > limit else None,
                "truncated": len(rows) > limit,
            }

    def _op_source_inspect(self, args, principal):
        result = self._op_source_documents(args, principal)
        return {**result, "state": self._op_source_state(args, principal)}

    def _op_source_refresh_history(self, args, principal):
        source_id = args.get("source_id")
        limit = args.get("limit", 10)
        if not isinstance(source_id, str) or not source_id or len(source_id) > 256:
            raise KnowledgeError("invalid source id")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise KnowledgeError("refresh history limit must be between 1 and 20")
        from .source_refresh import refresh_history

        with self.store._connection() as db:
            self._ready(db)
            source = self._source(db, source_id, principal)
            history = refresh_history(db, source["id"], limit)
            owner = json.loads(source["owner_json"])
            is_source_owner = all(
                owner.get(key) == getattr(principal, key, None)
                for key in ("agent", "deployment", "workspace")
            )
            if not is_source_owner:
                # Run metrics summarize the whole source, while document ACLs may
                # remain narrower than the source ACL. Never vary this redaction
                # based on whether hidden documents exist.
                history["runs"] = [
                    {**run, "metrics": {}} for run in history["runs"]
                ]
            return history

    def _op_source_state(self, args, principal):
        with self.store._connection() as db:
            src = self._source(db, args.get("source_id"), principal)
            return {
                "provider": src["provider"],
                "label": src["label"],
                "state": src["state"],
                "generation": src["generation"],
            }

    def _op_source_document(self, args, principal):
        with self.store._connection() as db:
            self._ready(db)
            doc = db.execute(
                "SELECT d.*,s.id AS source_id,s.acl_json AS source_acl FROM knowledge_documents d JOIN knowledge_sources s ON s.id=d.source_id WHERE d.id=? AND d.state='active' AND s.state='active'",
                (args.get("document_id"),),
            ).fetchone()
            if (
                not doc
                or not _allowed(doc["source_acl"], principal)
                or not _allowed(doc["acl_json"], principal)
            ):
                raise AccessDenied("document unavailable")
            rows = db.execute(
                "SELECT c.* FROM knowledge_chunks c JOIN knowledge_revisions r ON r.id=c.revision_id WHERE r.document_id=? AND r.state='active' ORDER BY c.ordinal",
                (doc["id"],),
            ).fetchall()
            return {
                "document_id": doc["id"],
                "source_id": doc["source_id"],
                "path": doc["path"],
                "title": doc["title"],
                "revision": doc["revision"],
                "content_hash": doc["content_hash"],
                "revision_id": rows[0]["revision_id"] if rows else None,
                "chunks": [
                    {
                        "chunk_id": r["id"],
                        "revision_id": r["revision_id"],
                        "ordinal": r["ordinal"],
                        "content": r["content"],
                        "content_hash": r["content_hash"],
                        "citation": {
                            **_citation(
                                doc["path"],
                                doc["title"],
                                doc["revision"],
                                r["ordinal"],
                                r["content_hash"],
                                r["content"],
                            ),
                            "source_id": doc["source_id"],
                            "document_id": doc["id"],
                        },
                    }
                    for r in rows
                ],
            }

    def _op_source_search(self, args, principal):
        query = args.get("query", "")
        if not isinstance(query, str) or not query.strip() or len(query) > 4096:
            raise KnowledgeError("query must be non-empty and bounded")
        limit = args.get("limit", 5)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise KnowledgeError("limit must be between 1 and 50")
        terms = list(dict.fromkeys(re.findall(r"\w+", query.lower())))[:32]
        if not terms:
            return {
                "results": [],
                "retrieval_status": "insufficient_evidence",
                "native_bsc_status": "not_run",
                "native_bsc_computations": 0,
                "embedding_calls": 0,
                "learned_semantics": False,
                "truncated": False,
            }
        match = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
        with self.store._connection() as db:
            self._ready(db)
            source_acl, source_params = _acl_sql("s", principal)
            document_acl, document_params = _acl_sql("d", principal)
            sql = (
                """SELECT c.*,r.revision,d.id document_id,d.path,d.title,s.id source_id,bm25(knowledge_fts) AS rank
              FROM knowledge_fts
              JOIN knowledge_chunks c ON c.rowid=knowledge_fts.rowid
              JOIN knowledge_revisions r ON r.id=c.revision_id
              JOIN knowledge_documents d ON d.id=r.document_id
              JOIN knowledge_sources s ON s.id=d.source_id
              WHERE knowledge_fts MATCH ? AND s.namespace=? AND s.workspace=? AND s.state='active'
                AND d.state='active' AND r.state='active' AND d.revision=r.revision
                AND """
                + source_acl
                + " AND "
                + document_acl
            )
            params = [
                match,
                self.store.namespace,
                self.store.workspace,
                *source_params,
                *document_params,
            ]
            if args.get("source_id"):
                sql += " AND s.id=?"
                params.append(args["source_id"])
            candidates = db.execute(
                sql + " ORDER BY rank,d.path,c.ordinal,c.id LIMIT 201", params
            ).fetchall()
            picked = candidates[:20]
            qtokens = set(terms)
            lex = []
            for row in picked:
                ct = set(re.findall(r"\w+", row["content"].lower()))
                score = len(qtokens & ct) / len(qtokens | ct) if qtokens | ct else 0.0
                lex.append((score, row))
            from palimpsest import native_hms

            bsc = (
                native_hms.score_candidates(
                    query, [{"id": r["id"], "content": r["content"]} for _, r in lex]
                )
                if lex
                else []
            )
            bsc_status = bsc[0].get("native_hms_status") if bsc else "not_run"
            results = []
            for (lexical, row), b in zip(lex, bsc, strict=False):
                native = b.get("bsc_similarity")
                combined = (
                    0.65 * lexical + 0.35 * ((native + 1) / 2)
                    if native is not None
                    else lexical
                )
                citation = _citation(
                    row["path"],
                    row["title"],
                    row["revision"],
                    row["ordinal"],
                    row["content_hash"],
                    row["content"],
                )
                citation.update(
                    {"source_id": row["source_id"], "document_id": row["document_id"]}
                )
                results.append(
                    {
                        "document_id": row["document_id"],
                        "source_id": row["source_id"],
                        "chunk_id": row["id"],
                        "revision_id": row["revision_id"],
                        "content_hash": row["content_hash"],
                        "content": row["content"],
                        "lexical_score": round(lexical, 6),
                        "native_bsc_score": native,
                        "score": round(combined, 6),
                        "citation": citation,
                    }
                )
        results.sort(
            key=lambda r: (
                -r["score"],
                r["citation"]["path"],
                r["citation"]["chunk"],
                r["chunk_id"],
            )
        )
        unique_encodings = (
            len(set([query] + [row["content"] for _, row in lex]))
            if bsc_status == "scored"
            else 0
        )
        output_limit = min(limit, 20)
        shown = results[:output_limit]
        return {
            "results": shown,
            "retrieval_status": "supported" if shown else "insufficient_evidence",
            "native_bsc_status": bsc_status,
            "native_bsc_computations": unique_encodings,
            "embedding_calls": 0,
            "learned_semantics": False,
            "candidate_window": len(picked),
            "truncated": len(candidates) > len(shown) or limit > 20,
        }

    def _op_source_memory_propose(self, args, principal):
        statement = args.get("statement")
        evidence = args.get("evidence")
        if (
            not isinstance(statement, str)
            or not statement.strip()
            or len(statement) > 4000
        ):
            raise KnowledgeError("statement must be non-empty and bounded")
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 20:
            raise KnowledgeError("1 to 20 evidence chunks required")
        ids = []
        with self.store._connection() as db:
            self._ready(db)
            for item in evidence:
                row = db.execute(
                    "SELECT c.id chunk_id,c.content_hash,c.content,r.id revision_id,r.revision,d.id document_id,d.source_id,d.acl_json,s.acl_json source_acl,d.state,s.state source_state FROM knowledge_chunks c JOIN knowledge_revisions r ON r.id=c.revision_id JOIN knowledge_documents d ON d.id=r.document_id JOIN knowledge_sources s ON s.id=d.source_id WHERE c.id=? AND r.state='active' AND d.state='active' AND s.state='active'",
                    (item.get("chunk_id"),),
                ).fetchone()
                if (
                    not row
                    or not _allowed(row["acl_json"], principal)
                    or not _allowed(row["source_acl"], principal)
                ):
                    raise AccessDenied("evidence unavailable")
                ids.append(
                    {
                        "chunk_id": row["chunk_id"],
                        "content_hash": row["content_hash"],
                        "revision_id": row["revision_id"],
                        "revision": row["revision"],
                        "document_id": row["document_id"],
                        "source_id": row["source_id"],
                    }
                )
        evidence_hash = _digest(_json({"statement": statement, "evidence": ids}))
        proposal_id = str(uuid.uuid4())
        with self.store._connection(write=True) as db:
            self._ready(db)
            db.execute(
                "INSERT INTO knowledge_proposals(id,statement,principal_id,state,evidence_json,evidence_hash,extractor,created_at) VALUES(?,?,?,'pending',?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (
                    proposal_id,
                    statement,
                    getattr(principal, "principal_id", ""),
                    _json(ids),
                    evidence_hash,
                    args.get("extractor", "human"),
                ),
            )
        return {
            "proposal_id": proposal_id,
            "state": "pending_review",
            "evidence_hash": evidence_hash,
            "evidence": ids,
        }

    def _op_source_memory_review(self, args, principal):
        proposal_id = args.get("proposal_id")
        decision = args.get("decision")
        expected = args.get("evidence_hash")
        visibility = args.get("visibility", "private")
        if visibility not in {"private", "workspace"}:
            raise KnowledgeError(
                "reviewed memory visibility must be private or workspace"
            )
        if decision not in {"approve", "reject"}:
            raise KnowledgeError("decision must be approve or reject")
        if getattr(principal, "role", "") not in {"read-write", "admin"}:
            raise AccessDenied("memory review unavailable")
        with self.store._connection(write=True) as db:
            self._ready(db)
            p = db.execute(
                "SELECT * FROM knowledge_proposals WHERE id=?", (proposal_id,)
            ).fetchone()
            if not p:
                raise KnowledgeError("proposal not found")
            if p["state"] != "pending":
                raise KnowledgeConflict("proposal is no longer pending review")
            if p["evidence_hash"] != expected:
                raise KnowledgeError("proposal evidence hash mismatch")
            evidence = json.loads(p["evidence_json"])
            for item in evidence:
                row = db.execute(
                    "SELECT c.content_hash,r.id revision_id,r.state revision_state,d.state document_state,d.acl_json,s.acl_json source_acl,s.state source_state FROM knowledge_chunks c JOIN knowledge_revisions r ON r.id=c.revision_id JOIN knowledge_documents d ON d.id=r.document_id JOIN knowledge_sources s ON s.id=d.source_id WHERE c.id=?",
                    (item["chunk_id"],),
                ).fetchone()
                if (
                    not row
                    or row["content_hash"] != item["content_hash"]
                    or row["revision_id"] != item["revision_id"]
                    or row["revision_state"] != "active"
                    or row["document_state"] != "active"
                    or row["source_state"] != "active"
                ):
                    raise KnowledgeConflict("proposal evidence is stale")
                if not _allowed(row["acl_json"], principal) or not _allowed(
                    row["source_acl"], principal
                ):
                    raise AccessDenied("proposal evidence is unavailable")
            actor = getattr(principal, "principal_id", "")
            if decision == "reject":
                db.execute(
                    "UPDATE knowledge_proposals SET state='rejected',reviewed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),review_actor=? WHERE id=?",
                    (actor, proposal_id),
                )
                db.execute(
                    "INSERT INTO knowledge_reviews(id,proposal_id,decision,reviewer_id,evidence_hash,memory_id,reviewed_at) VALUES(?,?,?, ?,?,NULL,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                    (
                        str(uuid.uuid4()),
                        proposal_id,
                        decision,
                        actor,
                        p["evidence_hash"],
                    ),
                )
                return {"proposal_id": proposal_id, "state": "rejected"}
            # Insert real durable memory in this transaction; provenance points to immutable evidence.
            row = self.store._insert(
                db,
                p["statement"],
                source="reviewed_document",
                category="general",
                visibility=visibility,
                owner_agent=getattr(principal, "agent", None),
                owner_deployment=getattr(principal, "deployment", None),
                provenance_status="verified",
                provenance_ref="knowledge-proposal:" + proposal_id,
                provenance_hash=p["evidence_hash"],
                provenance_version="knowledge-source-v1",
            )
            for item in evidence:
                r = db.execute(
                    "SELECT id,source_id,acl_json FROM knowledge_documents WHERE id=?",
                    (item["document_id"],),
                ).fetchone()
                db.execute(
                    "INSERT INTO knowledge_memory_support(memory_id,source_id,document_id,revision_id,chunk_id,acl_json) VALUES(?,?,?,?,?,?)",
                    (
                        row["id"],
                        item["source_id"],
                        item["document_id"],
                        item["revision_id"],
                        item["chunk_id"],
                        r["acl_json"],
                    ),
                )
            db.execute(
                "UPDATE knowledge_proposals SET state='approved',memory_id=?,reviewed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),review_actor=? WHERE id=?",
                (row["id"], actor, proposal_id),
            )
            db.execute(
                "INSERT INTO knowledge_reviews(id,proposal_id,decision,reviewer_id,evidence_hash,memory_id,reviewed_at) VALUES(?,?,?, ?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (
                    str(uuid.uuid4()),
                    proposal_id,
                    decision,
                    actor,
                    p["evidence_hash"],
                    row["id"],
                ),
            )
        return {
            "proposal_id": proposal_id,
            "state": "approved",
            "memory_id": row["id"],
            "visibility": visibility,
            "provenance_hash": p["evidence_hash"],
        }

    def _op_source_memory_list(self, args, principal):
        state = args.get("state", "pending")
        if state not in {"pending", "approved", "rejected", "stale", "all"}:
            raise KnowledgeError("invalid proposal state")
        with self.store._connection() as db:
            self._ready(db)
            rows = db.execute(
                "SELECT * FROM knowledge_proposals ORDER BY created_at DESC,id LIMIT ?",
                (MAX_PAGE + 1,),
            ).fetchall()
            truncated = len(rows) > MAX_PAGE
            out = []
            for proposal in rows[:MAX_PAGE]:
                evidence = json.loads(proposal["evidence_json"])
                permitted = True
                current = True
                passages = []
                for item in evidence:
                    row = db.execute(
                        "SELECT c.content_hash,c.content,c.ordinal,r.id revision_id,r.revision,r.state revision_state,d.id document_id,d.path,d.title,d.revision current_revision,d.state document_state,d.acl_json,s.id source_id,s.acl_json source_acl,s.state source_state FROM knowledge_chunks c JOIN knowledge_revisions r ON r.id=c.revision_id JOIN knowledge_documents d ON d.id=r.document_id JOIN knowledge_sources s ON s.id=d.source_id WHERE c.id=?",
                        (item["chunk_id"],),
                    ).fetchone()
                    if (
                        not row
                        or row["content_hash"] != item["content_hash"]
                        or row["revision_id"] != item["revision_id"]
                        or row["document_state"] != "active"
                        or row["source_state"] != "active"
                        or not _allowed(row["acl_json"], principal)
                        or not _allowed(row["source_acl"], principal)
                    ):
                        permitted = False
                        break
                    if (
                        row["revision_state"] != "active"
                        or row["revision"] != row["current_revision"]
                    ):
                        current = False
                    citation = _citation(
                        row["path"],
                        row["title"],
                        row["revision"],
                        row["ordinal"],
                        row["content_hash"],
                        row["content"],
                    )
                    citation.update(
                        {
                            "source_id": row["source_id"],
                            "document_id": row["document_id"],
                        }
                    )
                    passages.append(
                        {
                            "chunk_id": item["chunk_id"],
                            "revision_id": row["revision_id"],
                            "content": row["content"],
                            "content_hash": row["content_hash"],
                            "citation": citation,
                        }
                    )
                if permitted and (
                    state == "all"
                    or state == proposal["state"]
                    or (
                        state == "stale"
                        and proposal["state"] == "pending"
                        and not current
                    )
                ):
                    shown_state = (
                        "stale"
                        if proposal["state"] == "pending" and not current
                        else proposal["state"]
                    )
                    out.append(
                        {
                            "proposal_id": proposal["id"],
                            "statement": proposal["statement"],
                            "state": shown_state,
                            "evidence_hash": proposal["evidence_hash"],
                            "evidence": passages,
                            "memory_id": proposal["memory_id"],
                            "created_at": proposal["created_at"],
                        }
                    )
            support_changes, support_changes_truncated = self._support_change_candidates(
                db, principal
            )
            return {
                "proposals": out,
                "truncated": truncated,
                "support_changes": support_changes,
                "support_changes_truncated": support_changes_truncated,
            }

    def _support_change_candidates(self, db, principal):
        """Derive bounded, owner-authorized review notices from retained bindings.

        These are read-time candidates, not durable events: rescanning the same
        exact old/new bindings yields the same opaque ID. Failed or partial syncs
        cannot create a notice because only the committed active document state
        is consulted. The notice carries hashes and revision identifiers only.
        """
        if principal is None:
            return [], False
        memory_sql = """m.namespace=? AND m.workspace IN (?, 'global')
            AND (m.visibility='global'
              OR (m.visibility='workspace' AND m.workspace IN (?, 'global'))
              OR (m.visibility='agent' AND m.owner_agent=? AND m.owner_deployment=?)
              OR (m.visibility='private' AND m.owner_agent=? AND m.owner_deployment=?))
            AND NOT EXISTS (SELECT 1 FROM retention rt WHERE rt.fact_id=m.id
              AND rt.expires_at IS NOT NULL
              AND (palimpsest_instant(rt.expires_at) IS NULL
                   OR palimpsest_instant(rt.expires_at)<=palimpsest_instant(?)))"""
        memory_params = (
            self.store.namespace,
            self.store.workspace,
            principal.workspace,
            principal.agent,
            principal.deployment,
            principal.agent,
            principal.deployment,
            self.store._now(db),
        )
        def acl_sql(column):
            return f"""EXISTS (SELECT 1 FROM json_each({column}) grant
                WHERE (json_extract(grant.value,'$.workspace')=?
                        AND json_extract(grant.value,'$.agent') IS NULL)
                   OR (json_extract(grant.value,'$.agent')=?
                        AND json_extract(grant.value,'$.deployment')=?
                        AND (json_extract(grant.value,'$.workspace') IS NULL
                          OR json_extract(grant.value,'$.workspace')=?)))"""
        acl_params = (
            principal.workspace, principal.agent, principal.deployment, principal.workspace,
        ) * 3
        changed_pairs = db.execute(
            f"""SELECT DISTINCT m.id memory_id,k.source_id,k.document_id
                FROM knowledge_memory_support k
                JOIN memories m ON m.id=k.memory_id
                JOIN knowledge_proposals p ON p.memory_id=m.id AND p.state='approved'
                JOIN knowledge_sources s ON s.id=k.source_id
                  AND s.namespace=m.namespace AND s.workspace=m.workspace
                JOIN knowledge_documents d ON d.id=k.document_id AND d.source_id=s.id
                JOIN knowledge_revisions r ON r.id=k.revision_id AND r.document_id=d.id
                LEFT JOIN knowledge_revisions nr ON nr.document_id=d.id AND nr.state='active'
                WHERE m.namespace=? AND m.workspace=? AND m.status='active'
                  AND p.evidence_hash=m.provenance_hash AND p.statement=m.content
                  AND ({memory_sql})
                  AND (s.state!='active' OR d.state!='active' OR nr.id IS NULL OR nr.id!=r.id)
                  AND {acl_sql('k.acl_json')} AND {acl_sql('s.acl_json')}
                  AND {acl_sql('d.acl_json')}
                ORDER BY m.id,k.source_id,k.document_id LIMIT ?""",
            (
                self.store.namespace,
                self.store.workspace,
                *memory_params,
                *acl_params,
                MAX_PAGE + 1,
            ),
        ).fetchall()
        truncated = len(changed_pairs) > MAX_PAGE
        candidates = []
        for pair in changed_pairs[:MAX_PAGE]:
            rows = db.execute(
                """SELECT m.id memory_id,m.content statement,k.source_id,k.document_id,
                          k.revision_id old_revision_id,r.revision old_revision,
                          r.content_hash old_document_hash,k.chunk_id,c.content_hash old_chunk_hash,
                          k.acl_json support_acl,s.acl_json source_acl,s.state source_state,
                          d.acl_json document_acl,d.state document_state,
                          nr.id new_revision_id,nr.revision new_revision,nr.content_hash new_document_hash
                   FROM knowledge_memory_support k
                   JOIN memories m ON m.id=k.memory_id
                   JOIN knowledge_proposals p ON p.memory_id=m.id AND p.state='approved'
                   JOIN knowledge_sources s ON s.id=k.source_id
                     AND s.namespace=m.namespace AND s.workspace=m.workspace
                   JOIN knowledge_documents d ON d.id=k.document_id AND d.source_id=s.id
                   JOIN knowledge_revisions r ON r.id=k.revision_id AND r.document_id=d.id
                   JOIN knowledge_chunks c ON c.id=k.chunk_id AND c.revision_id=r.id
                   LEFT JOIN knowledge_revisions nr ON nr.document_id=d.id AND nr.state='active'
                   WHERE k.memory_id=? AND k.source_id=? AND k.document_id=?
                     AND p.evidence_hash=m.provenance_hash AND p.statement=m.content
                   ORDER BY k.revision_id,k.chunk_id LIMIT 21""",
                (pair["memory_id"], pair["source_id"], pair["document_id"]),
            ).fetchall()
            if len(rows) > 20:
                truncated = True
                continue
            if any(
                not _allowed(row["support_acl"], principal)
                or not _allowed(row["source_acl"], principal)
                or not _allowed(row["document_acl"], principal)
                for row in rows
            ):
                continue
            if not rows:
                continue
            memory_id, source_id, document_id = (
                pair["memory_id"], pair["source_id"], pair["document_id"]
            )
            first = rows[0]
            current = (
                first["source_state"] == "active"
                and first["document_state"] == "active"
                and first["new_revision_id"] is not None
            )
            same_revision = current and all(
                row["old_revision_id"] == row["new_revision_id"] for row in rows
            )
            if same_revision:
                continue
            status = "unresolved" if current else "source_withdrawn"
            old_support = sorted(
                (row["old_revision_id"], row["old_chunk_hash"])
                for row in rows
            )
            new_binding = (
                [first["new_revision_id"], first["new_revision"], first["new_document_hash"]]
                if current
                else None
            )
            binding = [
                memory_id,
                source_id,
                document_id,
                hashlib.sha256(first["statement"].encode("utf-8")).hexdigest(),
                old_support,
                new_binding,
                status,
            ]
            change_id = hashlib.sha256(
                json.dumps(binding, separators=(",", ":"), ensure_ascii=False).encode(
                    "utf-8"
                )
            ).hexdigest()
            candidates.append(
                {
                    "change_id": change_id,
                    "memory_id": memory_id,
                    "statement_sha256": binding[3],
                    "source_id": source_id,
                    "document_id": document_id,
                    "old_revision": first["old_revision"],
                    "old_revision_id": first["old_revision_id"],
                    "old_document_hash": first["old_document_hash"],
                    "old_support_hash": hashlib.sha256(
                        json.dumps(old_support, separators=(",", ":")).encode()
                    ).hexdigest(),
                    "new_revision": first["new_revision"] if current else None,
                    "new_revision_id": first["new_revision_id"] if current else None,
                    "new_document_hash": first["new_document_hash"] if current else None,
                    "status": status,
                    "support_status": "unresolved",
                    "auto_correction": False,
                }
            )
        candidates.sort(key=lambda item: item["change_id"])
        return candidates, truncated

    def _op_source_graph(self, args, principal):
        with self.store._connection() as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_schema'"
            ).fetchone():
                return {"nodes": [], "edges": [], "source_count": 0, "truncated": False}
        source_page = self._op_source_list({}, principal)
        sources = source_page["sources"]
        nodes = []
        edges = []
        truncated = bool(source_page.get("truncated"))
        max_nodes = 2000
        max_edges = 6000
        with self.store._connection() as db:
            for source in sources:
                if len(nodes) >= max_nodes:
                    truncated = True
                    break
                source_meta = db.execute(
                    "SELECT provider,state FROM knowledge_sources WHERE id=?",
                    (source["source_id"],),
                ).fetchone()
                nodes.append(
                    {
                        "id": source["source_id"],
                        "source_id": source["source_id"],
                        "type": "source",
                        "provider": source_meta["provider"],
                        "state": source_meta["state"],
                        "label": source["label"][:160],
                        "document_count": source["documents"],
                    }
                )
                docs = self._document_rows(db, source["source_id"], principal)
                if len(docs) >= MAX_PAGE:
                    truncated = True
                for doc in docs:
                    if len(nodes) >= max_nodes or len(edges) >= max_edges:
                        truncated = True
                        break
                    active_revision = db.execute(
                        "SELECT id FROM knowledge_revisions WHERE document_id=? AND state='active' LIMIT 1",
                        (doc["id"],),
                    ).fetchone()
                    nodes.append(
                        {
                            "id": doc["id"],
                            "type": "document",
                            "source_id": source["source_id"],
                            "provider": source_meta["provider"],
                            "document_id": doc["id"],
                            "path": doc["path"][:512],
                            "label": doc["title"][:160],
                            "revision": doc["revision"],
                            "revision_id": active_revision["id"] if active_revision else None,
                        }
                    )
                    edges.append(
                        {
                            "source": source["source_id"],
                            "target": doc["id"],
                            "type": "contains",
                        }
                    )
                    gate, gate_params = self.store._candidate_scope_sql(principal)
                    memories = db.execute(
                        f"SELECT DISTINCT m.id,m.content FROM knowledge_memory_support k JOIN memories m ON m.id=k.memory_id WHERE k.document_id=? AND m.status='active' AND ({gate}) ORDER BY m.id LIMIT ?",
                        (doc["id"], *gate_params, 101),
                    ).fetchall()
                    if len(memories) > 100:
                        truncated = True
                    for memory in memories[:100]:
                        if len(edges) >= max_edges or (
                            len(nodes) >= max_nodes
                            and memory["id"] not in {n["id"] for n in nodes}
                        ):
                            truncated = True
                            break
                        if memory["id"] not in {n["id"] for n in nodes}:
                            nodes.append(
                                {
                                    "id": memory["id"],
                                    "type": "memory",
                                    "memory_id": memory["id"],
                                    "label": memory["content"][:320],
                                }
                            )
                        edges.append(
                            {
                                "source": doc["id"],
                                "target": memory["id"],
                                "type": "supports",
                            }
                        )
        return {
            "nodes": nodes,
            "edges": edges,
            "source_count": len(sources),
            "node_count": len(nodes),
            "edge_count": len(edges),
            "truncated": truncated,
        }
