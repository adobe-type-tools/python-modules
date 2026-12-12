"""Unit tests for contextual.io.goadb_parser."""

from __future__ import annotations

from pathlib import Path

from contextual.io.goadb_parser import (
    GoadbEntry,
    build_production_to_unicode,
    parse_goadb_commented,
    parse_goadb_entries,
    primary_scalar_from_goadb_glyph_name,
)


def test_agl_dotted_arab_punctuation_resolves():
    assert primary_scalar_from_goadb_glyph_name("colon.arab") == 0x003A
    assert primary_scalar_from_goadb_glyph_name("exclam.arab") == 0x0021
    assert primary_scalar_from_goadb_glyph_name("period.arab") == 0x002E


def test_agl_standard_glyph_names_resolve():
    assert primary_scalar_from_goadb_glyph_name("guilsinglleft") == 0x2039
    assert primary_scalar_from_goadb_glyph_name("guilsinglright") == 0x203A


def test_agl_does_not_false_positive_production_names():
    assert primary_scalar_from_goadb_glyph_name("hamzada") is None
    assert primary_scalar_from_goadb_glyph_name("A1") is None
    assert primary_scalar_from_goadb_glyph_name("a") is None


def test_uni_prefix_still_wins_over_agl():
    assert primary_scalar_from_goadb_glyph_name("uni0627") == 0x0627


def test_space_separated_comment_does_not_pollute_production_name():
    entry = GoadbEntry.from_line(
        "#uni0622.fina\tarAlefMadda.f    # RETIRED (component redirect) -> arAlef.f"
    )
    assert entry is not None
    assert entry.production_name == "arAlefMadda.f"
    assert entry.glyph_name == "uni0622.fina"
    assert entry.is_commented is True


def test_lineage_claim_is_preserved_not_discarded():
    entry = GoadbEntry.from_line("#uni0637.fina\tarTah.f    # MERGED -> arTah")
    assert entry is not None
    assert entry.production_name == "arTah.f"
    assert entry.inline_comment == "MERGED -> arTah"


def test_tab_separated_comment_on_an_active_row():
    entry = GoadbEntry.from_line("uni067B\tarBeeh\t# SND, SRK")
    assert entry is not None
    assert entry.is_commented is False
    assert entry.production_name == "arBeeh"
    assert entry.inline_comment == "SND, SRK"
    assert entry.unicode_aliases == ""


def test_comment_after_a_real_column_three():
    entry = GoadbEntry.from_line("uni06D0\tarE\tuni06D0,uniFBE4\t# PAS")
    assert entry is not None
    assert entry.unicode_aliases == "uni06D0,uniFBE4"
    assert entry.inline_comment == "PAS"


def test_no_comment_leaves_the_field_empty():
    entry = GoadbEntry.from_line("uni0627\tarAlef")
    assert entry is not None
    assert entry.inline_comment == ""


def test_build_production_to_unicode_excludes_commented_by_default(tmp_path: Path):
    goadb = tmp_path / "GlyphOrderAndAliasDB"
    goadb.write_text(
        "uni0627\tarAlef\n"
        "#uni0637.fina\tarTah.f    # MERGED -> arTah\n"
        "uni067B\tarBeeh\t# SND, SRK\n",
        encoding="utf-8",
    )
    entries = parse_goadb_entries(goadb)
    assert len(entries) == 3
    assert parse_goadb_commented(goadb) == {"arTah.f"}
    active = build_production_to_unicode(goadb)
    every = build_production_to_unicode(goadb, include_commented=True)
    assert active == {"arAlef": 0x0627, "arBeeh": 0x067B}
    assert every == {"arAlef": 0x0627, "arTah.f": 0x0637, "arBeeh": 0x067B}
