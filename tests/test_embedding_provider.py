import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from palimpsest.embedding_provider import RemoteGPUEmbeddingProvider, EmbeddingProviderError


class _Handler(BaseHTTPRequestHandler):
    seen = []
    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        self.__class__.seen.append((self.path, dict(self.headers), body))
        text = body["input"]
        items = text if isinstance(text, list) else [text]
        payload = {"object": "list", "model": body["model"],
                   "data": [{"object": "embedding", "index": i,
                             "embedding": [float(i + 1), 0.0, 0.0]}
                            for i, _ in enumerate(items)],
                   "usage": {"prompt_tokens": 1, "total_tokens": 1}}
        encoded = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)
    def log_message(self, *_):
        pass


class EmbeddingProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _Handler.seen = []
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        assert not cls.thread.is_alive()

    def test_batch_is_versioned_normalized_and_authenticated(self):
        provider = RemoteGPUEmbeddingProvider(self.base, "test-model", api_key="secret", timeout=2)
        result = provider.embed(["one", "two"])
        self.assertEqual(result.model_id, "test-model")
        self.assertEqual(result.dimension, 3)
        self.assertEqual(len(result.vectors), 2)
        self.assertAlmostEqual(sum(x*x for x in result.vectors[0]), 1.0)
        path, headers, body = _Handler.seen[-1]
        self.assertEqual(path, "/v1/embeddings")
        self.assertEqual(headers["Authorization"], "Bearer secret")
        self.assertEqual(body["input"], ["one", "two"])

    def test_dimension_drift_fails_closed(self):
        provider = RemoteGPUEmbeddingProvider(self.base, "test-model", timeout=2)
        first = provider.embed(["one"])
        self.assertEqual(first.dimension, 3)
        provider._dimension = 2
        with self.assertRaises(EmbeddingProviderError):
            provider.embed(["two"])

    def test_rejects_non_loopback_without_explicit_opt_in(self):
        with self.assertRaises(ValueError):
            RemoteGPUEmbeddingProvider("http://example.invalid/v1", "model")

    def test_from_environment_allows_explicit_host_gateway_opt_in(self):
        provider = RemoteGPUEmbeddingProvider.from_environment(
            environ={
                "REMOTE_GPU_EMBEDDING_URL": "http://host.docker.internal:8000/v1",
                "REMOTE_GPU_EMBEDDING_MODEL": "remote-gpu-model",
                "REMOTE_GPU_API_KEY": "secret",
                "REMOTE_GPU_EMBEDDING_ALLOW_REMOTE": "1",
            },
        )
        self.assertEqual(provider.base_url, "http://host.docker.internal:8000/v1")
        self.assertEqual(provider.model_id, "remote-gpu-model")
        self.assertEqual(provider.api_key, "secret")

    def test_from_environment_ignores_lm_studio_configuration(self):
        with self.assertRaises(ValueError):
            RemoteGPUEmbeddingProvider.from_environment(environ={
                "LM_STUDIO_EMBEDDING_URL": "http://127.0.0.1:1234/v1",
                "LM_STUDIO_EMBEDDING_MODEL": "local-model",
                "LM_STUDIO_API_KEY": "secret",
            })


if __name__ == "__main__":
    unittest.main()
