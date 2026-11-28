# Reference

Exact contracts and advanced configuration. For a first working example use [Start](../getting-started.md); for a task use [Guides](../guides.md).

## Client contracts

- **[HTTP and Python entry points](../api.md)** — request/response shape, scope boundaries and refusal behavior.
- **[Operation catalog](operations.md)** — generated arguments, permissions and replay support. It is a lookup table, not a tutorial or a promise that every transport exposes every operation.

## Optional search and vector backends

Read [the backend overview](../backends.md) first. Then choose the specific question:

| Question | Reference |
| --- | --- |
| What validates vectors? | [Vector validation](../vector-validation.md) |
| How are derived records written explicitly? | [Projection](../backend-projection.md) |
| What does a restart-scoped switch prove? | [Switching and parity](../backend-switching.md) |
| What refuses unsafe vendor setup? | [Vendor safeguards](../vendor-safeguards.md) |
| How is MongoDB integrated? | [MongoDB](../mongodb.md) |
| How is Weaviate integrated? | [Weaviate](../weaviate.md) |

## Development

[Contributing and building the docs](../development.md) covers local development, verification and generated references. A reference page describes a contract; [Evidence](../evidence.md) describes the acceptance actually observed.
