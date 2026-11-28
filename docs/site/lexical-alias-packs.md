# Reviewed lexical alias packs

Optional query expansion uses the immutable registry in
`palimpsest/lexical_alias_packs.py`. A caller must select one pack and its
version explicitly through `expansion_policy`; the registry does not alter
default retrieval. Each pack fixes its forms, required context terms, literal
exclusions, and maximum number of alternate expansions.

`git-working-tree-v1` selects lowercase `worktree` and `working tree` only in a
single clause containing `git`. It refuses a missing or repeated selection,
quoted or path targets, case variants/identifier-boundary uses, and negated
queries. When exact retrieval returns no supported evidence, the bounded
fallback admits only a source that supports the original query after the
reviewed spelling rewrite. The original source content is never rewritten.

The existing `query-expansion-v1` postgres engine pack and
`query-expansion-v2` ticket workflow pack are registered alongside it. Their
versions and rule forms remain stable. An alias pack is a lexical recall aid,
not a synonym generator, semantic parser, truth claim, or evidence of source
independence. New vocabulary requires a new reviewed registry entry and
counterexamples for context ambiguity, case-sensitive identifiers, quoting,
negation, and unrelated queries.
