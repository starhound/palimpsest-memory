# Glossary

If a search returns the wrong instruction, start with three questions. Which **authority** owns the record? What **evidence** supports it? Which **revision** did the answer cite?

## Records and permission

| Term | Meaning in Palimpsest |
| --- | --- |
| Authority | The store that decides which record is current and readable. [Choose between SQLite and OpenSearch](architecture-storage-authorities.md). |
| Principal and scope | The caller and the part of the collection they may access. A namespace and workspace locate records; knowing their names does not grant access. |
| Receipt | Evidence that an operation or capture occurred. A capture receipt does not mean a claim was approved. |
| Candidate | In review, a proposed fact. In retrieval, a possible match. Neither meaning guarantees that the text belongs in an answer. |
| Provenance | The link from a claim to its source or explicit review. A citation identifies the record; provenance explains how it got there. |
| Revision | A particular version of a record. An ID alone may refer to a newer version than the one you reviewed. |
| Eligibility | The checks a record must pass now, including scope, lifecycle and evidence. A good similarity score cannot override them. |
| Abstention | A deliberate refusal to supply an unsupported answer. A timeout or inaccessible authority is a different outcome. |

## Search and cognition

**Binary Spatter Code (BSC)** represents features as binary vectors. It gives native hybrid search a reproducible way to compare candidates without downloading a model. [See an example](holographic-memory.md).

**Embedding** usually means a dense vector from a model here. The model computes coordinates; the vector store searches them. SQLite can use embeddings to reorder admitted records. OpenSearch authority requires an embedder and can discover candidates using vectors.

**Projection** is a derived view, such as a search index. **Materialization** is the act of building or updating that view. A stale projection cannot make an old record current. [Check cleanup obligations](architecture-consistency.md).

**Working set** means the source revisions selected for one cognition task. A **binding** pins them to a specific scope and credential. The **sidecar** is private local storage for that binding and derived data, separate from the source store. Forgetting a sidecar does not forget a source. [Compare limits](limits.md).

**Episode** groups events with their sources. A **procedure** describes steps and alternatives. An **outcome** records what happened on an attempt. None of these authorizes running the procedure. [Explore cognition](cognition.md).
