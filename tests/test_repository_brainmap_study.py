import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evaluation.repository_brainmap_fixture import (
    SOURCE_GROUPS,
    _source_body,
    seed_service,
)
from evaluation.repository_brainmap_study import (
    MAX_EVIDENCE_BYTES,
    SOURCE_REVISION,
    evidence,
    load_tasks,
    task_prompt,
    text_graph_context,
)

ROOT = Path(__file__).resolve().parents[1]
# Pinned-source line ranges and the disposable graph read a historical revision
# that lives in upstream ancestry absent from a public source-only snapshot.
PINNED_SOURCE_UNAVAILABLE = (
    "pinned repository source revision %s is not present in this source-only "
    "snapshot" % SOURCE_REVISION
)


def _pinned_source_available():
    try:
        probe = subprocess.run(
            ["git", "-C", str(ROOT), "cat-file", "-e", SOURCE_REVISION + "^{commit}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except OSError:
        return False
    return probe.returncode == 0


class RepositoryBrainMapStudyTests(unittest.TestCase):
    def test_frozen_tasks_match_the_historical_repository_corpus(self):
        tasks = load_tasks()
        self.assertEqual(len(tasks["cases"]), 12)
        self.assertEqual(SOURCE_REVISION, "4b3fa04797088369baaf8f19ad71d8d9aebf3958")
        self.assertEqual(len(text_graph_context()["nodes"]), 9)
        for arm in ("text", "brainmap"):
            for case in tasks["cases"]:
                prompt = task_prompt(case["id"], arm)
                self.assertIn(case["query"], prompt)

    def test_arm_prompts_differ_only_by_the_image_instruction(self):
        text = task_prompt("invalid-turn-role", "text")
        brainmap = task_prompt("invalid-turn-role", "brainmap")
        self.assertEqual(
            text.replace("No image is attached; use the textual source/document graph below.", "ARM"),
            brainmap.replace(
                "A screenshot of the actual WholeAtlas BSC sphere is attached. It shows only the same authorized source/document nodes and containment edges listed below.",
                "ARM",
            ),
        )

    def test_evidence_broker_returns_pinned_read_only_line_ranges(self):
        if not _pinned_source_available():
            self.skipTest(PINNED_SOURCE_UNAVAILABLE)
        result = evidence("invalid-turn-role", "evaluation/replay_harness.py", 1, 5)
        self.assertEqual(result["source_revision"], SOURCE_REVISION)
        self.assertEqual(result["start_line"], 1)
        self.assertEqual(result["end_line"], 5)
        self.assertEqual(len(result["text"].splitlines()), 5)
        self.assertLess(len(__import__("json").dumps(result).encode()), MAX_EVIDENCE_BYTES)
        pinned_line = _source_body(SOURCE_REVISION, "evaluation/replay_harness.py").decode().splitlines()[52]
        self.assertEqual(
            evidence("invalid-turn-role", "evaluation/replay_harness.py", 53, 1)["text"],
            f"53: {pinned_line}",
        )
        with self.assertRaisesRegex(ValueError, "outside"):
            evidence("invalid-turn-role", "pyproject.toml", 1, 5)
        with self.assertRaisesRegex(ValueError, "line_count"):
            evidence("invalid-turn-role", "evaluation/replay_harness.py", 1, 81)

    def test_disposable_native_source_graph_contains_only_repo_documents(self):
        if not _pinned_source_available():
            self.skipTest(PINNED_SOURCE_UNAVAILABLE)
        with tempfile.TemporaryDirectory() as temporary:
            with patch(
                "evaluation.repository_brainmap_fixture._git",
                side_effect=AssertionError("fixture must not read checkout HEAD"),
            ):
                service, store, owner, revision, graph = seed_service(
                    Path(temporary) / "fixture.sqlite3", "disposable-test-token"
                )
            self.assertEqual(revision, SOURCE_REVISION)
            self.assertEqual(graph["source_count"], 3)
            self.assertEqual(graph["node_count"], 9)
            self.assertEqual(graph["edge_count"], 6)
            self.assertEqual({node["type"] for node in graph["nodes"]}, {"source", "document"})
            with store._connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM knowledge_proposals").fetchone()[0], 0)
            selected = service.knowledge.dispatch("source_graph", {}, principal=owner)
            self.assertEqual(selected["node_count"], 9)
            expected = {
                path: hashlib.sha256(_source_body(SOURCE_REVISION, path)).hexdigest()
                for paths in SOURCE_GROUPS.values()
                for path in paths
            }
            actual = {
                node["path"]: node["revision"]
                for node in graph["nodes"]
                if node["type"] == "document"
            }
            self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
