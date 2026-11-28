"""Generate the current public operation inventory; no database or network access."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contracts.operations import REGISTRY
ROOT = Path(__file__).resolve().parents[1]

def generate():
    lines = ['# Operation reference', '',
             'Generated from `contracts.operations.REGISTRY`. These are Service operation names, not a guarantee that every adapter exposes every operation.', '',
             'Consult deployed MCP discovery for tool names and JSON schemas. Required fields and permissions are only the entry contract; eligibility and state-dependent refusals still apply.', '',
             f'**{len(REGISTRY)} current operations.**', '']
    for name, op in sorted(REGISTRY.items()):
        lines += [f'## `{name}`', '',
                  f'- Permission: `{op.permission}`; mutating: **{str(op.mutating).lower()}**.',
                  f'- Principal required: **{str(op.principal_required).lower()}**; request replay contract: **{str(op.idempotent).lower()}**.',
                  '- Required arguments: ' + (', '.join(f'`{x}`' for x in sorted(op.required)) or 'none') + '.',
                  '- Optional arguments: ' + (', '.join(f'`{x}`' for x in sorted(op.args - op.required)) or 'none') + '.', '']
    return '\n'.join(lines)

if __name__ == '__main__':
    dest = ROOT / 'docs/site/reference/operations.md'
    if '--check' in sys.argv:
        if not dest.exists() or dest.read_text() != generate():
            raise SystemExit('operation reference is out of date')
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(generate())
