# Palimpsest for Hermes

This directory owns the native Palimpsest memory provider and its host setup. `palimpsest install hermes` remains the supported activation entry point; it binds to an existing, scoped OpenSearch authority and verifies the selected profile. Follow the [Hermes setup and credential guide](../../docs/site/hermes-credentials.md) for the exact command and supported host revision. The optional compatibility patch is pinned and must not be applied to an arbitrary checkout.

The provider is bundled in the Palimpsest wheel; this directory is not advertised as a separately published Hermes package. Never distribute profile state or credentials with provider files.
