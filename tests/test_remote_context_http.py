import tempfile, threading, unittest
from pathlib import Path
from adapters.global_http import serve
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.improvements import serialize_context_packet

class RemoteContextHTTPTests(unittest.TestCase):
    def test_remote_client_delivers_bounded_context_packet_over_http(self):
        with tempfile.TemporaryDirectory() as d:
            srv = serve(Path(d) / "m.sqlite3", "localhost", 0, "test-token")
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            endpoint = "http://localhost" + ":" + str(srv.server_port)
            client = RemoteClient(endpoint, "test-token", Identity("codex", "remote", "global"))
            saved = client.remember("relay context delivery", "context-test")
            client._request('provenance_repair', {'id': saved['id'],
                'user_confirmed': True, 'source_ref': 'synthetic HTTP context evidence',
                'request_id': 'context-http-provenance'})
            # Content compatibility needs room for the complete packet envelope.
            packet = client.context_packet("relay context delivery", budget=20000)
            self.assertEqual(packet["query"], "relay context delivery")
            self.assertTrue(packet["bounded"])
            self.assertLessEqual(packet["chars"], 200)
            self.assertEqual(len(serialize_context_packet(packet)), packet['serialized_bytes'])
            self.assertLessEqual(packet['serialized_bytes'], 20000)
            self.assertIn(saved["id"], [item["id"] for item in packet["items"]])

if __name__ == "__main__":
    unittest.main()
