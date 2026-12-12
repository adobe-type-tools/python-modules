"""Regression tests for contextual/ logic-audit fixes."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from contextual.gsub.compact_anchor_resolver import (
    AnchorContextDecoder,
    _ShapedChain,
    _merge_shaped_branches,
    _synthesize_merged_compact,
    decode_anchor_references,
    find_compactable_clusters,
    parse_anchor_body,
)
from contextual.gsub.follower_effective_outputs import _rules_touching_index
from contextual.gsub.gsub_resolution_walker import (
    AppliedRule,
    FeaIndex,
    GsubResolutionWalker,
)
from contextual.io.fea_parse import parse_fea
from contextual.io.font_cache import _fea_sha, font_dependency_key
from contextual.io.named_class_map import iter_ufo_named_class_tokens
from contextual.io.ufo_reader import UFOReader
from contextual.ckern.emit_ckern import emit_ckern_fea
from contextual.cmark.emit_cmark import _tokens_for_element


def _walker_from_fea(tmp_path: Path, fea_text: str) -> GsubResolutionWalker:
    fea = tmp_path / "features.fea"
    fea.write_text(fea_text, encoding="utf-8")
    parsed = parse_fea(fea)
    return GsubResolutionWalker(FeaIndex(parsed), has_exit_anchor=lambda _g: False)


# 1. Earlier GSUB features must not re-fire after a later feature mutates the buffer
def test_gsub_earlier_feature_does_not_refire_after_later_feature(tmp_path):
    walker = _walker_from_fea(
        tmp_path,
        "feature ccmp {\n"
        "    sub a by b;\n"
        "    sub c by d;\n"
        "} ccmp;\n"
        "feature calt {\n"
        "    sub b by c;\n"
        "} calt;\n",
    )
    res = walker.shape_sequence(["a"])
    assert res.output_sequence == ["c"]
    assert [r.feature for r in res.applied_rules] == ["ccmp", "calt"]


# 2. Literal mark token B2 must not decompose into arBeh.m-2
def test_literal_mark_token_b2_preserved_as_mark():
    parsed = parse_anchor_body("bottomAR.B2")
    assert parsed.parse_error is None
    elem = parsed.before_star[0]
    assert elem.host_glyph == ""
    assert elem.mark.scope == "mark_element"
    assert elem.mark.literals == ("B2",)
    decoded = decode_anchor_references("bottomAR.B2")
    assert decoded.is_contextual
    assert [(r.name, r.role) for r in decoded.refs] == [("B2", "mark")]


# 3. Whole-chain OR (|) anchors decode cleanly in AnchorContextDecoder
def test_anchor_context_decoder_supports_whole_chain_or():
    decoded = AnchorContextDecoder().decode("bottomAR.Of|Om-Ef")
    assert decoded.is_contextual
    assert decoded.parse_error is None
    assert decoded.base == "bottomAR"
    names = {r.name for r in decoded.refs}
    assert "arAin.f" in names
    assert "arAin.m-Ef" in names


# 4. find_compactable_clusters accepts dict anchor records without crashing
def test_find_compactable_clusters_accepts_dict_records(tmp_path):
    walker = _walker_from_fea(tmp_path, "languagesystem DFLT dflt;\n")
    records = [
        {"name": "bottomAR.Am+Bm", "glyph": "arAlef.m", "x": 100, "y": -50},
        {"name": "bottomAR.Am+Cm", "glyph": "arAlef.m", "x": 102, "y": -48},
    ]
    # Must not raise ValueError from getattr-only fallback
    clusters = find_compactable_clusters(records, walker)
    assert isinstance(clusters, list)


# 5. _synthesize_merged_compact compares full branch signatures, not only branch 0
def test_synthesize_merged_compact_checks_all_branches(monkeypatch):
    import contextual.gsub.compact_anchor_resolver as car

    def fake_shape(anchor_name, glyph, walker, **kwargs):
        if anchor_name == "bottomAR.Am+Bm":
            c = _ShapedChain(("arAlef.m", "arBeh.m"), 0)
            c.branches = (("arAlef.m", "arBeh.m"), ("arAlef.m", "arPeh.m"))
            return (c, "phase_1", (), (), ())
        if anchor_name == "bottomAR.Am+Cm":
            c = _ShapedChain(("arAlef.m", "arSad.m"), 0)
            c.branches = (("arAlef.m", "arSad.m"),)
            return (c, "phase_1", (), (), ())
        # Candidate matches branch 0 of Am+Bm, but drops branch 1 (arPeh.m)
        c = _ShapedChain(("arAlef.m", "arBeh.m"), 0)
        c.branches = (("arAlef.m", "arBeh.m"), ("arAlef.m", "arSad.m"))
        return (c, "phase_1", (), (), ())

    monkeypatch.setattr(car, "_shape_full_chain", fake_shape)
    monkeypatch.setattr(car, "_resolved_branch_signature", lambda base, branch: tuple(branch))
    members = [
        {"name": "bottomAR.Am+Bm", "glyph": "arAlef.m", "x": 0, "y": 0},
        {"name": "bottomAR.Am+Cm", "glyph": "arAlef.m", "x": 0, "y": 0},
    ]
    res = _synthesize_merged_compact(members, walker=None)
    assert res is not None
    _merged_body, _base, lossless_map = res
    assert lossless_map["bottomAR.Am+Bm"] is False
    assert lossless_map["bottomAR.Am+Cm"] is True

    # If one member lacks .branches, candidate cannot be falsely marked lossless
    def fake_shape_mixed_branchless(anchor_name, glyph, walker, **kwargs):
        if anchor_name == "bottomAR.Am+Bm":
            c = _ShapedChain(("arAlef.m", "arBeh.m"), 0)
            c.branches = (("arAlef.m", "arBeh.m"),)
            return (c, "phase_1", (), (), ())
        if anchor_name == "bottomAR.Am+Cm":
            return (_ShapedChain(("arAlef.m", "arSad.m"), 0), "phase_1", (), (), ())
        c = _ShapedChain(("arAlef.m", "arBeh.m"), 0)
        c.branches = (("arAlef.m", "arBeh.m"), ("arAlef.m", "arExtra.m"))
        return (c, "phase_1", (), (), ())

    monkeypatch.setattr(car, "_shape_full_chain", fake_shape_mixed_branchless)
    res2 = _synthesize_merged_compact(members, walker=None)
    assert res2 is not None
    assert res2[2]["bottomAR.Am+Bm"] is False


# 6. _rules_touching_index uses application-time provenance even after buffer length shifts
def test_rules_touching_index_survives_buffer_length_shift():
    # Input [0: a, 1: b, 2: c]: rule fires on slot 2 (prov {2}), then ligature merges slots 0+1 -> final len 2
    applied = [
        AppliedRule(step_index=2, rule_line=10, feature="medi", phase="phase_1", provenance=frozenset({2})),
        AppliedRule(step_index=0, rule_line=20, feature="liga", phase="phase_1", provenance=frozenset({0, 1})),
    ]
    final_prov = [frozenset({0, 1}), frozenset({2})]
    ev = _rules_touching_index(applied, input_index=2, provenance=final_prov)
    assert [e.rule_line for e in ev] == [10]


# 7. _tokens_for_element preserves abutted mark slots on named_class elements
def test_emit_cmark_named_class_preserves_abutted_mark_slot():
    parsed = parse_anchor_body("bottomAR.~Rlv")
    assert parsed.parse_error is None
    elem = parsed.before_star[0]
    assert elem.named_class == "~Rl"
    assert elem.mark.scope == "abutted_mark_slot"
    tokens = _tokens_for_element(elem, refs=[], fea_classes={"GPOS_REH_LONG"})
    assert tokens == ["@GPOS_REH_LONG", "@MarksBelow"]


# 8. Mixed base+mark pair-side class splits so base member carries value on itself, not prior context
def test_emit_ckern_splits_mixed_base_and_mark_kern1_class():
    doc = {
        "schemaVersion": 1,
        "candidates": [
            {
                "slots": ["ctx", "public.kern1.mix", "V"],
                "kern1Index": 1,
                "kern2Index": 2,
                "value": {"xPlacement": 0, "yPlacement": 0, "xAdvance": -50, "yAdvance": 0},
            }
        ],
    }
    groups = {"public.kern1.mix": ["A", "m1"]}
    shipping = {"ctx", "A", "m1", "V"}
    marks = {"m1"}
    mark_sets = {"Marks": {"m1"}}
    fea, _stats = emit_ckern_fea(
        doc,
        groups=groups,
        shipping=shipping,
        ufo_name="Test.ufo",
        mark_glyphs=marks,
        mark_class_members=mark_sets,
    )
    # Base A must carry the lookup directly on A (not shifted onto ctx)
    assert "pos ctx A' lookup" in fea
    # Mark m1 must shift its carrier onto preceding base ctx
    assert "pos ctx' lookup" in fea
    assert "m1' V'" in fea


# 9. Diamond FEA includes expand both occurrences without a false cycle warning
def test_parse_fea_allows_diamond_includes_and_guards_true_cycles(tmp_path):
    (tmp_path / "common.fea").write_text(
        "feature ccmp {\n    sub a by b;\n} ccmp;\n", encoding="utf-8"
    )
    (tmp_path / "b.fea").write_text("include(common.fea);\n", encoding="utf-8")
    (tmp_path / "c.fea").write_text("include(common.fea);\n", encoding="utf-8")
    root = tmp_path / "main.fea"
    root.write_text("include(b.fea);\ninclude(c.fea);\n", encoding="utf-8")
    parsed = parse_fea(root)
    assert not any("cycle" in w for w in parsed.warnings)
    assert len(parsed.rules) == 2

    # True cycle still caught
    (tmp_path / "cyc1.fea").write_text("include(cyc2.fea);\n", encoding="utf-8")
    (tmp_path / "cyc2.fea").write_text("include(cyc1.fea);\n", encoding="utf-8")
    cyc = parse_fea(tmp_path / "cyc1.fea")
    assert any("cycle" in w for w in cyc.warnings)


# 10 & 13. font_dependency_key distinguishes OSError from absent FEA, and _fea_sha detects same-size same-mtime edits
def test_font_cache_oserror_sentinel_and_same_mtime_rewrite(tmp_path, monkeypatch):
    ufo = tmp_path / "Test.ufo"
    ufo.mkdir()
    fea = ufo / "features.fea"
    font = SimpleNamespace(path=str(ufo))

    key_absent = font_dependency_key(font)
    fea.write_text("AAAA", encoding="utf-8")
    sha1 = _fea_sha(fea)
    st = fea.stat()
    fea.write_text("BBBB", encoding="utf-8")
    os.utime(fea, ns=(st.st_atime_ns, st.st_mtime_ns))
    sha2 = _fea_sha(fea)
    assert sha1 != sha2

    import contextual.io.font_cache as fc

    def boom(_path):
        raise OSError("transient read error")

    monkeypatch.setattr(fc, "_fea_sha", boom)
    key_err1 = font_dependency_key(font)
    key_err2 = font_dependency_key(font)
    assert key_err1 != key_absent
    assert key_err1 != key_err2


# 11. UFOReader.read_all_components raises on malformed .glif instead of returning []
def test_ufo_reader_read_all_components_raises_on_malformed_glif(tmp_path):
    ufo = tmp_path / "Bad.ufo"
    glyphs = ufo / "glyphs"
    glyphs.mkdir(parents=True)
    (glyphs / "bad.glif").write_text("<glyph name='bad'><outline>", encoding="utf-8")
    reader = UFOReader(str(ufo))
    with pytest.raises(ValueError, match="Could not parse GLIF"):
        reader.read_all_components()


# 12. iter_ufo_named_class_tokens recognizes single-quoted XML anchor attributes
def test_iter_ufo_named_class_tokens_handles_single_quotes(tmp_path):
    ufo = tmp_path / "SingleQuote.ufo"
    glyphs = ufo / "glyphs"
    glyphs.mkdir(parents=True)
    (glyphs / "a.glif").write_text(
        "<?xml version='1.0' encoding='UTF-8'?>\n"
        "<glyph name='a' format='2'>\n"
        "  <anchor name='bottomAR.~Rl' x='0' y='0'/>\n"
        "</glyph>\n",
        encoding="utf-8",
    )
    (glyphs / "bad.glif").write_text("<glyph name='bad'><outline>", encoding="utf-8")
    assert list(iter_ufo_named_class_tokens(ufo)) == ["~Rl"]
