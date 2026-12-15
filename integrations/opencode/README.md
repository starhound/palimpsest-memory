# Palimpsest for OpenCode

`palimpsest install opencode` configures the shared MCP server in OpenCode. `palimpsest uninstall opencode` removes the managed configuration without removing memory data. This adapter is not a native memory provider, does not inject automatic recall, and is not published to npm.

The experimental native plugin prototype lives in [`plugin/`](plugin/README.md) with its installer in `native_plugin.py`. It adds a separate owned `plugins` entry for opt-in bounded recall and explicit propose/confirm capture. It is not wired into the supported installer, is not published, and its harness results are not real-host acceptance.
