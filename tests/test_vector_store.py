import tempfile, unittest
from palimpsest.vector_store import SQLiteVectorStore, available_backends

class SQLiteVectorStoreTests(unittest.TestCase):
    def test_round_trip_cosine_and_dimension_filter(self):
        with tempfile.NamedTemporaryFile(suffix=".sqlite3") as f:
            store=SQLiteVectorStore(f.name)
            store.upsert("a", [1,0], {"source":"test"})
            store.upsert("b", [0,1])
            store.upsert("wrong", [1,0,0])
            rows=store.search([.9,.1], 3)
            self.assertEqual([x.key for x in rows], ["a","b"])
            self.assertEqual(rows[0].metadata["source"], "test")
            store.close()
    def test_backend_choices_include_sqlite_and_common_targets(self):
        names=available_backends()
        self.assertEqual(names[0], "sqlite3")
        for name in ("pgvector","qdrant","weaviate","milvus","chroma","lancedb","pinecone"):
            self.assertIn(name,names)

if __name__ == "__main__": unittest.main()
