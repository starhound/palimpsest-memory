"""Conservative two-hop composition from affirmative, independently anchored evidence."""

from __future__ import annotations

import re

from .retrieval import query_support_tokens

# Query operators, grammatical carriers, and weak relation words do not count as
# record-specific anchors. This is domain-independent rather than a question list.
_QUERY_STOP = frozenset(
    "a an the is are was were be being been of to for by with on in at from and or that which who what where when it its their his her this these those under does do did can could should would will please tell show find identify read trace join connect relate pair determine together according as into about".split()
)
_NEGATIVE = re.compile(
    r"\b(?:not|never|no|without|except|unless|if|cannot|might|may|formerly|previously|uncertain|unconfirmed)\b|n['’]t\b|\?",
    re.I,
)
# Broad relation predicates; require affirmative relational evidence on both
# sides rather than treating any token overlap as a fact.
_RELATION = re.compile(
    r"\b(?:authoriz\w*|locat\w*|giv\w*|connect\w*|nam\w*|record\w*|cover\w*|find\w*|assign\w*|link\w*|specif\w*|identif\w*|mention\w*|associat\w*|request\w*|describ\w*|mark\w*|tie\w*|support\w*|operat\w*|fund\w*|require\w*|need\w*|store\w*|manag\w*|administer\w*|stock\w*|supply\w*|provid\w*|sell\w*|house\w*|install\w*|control\w*|coordinate\w*|contain\w*|hold\w*|place\w*|transfer\w*|move\w*|use\w*|own\w*|belong\w*|carry\w*|include\w*|list\w*|state\w*|show\w*|indicate\w*)\b",
    re.I,
)
_REF = re.compile(
    r"\b(?:ref(?:erence)?|key|case|id)\s*[:#-]?\s*([A-Z]{1,5}\d[\w-]*|\d{1,6})\b", re.I
)


def _terms(text: str) -> set[str]:
    result = set()
    for token in query_support_tokens(text):
        token = token.casefold()
        if token in _QUERY_STOP:
            continue
        # Normalize common inflections without domain-specific query templates.
        irregular = {
            "found": "find",
            "finds": "find",
            "shown": "show",
            "given": "give",
            "written": "write",
        }
        if token in irregular:
            token = irregular[token]
        elif token in {"authorization", "authorizations"}:
            token = "authorize"
        elif token in {"location", "locations"}:
            token = "locate"
        elif token.endswith("assignment"):
            token = token[:-9] + "assign"
        elif token.endswith("ization") and len(token) > 8:
            token = token[:-7] + "ize"
        elif token.endswith("ation") and len(token) > 6:
            token = token[:-5] + "ate"
        elif token.endswith("ies") and len(token) > 4:
            token = token[:-3] + "y"
        elif token.endswith("ing") and len(token) > 5:
            token = token[:-3]
        elif token.endswith("ed") and len(token) > 4:
            token = token[:-2]
            if token.endswith(("r", "t", "g")):
                token += "e"
            elif token.endswith("i"):
                token = token[:-1] + "y"
        elif token.endswith("s") and len(token) > 3:
            token = token[:-1]
        result.add(token)
    return result


def _phrases(clause, query_terms):
    # Keep bridge words adjacent and retain proper names. A predicate repeated
    # on both sides is not an independent linking phrase.
    words = re.findall(r"[\w-]+", clause.casefold())
    phrase = []
    for word in [*words, ""]:
        if word and word not in _QUERY_STOP and not _RELATION.fullmatch(word):
            phrase.append(word)
            continue
        if 2 <= len(phrase) <= 8 and set(phrase) - query_terms:
            yield tuple(phrase)
        phrase.clear()


def retrieve_two_hop(query: str, fused_rows, *, max_rows: int = 128):
    """Select one unambiguous pair from the actual ranked, scoped candidates."""
    if (
        not isinstance(query, str)
        or not 0 < len(query) <= 4096
        or not 1 <= max_rows <= 128
    ):
        return []
    if len(fused_rows) > max_rows or _NEGATIVE.search(query.strip().rstrip("?")):
        return []
    qterms = _terms(query)
    if len(qterms) < 3:
        return []
    names = {
        word.casefold() for word in re.findall(r"(?<!^)\b[A-Z][\w-]+", query.strip())
    }
    constraints = (names & qterms) | qterms.intersection(
        {
            "price",
            "cost",
            "budget",
            "deadline",
            "author",
            "weight",
            "temperature",
            "color",
            "material",
            "serial",
            "code",
            "quantity",
            "signed",
            "owner",
        }
    )
    # Never pair a labelled record through weaker incidental prose. Index each
    # assertion by its full reference set, or by its contiguous bridge phrases.
    index = {}
    pair = None
    for row in fused_rows:
        if (
            not row.get("candidate_sources")
            or not row.get("lane_status")
            or row.get("eligible") is False
        ):
            continue
        content = row.get("content", "")
        if not content or len(content) > 4096 or _NEGATIVE.search(content):
            continue
        clauses = re.split(r"[.!?;\n]|\b(?:but|whereas|however)\b", content, flags=re.I)
        for clause in clauses[:16]:
            if not _RELATION.search(clause):
                continue
            anchors = _terms(clause) & qterms
            if len(anchors) < 2:
                continue
            refs = frozenset(value.casefold() for value in _REF.findall(clause))
            if not refs and _REF.search(content):
                continue
            keys = [refs] if refs else _phrases(clause, qterms)
            for key in keys:
                bucket = index.setdefault(key, [])
                for prior, other in bucket:
                    if (
                        prior["id"] == row["id"]
                        or not anchors - other
                        or not other - anchors
                    ):
                        continue
                    if not constraints <= anchors | other:
                        continue
                    if pair and (pair[0]["id"], pair[1]["id"]) != (
                        prior["id"],
                        row["id"],
                    ):
                        return []
                    pair = (prior, row)
                bucket.append((row, anchors))
    return list(pair) if pair else []
