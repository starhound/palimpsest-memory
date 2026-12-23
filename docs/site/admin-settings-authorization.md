# Administrative settings authorization inventory

This table is generated from `TUNING` and `CAPABILITIES` in `palimpsest/domains/operations/admin_settings.py`. CI checks exact coverage so every accepted write key has an explicit capability and privacy classification.

| Writable field | Required role / capability | Validation | CAS rule | Audit event | Privacy classification |
| --- | --- | --- | --- | --- | --- |
| `embedding_timeout` | `admin` / `engine_settings.update.embedding_timeout` | number (booleans rejected) in [0.1, 60.0] | required expected_version must match current state version | `engine_settings_update; before/after numeric values` | operational configuration; non-secret numeric value |
| `embedding_recovery_timeout` | `admin` / `engine_settings.update.embedding_recovery_timeout` | number (booleans rejected) in [1.0, 300.0] | required expected_version must match current state version | `engine_settings_update; before/after numeric values` | operational configuration; non-secret numeric value |

Settings reads require an `agent` role or higher in the configured workspace. Writes require `admin`, a writable store, a live supported provider, and an independent service transaction. The viewer UI uses a separately elevated admin session for writes. Provider credentials, model identifiers, and endpoint values are never serialized into browser-readable settings.
