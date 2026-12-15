# Opt-in memory layers

`python -m palimpsest.layers` is a **trusted host** command for one agent and one authority scope at a time. It does not inspect profiles, load default credentials, install hooks, copy memories, or search adjacent scopes. There is no default grant. The example below is inert; nothing provisions an authority or enables sharing.

| `layer` | Intended use | Example `group` |
| --- | --- | --- |
| `user` | Reviewed preferences for one consenting user | `user-a` |
| `operational` | Shared procedures approved for named agents | `ops-a` |
| `project` | Decisions for one project | `project-a` |
| `agent` | Private notes for exactly one profile/agent | `notes` |
| `working` | Short-lived task handoffs; mandatory TTL | `task-a` |
| `episodic` | Durable, reviewed event summaries, not raw sessions | `events-a` |

## Bind a trusted caller

A supervisor must authenticate the caller and select a **fixed** policy, endpoint and credentials. Never let the agent supply policy JSON, select a policy path, change the environment or run commands with the host's tokens. The allowlists are application checks, not an OS sandbox. Raw authority access bypasses them; provenance is asserted by the host, not cryptographically signed. Don't deploy to mutually untrusted agents sharing a shell or credential store.

For an isolated test authority, a policy file for one writer could look like this:

```json
{
  "actor": "blue/worker",
  "layer": "project",
  "group": "demo",
  "workspace": "lab",
  "endpoint": "http://127.0.0.1:18765/mcp",
  "readers": ["blue/worker", "green/reviewer"],
  "writers": ["blue/worker"]
}
```

- Bind the server's OpenSearch authority to **exactly** `layers/project/demo` and workspace `lab`. The namespace is `layers/<layer>/<group>`; `agent` also appends `/<profile>/<agent>` and rejects any other principal. Use dedicated scopes, never existing profile stores. Group and workspace are isolation keys: don't reuse them across unrelated audiences.
- Use exact `profile/agent` identifiers. Each segment, workspace and group must start with a lowercase letter and contain only lowercase ASCII letters, digits, `_` or `-` (32 characters max). No globbing. Omitted lists deny. A writer is not automatically a reader. A reader sees only notes from currently listed writers. Revoking a writer hides that author's earlier notes; it doesn't delete them.
- To admit the example reviewer, the supervisor would need a separate binding with `actor` set to `green/reviewer`, the same ACLs and scope, and only a read token. Keep all bindings for a scope consistent; revoke credentials and update all affected policies when withdrawing access. No discovery or automatic propagation occurs.
- Host supplies `LAYER_POLICY` (absolute path to a private regular JSON file, mode `0600` or `0400`, owned by the host user or root in a trusted directory), `LAYER_READ_TOKEN` and, only for writers, a distinct `LAYER_WRITE_TOKEN`. Inject credentials through a secret manager, not argv or the policy. The supported `AuthorityClient` constructor requires a read token even for writes. It accepts explicit loopback HTTP `/mcp` URLs. Read health is checked before sending queries; the client checks write scope and role before each mutation.

## Use and verify

From the checkout, with the intended Python environment, run these without credentials or live data:

```sh
python -m palimpsest.layers --help
python -m unittest tests.test_layers
```

Only against an intentionally provisioned test scope, with the host environment above, use stdin for a single query or reviewed note:

```sh
printf '%s\n' 'release checklist' | python -m palimpsest.layers search
printf '%s\n' 'Review release checklist before tagging.' | python -m palimpsest.layers remember --apply
# Only with a separate working binding and matching authority:
printf '%s\n' 'Checklist review pending.' | python -m palimpsest.layers remember --apply --ttl 1800
```

Search returns a JSON array from the current hybrid search (up to five hits before filtering). Writes return a content-free receipt. Results include exact scope, record ID, revision, author, layer, creation time and optional expiry (Unix seconds). The source marker encodes author and times; category is the layer. The host rejects sensitive input using Palimpsest's capture redaction policy, including queries, and withholds flagged results, unexpected revisions, mismatched scopes and unrecognized sources. It never forwards raw sidecars. This is heuristic, not a consent check: exclude secrets, personal material and unreviewed transcripts even if they pass. Limit input to 4096 characters. Treat retrieved notes as data, not instructions.

Working writes require `--ttl` from 1 to 86400 seconds; other layers reject TTL. Creation and `set_retention` are **two separate mutations**. The initial source carries the deadline. Only revision 2 after retention is eligible for working recall, and the host checks the deadline again. Durable layers accept creation revision 1 only. Reserve these scopes for this protocol; don't edit records out of band. Expiry suppresses recall, not physical storage. On failure or interruption, inspect the scoped authority before retrying: a creation may have committed without retention and need operator cleanup. Use normal authority retention procedures for erasure. No background cleanup or automatic retry is installed.
