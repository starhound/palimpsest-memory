# Redaction precision: genuine technical identifiers must survive capture while
# every real address, credential, contact and inline lookalike is still
# quarantined. Fixed synthetic corpus; invented addresses/secrets only.
import re
import subprocess
import types
import unittest

from palimpsest.redaction import MARKER, redact, safe_metadata

BASELINE = "5b56dd9af9467d825d5ceec639e1a9b4e3326a34"

# Must pass through unchanged: identifiers a coding memory legitimately keeps.
TECHNICAL = (
    # pytest node ids and native qualified names
    "tests/test_store.py::test_session_open",
    "tests/test_pre_ingest_redaction.py::PreIngestRedactionTests::test_near_misses_remain_explicit_pending_candidates",
    "python -m pytest tests/test_a.py::TestA::test_b -q",
    "run tests/test_a.py::test_b[param-1]",
    "tests/test_a.py::TestCafe::test_beef",
    "src/cafe.py::test_dead::test_beef",
    "palimpsest.store.Store.session_open",
    "contracts.operations.IdempotencyConflict",
    "python -m unittest tests.test_store",
    # scope-resolution and slice operators (the IPv6 unspecified address "::")
    "std::vector<int>::push_back",
    "Foo<Bar>::baz",
    "reverse it with arr[::-1]",
    "the `::` operator",
    "::File.exist?(path)",
    "use (::Rails.root) explicitly",
    "map :: (a -> b) -> [a] -> [b]",
    "ActiveRecord::Base.connection",
    "see the :: section",
    # package specifiers are not email addresses
    "react@18.2.0",
    "npm install lodash@4.17.21",
    "node@20.11.0",
    "@types/node@20.1.0",
    # dotted quads with an octet above 255 are not IPv4 addresses
    "version 1.0.256.1",
    "build 4.0.300.1",
    "999.999.999.999",
    # colon groups that are not addresses
    "12:30:45",
    "ab:cd:ef",
    "image@sha256:abcdef",
)

# Must be quarantined whole. Real formats, invented values.
SENSITIVE = (
    "2001:db8::dead:beef",
    "2001:0db8:0000:0000:0000:ff00:0042:8329",
    "a:b:c:d:e:f:1:2",
    "::1",
    "x = ::1",
    "[fd12:3456:789a::1]:443",
    "fe80::1%eth0",
    "fe80::abcd%25eth0",
    "[fe80::1%eth0]:22",
    "::ffff:192.0.2.1",
    "2001:db8::",
    "[::]:8080",
    # bare "::" named as an address (wildcard bind), not an operator
    "bind address ::",
    "listen on ::",
    "bind=::",
    "--bind :: --port 8080",
    "address: ::",
    "default route ::/0",
    "route ::/0 via fe80::1",
    "tests/test_net.py::test_parse[fe80::1]",
    "tests/test_net.py::test_parse[2001:db8::1]",
    "The server is at 2001:db8::1.",
    "loopback is ::1.",
    "gateway fe80::1%eth0.",
    "addr=2001:db8::1;",
    "10.255.0.17:5432",
    "server 10.0.0.1.",
    "host (10.0.0.1).",
    "192.168.001.001",
    "010.0.0.1",
    "0.0.0.0",
    "user@example.test",
    "a@b.c",
    "user@sub.example.co.uk",
    "user@192.168.250.17",
    "synthetic.person@example.test",
    "password=synthetic-pass-13",
    "api_key = \"synthetic quoted key\"",
    'Authorization: Bearer synthetic-fixture-token',
    'sk-synthetic-fixture-token',
    'ghp_syntheticfixturetoken00',
    'AKIASYNTHETICFIXTUR0',
    'eyJzeW50aGV0aWM.c3ludGhldGlj.Zml4dHVyZQ',
    '-----BEGIN SYNTHETIC PRIVATE KEY-----',
    "aa:bb:cc:dd:ee:13",
    "db-13.svc.cluster.local",
    "+1 (202) 555-0198",
    # technical identifier plus a real value on the same line
    "tests/test_a.py::test_b password=synthetic-inline",
    "arr[::-1] then connect to fe80::1",
    "react@18.2.0 maintained by synthetic.person@example.test",
    "std::vector<int> token=synthetic-token",
    "PASSWORD=arr[::-1]",
)

# Ambiguous syntax that is also a well-formed address literal: stays closed.
AMBIGUOUS_RETAINED = (
    "s[::2]",
    "a[::]",
)


def _baseline_redact():
    module = types.ModuleType("palimpsest.redaction_baseline")
    module.__package__ = "palimpsest"
    try:
        code = subprocess.check_output(["git", "show", BASELINE + ":palimpsest/redaction.py"], text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return None
    exec(compile(code, "baseline_redaction", "exec"), module.__dict__)
    return module.redact


class RedactionTechnicalIdentifierTests(unittest.TestCase):
    def test_technical_identifiers_pass_through(self):
        for text in TECHNICAL:
            with self.subTest(text=text):
                self.assertEqual(redact(text), (text, False))
                safe_metadata(value=text)

    def test_sensitive_values_quarantined_whole(self):
        for text in SENSITIVE + AMBIGUOUS_RETAINED:
            with self.subTest(text=text):
                self.assertEqual(redact(text), (MARKER, True))
                self.assertEqual(redact("remember that " + text + " please"), (MARKER, True))
                with self.assertRaises(ValueError) as exc:
                    safe_metadata(value=text)
                self.assertNotIn(text, str(exc.exception))

    def test_operator_exclusion_requires_bare_leading_colons(self):
        # Only a leading "::" can be an operator; grouped addresses never are.
        for text in ("2001:db8::1xyz", "fd12:3456:789a::1]", "2001:db8::1/64"):
            with self.subTest(text=text):
                self.assertTrue(redact(text)[1])
        # Trailing sentence punctuation does not hide an address.
        for text in ("2001:db8::1.", "::1.", "10.0.0.1.", "2001:db8::1:"):
            with self.subTest(text=text):
                self.assertTrue(redact(text)[1])
        # A five-part version is still not a dotted quad.
        self.assertEqual(redact("v1.2.3.4.5 released")[1], False)

    def test_precision_and_recall_against_baseline_corpus(self):
        baseline = _baseline_redact()
        if baseline is None:
            # The baseline redaction source lives in upstream ancestry absent
            # from a public source-only snapshot (commit %s).
            self.skipTest(
                "baseline redaction source %s is not present in this source-only "
                "snapshot" % BASELINE)
        before_fp = sum(baseline(t)[1] for t in TECHNICAL)
        after_fp = sum(redact(t)[1] for t in TECHNICAL)
        before_tp = sum(baseline(t)[1] for t in SENSITIVE)
        after_tp = sum(redact(t)[1] for t in SENSITIVE)
        self.assertEqual(after_fp, 0)
        self.assertEqual(after_tp, len(SENSITIVE))
        self.assertLess(after_fp, before_fp)
        self.assertGreaterEqual(after_tp, before_tp)
        # Nothing the baseline caught in the sensitive corpus is released.
        for text in SENSITIVE:
            if baseline(text)[1]:
                self.assertTrue(redact(text)[1], text)


if __name__ == "__main__":
    unittest.main()
