"""Regenerate the deterministic educational SVG from native BSC outputs."""
from pathlib import Path

from palimpsest.bsc_role_binding_fixture import render_svg

Path("evaluation/reports/bsc_role_binding_educational_v1.svg").write_text(
    render_svg() + "\n", encoding="utf-8"
)
