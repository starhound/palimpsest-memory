import json,unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from palimpsest.usefulness_evaluation import run_usefulness_evaluation
class UsefulnessEvaluationTests(unittest.TestCase):
 def test_held_out_corpus_has_required_case_kinds(self):
  data=json.loads(Path("evaluation/conversational_corpus.json").read_text()); kinds={x["kind"] for x in data["cases"]}
  self.assertTrue({"relevant","irrelevant","conflicting","temporal","privacy","poisoned","code"}<=kinds)
 def test_runner_compares_baseline_and_memory_and_reports_metrics(self):
  report=run_usefulness_evaluation("test",write_reports=False); self.assertEqual(report["metrics"]["corpus_cases"],8); self.assertEqual(report["metrics"]["memory"]["privacy_violations"],0); self.assertEqual(report["metrics"]["memory"]["provenance_rate"],1.0)
 def test_reports_are_machine_readable_and_markdown(self):
  with tempfile.TemporaryDirectory() as directory, patch('palimpsest.usefulness_evaluation.REPORT_DIR', Path(directory)):
   report=run_usefulness_evaluation("test",write_reports=True); self.assertTrue((Path(directory)/"hermes_usefulness.json").exists()); self.assertIn("# Hermes usefulness evaluation",(Path(directory)/"hermes_usefulness.md").read_text()); self.assertEqual(report["corpus_sha256"],__import__("hashlib").sha256(Path("evaluation/conversational_corpus.json").read_bytes()).hexdigest())
if __name__=="__main__": unittest.main()
