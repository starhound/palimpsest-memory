"""Immutable, explicitly selected lexical alias packs reviewed in source."""
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class LexicalAliasPack:
    version: str
    alias_id: str
    forms: tuple[str, ...]
    context_terms: tuple[str, ...]
    literal_exclusions: tuple[str, ...]
    max_expansions: int


PACKS = MappingProxyType({
    'query-expansion-v1': LexicalAliasPack(
        version='query-expansion-v1', alias_id='postgres-engine',
        forms=('postgres', 'postgresql'), context_terms=('database',),
        literal_exclusions=('quoted_text', 'path', 'multiple_spellings'), max_expansions=1),
    'query-expansion-v2': LexicalAliasPack(
        version='query-expansion-v2', alias_id='workflow-next-action',
        forms=('next_action', 'next action'), context_terms=('ticket',),
        literal_exclusions=('quoted_text', 'path'), max_expansions=1),
    'git-working-tree-v1': LexicalAliasPack(
        version='git-working-tree-v1', alias_id='git-working-tree',
        forms=('worktree', 'working tree'), context_terms=('git',),
        literal_exclusions=('quoted_text', 'path', 'identifier', 'case_sensitive', 'negation'),
        max_expansions=1),
})
