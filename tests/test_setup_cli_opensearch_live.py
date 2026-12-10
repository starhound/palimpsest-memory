"""Live OpenSearch checks for `palimpsest-setup create-opensearch`.

Runs only when ``PALIMPSEST_TEST_OPENSEARCH_PORT`` points at a disposable
OpenSearch node, the same convention the repository's other live suites use.
The test owns one uniquely named index and deletes only that index.
"""

import json
import os
import subprocess
import sys
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT", "")
HOST = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_HOST", "127.0.0.1")
ROOT = Path(__file__).resolve().parents[1]
INDEX = "palimpsest-setup-live-" + uuid.uuid4().hex[:10]
NAMESPACE = "team/live-setup"
WORKSPACE = "project"
DIMENSION = 8
MODEL = "live-fixture-model"


def request(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    call = urllib.request.Request(
        f"http://{HOST}:{PORT}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(call, timeout=15) as response:
        return response.status, json.load(response)


def setup_cli(*arguments):
    command = [sys.executable, "-m", "palimpsest.setup_cli", *arguments]
    result = subprocess.run(
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    return result.returncode, (
        json.loads(result.stdout) if result.stdout.strip() else {}
    )


@unittest.skipUnless(PORT, "PALIMPSEST_TEST_OPENSEARCH_PORT is not set")
class LiveAuthoritySetupTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(self.cleanup)
        _, root = request("GET", "/")
        self.assertEqual(root["version"]["distribution"], "opensearch")

    def cleanup(self):
        try:
            request("DELETE", f"/{INDEX}")
        except OSError:
            pass

    def arguments(self, *extra, index=INDEX):
        return [
            "create-opensearch",
            "--url",
            f"http://{HOST}:{PORT}",
            "--index",
            index,
            "--dimension",
            str(DIMENSION),
            "--embedding-url",
            "http://127.0.0.1:18080/v1",
            "--embedding-model",
            MODEL,
            "--namespace",
            NAMESPACE,
            "--workspace",
            WORKSPACE,
            "--auth-mode",
            "none",
            *extra,
        ]

    def test_plan_then_explicit_initialization_creates_and_verifies_one_index(self):
        code, payload = setup_cli(*self.arguments())
        self.assertEqual(code, 0, payload)
        self.assertFalse(payload["authority_created"])
        with self.assertRaises(urllib.error.HTTPError) as missing:
            request("GET", f"/{INDEX}")
        missing.exception.close()

        code, payload = setup_cli(*self.arguments("--apply-initialization"))
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["initialization"]["verified"], payload)
        _, mapping = request("GET", f"/{INDEX}/_mapping")
        meta = mapping[INDEX]["mappings"]["_meta"]
        self.assertEqual(meta["schema"], "palimpsest-authority-v1")
        self.assertEqual(meta["model"], MODEL)
        self.assertEqual(meta["namespace"], NAMESPACE)
        self.assertEqual(meta["workspace"], WORKSPACE)
        self.assertEqual(
            mapping[INDEX]["mappings"]["properties"]["vector"]["dimension"], DIMENSION
        )
        self.assertFalse(mapping[INDEX].get("aliases"))

        code, payload = setup_cli(*self.arguments("--apply-initialization"))
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["initialization"]["verified"], payload)

    def test_incompatible_existing_index_is_refused_and_left_alone(self):
        request("PUT", f"/{INDEX}", {"settings": {"index": {"number_of_replicas": 0}}})
        _, before = request("GET", f"/{INDEX}")
        code, payload = setup_cli(*self.arguments("--apply-initialization"))
        self.assertEqual(code, 1, payload)
        self.assertFalse(payload["initialization"]["verified"])
        _, after = request("GET", f"/{INDEX}")
        self.assertEqual(before[INDEX]["settings"], after[INDEX]["settings"])
        self.assertEqual(before[INDEX]["mappings"], after[INDEX]["mappings"])


if __name__ == "__main__":
    unittest.main()
