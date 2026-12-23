"""Bounded, opt-in orthographic equivalences; never translation/transliteration."""
import re
import unicodedata

from palimpsest import retrieval

VERSION = "multilingual-normalization-v1"
CANONICAL_VERSION = "multilingual-normalization-v2"
MAX_SQL_STEPS = 200_000
MAX_PYTHON_WORK = 1_000_000
MAX_EVIDENCE_CHARS = 16384
# Deliberately small reviewed lexical vocabulary. Ambiguous minimal pairs such
# as si/sí, ou/où, resume/résumé and all arbitrary user mappings are excluded.
SPELLINGS = {
    "fr": {"café": ("café", "cafe")},
    "es": {"configuración": ("configuración", "configuracion"),
           "información": ("información", "informacion"),
           "conexión": ("conexión", "conexion")},
}
# v2 adds canonical composition only, not cross-script or accentless aliases.
# Script is a caller-declared constraint, never language detection.
CANONICAL_SCRIPTS = {"el": ("GREEK",), "ru": ("CYRILLIC",),
                     "ko": ("HANGUL",), "ja": ("HIRAGANA", "KATAKANA")}
_WORD = re.compile(r"/?[\w\u0300-\u036f\u3099\u309a]+(?:[./-][\w\u0300-\u036f\u3099\u309a]+)*", re.UNICODE)
_PATH = re.compile(r"(?<!\w)(?:/|\./|\.\./)[^\s\"'`“”‘’「」『』«»]+")
_QUOTED = re.compile(r'"([^"\n]+)"|`([^`\n]+)`|“([^”\n]+)”|‘([^’\n]+)’|\'([^\'\n]+)\'|「([^」\n]+)」|『([^』\n]+)』|«([^»\n]+)»')


def _canonical_term(term, language):
    return (isinstance(term, str) and 1 <= len(term) <= 48 and
            unicodedata.normalize("NFC", term) == term and term.isalpha() and
            term == term.lower() and
            all(unicodedata.name(c, "").startswith(CANONICAL_SCRIPTS[language]) for c in term))


def validate_policy(value, query, limit):
    if not isinstance(value, dict) or set(value) - {"version", "language", "terms"}:
        raise ValueError("invalid normalization_policy")
    version = value.get("version", VERSION)
    if version not in (VERSION, CANONICAL_VERSION):
        raise ValueError("unsupported normalization version")
    language = value.get("language")
    languages = set(SPELLINGS) | (set(CANONICAL_SCRIPTS) if version == CANONICAL_VERSION else set())
    if not isinstance(language, str) or language not in languages:
        raise ValueError("unsupported normalization language for version")
    terms = value.get("terms")
    if (not isinstance(terms, list) or not 1 <= len(terms) <= 3 or
            any(not isinstance(t, str) or
                (t not in SPELLINGS[language] if language in SPELLINGS else not _canonical_term(t, language))
                for t in terms) or
            len(set(terms)) != len(terms)):
        raise ValueError("normalization terms require 1..3 distinct reviewed entries or NFC script words of 1..48 letters")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a nonempty string")
    if len(query.encode("utf-8")) > 8192:
        raise ValueError("query exceeds 8192 bytes")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("normalization limit must be 1..100")
    return {"version": version, "language": language, "terms": sorted(terms)}


class QueryView:
    def __init__(self, query, policy):
        self.policy = policy
        self.work_used = 0
        self.mapping = {spelling: term for term in policy["terms"]
                        for spelling in SPELLINGS.get(policy["language"], {}).get(term, (term,))}
        self.query_words = {m.group() for m in _WORD.finditer(query)}
        self.literals = [next(g for g in m.groups() if g is not None)
                         for m in _QUOTED.finditer(query)]
        # All non-lowercase lexical words (names/scripts), IDs, paths and mixed
        # script tokens retain byte/case-sensitive matching in this opt-in path.
        paths = list(_PATH.finditer(query))
        self.exact_tokens = [m.group() for m in paths] + [
            m.group() for m in _WORD.finditer(query)
            if not any(p.start() <= m.start() < p.end() for p in paths)
            and not self._lexical(m.group()) and retrieval.query_support_tokens(m.group())]

    def _lexical(self, word):
        nfc = unicodedata.normalize("NFC", word)
        if (self.policy.get("version") == CANONICAL_VERSION and
                self.policy["language"] in CANONICAL_SCRIPTS and nfc in self.mapping):
            return _canonical_term(nfc, self.policy["language"])
        return bool(nfc and nfc.isalpha() and nfc.islower() and
                    all("LATIN" in unicodedata.name(c, "") for c in nfc))

    def _charge_work(self, amount):
        # Bounded typo/expansion subclasses share the literal protection code.
        self.work_used += amount
        if self.work_used > MAX_PYTHON_WORK:
            raise ValueError("normalization search exceeded Python work budget")

    def text(self, text):
        self._charge_work(len(text) + 1)
        if len(text) > MAX_EVIDENCE_CHARS:
            raise ValueError("normalization evidence exceeds 16384 characters")
        protected = [m for pattern in (_QUOTED, _PATH) for m in pattern.finditer(text)]
        self._charge_work(len(self.mapping))
        folded = {form.casefold(): term for form, term in self.mapping.items()}
        def replace(match):
            self._charge_work(len(protected) + 1)
            word = match.group()
            if not self._lexical(word):
                # Do not let casefold downstream turn a protected name into a
                # selected lexical equivalence (Cafe/Café are distinct names).
                if unicodedata.normalize("NFC", word).casefold() in folded:
                    return "literal_" + word.encode("utf-8").hex()
                return word
            nfc = unicodedata.normalize("NFC", word)
            # Quoted/path evidence cannot introduce an equivalence for a lexical
            # query. Identical original spellings remain usable as exact text.
            if (nfc in self.mapping and word not in self.query_words and
                    any(p.start() <= match.start() < p.end() for p in protected)):
                return "literal_" + word.encode("utf-8").hex()
            # Only caller-selected entries are changed, including NFC. No
            # global accent stripping, compatibility folding or script mapping.
            return self.mapping.get(nfc, word)
        return _WORD.sub(replace, text)

    def literals_supported(self, evidence):
        self._charge_work(sum(len(t) for t in evidence) * (1 + len(self.exact_tokens) + len(self.literals)))
        return (all(any(literal in text for text in evidence) for literal in self.literals)
                and all(any(re.search(r"(?<![\w\u0300-\u036f\u3099\u309a./-])" + re.escape(token) +
                                      r"(?![\w\u0300-\u036f\u3099\u309a./-])", text)
                            for text in evidence) for token in self.exact_tokens))

    def names_supported(self, query, names):
        query_words = [m.group() for m in _WORD.finditer(query)]
        self._charge_work(len(self.mapping) + sum(len(n) + 1 for n in names) * (len(query_words) + 1))
        folded = {form.casefold(): term for form, term in self.mapping.items()}
        for name in names:
            for match in _WORD.finditer(name):
                word = match.group()
                canonical = folded.get(unicodedata.normalize("NFC", word).casefold())
                if canonical and any(folded.get(unicodedata.normalize("NFC", q).casefold()) == canonical
                                     and q != word for q in query_words):
                    return False
        return True

    def tokens(self, text):
        return retrieval.query_support_tokens(self.text(text))

    def clauses(self, text):
        return retrieval.query_support_clauses(self.text(text))

    def candidates(self, text):
        self._charge_work(len(text) + 1)
        if self.policy.get("version") == CANONICAL_VERSION:
            # unicode61 does not compose Greek/Cyrillic/kana/Jamo. Search both
            # canonical encodings of selected words, not a dictionary/corpus.
            # Prefix/fragment coincidences still need full predicate admission.
            selected = []
            for match in _WORD.finditer(text):
                word = unicodedata.normalize("NFC", match.group())
                if word in self.mapping and self._lexical(match.group()):
                    for form in (word, unicodedata.normalize("NFD", word)):
                        selected.extend(retrieval.query_candidate_tokens(form))
            return tuple(dict.fromkeys(selected + list(retrieval.query_candidate_tokens(text))))
        # unicode61's default accent-insensitive index retrieves these Latin
        # variants already. Predicate admission still requires the exact policy.
        # Use real indexed spellings, never the protected-name placeholders
        # used only by predicate support. OR terms remain quoted by Store.
        return retrieval.query_candidate_tokens(text)

    def decision(self, query, evidence):
        decision = retrieval.query_support_decision(self.text(query), [self.text(t) for t in evidence])
        if decision.supported and not self.literals_supported(evidence):
            return retrieval.QuerySupportDecision(False, decision.threshold_version, (), (),
                                                  ("exact_literal_unsupported",))
        return decision
