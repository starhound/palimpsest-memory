"""HTTP denial fixtures must release response sockets after assertions."""
import importlib
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

class HTTPErrorCustodyTests(unittest.TestCase):
    def test_denial_responses_are_closed(self):
        for module_name, class_name, method in (
            ('tests.test_operation_contract','OperationContractTests','test_http_rejects_scope_fields_and_reports_contract_errors'),
            ('tests.test_p0_security','P0SecurityTests','test_http_rejects_spoofed_identity_headers')):
            with self.subTest(module=module_name):
                module=importlib.import_module(module_name)
                original=module.urlopen
                responses=[]
                def opened(*a,**k):
                    try:return original(*a,**k)
                    except HTTPError as exc:
                        responses.append(exc)
                        raise
                try:
                    case=getattr(module,class_name)(method)
                    result=unittest.TestResult()
                    with patch.object(module,'urlopen',side_effect=opened):case.run(result)
                    self.assertTrue(result.wasSuccessful(), result.errors+result.failures)
                    self.assertTrue(responses)
                    self.assertTrue(all(r.fp is None or r.fp.closed for r in responses), 'HTTPError response owner did not close')
                finally:
                    for response in responses:response.close()
