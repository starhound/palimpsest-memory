"""Render the reviewed administrative settings authorization inventory."""
import sys
from pathlib import Path

from palimpsest.admin_settings import CAPABILITIES, TUNING

TARGET = Path(__file__).resolve().parents[1] / 'docs/site/admin-settings-authorization.md'


def render():
    rows = [
        '# Administrative settings authorization inventory',
        '',
        'This table is generated from `TUNING` and `CAPABILITIES` in '
        '`palimpsest/domains/operations/admin_settings.py`. CI checks exact coverage so every accepted '
        'write key has an explicit capability and privacy classification.',
        '',
        '| Writable field | Required role / capability | Validation | CAS rule | Audit event | Privacy classification |',
        '| --- | --- | --- | --- | --- | --- |',
    ]
    for key, (_, low, high, integer) in TUNING.items():
        item = CAPABILITIES[key]
        value_type = 'integer' if integer else 'number (booleans rejected)'
        rows.append(
            f"| `{key}` | `{item['role']}` / `{item['capability']}` | "
            f"{value_type} in [{low}, {high}] | {item['cas']} | "
            f"`{item['audit']}` | {item['privacy']} |"
        )
    rows += [
        '',
        'Settings reads require an `agent` role or higher in the configured workspace. '
        'Writes require `admin`, a writable store, a live supported provider, and an '
        'independent service transaction. The viewer UI uses a separately elevated '
        'admin session for writes. Provider credentials, model identifiers, and endpoint '
        'values are never serialized into browser-readable settings.',
        '',
    ]
    return '\n'.join(rows)


if __name__ == '__main__':
    generated = render()
    if '--check' in sys.argv:
        if not TARGET.exists() or TARGET.read_text() != generated:
            print(f'{TARGET.relative_to(TARGET.parents[1])} is stale; regenerate it')
            raise SystemExit(1)
    else:
        TARGET.write_text(generated)
