import json
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch
from urllib.request import HTTPSHandler, ProxyHandler, build_opener, urlopen

from palimpsest.embedding_provider import (
    EmbeddingProviderError,
    RemoteGPUEmbeddingProvider,
    _read_response,
)
from palimpsest.vector_adapters import _NoRedirect


class _Handler(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []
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
        if text == ['redirect']:
            self.send_response(302)
            self.send_header('Location', '/redirect-target')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if text == ["chunked"]:
            self.send_header("Transfer-Encoding", "chunked")
        elif text != ["unframed"]:
            self.send_header("Content-Length", str(len(encoded) + (text == ["truncated"])))
        self.end_headers()
        try:
            if text == ["chunked"]:
                self.wfile.write(f"{len(encoded):x}\r\n".encode() + encoded + b"\r\n0\r\n\r\n")
            elif text == ["paced"]:
                for byte in encoded[:40]:
                    self.wfile.write(bytes([byte]))
                    time.sleep(0.025)
                self.wfile.write(encoded[40:])
            else:
                self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass
    def do_GET(self):
        self.seen.append((self.path, dict(self.headers), None))
        self.send_error(404)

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

    def test_response_byte_limit_applies_before_parsing(self):
        for text in ("framed", "unframed", "chunked"):
            with self.subTest(text=text):
                provider = RemoteGPUEmbeddingProvider(self.base, "test-model", timeout=2)
                with patch('palimpsest.embedding_provider._MAX_RESPONSE_BYTES', 64):
                    with self.assertRaisesRegex(EmbeddingProviderError, '^embedding provider request failed$'):
                        provider.embed([text])
                self.assertIsNone(provider.metadata['dimension'])
                self.assertEqual(provider.circuit_status['failed_requests'], 1)

    def test_embedding_redirect_is_refused_without_following_it(self):
        provider = RemoteGPUEmbeddingProvider(self.base, 'test-model', timeout=2)
        start = len(_Handler.seen)
        with self.assertRaisesRegex(EmbeddingProviderError, '^embedding provider request failed$'):
            provider.embed(['redirect'])
        self.assertEqual([entry[0] for entry in _Handler.seen[start:]], ['/v1/embeddings'])

    def test_response_body_has_absolute_deadline(self):
        provider = RemoteGPUEmbeddingProvider(self.base, "test-model", timeout=0.25)
        start = time.monotonic()
        with self.assertRaisesRegex(EmbeddingProviderError, '^embedding provider request failed$'):
            provider.embed(["paced"])
        self.assertLess(time.monotonic() - start, 0.8)
        self.assertIsNone(provider.metadata['dimension'])
        self.assertEqual(provider.circuit_status['failed_requests'], 1)

    def test_declared_length_truncation_is_refused_before_json_parsing(self):
        provider = RemoteGPUEmbeddingProvider(self.base, "test-model", timeout=2)
        with self.assertRaisesRegex(EmbeddingProviderError, '^embedding provider request failed$'):
            provider.embed(["truncated"])
        self.assertIsNone(provider.metadata['dimension'])

    @unittest.skipUnless(shutil.which('openssl'), 'requires disposable TLS certificate generation')
    def test_tls_responses_use_the_same_cap_and_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            key, certificate = (Path(directory) / name for name in ('key.pem', 'cert.pem'))
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                            '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                            '-keyout', str(key), '-out', str(certificate)],
                           check=True, capture_output=True, timeout=15)
            server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_tls.load_cert_chain(certificate, key)
            client_tls = ssl.create_default_context(cafile=str(certificate))
            opener = build_opener(ProxyHandler({}), _NoRedirect(), HTTPSHandler(context=client_tls)).open
            with HTTPServer(('127.0.0.1', 0), _Handler) as server:
                server.socket = server_tls.wrap_socket(server.socket, server_side=True)
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                endpoint = f'https://127.0.0.1:{server.server_port}/v1'
                try:
                    with patch('palimpsest.embedding_provider.urlopen', opener):
                        self.assertEqual(RemoteGPUEmbeddingProvider(endpoint, 'test-model').embed(['one']).dimension, 3)
                        with (patch('palimpsest.embedding_provider._MAX_RESPONSE_BYTES', 64),
                              self.assertRaisesRegex(EmbeddingProviderError, '^embedding provider request failed$')):
                            RemoteGPUEmbeddingProvider(endpoint, 'test-model').embed(['chunked'])
                        start = time.monotonic()
                        with self.assertRaisesRegex(EmbeddingProviderError, '^embedding provider request failed$'):
                            RemoteGPUEmbeddingProvider(endpoint, 'test-model', timeout=0.25).embed(['paced'])
                        self.assertLess(time.monotonic() - start, 0.8)
                finally:
                    server.shutdown()
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())

    def test_exact_byte_limit_accepts_complete_response(self):
        payload = json.dumps({'model': 'test-model', 'input': ['one']}).encode()
        with urlopen(self.base + '/embeddings', data=payload, timeout=2) as response:
            content_length = int(response.headers['Content-Length'])
            with patch('palimpsest.embedding_provider._MAX_RESPONSE_BYTES', content_length):
                self.assertEqual(len(_read_response(response, time.monotonic() + 2)), content_length)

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
