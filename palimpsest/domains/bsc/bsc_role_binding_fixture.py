"""Deterministic, source-derived teaching fixture for native BSC operations.

The vectors here use explicit 256-bit toy inputs so every bit is inspectable.
The production default is 8192 dimensions. Layout positions in the SVG are
presentation metadata and are never passed to BSC operations.
"""
from __future__ import annotations

from palimpsest import holographic

FIXTURE_VERSION = "bsc-role-binding-educational-v1"
ALGORITHM_VERSION = "atomic-shake256-v1/xor-bind-v1/majority-tie-v1"
ILLUSTRATIVE_DIMENSIONS = 256
PRODUCTION_DIMENSIONS = holographic.DEFAULT_DIMENSIONS

# Layout only. These coordinates have no relationship to vector bit indices.
LAYOUT = {"subject": (64, 112), "role": (250, 112), "value": (436, 112), "bundle": (250, 300)}


def build_fixture(layout=None) -> dict:
    """Compute native outputs; optional layout is presentation-only metadata."""
    d = ILLUSTRATIVE_DIMENSIONS
    subject = holographic.atomic("fixture:subject:cedar", d)
    role = holographic.atomic("fixture:role:owner", d)
    value = holographic.atomic("fixture:value:mira", d)
    key = holographic.bind(subject, role)
    bound = holographic.bind(key, value)
    recovered_key = holographic.bind(bound, value)
    recovered_value = holographic.bind(bound, key)

    # Small explicit vectors make majority, tie handling, and distances easy to inspect.
    votes = [0x0F0F, 0x3333, 0x5555]
    majority = holographic.bundle(votes, d)
    distances = [(vote ^ majority).bit_count() for vote in votes]
    collision_votes = [majority, majority, majority ^ 1]
    collision_output = holographic.bundle(collision_votes, d)
    even_tie_votes = [0, (1 << d) - 1]
    even_tie_output = holographic.bundle(even_tie_votes, d)
    return {
        "fixture_version": FIXTURE_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "dimensions": {"illustrative": d, "production_default": PRODUCTION_DIMENSIONS},
        "role_binding": {
            "subject": subject, "role": role, "value": value,
            "key_subject_xor_role": key,
            "bound_key_xor_value": bound,
            "unbind_value_recovers_key": recovered_key == key,
            "unbind_key_recovers_value": recovered_value == value,
            "hamming_bound_to_key": (bound ^ key).bit_count(),
        },
        "majority": {
            "inputs": votes, "output": majority, "input_to_output_hamming": distances,
            "is_lossy": True,
            "collision_inputs": collision_votes,
            "collision_output": collision_output,
        },
        "even_tie": {
            "inputs": even_tie_votes, "output": even_tie_output,
            "input_to_output_hamming": [(value ^ even_tie_output).bit_count() for value in even_tie_votes],
        },
        "layout": {name: list(point) for name, point in (layout or LAYOUT).items()},
        "layout_is_bsc_coordinate": False,
    }


def render_svg(fixture: dict | None = None) -> str:
    """Render a compact educational diagram using the computed fixture values."""
    f = fixture or build_fixture()
    rb = f["role_binding"]
    maj = f["majority"]
    tie = f["even_tie"]
    def bits(value: int, width: int = 32) -> str:
        return format(value, f"0{width}b")[-width:]
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="900" height="510" viewBox="0 0 900 510" role="img" aria-labelledby="title desc">
<title id="title">BSC role binding and majority fixture</title><desc id="desc">Computed XOR binding is reversible; majority bundling is lossy. Decorative positions are not BSC coordinates.</desc>
<rect width="900" height="510" fill="#101a2b"/><g fill="#eef4ff" font-family="system-ui,sans-serif">
<text x="32" y="42" font-size="22" font-weight="700">BSC role binding: computed operations</text>
<text x="32" y="68" font-size="13" fill="#9fb1cc">{f['fixture_version']} · {f['algorithm_version']} · illustrative {f['dimensions']['illustrative']} bits; production default {f['dimensions']['production_default']} bits</text>
<rect x="32" y="94" width="836" height="180" rx="14" fill="#182941" stroke="#426181"/>
<text x="52" y="124" font-size="16" font-weight="700">Reversible XOR binding</text>
<text x="52" y="154" font-size="14">subject XOR role = key</text><text x="52" y="176" font-family="monospace" font-size="12">{bits(rb['key_subject_xor_role'])} (low 32 bits shown)</text>
<text x="52" y="205" font-size="14">key XOR value = bound record</text><text x="52" y="227" font-family="monospace" font-size="12">{bits(rb['bound_key_xor_value'])} (low 32 bits shown)</text>
<text x="52" y="253" font-size="13" fill="#8de0b1">unbind value → key: {rb['unbind_value_recovers_key']} · unbind key → value: {rb['unbind_key_recovers_value']} · bound-to-key Hamming: {rb['hamming_bound_to_key']}</text>
<rect x="32" y="294" width="836" height="154" rx="14" fill="#182941" stroke="#8e7046"/>
<text x="52" y="324" font-size="16" font-weight="700">Lossy majority bundle · repeated votes count</text>
<text x="52" y="350" font-family="monospace" font-size="13">{', '.join(hex(x) for x in maj['inputs'])} → {hex(maj['output'])}</text>
<text x="52" y="377" font-size="13">Hamming distance from each input: {', '.join(map(str, maj['input_to_output_hamming']))} bits (per {f['dimensions']['illustrative']}-bit vector)</text>
<text x="52" y="405" font-size="13" fill="#ffd28d">A different input set {', '.join(hex(x) for x in maj['collision_inputs'])} also bundles to {hex(maj['collision_output'])}; votes cannot be recovered.</text>
<text x="52" y="432" font-size="13">Even tie: 0 + all-ones → low 32 tie bits {bits(tie['output'])}; Hamming {', '.join(map(str, tie['input_to_output_hamming']))} / {f['dimensions']['illustrative']} bits</text>
<text x="32" y="482" font-size="12" fill="#9fb1cc">Layout is decorative only: its x/y positions are never interpreted as vector bits or BSC coordinates.</text></g></svg>'''
