"""Bounded single-edit lexical fallback, explicitly selected by the caller.

No corpus dictionary scan, persistent representation, model or semantic matching.
"""
import re
import sqlite3
import string

from palimpsest import retrieval
from .multilingual_normalization import QueryView as LiteralView, _WORD

VERSION = "typo-fallback-v1"
DEFAULTS = {"candidate_limit": 64, "max_work": 1_000_000, "max_sql_steps": 200_000}
MAXIMA = {"candidate_limit": 64, "max_work": 2_000_000, "max_sql_steps": 200_000}


def validate_policy(value, query, limit):
    if not isinstance(value, dict) or set(value) - {"version", "terms", *DEFAULTS}:
        raise ValueError("invalid typo_policy")
    if value.get("version", VERSION) != VERSION:
        raise ValueError("unsupported typo version")
    if not isinstance(query, str) or not query.strip() or len(query.encode("utf-8")) > 2048:
        raise ValueError("typo query must be nonempty and at most 2048 bytes")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("typo limit must be 1..100")
    terms = value.get("terms")
    if (not isinstance(terms, list) or len(terms) != 1 or
            not isinstance(terms[0], str) or not re.fullmatch(r"[a-z]{5,24}", terms[0])):
        raise ValueError("typo terms must select one lowercase ASCII lexical word of length 5..24")
    if (terms[0] not in [m.group() for m in _WORD.finditer(query)] or
            len(retrieval.query_support_tokens(terms[0])) != 1):
        raise ValueError("selected typo term must occur as a substantive query word")
    if len(retrieval.query_support_tokens(query)) > 32 or len(retrieval.query_support_clauses(query)) != 1:
        raise ValueError("typo policy supports one clause and at most 32 substantive query terms")
    policy = {"version": VERSION, "terms": list(terms)}
    for key, default in DEFAULTS.items():
        val = value.get(key, default)
        if type(val) is not int or not 1 <= val <= MAXIMA[key]:
            raise ValueError("invalid typo " + key)
        policy[key] = val
    return policy


class Work:
    def __init__(self, maximum):
        self.maximum = maximum
        self.used = 0

    def charge(self, amount):
        self.used += amount
        if self.used > self.maximum:
            raise ValueError("typo search exceeded Python work budget")


def variants(word, work):
    # At length <=24, fewer than 2048 distinct variants including the exact term.
    found = {word}
    for i in range(len(word) + 1):
        work.charge(1)
        left, right = word[:i], word[i:]
        for letter in string.ascii_lowercase:
            work.charge(2)
            found.add(left + letter + right)
            if right:
                found.add(left + letter + right[1:])
        if right:
            found.add(left + right[1:])
        if len(right) > 1:
            found.add(left + right[1] + right[0] + right[2:])
    if len(found) > 2048:
        raise ValueError("typo variant bound exceeded")
    return sorted(found)


class QueryView(LiteralView):
    def __init__(self, query, policy, work, fallback=False):
        # Reuse the inherited exact path/name/quote constraints, not its tiny
        # reviewed accent vocabulary. No accent folding is introduced here.
        super().__init__(query, {"language": "fr", "terms": []})
        self.policy, self.work, self.fallback = policy, work, fallback
        self.candidate_count = 0
        self.forms = variants(policy["terms"][0], work) if fallback else []
        self.mapping = {form: policy["terms"][0] for form in self.forms}
        self.cache = {}

    def text(self, text):
        self.work.charge(len(text) + 1)
        if len(text) > 16384:
            raise ValueError("typo evidence exceeds text work budget")
        if text not in self.cache:
            self.cache[text] = super().text(text)
        return self.cache[text]

    def _charge_work(self, amount):
        self.work.charge(amount)

    def names_supported(self, query, names):
        self.work.charge(sum(len(n) + 1 for n in names))
        return super().names_supported(query, names)

    def literals_supported(self, evidence):
        self.work.charge(sum(len(t) for t in evidence) * (1 + len(self.exact_tokens) + len(self.literals)))
        return super().literals_supported(evidence)

    def match(self, query):
        def quoted(word):
            return '"' + word.replace('"', '""') + '"'
        groups = []
        selected = retrieval.query_support_tokens(self.policy["terms"][0])[0]
        # One independently supported fact must cover ALL substantive terms.
        # This deliberately does not fuzzy-join relationship witnesses.
        for term in dict.fromkeys(retrieval.query_support_tokens(query)):
            forms = self.forms if term == selected else retrieval.query_candidate_tokens(term)
            groups.append("(" + " OR ".join(quoted(f) for f in forms) + ")")
        return " AND ".join(groups)


class TypoResults(list):
    def __init__(self, rows, metadata):
        super().__init__(rows)
        self.typo_metadata = metadata


def search(store, query, value, **kwargs):
    policy = validate_policy(value, query, kwargs["limit"])
    return bounded_search(store, query, policy, QueryView, **kwargs)


def bounded_search(store, query, policy, view_factory, *, metadata_key="typo_retrieval",
                   fallback_method="bounded-typo-fallback", result_type=TypoResults, **kwargs):
    """Shared snapshot/work envelope; all admission remains in Store._search."""
    work = Work(policy["max_work"])
    with store._connection() as db:
        previous = getattr(store._transaction_state, "connection", None)
        store._transaction_state.connection = db
        own_snapshot = not db.in_transaction
        steps = 0
        try:
            if own_snapshot:
                db.execute("BEGIN")
            # Both phases share one snapshot, clock and combined SQL/Python budget.
            interval = min(100, policy["max_sql_steps"])
            sql_limit = policy["max_sql_steps"] // interval * interval
            def progress():
                nonlocal steps
                steps += interval
                return int(steps >= sql_limit)
            db.set_progress_handler(progress, interval)
            args = dict(kwargs)
            args["_policy_time"] = kwargs["as_of"] or store._now(db)
            view = view_factory(query, policy, work)
            rows = store._search(query, **args, _typo_view=view)
            exact_candidates = view.candidate_count
            method = "exact"
            if not rows:
                view = view_factory(query, policy, work, fallback=True)
                rows = store._search(query, **args, _typo_view=view)
                method = fallback_method
            metadata = dict(policy, method=method, fallback_attempted=view.fallback,
                            exact_positive_results=0 if view.fallback else len(rows),
                            exact_candidates=exact_candidates, candidates=view.candidate_count,
                            exact_candidate_limit_reached=exact_candidates == policy["candidate_limit"],
                            candidate_limit_reached=view.candidate_count == policy["candidate_limit"],
                            total_direct_candidates=exact_candidates + (view.candidate_count if view.fallback else 0),
                            variant_count=len(view.forms), max_evidence_chars=16384,
                            work=work.used, sql_steps=steps,
                            evidence_policy="single_fact_lexical_not_entailment" if view.fallback else "exact_authorized_packet",
                            candidate_window="bounded_not_exhaustive")
            for row in rows:
                row["retrieval_method"] = method
                row[metadata_key] = metadata.copy()
            return result_type(rows, metadata)
        except sqlite3.OperationalError as exc:
            if steps < sql_limit or str(exc) != "interrupted":
                raise
            raise ValueError("typo search exceeded SQL work budget") from None
        finally:
            db.set_progress_handler(None, 0)
            store._transaction_state.connection = previous
            if own_snapshot:
                db.rollback()
