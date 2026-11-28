import unittest
from pathlib import Path


class TestReleasePathPortability(unittest.TestCase):
    def test_test_and_benchmark_temp_paths_have_no_machine_specific_root(self):
        root = Path(__file__).resolve().parents[1]
        files = [*root.glob("tests/test_*.py"), root / "benchmarks/bench_capability.py"]
        forbidden = ("/home/" + "example/.cache", "/home/" + "example/workspace/project")
        offenders = [
            f"{path}:{token}"
            for path in files
            for token in forbidden
            if token in path.read_text()
        ]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
