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
    r"\b(?:authoriz\w*|locat\w*|giv\w*|connect\w*|nam\w*|record\w*|cover\w*|find\w*|assign\w*|link\w*|specif\w*|identif\w*|mention\w*|associat\w*|request\w*|describ\w*|mark\w*|tie\w*|support\w*|operat\w*|fund\w*|require\w*|need\w*|store\w*|manag\w*|administer\w*|stock\w*|suppl\w*|provid\w*|sell\w*|house\w*|install\w*|control\w*|coordinat\w*|contain\w*|hold\w*|place\w*|transfer\w*|move\w*|use\w*|own\w*|belong\w*|carry\w*|include\w*|list\w*|state\w*|show\w*|indicate\w*|work\w*|live\w*|review\w*|lead\w*|repair\w*|inspect\w*|deliver\w*|calibrat\w*|maintain\w*)\b",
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
    # A single proper name may be the only shared spelling of an intermediate.
    for word in clause.split():
        clean = word.strip(".,:;!?()[]{}\"'")
        if clean[:1].isupper() and clean.casefold() not in _QUERY_STOP | query_terms:
            yield (clean.casefold(),)
    phrase = []
    for word in [*words, ""]:
        if word and word not in _QUERY_STOP and not _RELATION.fullmatch(word):
            phrase.append(word)
            continue
        if 2 <= len(phrase) <= 8 and set(phrase) - query_terms:
            yield tuple(phrase)
        phrase.clear()


def missing_endpoint(query, content):
    """A lone intermediate must not be treated as an answer to a second relation."""
    if not re.match(r"\s*(?:who|where|which)\b", query, re.I):
        return False
    predicates = _RELATION.findall(query.casefold())
    if len(predicates) < 2:
        return False
    where = query.strip().casefold().startswith("where ")
    endpoint = predicates[-1 if where else 0]
    if endpoint.endswith(("er", "or")) or not _terms(endpoint):
        return False
    return _terms(endpoint).isdisjoint(_terms(content))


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
    count = 0
    matches = {}
    predicates = _RELATION.findall(query.lower())
    roles = [
        word[:-2]
        for word in predicates
        if word.endswith(("er", "or")) and word != "deliver"
    ]
    verbs = [word for word in predicates if word[:-2] not in roles]
    where = query.lower().startswith("where ")
    endpoint = _terms(verbs[-1 if where else 0]) if verbs else set()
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
            terms = _terms(clause)
            anchors = terms & qterms
            if not anchors:
                continue
            refs = frozenset(value.casefold() for value in _REF.findall(clause))
            if not refs and _REF.search(content):
                continue
            keys = [refs] if refs else _phrases(clause, qterms)
            for key in keys:
                count += 1
                if count > 512:
                    return []
                bucket = index.setdefault(key, [])
                current = (row, anchors, terms, clause)
                for prior in bucket:
                    other = prior[1]
                    if (
                        prior[0]["id"] == row["id"]
                        or not constraints <= anchors | other
                    ):
                        continue
                    if not anchors - other or not other - anchors:
                        continue
                    if refs or len(key) > 1:
                        # Labelled or full-phrase joins need independent evidence
                        # on both records, even when a relation verb is omitted.
                        if min(len(anchors), len(other)) >= 2:
                            matches[frozenset((prior[0]["id"], row["id"]))] = (
                                prior[0],
                                row,
                            )
                        continue
                    for source, target in ((prior, current), (current, prior)):
                        if len(source[1]) < 2 or not target[1] & endpoint:
                            continue
                        if not target[2] - qterms - set(key):
                            continue
                        if any(
                            not any(term.startswith(role) for term in source[2])
                            for role in roles
                        ):
                            continue
                        if where and not re.search(
                            r"\b(?:at|in|near|inside|beside)\s+\w+", target[3], re.I
                        ):
                            continue
                        matches[frozenset((source[0]["id"], target[0]["id"]))] = (
                            source[0],
                            target[0],
                        )
                    if len(matches) > 1:
                        return []
                bucket.append(current)
    return list(next(iter(matches.values()))) if len(matches) == 1 else []
