"""Synthetic, in-process Hermes recall regression set. Run from the repo root:

PALIMPSEST_HERMES_SOURCE=/path/to/hermes-agent python -m benchmarks.bench_hermes_recall

Scores exact ordered content, identity and revision (including all witnesses).
Each correction batch shares competing subjects and properties. Trials within
a batch are correlated; these are not production release-gate observations.
Baseline: same authority's original current, unmodified query. Fixture search
returns the tiny candidate pool, not real OpenSearch ANN ranks. Embeddings are
synthetic. No transport, credentials, model downloads, or durable writes.
This is a regression set, not a held-out natural-language quality estimate.

Limitations: a single alternate phrase rewrite after an empty search does not
handle arbitrary paraphrases, negation or predicate direction. The optional
authority relationship policy must be advertised; two-hop lexical chains are
not entailment. Incomplete projections, ambiguous anchors and discovery caps
can lead to abstention. No graph joins across time. Episodes are ordered only
within the returned limit, using retained validity, not inferred event dates.
UTC suffixes use midnight for 'as of YYYY-MM-DD', calendar days for 'on',
Monday weeks for 'last week'. Confidence is not a calibrated probability.
Update age is a proxy for review need, not expiry: 14 days for volatile text,
365 for preferences, 90 otherwise. Review-age rows remain available explicitly
but not through automatic prefetch. Unknown update age is downweighted.
"""
import json
import os
import sys
from collections import Counter
from dataclasses import asdict

from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


FACTS = (
    "Orchid deploy window Thursday", "Iris deploy window Monday",
    "Reef deadline Friday", "Aster maintenance window Sunday",
    "Luna editor preference Vim", "Birch work hours mornings",
    "Cedar timezone UTC", "Kite repository archived", "Rae owns Harbor",
    "Vega manager is Noel", "Atlas owner is Mira", "Mira member of Platform",
    "Platform manager role is Dana", "Elm owner is Kim", "Tess member of Lake",
    "Lake manager role is Evan", "Quartz policy Blue",
)
CURRENT = "Quartz policy Green"
CASES = (
    ("direct", "Orchid deploy window", (0,)),
    ("direct", "Who owns Harbor?", (8,)),
    ("paraphrase", "When is the Iris rollout slot?", (1,)),
    ("paraphrase", "What is the Orchid deployment window?", (0,)),
    ("paraphrase", "Reef due date", (2,)),
    ("paraphrase", "Aster maintenance slot", (3,)),
    ("paraphrase", "Luna preferred editor", (4,)),
    ("paraphrase", "Birch working hours", (5,)),
    ("paraphrase", "Cedar time zone", (6,)),
    ("paraphrase", "Kite repo", (7,)),
    ("paraphrase", "Who is in charge of Harbor?", (8,)),
    ("paraphrase", "Who is Vega’s supervisor?", (9,)),
    ("chain", "Atlas owner manager role", (10, 11, 12)),
    ("chain", "Atlas owner member", (10, 11)),
    ("episode", "Quartz policy as of 2025-03-01", (16,)),
    ("episode", "Quartz policy on 2025-04-01", (16, 17)),
    ("episode", "Quartz policy as of 2025-04-01T12:00:00Z", (17,)),
    ("abstain", "Elm owner manager role", ()),  # disconnected bridge
    ("abstain", "Quartz policy as of 2024-12-10", ()),
    ("abstain", "Orchid emergency rollout slot", ()),
    ("abstain", "Who is the Harbor supervisor?", ()),
    ("abstain", "Iris not deployment window", ()),
    ("abstain", "Cedar preferred editor", ()),
    ("abstain", "Reef due date extension", ()),
    ("abstain", "Kite-repo permissions", ()),
    ("abstain", "Unknown owner manager role", ()),
    ("abstain", "Aster maintenance slot encryption key", ()),
    ("abstain", "When must Reef not be completed?", ()),
    ("abstain", "When must Reef be finished early?", ()),
    ("abstain", "When must Reef Phase Two be finished?", ()),
    ("abstain", "Whose responsibility is Harbor Billing?", ()),
    ("abstain", "Whose responsibility is not Harbor?", ()),
    ("abstain", "Whose responsibility is Harbor or Elm?", ()),
    # Open-ended probes, including previously unsupported question shapes.
    ("exploratory", "When must Reef be finished?", (2,)),
    ("exploratory", "Whose responsibility is Harbor?", (8,)),
    ("exploratory", "By when do we need to wrap up Reef?", (2,)),
    ("exploratory", "Who looks after Harbor?", (8,)),
    ("exploratory", "Which day can we ship Orchid?", (0,)),
    ("exploratory", "What editor does Luna favor?", (4,)),
)


class FixtureClient:
    namespace, workspace = "synthetic", "fixture"

    def __init__(self):
        self.store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), self.namespace, self.workspace)
        self.store.initialize()
        self.selectors = {}

    def seed(self, text, replacement=None):
        record = self.store.remember(text, "evaluation:fixture", t_valid="2025-01-01T00:00:00Z")
        self.selectors[text] = (record["id"], 1)
        if replacement:
            self.store.correct(record["id"], replacement, "evaluation:fixture", 1,
                               t_valid="2025-04-01T12:00:00Z")
            self.selectors[replacement] = (record["id"], 2)

    def health(self):
        return self.store.verify()

    def call(self, name, args):
        assert name == "memory_search_hybrid"
        return {"results": self.store.search(**args)}

    def search_relationships(self, query, **kwargs):
        packet = self.store._search_relationship_packet(query, **kwargs)
        return {"results": list(packet.rows), "relationship_retrieval": {
            "chains": [[asdict(selector) for selector in path] for path in packet.chains],
            "evidence_policy": "lexical_chain_not_entailment"}}


# Query wording and evidence are specified independently of the rewrite table.
PARAPHRASES = (
    ("What is the release window for Nimbus?", "Nimbus deploy window Wednesday"),
    ("Who has ownership of Juniper?", "Engineering owns Juniper"),
    ("Who is responsible for Cobalt?", "Research owns Cobalt"),
    ("What is the cutoff date for Indigo?", "Indigo deadline September"),
    ("Briar disaster recovery plan", "Briar disaster recovery procedure uses snapshots"),
    ("How do I sign in to Trellis?", "I log in to Trellis via SSO"),
    ("Does Delta require two factor authentication?", "Delta does require 2fa"),
    ("Beacon data retention period", "Beacon data retention duration thirty days"),
    ("How to restore from backup for Pearl?", "Pearl recover from backup using archive"),
    ("What Maple likes best", "Maple prefers short reviews"),
    ("What is Raven's repository?", "Raven repo is tools/core"),
    ("What is Finch's deadline?", "Finch due date Tuesday"),
    ("Who is the manager of Aspen?", "Aspen supervisor is Rowan"),
)

PROJECTS = ("Marble", "Pine", "Dune", "Thistle", "Willow", "Grove", "Ripple", "Fog", "Shell", "Ash")
# Rotate values so an obsolete answer for one project can be current for another.
CHANGES = (
    ("deploy window", "rollout slot", ("Monday", "Thursday", "Saturday")),
    ("deadline", "due date", ("March", "April", "July")),
    ("editor preference", "preferred editor", ("Emacs", "Vim", "Nano")),
    ("timezone", "time zone", ("UTC", "CET", "JST")),
    ("manager", "supervisor", ("Robin", "Sky", "River")),
    ("backup location", "backup location", ("vault", "tape", "cloud")),
    ("release channel", "release channel", ("beta", "stable", "nightly")),
    ("review cadence", "review cadence", ("daily", "weekly", "monthly")),
    ("export format", "export format", ("JSON", "CSV", "XML")),
    ("build system", "build system", ("CMake", "Meson", "Bazel")),
)


def batches():
    client = FixtureClient()
    for fact in FACTS[:-1]:
        client.seed(fact)
    client.seed(FACTS[-1], CURRENT)
    contents = FACTS + (CURRENT,)
    yield client, [(group, query, tuple(contents[i] for i in indices)) for group, query, indices in CASES]

    client = FixtureClient()
    for _, fact in PARAPHRASES:
        client.seed(fact)
    yield client, [("paraphrase", query, (fact,)) for query, fact in PARAPHRASES]

    for start in range(0, len(PROJECTS), 2):
        client = FixtureClient()
        cases = []
        for index, project in enumerate(PROJECTS[start:start + 2], start):
            for offset, (field, alias, values) in enumerate(CHANGES):
                before = values[(index + offset) % len(values)]
                after = values[(index + offset + 1) % len(values)]
                original = f"{project} {field} {before}"
                current = f"{project} {field} {after}"
                client.seed(original, current)
                cases.append(("current", f"{project} {alias}", (current,)))
                cases.append(("obsolete_only", original, ()))
            # All key terms appear in the batch, but no single record supports them together.
            for mismatch in ("backup format", "release deadline channel", "editor build system",
                             "review supervisor", "export location"):
                cases.append(("abstain", f"{project} {mismatch}", ()))
        yield client, cases


def evaluate():
    sys.path.insert(0, os.environ["PALIMPSEST_HERMES_SOURCE"])
    from integrations.hermes.authority import PalimpsestProvider

    def observed(rows):
        return [(row["content"], row["id"], row["revision"]) for row in rows]

    scores, misses = {}, []
    for client, cases in batches():
        provider = PalimpsestProvider()
        provider._client = client
        for group, query, contents in cases:
            expected = [(text, *client.selectors[text]) for text in contents]
            baseline = client.store.search(query, limit=8)
            answer = json.loads(provider.handle_tool_call("palimpsest_recall", {"query": query, "limit": 8}))
            if "error" in answer:
                raise RuntimeError((query, answer["error"]))
            tally = scores.setdefault(group, Counter(total=0, baseline=0, enhanced=0))
            tally["total"] += 1
            tally["baseline"] += observed(baseline) == expected
            if observed(answer["results"]) == expected:
                tally["enhanced"] += 1
            else:
                misses.append((group, query))
    return {"scores": scores, "misses": misses}


if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, indent=2))
    sys.exit(any(group != "exploratory" for group, _ in report["misses"]))