"""FEA class glyph-range expansion (``A-Z``, etc.)."""

from __future__ import annotations

import sys
from pathlib import Path


from contextual.io.fea_parse import expand_fea_class_token, parse_fea


def test_expand_single_char_range():
    assert expand_fea_class_token("A-Z") == [chr(c) for c in range(ord("A"), ord("Z") + 1)]


def test_expand_preserves_glyph_names_with_internal_hyphens():
    assert expand_fea_class_token("arBeh0.m-A") == ["arBeh0.m-A"]


def test_parse_fea_expands_class_ranges(tmp_path: Path):
    fea = tmp_path / "ranges.fea"
    fea.write_text("@LETTERS = [ A-Z AE ];\n", encoding="utf-8")
    data = parse_fea(fea, resolve_includes=False)
    letters = data.classes_expanded["LETTERS"]
    assert "A" in letters and "Z" in letters
    assert "A-Z" not in letters
    assert "AE" in letters


def test_parse_fea_multi_glyph_rhs(tmp_path: Path):
    fea = tmp_path / "decompose.fea"
    fea.write_text(
        "feature ccmp {\n"
        "  lookup DECOMPOSE {\n"
        "    sub arBeh by arBeh0 B1;\n"
        "  } DECOMPOSE;\n"
        "} ccmp;\n",
        encoding="utf-8",
    )
    data = parse_fea(fea, resolve_includes=False)
    assert len(data.rules) == 1
    assert data.rules[0].outputs == ["arBeh0", "B1"]
