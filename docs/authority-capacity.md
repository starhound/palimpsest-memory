# Authority primary-shard capacity monitor

`scripts/authority_capacity.py` is a read-only polling check. It issues authenticated
`GET /<exact-index>/_stats/store?level=shards` requests and sums only primary
copies. It does not request documents, mappings, settings, or cluster-wide health,
and never changes indices. Output is one private-content-free JSON object on stdout;
paths, URLs, credentials, and exception messages are not emitted. Exit status is 1
for inaccessible/partial statistics, allocation failure, or rollover threshold.

Run once per configured service scope (or pass several environment files):

```sh
python3 scripts/authority_capacity.py --env-file /etc/palimpsest/authority.env
python3 scripts/authority_capacity.py --env-file /etc/palimpsest/authority.env \
  --env-file /etc/palimpsest/profile-foo.env --threshold-gib 10
```

The default threshold is 10 GiB (GiB = 1,073,741,824 bytes); the largest individual
primary shard is the rollover trigger, while total primary bytes are informational.
At 80% of the threshold the result is a proactive warning, and at/above 100% it
reports rollover. Each env file must contain the existing `PALIMPSEST_OPENSEARCH_AUTHORITY_URL` and
`PALIMPSEST_OPENSEARCH_AUTHORITY_INDEX` keys accepted by
`scripts/authority_upgrade_backup.py`. Candidate index can be explicitly set with
`PALIMPSEST_OPENSEARCH_AUTHORITY_CANDIDATE_INDEX`; otherwise the monitor derives
`palimpsest-vm-<profile>-candidates-v1` only from an exact authority index
`palimpsest-vm-<profile>-authority-v1`. Other or ambiguous scopes fail closed as
`candidate_scope_invalid`. Index identifiers are validated as exact names; wildcard,
comma, slash and path forms are rejected. A missing or unreadable scope produces
an alert without exposing its path. The check also reads `/_cat/allocation?format=json&bytes=b`; disk usage
at/above 80% is reported as allocation pressure. If the role cannot read that
endpoint it reports `allocation_inaccessible` (this is deliberately visible, not
silently treated as healthy).

## Timer handoff

The deployment owner should install a user/systemd timer for each scope after
reviewing the service's least-privilege role. Keep env files private and use the
same file that configures the authority. Capture stdout in a protected monitoring
sink; alert on exit 1 and separately route `warning` reports for proactive action.
Do not pass secrets on the command line or send output to public logs. This task
does not install timers, access a live cluster, or change deployment state.

## Offline verification

Run `python -m pytest
tests/test_authority_capacity.py -q`. The tests use synthetic shard payloads and
a fake cluster only; they do not connect to OpenSearch or read user data.
