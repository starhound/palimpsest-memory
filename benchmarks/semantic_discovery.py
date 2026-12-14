"""Semantic candidate discovery arms: predictive keys and clause multi-vector.

Frozen-implementation module for the recall-lab experiment (not a 0.19.0 release
component). Candidate discovery only: every candidate is re-validated against the
authority store before it can be returned (`validate`).

Arms (independent, no router):
  * predictive : DETERMINISTIC derived keys. Template pseudo-questions are derived
                 from each memory's clause structure (no LLM, no randomness) and
                 embedded; score = max cosine(query, key vectors of the memory).
  * clause     : "multi-vector, clause-level". Each memory is split into clauses,
                 each clause embedded; score = max cosine over a memory's clause
                 vectors. This is NOT token-level late interaction.

Encoder: nomic-embed-text (digest pinned by the caller), `search_document: ` on the
indexed side, `search_query: ` on the query side, via the shared hashed cache.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
from dataclasses import dataclass

import numpy as np

COPULA = re.compile(r"^(?P<head>.+?)\s+(?:is|are|was|were|will be)\s+(?P<val>.+)$", re.I)
CLAUSE_SPLIT = re.compile(r"\s*(?:[.;!?]+|,\s*(?:and|but|while|so)\s+|\s+(?:and|but|while)\s+(?=[A-Za-z ]+\s+(?:is|are|was|were)\b))\s*")
DAYS = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
        "january", "february", "march", "april", "may", "june", "july", "august",
        "september", "october", "november", "december", "today", "tomorrow"}
TEMPLATES = {
    "when": ["When is the {f} for {e}?", "When does {e} {f}?", "What date is the {f} of {e}?"],
    "howmuch": ["How much is the {f} for {e}?", "What is the {f} of {e}?", "What number is the {f} for {e}?"],
    "who": ["Who is the {f} of {e}?", "Who looks after {e}?", "Who is responsible for the {f} of {e}?"],
    "what": ["What is the {f} of {e}?", "What is the {f} for {e}?", "Tell me the {f} of {e}."],
}


def clauses(text: str) -> list[str]:
    """Deterministic clause split; clauses missing a subject inherit the lead entity."""
    parts = [p.strip() for p in CLAUSE_SPLIT.split(text) if p and p.strip()]
    lead = re.match(r"^([A-Z][A-Za-z0-9-]*)\b", text.strip())
    out = []
    for p in parts:
        if lead and not re.match(r"^[A-Z]", p):
            p = f"{lead.group(1)} {p}"
        out.append(p)
    return out or [text.strip()]


def _wh(val: str) -> str:
    v = val.strip().rstrip(".").lower()
    first = v.split()[0] if v.split() else ""
    if first in DAYS or re.match(r"^\d{4}-\d{2}-\d{2}", v):
        return "when"
    if re.match(r"^[$€£]?\d", v):
        return "howmuch"
    if re.match(r"^[A-Z][a-z]+$", val.strip().rstrip(".")):
        return "who"
    return "what"


def derive_keys(text: str) -> list[str]:
    """Predicted questions. Pure function of the text: same input, same keys."""
    keys: list[str] = []
    for clause in clauses(text):
        m = COPULA.match(clause)
        if not m:
            continue
        head, val = m.group("head").split(), m.group("val")
        if len(head) < 2:
            continue
        entity = head[0]
        field = " ".join(head[1:])
        for t in TEMPLATES[_wh(val)]:
            keys.append(t.format(e=entity, f=field))
    # Dedupe, order-preserving.
    return list(dict.fromkeys(keys)) or [text.strip()]


# Abstention thresholds: 98th percentile of top-1 scores on DEV negatives
# (benchmarks/bench_semantic_discovery_dev.py, seeds 101/202). Fixed at freeze.
TAU = {"predictive": 0.7541, "clause": 0.7871}


def answer(index: "Index", q: np.ndarray, k: int = 5) -> list[tuple[str, float]]:
    """Candidates for one query, or [] (abstain) when the top-1 score is <= TAU."""
    cands = index.candidates(q, k)
    return cands if cands and cands[0][1] > TAU[index.arm] else []


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class Index:
    """Derived tier. A build-time snapshot; never updated on mutation."""
    arm: str
    vecs: np.ndarray            # (rows, 768) float32, L2-normalised
    owner: np.ndarray           # row -> memory position
    mem_ids: list[str]
    mem_hash: list[str]         # content sha256 at index time (expected revision)
    texts: list[str]            # the indexed unit per row (key or clause)

    def candidates(self, q: np.ndarray, k: int) -> list[tuple[str, float]]:
        s = self.vecs @ q
        best = np.full(len(self.mem_ids), -1.0, dtype=np.float32)
        np.maximum.at(best, self.owner, s)      # max-sim over a memory's vectors
        order = np.argsort(-best)[:k]
        return [(self.mem_ids[i], float(best[i])) for i in order]

    def nbytes(self) -> dict:
        return {"vectors_fp32": int(self.vecs.nbytes), "rows": int(len(self.vecs)),
                "row_map": int(self.owner.nbytes)}


def build_units(arm: str, memories: list[dict]) -> tuple[list[str], list[int]]:
    units, owner = [], []
    for pos, m in enumerate(memories):
        us = derive_keys(m["content"]) if arm == "predictive" else clauses(m["content"])
        for u in us:
            units.append(u)
            owner.append(pos)
    return units, owner


def build_index(arm: str, memories: list[dict], embed_docs) -> Index:
    """`embed_docs(texts) -> (n,768) float32 normalised` applies `search_document: `."""
    units, owner = build_units(arm, memories)
    return Index(arm, embed_docs(units), np.asarray(owner, dtype=np.int64),
                 [m["id"] for m in memories], [sha(m["content"]) for m in memories], units)


# ------------------------------------------------------------------ validation

def validate(store, principal, mem_id: str, expected_hash: str, now: dt.datetime) -> dict | None:
    """Authority check applied to EVERY candidate before it can be returned.

    Rejects: missing/deleted/tombstoned, superseded or revision-changed (content
    hash differs from the indexed one), expired (t_invalid <= now or retention
    expiry), and anything the principal cannot read (scope/visibility/grant).
    """
    with store._connection() as db:
        try:
            row = store._get(db, mem_id, owning=True, principal=principal, require_current=True)
        except ValueError:
            return None
        if row["status"] != "active" or row.get("superseded_by"):
            return None
        if sha(row["content"]) != expected_hash:
            return None
        inv = row.get("t_invalid")
        if inv is not None and _parse(inv) <= now:
            return None
        ret = db.execute("SELECT expires_at FROM retention WHERE fact_id=?", (mem_id,)).fetchone() \
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='retention'").fetchone() else None
        if ret and ret[0] is not None and _parse(ret[0]) <= now:
            return None
        return row


def _parse(s: str) -> dt.datetime:
    d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
