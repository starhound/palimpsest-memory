import base64
import json
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from palimpsest import microsoft_oauth_http as transport
from palimpsest import microsoft_oauth_http_worker as worker
from palimpsest.knowledge_connectors import ConnectorError


class MicrosoftOAuthHTTPTests(unittest.TestCase):
    def test_form_and_endpoint_allow_only_device_and_token_protocol(self):
        body = urlencode({"client_id": "client-id", "scope": transport.SCOPES}).encode()
        self.assertEqual(transport._form_request(body, "devicecode"), "device_authorization")
        for url in (
            "http://login.microsoftonline.com/common/oauth2/v2.0/devicecode",
            "https://evil.example/common/oauth2/v2.0/devicecode",
            "https://login.microsoftonline.com/common/oauth2/v2.0/devicecode?redirect=1",
            "https://login.microsoftonline.com/common/../token",
        ):
            with self.subTest(url=url), self.assertRaises(ConnectorError):
                transport._tenant_from_url(url, "devicecode")
        for invalid in (
            urlencode({"client_id": "client-id", "scope": "Files.Read"}).encode(),
            urlencode([("client_id", "client-id"), ("client_id", "other"), ("scope", transport.SCOPES)]).encode(),
        ):
            with self.assertRaises(ConnectorError):
                transport._form_request(invalid, "devicecode")

    def test_transport_returns_bounded_400_json_and_refuses_redirect_status(self):
        response_body = b'{"error":"authorization_pending"}'
        completed = type("Completed", (), {
            "returncode": 0,
            "stdout": json.dumps({"ok": True, "status": 400, "body_b64": base64.b64encode(response_body).decode()}).encode(),
        })()
        with patch.object(transport.subprocess, "run", return_value=completed) as run:
            result = transport.microsoft_oauth_http(
                "POST",
                "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                {"Content-Type": "application/x-www-form-urlencoded"},
                urlencode({
                    "client_id": "client-id",
                    "device_code": "device-code",
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                }).encode(),
                1024,
            )
        self.assertEqual(result, (400, {}, response_body))
        self.assertEqual(run.call_args.kwargs["timeout"], transport.TIMEOUT_SECONDS)
        for status in (302, 599):
            bad = type("Completed", (), {
                "returncode": 0,
                "stdout": json.dumps({"ok": True, "status": status, "body_b64": ""}).encode(),
            })()
            with patch.object(transport.subprocess, "run", return_value=bad):
                if status == 302:
                    with self.assertRaises(ConnectorError):
                        transport.microsoft_oauth_http(
                            "POST",
                            "https://login.microsoftonline.com/common/oauth2/v2.0/devicecode",
                            {"Content-Type": "application/x-www-form-urlencoded"},
                            urlencode({"client_id": "client-id", "scope": transport.SCOPES}).encode(),
                            1024,
                        )
                else:
                    self.assertEqual(
                        transport.microsoft_oauth_http(
                        "POST",
                        "https://login.microsoftonline.com/common/oauth2/v2.0/devicecode",
                        {"Content-Type": "application/x-www-form-urlencoded"},
                        urlencode({"client_id": "client-id", "scope": transport.SCOPES}).encode(),
                        1024,
                        )[0],
                        status,
                    )

    def test_worker_refuses_redirect_and_reads_no_more_than_limit_plus_one(self):
        class Response:
            def __init__(self, status, payload):
                self.status = status
                self.payload = payload
                self.read_size = None

            def read(self, size):
                self.read_size = size
                return self.payload

        class Connection:
            response = None

            def __init__(self, *args, **kwargs):
                self.args = args

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return self.response

            def close(self):
                pass

        body = urlencode({"client_id": "client-id", "scope": worker.SCOPES}).encode()
        response = Response(200, b'{"device_code":"secret"}')
        Connection.response = response
        with patch.object(worker.http.client, "HTTPSConnection", Connection):
            value = worker.perform("common", "devicecode", "device_authorization", body, 64)
        self.assertTrue(value["ok"])
        self.assertEqual(response.read_size, 65)
        Connection.response = Response(302, b"redirect")
        with patch.object(worker.http.client, "HTTPSConnection", Connection):
            with self.assertRaises(ValueError):
                worker.perform("common", "devicecode", "device_authorization", body, 64)


if __name__ == "__main__":
    unittest.main()
