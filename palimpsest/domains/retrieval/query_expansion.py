"""Issue 29: reviewed lexical aliases, never generated semantic paraphrases.

Reuses the bounded lexical snapshot and the canonical Store policy engine.
"""
import re
from palimpsest import retrieval
from .multilingual_normalization import QueryView as LiteralView, _WORD, _QUOTED, _PATH
from .typo_fallback import QueryView as BoundedView, bounded_search, DEFAULTS, MAXIMA
from .lexical_alias_packs import PACKS

VERSION = PACKS['query-expansion-v1'].version
# Reviewed engine-name alias only, with mandatory database context. In particular
# 'postgres' alone may name an OS account, so is not a safe expansion request.
RULES = {PACKS['query-expansion-v1'].alias_id: PACKS['query-expansion-v1'].forms}


def validate_policy(value, query, limit):
    if not isinstance(value, dict) or set(value) - {"version", "aliases", *DEFAULTS}:
        raise ValueError("invalid expansion_policy")
    if not isinstance(value.get('version'), str) or value['version'] not in PACKS:
        raise ValueError("unsupported expansion version; explicit version required")
    if (not isinstance(query, str) or not query.strip() or
            len(query.encode("utf-8")) > 2048):
        raise ValueError("expansion query must be nonempty and at most 2048 bytes")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("expansion limit must be 1..100")
    if value.get('version') == 'query-expansion-v2':
        return validate_workflow_policy(value, query, limit)
    if value.get('version') == 'git-working-tree-v1':
        return validate_git_worktree_policy(value, query, limit)
    aliases = value.get('aliases')
    if aliases != [PACKS[VERSION].alias_id]:
        raise ValueError("expansion aliases must select the reviewed postgres-engine rule")
    words = [m.group() for m in _WORD.finditer(query)]
    selected = [word for word in RULES[aliases[0]] if word in words]
    # Selecting both spellings is ambiguous: preserve the request, do not collapse
    # an explicit two-term constraint into a single equivalent predicate.
    if (len(selected) != 1 or
            not set(PACKS[VERSION].context_terms) <= set(retrieval.query_support_tokens(query))):
        raise ValueError("ambiguous expansion: select one engine spelling with database context")
    protected = [m.group() for pattern in (_QUOTED, _PATH) for m in pattern.finditer(query)]
    if any(selected[0] in [m.group() for m in _WORD.finditer(text)] for text in protected):
        raise ValueError("expansion cannot select quoted text or paths")
    if (len(retrieval.query_support_tokens(query)) > 32 or
            len(retrieval.query_support_clauses(query)) != 1 or retrieval.relation_query(query)):
        raise ValueError("expansion supports one non-relational clause and at most 32 substantive terms")
    pack = PACKS[VERSION]
    policy = {"version": VERSION, "aliases": list(aliases), "terms": selected,
              'context_terms': list(pack.context_terms),
              'literal_exclusions': list(pack.literal_exclusions),
              'max_expansions': pack.max_expansions,
              "original_query": query, "rules": {aliases[0]: list(RULES[aliases[0]])}}
    for key, default in DEFAULTS.items():
        val = value.get(key, default)
        if type(val) is not int or not 1 <= val <= MAXIMA[key]:
            raise ValueError("invalid expansion " + key)
        policy[key] = val
    return policy


class QueryView(BoundedView):
    def __init__(self, query, policy, work, fallback=False):
        LiteralView.__init__(self, query, {"language": "fr", "terms": []})
        self.policy, self.work, self.fallback = policy, work, fallback
        self.candidate_count = 0
        self.forms = list(RULES[policy["aliases"][0]]) if fallback else []
        self.mapping = {form: policy["terms"][0] for form in self.forms}
        self.cache = {}

    def text(self, text):
        self.work.charge(len(text) + 1)
        if len(text) > 16384:
            raise ValueError("expansion evidence exceeds text work budget")
        if text not in self.cache:
            protected = [m for pattern in (_QUOTED, _PATH) for m in pattern.finditer(text)]

            def replace(match):
                self.work.charge(len(protected) + 1)
                word = match.group()
                if word.casefold() in self.mapping:
                    if word not in self.mapping or any(p.start() <= match.start() < p.end() for p in protected):
                        return "literal_" + word.encode("utf-8").hex()
                    return self.mapping[word]
                return word

            self.cache[text] = _WORD.sub(replace, text)
        return self.cache[text]



WORKFLOW_VERSION = PACKS['query-expansion-v2'].version
_WORKFLOW_PATTERN = re.compile(r'(?<![\w./-])(?:next_action|next[ \t]+action)(?![\w./-])')

def validate_workflow_policy(value, query, limit):
    pack = PACKS[WORKFLOW_VERSION]
    if value.get('aliases') != [pack.alias_id]:
        raise ValueError('v2 expansion requires the reviewed workflow-next-action rule')
    hits=list(_WORKFLOW_PATTERN.finditer(query))
    if (len(hits) != 1 or
            not set(PACKS[WORKFLOW_VERSION].context_terms) <=
            set(retrieval.query_support_tokens(query))):
        raise ValueError('workflow expansion requires one next-action spelling and ticket context')
    protected=[m for pattern in (_QUOTED,_PATH) for m in pattern.finditer(query)]
    if any(p.start() <= hits[0].start() < p.end() for p in protected):
        raise ValueError('workflow expansion cannot select quoted text or paths')
    if len(retrieval.query_support_tokens(query))>32 or len(retrieval.query_support_clauses(query))!=1 or retrieval.relation_query(query):
        raise ValueError('workflow expansion requires one non-relational clause')
    policy={'version':WORKFLOW_VERSION,'aliases':[pack.alias_id],'terms':[hits[0].group()],
            'context_terms':list(pack.context_terms),
            'literal_exclusions':list(pack.literal_exclusions),
            'max_expansions':pack.max_expansions,
            'original_query':query,'rules':{pack.alias_id:list(pack.forms)}}
    for key,default in DEFAULTS.items():
        val=value.get(key,default)
        if type(val) is not int or not 1<=val<=MAXIMA[key]:raise ValueError('invalid expansion '+key)
        policy[key]=val
    return policy

class WorkflowView(QueryView):
    def __init__(self, query, policy, work, fallback=False):
        LiteralView.__init__(self,query,{'language':'fr','terms':[]})
        self.policy,self.work,self.fallback=policy,work,fallback
        self.candidate_count=0;self.forms=list(PACKS[WORKFLOW_VERSION].forms) if fallback else []
        self.mapping={};self.cache={}
        if fallback:self.exact_tokens=[x for x in self.exact_tokens if x!='next_action']
    def text(self,text):
        self.work.charge(len(text)+1)
        if len(text)>16384:raise ValueError('expansion evidence exceeds text work budget')
        if text not in self.cache:
            protected=[m for pattern in (_QUOTED,_PATH) for m in pattern.finditer(text)]
            if self.fallback:
                # Paths, quotes and differently cased labels cannot introduce
                # an equivalence by falling through ordinary case folding.
                self.work.charge(len(protected)+1)
                ranges=[p for p in protected if re.search(r'next[_ \t]+action',p.group(),re.I)]
                masked=text
                for p in sorted(ranges,key=lambda p:p.start(),reverse=True):
                    self.work.charge(len(masked)+1)
                    masked=masked[:p.start()]+'literal_'+p.group().encode().hex()+masked[p.end():]
                self.work.charge(len(masked)+1)
                masked=re.sub(r'(?<![\w./-])(?:next_action|next[ \t]+action)(?![\w./-])',
                    lambda m: 'next_action' if m.group()==m.group().lower() else 'literal_'+m.group().encode().hex(),
                    masked,flags=re.I)
                self.cache[text]=masked
            else:
                self.cache[text]=text
        return self.cache[text]
    def match(self,query):
        quoted=lambda word:'"'+word.replace('"','""')+'"'
        groups=[]
        for term in dict.fromkeys(retrieval.query_support_tokens(self.text(query))):
            forms=self.forms if term=='next_action' else retrieval.query_candidate_tokens(term)
            groups.append('('+' OR '.join(quoted(x) for x in forms)+')')
        return ' AND '.join(groups)


_WORKTREE_PATTERN = re.compile(r'(?<![\w./-])(?:worktree|working[ \t]+tree)(?![\w./-])')
_NEGATION_PATTERN = re.compile(r'\b(?:no|not|never|without|cannot|neither|nor)\b', re.I)


def validate_git_worktree_policy(value, query, limit):
    pack = PACKS['git-working-tree-v1']
    if value.get('aliases') != [pack.alias_id]:
        raise ValueError('git worktree expansion requires the reviewed git-working-tree pack')
    hits = list(_WORKTREE_PATTERN.finditer(query))
    terms = set(retrieval.query_support_tokens(query))
    has_worktree_term = 'worktree' in terms or {'working', 'tree'} <= terms
    if len(hits) != 1 or 'git' not in terms or not has_worktree_term:
        raise ValueError('git worktree expansion requires one worktree spelling and git context')
    protected = [m for pattern in (_QUOTED, _PATH) for m in pattern.finditer(query)]
    if any(p.start() <= hits[0].start() < p.end() for p in protected):
        raise ValueError('git worktree expansion cannot select quoted text or paths')
    if _NEGATION_PATTERN.search(query):
        raise ValueError('git worktree expansion refuses negated queries')
    if (len(retrieval.query_support_tokens(query)) > 32 or
            len(retrieval.query_support_clauses(query)) != 1 or retrieval.relation_query(query)):
        raise ValueError('git worktree expansion requires one non-relational clause')
    policy = {'version': pack.version, 'aliases': [pack.alias_id],
              'terms': [hits[0].group()], 'rules': {pack.alias_id: list(pack.forms)},
              'context_terms': list(pack.context_terms),
              'literal_exclusions': list(pack.literal_exclusions),
              'max_expansions': pack.max_expansions, 'original_query': query}
    for key, default in DEFAULTS.items():
        val = value.get(key, default)
        if type(val) is not int or not 1 <= val <= MAXIMA[key]:
            raise ValueError('invalid expansion ' + key)
        policy[key] = val
    return policy


class GitWorktreeView(BoundedView):
    """Explicit lower-case Git worktree alias; never rewrites literals/paths."""
    def __init__(self, query, policy, work, fallback=False):
        LiteralView.__init__(self, query, {'language': 'fr', 'terms': []})
        self.policy, self.work, self.fallback = policy, work, fallback
        self.candidate_count = 0
        self.forms = list(PACKS['git-working-tree-v1'].forms) if fallback else []
        self.cache = {}

    def text(self, text):
        self.work.charge(len(text) + 1)
        if len(text) > 16384:
            raise ValueError('expansion evidence exceeds text work budget')
        if text not in self.cache:
            protected = [m for pattern in (_QUOTED, _PATH) for m in pattern.finditer(text)]
            if not self.fallback:
                self.cache[text] = text
            else:
                def replace(match):
                    self.work.charge(len(protected) + 1)
                    if (_NEGATION_PATTERN.search(text) or
                            any(p.start() <= match.start() < p.end() for p in protected)):
                        return 'literal_' + match.group().encode('utf-8').hex()
                    return 'worktree'
                self.cache[text] = _WORKTREE_PATTERN.sub(replace, text)
        return self.cache[text]

    def match(self, query):
        quoted = lambda word: '"' + word.replace('"', '""') + '"'
        terms = dict.fromkeys(retrieval.query_support_tokens(self.text(query)))
        groups = []
        for term in terms:
            forms = self.forms if term == 'worktree' else retrieval.query_candidate_tokens(term)
            groups.append('(' + ' OR '.join(quoted(form) for form in forms) + ')')
        return ' AND '.join(groups)


class ExpansionResults(list):
    def __init__(self, rows, metadata):
        super().__init__(rows)
        self.expansion_metadata = metadata


def search(store, query, value, **kwargs):
    policy = validate_policy(value, query, kwargs["limit"])
    try:
        view = (WorkflowView if policy['version'] == WORKFLOW_VERSION else
                GitWorktreeView if policy['version'] == 'git-working-tree-v1' else QueryView)
        return bounded_search(store, query, policy, view,
                              metadata_key="expansion_retrieval",
                              result_type=ExpansionResults,
                              fallback_method="bounded-query-expansion", **kwargs)
    except ValueError as exc:
        # The common budget machinery predates expansion. Keep its contract but
        # do not mislabel this operation as a typo search in public errors.
        if str(exc).startswith("typo "):
            raise ValueError("expansion " + str(exc)[5:]) from None
        raise
