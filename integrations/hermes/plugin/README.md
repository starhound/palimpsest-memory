# Palimpsest Hermes memory provider

Uses a loopback Palimpsest authority as Hermes' memory provider. Configure `PALIMPSEST_AUTHORITY_ENDPOINT`, `PALIMPSEST_AUTHORITY_NAMESPACE`, `PALIMPSEST_AUTHORITY_WORKSPACE`, and `PALIMPSEST_READ_TOKEN`; `PALIMPSEST_WRITE_TOKEN` is optional and enables writes. Tokens are read through Hermes' secret scope when available.
