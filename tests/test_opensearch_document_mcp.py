import unittest

from adapters.opensearch_document_mcp import register_opensearch_document_tools


class FakeServer:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def register(function):
            self.tools[function.__name__] = function
            return function
        return register


class OpenSearchDocumentMCPTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.principal = {"agent": "agent-a", "deployment": "deploy-a", "workspace": "team-a"}
        self.authorized_principal = dict(self.principal)
        self.docs = [{"document_id": "doc-a", "content": "synthetic secret"}]
        self.calls = []

        def resolve(principal, source_id):
            self.calls.append(("authorize", principal, source_id))
            if principal != self.authorized_principal or source_id != "configured-source":
                raise PermissionError("source access denied")
            return {"source_id": source_id, "alias": "operator-approved-alias"}

        def list_docs(principal, source):
            self.calls.append(("list", principal, source))
            return {"source_id": source["source_id"], "documents": list(self.docs)}

        def read_doc(principal, source, document_id):
            self.calls.append(("read", principal, source, document_id))
            for document in self.docs:
                if document["document_id"] == document_id:
                    return {**document, "source_id": source["source_id"]}
            raise LookupError("document unavailable")

        self.handlers = register_opensearch_document_tools(
            self.server, resolve_source=resolve, read_documents=list_docs,
            read_document=read_doc, current_principal=lambda: self.principal,
        )

    def test_registration_exposes_only_acl_read_tools_and_no_untrusted_scope_inputs(self):
        self.assertEqual(set(self.server.tools), {"source_documents", "source_document"})
        self.assertEqual(set(self.handlers), set(self.server.tools))
        self.assertEqual(self.handlers["source_documents"]("configured-source"),
                         {"source_id": "configured-source", "documents": self.docs})
        self.assertEqual(self.handlers["source_document"]("configured-source", "doc-a"),
                         {**self.docs[0], "source_id": "configured-source"})
        self.assertEqual([call[0] for call in self.calls], ["authorize", "list", "authorize", "read"])
        self.assertNotIn("path", self.handlers["source_documents"].__annotations__)

    def test_unauthorized_principal_is_rejected_before_any_document_query_or_mutation(self):
        self.principal = {"agent": "intruder", "deployment": "deploy-x", "workspace": "team-x"}
        with self.assertRaises(PermissionError):
            self.handlers["source_documents"]("configured-source")
        with self.assertRaises(PermissionError):
            self.handlers["source_document"]("configured-source", "doc-a")
        self.assertEqual([call[0] for call in self.calls], ["authorize", "authorize"])
        self.assertEqual(self.docs, [{"document_id": "doc-a", "content": "synthetic secret"}])

    def test_caller_cannot_select_unconfigured_source_or_supply_paths_refs_acl_or_credentials(self):
        with self.assertRaises(PermissionError):
            self.handlers["source_documents"]("arbitrary-source")
        with self.assertRaises(TypeError):
            self.handlers["source_documents"]("configured-source", path="/etc/passwd")
        with self.assertRaises(TypeError):
            self.handlers["source_document"]("configured-source", "doc-a", ref="deadbeef")
        self.assertEqual([call[0] for call in self.calls], ["authorize"])

    def test_withdrawn_documents_disappear_from_current_acl_reader(self):
        self.handlers["source_documents"]("configured-source")
        self.docs.clear()
        self.assertEqual(self.handlers["source_documents"]("configured-source"),
                         {"source_id": "configured-source", "documents": []})
        with self.assertRaises(LookupError):
            self.handlers["source_document"]("configured-source", "doc-a")
        self.assertEqual([call[0] for call in self.calls],
                         ["authorize", "list", "authorize", "list", "authorize", "read"])

    def test_declared_source_must_match_authorized_source(self):
        for declared in ("configured-source", "other-source", None, ["configured-source"]):
            with self.subTest(declared=declared):
                row = {"source_id": declared, "document_id": "doc-a", "content": "sample"}
                listing = {"source_id": declared, "documents": [row]}
                tools = register_opensearch_document_tools(
                    FakeServer(), resolve_source=lambda *_: object(),
                    read_documents=lambda *_, listing=listing: listing,
                    read_document=lambda *_, row=row: row,
                    current_principal=lambda: self.principal,
                )
                for name, args, expected in (
                    ("source_documents", ("configured-source",), listing),
                    ("source_document", ("configured-source", "doc-a"), row),
                ):
                    if declared == "configured-source":
                        self.assertEqual(tools[name](*args), expected)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "source binding"):
                            tools[name](*args)

    def test_missing_request_principal_fails_before_source_resolution(self):
        server = FakeServer()
        calls = []
        tools = register_opensearch_document_tools(
            server, resolve_source=lambda *args: calls.append("authorize"),
            read_documents=lambda *args: calls.append("list"),
            read_document=lambda *args: calls.append("read"), current_principal=lambda: None,
        )
        with self.assertRaises(PermissionError):
            tools["source_documents"]("configured-source")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
