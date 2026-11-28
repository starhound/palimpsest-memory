import unittest
from palimpsest.embedding_experiment import LocalEmbeddingSidecar, run_embedding_experiment

class EmbeddingExperimentTests(unittest.TestCase):
    def test_async_sidecar_isolated_and_versioned(self):
        sidecar=LocalEmbeddingSidecar()
        source=[{"id":"c1","content":"local SQLite backup"}]
        futures=sidecar.embed_candidates(source)
        result=futures[0].result()
        self.assertEqual(source[0], {"id":"c1","content":"local SQLite backup"})
        self.assertTrue(result["embedding"]["deterministic"])
        self.assertEqual(result["embedding"]["model_version"], "1.0.0")
        self.assertIn("local/offline", result["provenance"])

    def test_failure_isolated_to_candidate_future(self):
        sidecar=LocalEmbeddingSidecar()
        futures=sidecar.embed_candidates([{"id":"bad","content":None}, {"id":"ok","content":"safe"}])
        with self.assertRaises(TypeError): futures[0].result()
        self.assertEqual(futures[1].result()["candidate_id"], "ok")

    def test_benchmark_reports_paired_metrics_and_authority(self):
        report=run_embedding_experiment()
        self.assertEqual(report["authoritative"], "deterministic")
        self.assertEqual(report["baseline"]["cases"], 8)
        self.assertEqual(report["embedding_candidate_rerank"]["cases"], 8)
        self.assertIn("model_id", report["model"])

if __name__ == "__main__": unittest.main()
