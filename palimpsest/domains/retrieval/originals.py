"""Palimpsest original methodologies (stdlib only, deterministic, no LLM).

1. localize_conflict  — differential unbinding over role-bound hypervectors:
   interpretable diff of two conflicting facts (which roles agree/disagree).
2. (trust backpropagation and canary facts live in store.py)
"""
import re
from palimpsest.holographic import atomic, bind, similarity

_DIM = 8192

_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_HOST = re.compile(r"(?<![\w.])(?:[a-z0-9][a-z0-9-]*\.)+[a-z0-9-]{2,}(?![\w.])", re.I)
_PATH = re.compile(r"(?<![\w])(/[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*)")
_NUM = re.compile(r"\b\d+\b")
_CAP = re.compile(r"\b[A-Z][a-z0-9-]*\b")

ROLES = ("subject", "value", "location", "time", "other")

def role_parse(content):
    """Deterministic shallow role labeling: returns {role: filler_string}."""
    roles = {}
    ip = _IPV4.search(content)
    host = _HOST.search(content)
    path = _PATH.search(content)
    if ip or host or path:
        roles["location"] = (ip or host or path).group(0)
    nums = _NUM.findall(content)
    if nums:
        roles["value"] = nums[-1]
    # subject = the phrase before the first linking verb/preposition (deterministic)
    parts = re.split(r"\b(?:is|are|was|were|lives?|at|in|on|via|from|use[sd]?|prefer[s]?)\b",
                     content, maxsplit=1, flags=re.I)
    if parts and parts[0].strip():
        subj = parts[0].strip().rstrip(":,")
        if len(subj) >= 2:
            roles.setdefault("subject", subj)
    return roles

def encode_roles(roles, dimensions=_DIM):
    """Fact hypervector = bundle of bind(role_hv, filler_hv) per role."""
    hvs = [bind(atomic(r, dimensions), atomic(v, dimensions)) for r, v in roles.items()]
    if not hvs:
        return 0
    acc = hvs[0]
    for hv in hvs[1:]:
        acc = bundle2(acc, hv, dimensions)
    return acc

def bundle2(a, b, dimensions=_DIM):
    # Pairwise majority with a fixed tie mask.
    mask = (1 << dimensions) - 1
    both = a & b
    return both | tie_fill_odd(a ^ b, mask)

def tie_fill_odd(ties, mask):
    # ties resolved by a fixed pseudo-random-ish but deterministic pattern: keep odd bits
    return ties & 0x5555555555555555 & mask

def localize_conflict(content_a, content_b, dimensions=_DIM):
    """Differential conflict localization.

    Returns {
      'agreeing_roles': [...],     # same role, similar filler
      'disagreeing_roles': [...],  # same role, dissimilar filler  <-- the actual conflict
      'unilateral_roles': [...],   # role present in only one fact
      'overall_similarity': float, # holographic similarity of full role encodings
    }
    Pure vector-symbolic arithmetic; no LLM, no embeddings model."""
    ra, rb = role_parse(content_a), role_parse(content_b)
    out = {"agreeing_roles": [], "disagreeing_roles": [], "unilateral_roles": [],
           "roles_a": ra, "roles_b": rb}
    for role in ROLES:
        in_a, in_b = role in ra, role in rb
        if in_a and in_b:
            pa = bind(atomic(role, dimensions), atomic(ra[role], dimensions))
            pb = bind(atomic(role, dimensions), atomic(rb[role], dimensions))
            sim = similarity(pa, pb, dimensions)
            (out["agreeing_roles"] if sim > 0.05 else out["disagreeing_roles"]).append(
                {"role": role, "a": ra[role], "b": rb[role], "similarity": round(sim, 4)})
        elif in_a or in_b:
            out["unilateral_roles"].append({"role": role,
                "a": ra.get(role), "b": rb.get(role)})
    ha = encode_roles(ra, dimensions)
    hb = encode_roles(rb, dimensions)
    out["overall_similarity"] = round(similarity(ha, hb, dimensions), 4) if ha and hb else 0.0
    out["verdict"] = ("conflict on: " + ", ".join(sorted(d["role"] for d in out["disagreeing_roles"]))
                      if out["disagreeing_roles"] else
                      ("unilateral differences only" if out["unilateral_roles"] else "no structural difference"))
    return out
