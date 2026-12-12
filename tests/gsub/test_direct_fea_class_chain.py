"""Regression tests for multi-lookup lookahead tokenization and direct FEA ~CLASS chains."""

from types import SimpleNamespace

from contextual.gsub.compact_anchor_resolver import (
    _is_direct_fea_class_chain,
    _resolve_direct_fea_class_chain,
    parse_anchor_branches,
)
from contextual.io.fea_parse import _tokenize_sub_left_right


def test_tokenize_sub_left_right_preserves_trailing_lookahead():
    left, right = _tokenize_sub_left_right(
        "sub [ @PRE_I @PRE_M ]' lookup DECOMPOSE_HEAD @NARROW @YEHBARREE"
    )
    assert left == "[ @PRE_I @PRE_M ]' @NARROW @YEHBARREE"
    assert right == "lookup DECOMPOSE_HEAD"


def test_tokenize_sub_left_right_strips_multiple_inline_lookups():
    left, right = _tokenize_sub_left_right(
        "sub @A' lookup L1 @B' lookup L2 @C"
    )
    assert left == "@A' @B' @C"
    assert right == "lookup L1 lookup L2"


def test_tokenize_sub_left_right_strips_consecutive_lookups_on_same_glyph():
    left, right = _tokenize_sub_left_right(
        "sub a' lookup L1 lookup L2 b"
    )
    assert left == "a' b"
    assert right == "lookup L1 lookup L2"


def test_direct_fea_class_chain_resolves_slots_and_marks():
    parsed = parse_anchor_branches(
        "belowAR.~NARROW_PRE_YEHBARREE+v+~LIGS_YEHBARREE_ALL"
    )[0]
    assert _is_direct_fea_class_chain(parsed)

    walker = SimpleNamespace(
        index=SimpleNamespace(
            fea=SimpleNamespace(
                classes_expanded={
                    "NARROW_PRE_YEHBARREE": ["arAlefMaksura.m"],
                    "LIGS_YEHBARREE_ALL": ["arBehYehBarree.f"],
                }
            )
        )
    )
    chain, phase, notes, _, _ = _resolve_direct_fea_class_chain(
        parsed.anchor_name, parsed, "arAlefMaksura.i", walker, (),
    )
    assert phase == "phase_1"
    assert notes == ()
    assert len(chain.branches) == 1
    kinds = [s.kind for s in chain.branches[0].writer_slots]
    assert kinds == ["named_class", "mark_set", "named_class"]


def test_direct_fea_class_chain_reports_empty_or_undefined_class():
    for classes in ({}, {"EMPTY_CLASS": []}):
        parsed = parse_anchor_branches("belowAR.~EMPTY_CLASS")[0]
        walker = SimpleNamespace(
            index=SimpleNamespace(fea=SimpleNamespace(classes_expanded=classes))
        )
        chain, _, notes, _, _ = _resolve_direct_fea_class_chain(
            parsed.anchor_name, parsed, "arAlefMaksura.i", walker, (),
        )
        assert chain == ()
        assert any(d.code == "undefined_class" for d in chain.diagnostics)
        assert notes
