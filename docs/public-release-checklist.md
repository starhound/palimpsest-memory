# Public release checklist

- Review the exact tree to publish, including test fixtures, documents, binaries, and generated assets, for secrets and identifying infrastructure details.
- Verify that release artifacts, build logs, history, and repository metadata do not contain private material or runtime data. Do not import history or issues from private deployments.
- Run the engine, transport, and documentation checks from a clean checkout. Record the exact commit and any untested surfaces.
- Recheck licensing and notices before publishing packages or browser assets.
- Keep deployment credentials and operator-specific configuration outside the repository.
