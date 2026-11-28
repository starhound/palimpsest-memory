"""Literal BSC capture must not rewrite source punctuation before review."""

import hashlib
import tempfile
import threading
import unittest
from pathlib import Path

from adapters.global_http import serve
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.ingestion import extract_explicit
from palimpsest.service import Service
from palimpsest.store import Store


class BscLiteralCaptureTests(unittest.TestCase):
    def test_authenticated_capture_review_recall_preserves_terminal_literal_values(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            server = serve(
                path,
                "127.0.0.1",
                0,
                "synthetic-literal-capture",
                agent="reviewer",
                deployment="fixture",
                workspace="study",
            )
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                endpoint = f"http://127.0.0.1:{server.server_port}"
                identity = Identity("reviewer", "fixture", "study")
                writer = RemoteClient(endpoint, "synthetic-literal-capture", identity)
                approved_ids = []
                for index, value in enumerate(("Mira.", "Mira!", "Mira?", "Mira...")):
                    with self.subTest(value=value):
                        content = f"Cedar{index} | owner | {value}"
                        args = {
                            "conversation_id": "literal-capture",
                            "session_id": "A",
                            "turn_id": str(index),
                            "content": "Remember that " + content,
                            "request_id": "capture-" + str(index),
                        }
                        captured = writer._request("ingest_turn", args)
                        candidate = writer._request(
                            "candidate_inspect", {"id": captured["candidate_id"]}
                        )
                        self.assertEqual(candidate["content"], content)
                        self.assertEqual(candidate["status"], "pending")
                        self.assertEqual(
                            writer.bsc_association_recall(f"Cedar{index}", "owner")[
                                "results"
                            ],
                            [],
                        )
                        replay = writer._request("ingest_turn", args)
                        self.assertEqual(replay, captured)
                        approved = writer._request(
                            "candidate_approve",
                            {
                                "id": candidate["id"],
                                "request_id": "review-" + str(index),
                            },
                        )
                        approved_ids.append(approved["memory_id"])
                        result = RemoteClient(
                            endpoint, writer.token, identity
                        ).bsc_association_recall(f"Cedar{index}", "owner")
                        row = result["results"][0]
                        self.assertEqual(row["content"], content)
                        self.assertEqual(row["value"], value)
                        self.assertEqual(
                            row["citation"]["fact_id"], approved["memory_id"]
                        )
                        self.assertEqual(
                            row["source_content_sha256"],
                            hashlib.sha256(content.encode()).hexdigest(),
                        )
                self.assertEqual(len(approved_ids), 4)
                rebuilt = writer._request("bsc_rebuild", {"fact_ids": approved_ids})
                self.assertEqual(rebuilt["projected"], 4)
                self.assertEqual(
                    writer.bsc_association_recall("Cedar0", "owner")["results"][0][
                        "value"
                    ],
                    "Mira.",
                )
                writer._request(
                    "forget", {"id": approved_ids[0], "request_id": "forget-first"}
                )
                self.assertEqual(
                    RemoteClient(
                        endpoint, writer.token, identity
                    ).bsc_association_recall("Cedar0", "owner")["results"],
                    [],
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

    def test_episode_capture_and_direct_store_preserve_punctuation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "memory.db")
            service = Service(store)
            for index, value in enumerate(
                ("Check backup!", "Review smoke?", "Keep suffix.")
            ):
                with self.subTest(value=value):
                    content = f"Cedar | step:{index} | {value}"
                    captured = store.ingest_turn(
                        "literal-sequence", "A", str(index), "Remember that " + content
                    )
                    candidate = service.dispatch(
                        "candidate_inspect", {"id": captured["candidate_id"]}
                    )
                    self.assertEqual(candidate["content"], content)
                    approved = service.dispatch(
                        "candidate_approve", {"id": candidate["id"]}
                    )
                    result = service.dispatch(
                        "bsc_sequence_recall", {"episode": "Cedar"}
                    )
                    row = next(
                        row
                        for row in result["results"]
                        if row["id"] == approved["memory_id"]
                    )
                    self.assertEqual(row["value"], value)
                    self.assertEqual(row["position"], index)

    def test_prose_punctuation_and_source_spans_retain_existing_contract(self):
        self.assertEqual(
            extract_explicit("Remember that Cedar is green.")["claim"], "Cedar is green"
        )
        self.assertEqual(extract_explicit("My preference is tea!")["claim"], "tea")
        self.assertIsNone(extract_explicit("Never remember Cedar | owner | Mira."))
        text = "Please remember that Cedar | owner | Mira?"
        extracted = extract_explicit(text)
        self.assertEqual(
            extracted["explanation"]["extractor_version"], "explicit-literal-v1"
        )
        span = extracted["explanation"]["spans"][0]
        self.assertEqual(text[span["start"] : span["end"]], "Cedar | owner | Mira?")
        self.assertIn(
            "conditional_or_uncertain_language", extracted["explanation"]["uncertainty"]
        )
        self.assertFalse(extracted["explanation"]["automatic_promotion_allowed"])
