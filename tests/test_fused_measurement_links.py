import unittest

from palimpsest.fused_relations import measurement_pair


def row(ident, content, **extra):
    return {
        "id": ident,
        "revision": 1,
        "content": content,
        "candidate_sources": ["lexical"],
        "lane_status": {"lexical": "available"},
        **extra,
    }


class MeasurementLinkTests(unittest.TestCase):
    query = "How far upstream is the creek-crossing marker from the path?"
    first = "The survey team selected marker Kestrel for the creek crossing."
    second = "Marker Kestrel stands 14 meters upstream from the footpath."

    def test_native_full_pair_preserves_candidates(self):
        from palimpsest.cognition import Native
        from palimpsest.security import CredentialRegistry
        from palimpsest.store import Store
        from tests.retention_fixtures import remember_verified
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "s.db", "synthetic", "desk")
            actor = CredentialRegistry(store).provision("synthetic", "test", "desk")
            source = Native(store, actor["token"])
            from palimpsest.domains.cognition.cog_token import (
                OnnxMiniLMEncoder,
                default_model_dir,
            )

            model = default_model_dir()
            if not (Path(model) / "model.onnx").is_file():
                self.skipTest("pinned offline semantic model unavailable")
            source._fused_dense_encoder = OnnxMiniLMEncoder(model)
            source._fused_dense_encoder_key = (
                str(Path(model).resolve()),
                source._fused_dense_encoder.name,
            )
            ids = [remember_verified(store, self.first, "user")["id"]]
            self.assertEqual(
                source.fused_candidates(self.query, abstain=True),
                {"status": "abstained", "results": []},
            )
            ids.append(remember_verified(store, self.second, "user")["id"])
            self.assertEqual(
                source.fused_candidates(self.query, limit=1, abstain=True),
                {"status": "abstained", "results": []},
            )
            result = source.fused_candidates(
                self.query, lanes=("lexical", "dense"), limit=2, abstain=True
            )
            self.assertEqual(result["status"], "supported")
            self.assertEqual({r["id"] for r in result["results"]}, set(ids))
            self.assertTrue(
                all(
                    r["candidate_sources"] and r["lane_status"]
                    for r in result["results"]
                )
            )

    def test_helper_requires_complete_pair(self):
        self.assertEqual(
            measurement_pair(self.query, [row("a", self.first), row("b", self.second)]),
            [row("a", self.first), row("b", self.second)],
        )

    def test_absent_or_inaccessible_endpoint_abstains(self):
        self.assertEqual(measurement_pair(self.query, [row("a", self.first)]), [])
        self.assertEqual(
            measurement_pair(
                self.query,
                [row("a", self.first), row("b", self.second, eligible=False)],
            ),
            [],
        )

    def test_ambiguous_endpoint_abstains(self):
        self.assertEqual(
            measurement_pair(
                self.query,
                [
                    row("a", self.first),
                    row("b", self.second),
                    row(
                        "c",
                        "Marker Kestrel stands 20 meters upstream from the footpath.",
                    ),
                ],
            ),
            [],
        )

    def test_wrong_direction_reference_and_subject_do_not_join(self):
        for first, second in (
            (
                self.first,
                "Marker Kestrel stands 14 meters downstream from the footpath.",
            ),
            (
                "Reference R4 selected marker Kestrel for the creek crossing.",
                "Reference R5: Marker Kestrel stands 14 meters upstream from the footpath.",
            ),
            (
                "The survey team selected marker Heron for the creek crossing.",
                self.second,
            ),
            (self.first, "Marker Heron stands 14 meters upstream from the footpath."),
        ):
            with self.subTest(first=first, second=second):
                self.assertEqual(
                    measurement_pair(self.query, [row("a", first), row("b", second)]),
                    [],
                )


if __name__ == "__main__":
    unittest.main()
