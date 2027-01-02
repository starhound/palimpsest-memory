"""Public Native timing reports must distinguish requested thread settings."""

import os
import unittest
from unittest.mock import patch

from evaluation import native_lanes_v023 as lanes
from evaluation import retrieval_changes_v023 as changes
from evaluation import retrieval_development_v023 as development


class ThreadBindingsTests(unittest.TestCase):
    def test_distinct_requests_cannot_share_a_binding(self):
        for runner in (development, changes, lanes):
            with (
                self.subTest(runner=runner.__name__),
                patch.dict(os.environ, clear=True),
            ):
                base = runner.bindings()
                os.environ["COG_TOKEN_THREADS"] = "2"
                reduced = runner.bindings()
                self.assertNotEqual(base, reduced)
                os.environ["OPENBLAS_NUM_THREADS"] = "1"
                single = runner.bindings()
                self.assertNotEqual(reduced, single)
                self.assertEqual(
                    single["requested_threads"], {"onnx_intra_op": 2, "openblas": 1}
                )
                self.assertEqual(
                    base["requested_threads"], {"onnx_intra_op": 4, "openblas": None}
                )
                self.assertEqual(
                    single[
                        "runner_sha256"
                        if runner is development
                        else "development_runner_sha256"
                    ],
                    development.provenance.file_digest(development.__file__),
                )

    def test_lane_runner_rejects_drift(self):
        with patch.dict(os.environ, COG_TOKEN_THREADS="2"):
            before = lanes.bindings()
            os.environ["COG_TOKEN_THREADS"] = "4"
            with self.assertRaises(RuntimeError):
                lanes._verify_bindings_unchanged(before)
