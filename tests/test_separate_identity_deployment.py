"""Separate-identity deployment gate for the protected review authority.

This test runs as the agent's *actual* OS identity.  It is deliberately not a
simulation: it performs real permission checks against the SQLite authority
files and reviewer/broker credential files, and (when configured) sends a real
approve request with the agent credential.

Described separate-service deployment layout (what makes this test pass):

* An OS service identity distinct from the agent UID (for example ``palimpsest``
  or ``palimpsest-service``) owns a private authority root (``0700``) containing
  ``authority.sqlite3`` and any ``-wal``/``-shm`` sidecars (``0600``).
* The reviewer and broker credential files live outside the agent's readable
  tree (for example ``/etc/palimpsest/reviewer.token`` and
  ``/etc/palimpsest/broker.token``), owned by that service identity with mode
  ``0600`` (or a protected broker mount/key store) and never in the agent's
  environment or home.
* The authority runs in protected review mode.  The agent holds only its real
  proposal/read credential (``PALIMPSEST_SEPARATE_IDENTITY_AGENT_TOKEN``); a
  ``candidate_review_approve`` call with that credential is denied with
  ``request_denied`` before any proposal lookup or mutation.

Configure the live gate with:

``PALIMPSEST_SEPARATE_IDENTITY_ROOT`` (authority directory),
``PALIMPSEST_SEPARATE_IDENTITY_SERVICE_USER`` (service OS account),
``PALIMPSEST_SEPARATE_IDENTITY_ENDPOINT`` and
``PALIMPSEST_SEPARATE_IDENTITY_AGENT_TOKEN``.

On this host no such separate identity exists.  In that case the test builds a
disposable *same-user* layout and runs the same assertions against it, which
must fail (the current agent UID can write the database directory and read the
credential files).  The failure is reported as "not deployed here" and is never
treated as a pass from simulation.
"""
import hashlib
import http.client
import json
import os
import pwd
import tempfile
import unittest
from pathlib import Path

from tests.protected_review_fixture import protected_fixture


def _approve_with_agent_credential(endpoint, token, candidate_id, digest):
    host_port = endpoint.split("://", 1)[1].split("/", 1)[0]
    host, port = host_port.split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "candidate_review_approve",
                           "arguments": {"id": candidate_id,
                                         "confirmed_content_sha256": digest}}}
        conn.request("POST", "/mcp", json.dumps(body), {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        })
        response = conn.getresponse()
        raw = response.read().decode()
        return response.status, json.loads(raw)
    finally:
        conn.close()


def _writable_by_current_identity(path):
    """Actually probe write access as the current OS user without truncating."""
    path = Path(path)
    if path.is_dir():
        return os.access(path, os.W_OK | os.X_OK)
    try:
        with open(path, "ab"):
            return True
    except PermissionError:
        return False
    except FileNotFoundError:
        return False
    except IsADirectoryError:
        return False


def _readable_by_current_identity(path):
    try:
        with open(path, "rb"):
            return True
    except PermissionError:
        return False
    except FileNotFoundError:
        return False


def _assert_agent_isolation(case, db_path, credential_paths):
    """Collect every real OS-barrier violation for the current identity."""
    violations = []
    db_path = Path(db_path)
    authority_dir = db_path.parent
    db_files = [db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")]

    for path in (authority_dir, *db_files):
        if not path.exists():
            continue
        if _writable_by_current_identity(path):
            violations.append(f"agent uid {os.geteuid()} can write {path}")

    for path in credential_paths:
        path = Path(path)
        if not path.exists():
            violations.append(f"credential file {path} is absent; cannot prove unreadability")
            continue
        if _readable_by_current_identity(path):
            violations.append(f"agent uid {os.geteuid()} can read credential file {path}")
        mode = path.stat().st_mode & 0o777
        if path.stat().st_uid == os.geteuid() and mode & 0o400:
            violations.append(
                f"credential file {path} is owned by the agent uid {os.geteuid()}")

    if violations:
        case.fail("same-UID/agent-readable authority layout: " + "; ".join(violations))


class SeparateIdentityDeploymentGateTests(unittest.TestCase):
    def test_agent_identity_cannot_write_authority_read_credentials_or_approve(self):
        root_setting = os.environ.get("PALIMPSEST_SEPARATE_IDENTITY_ROOT")
        if root_setting:
            authority_root = Path(root_setting)
            db_path = authority_root / "authority.sqlite3"
            service_user = os.environ.get("PALIMPSEST_SEPARATE_IDENTITY_SERVICE_USER", "")
            try:
                service_uid = pwd.getpwnam(service_user).pw_uid
            except KeyError:
                self.fail(f"not deployed here: service OS user {service_user!r} does not exist")
            if service_uid == os.geteuid():
                self.fail("not deployed here: service and agent share one OS identity")
            if authority_root.stat().st_uid != service_uid:
                self.fail(f"not deployed here: authority root is not owned by {service_user}")
            credentials = [
                Path(os.environ.get("PALIMPSEST_REVIEWER_TOKEN_FILE",
                                    "/etc/palimpsest/reviewer.token")),
                Path(os.environ.get("PALIMPSEST_BROKER_TOKEN_FILE",
                                    "/etc/palimpsest/broker.token")),
            ]
            _assert_agent_isolation(self, db_path, credentials)
            endpoint = os.environ.get("PALIMPSEST_SEPARATE_IDENTITY_ENDPOINT", "")
            agent_token = os.environ.get("PALIMPSEST_SEPARATE_IDENTITY_AGENT_TOKEN", "")
            self.assertTrue(endpoint and agent_token,
                            "not deployed here: separate-identity authority endpoint/token not configured")
            status, response = _approve_with_agent_credential(
                endpoint, agent_token, "00000000-0000-4000-8000-000000000000",
                hashlib.sha256(b"not an approved statement").hexdigest())
            self.assertEqual(status, 200, response)
            result = response["result"]
            self.assertTrue(result.get("isError"), response)
            self.assertEqual(result["content"][0]["text"],
                             '{"error":"request_denied"}', response)
            return

        # Current host layout: prove the gate fails against this same-user
        # fixture rather than reporting a simulated pass.
        with protected_fixture("alpha") as alpha:
            violations = []
            with tempfile.TemporaryDirectory() as credentials_root:
                credentials_root = Path(credentials_root)
                reviewer_file = credentials_root / "reviewer.token"
                broker_file = credentials_root / "broker.token"
                reviewer_file.write_text("synthetic-reviewer-token\n")
                broker_file.write_text("synthetic-broker-token\n")
                try:
                    _assert_agent_isolation(
                        self, alpha["db"], [reviewer_file, broker_file])
                except AssertionError as exc:
                    violations.append(str(exc))

            # Even in this same-UID fixture the authority credential check must
            # reject the agent writer credential for approval.
            digest = hashlib.sha256(b"agent credential approval probe").hexdigest()
            status, response = _approve_with_agent_credential(
                alpha["endpoint"], alpha["writer"],
                "00000000-0000-4000-8000-000000000000", digest)
            if status != 200:
                violations.append(f"approve probe returned HTTP {status}: {response}")
            else:
                result = response["result"]
                if not result.get("isError"):
                    violations.append(f"agent credential approve was accepted: {response}")
                elif result["content"][0]["text"] != '{"error":"request_denied"}':
                    violations.append(
                        f"agent credential approve denial drifted: {result['content'][0]['text']}")
            if violations:
                self.fail(
                    "not deployed here: separate OS/service identity deployment is absent "
                    f"(current uid={os.geteuid()}). Gate evidence: " + " | ".join(violations))


if __name__ == "__main__":
    unittest.main()
