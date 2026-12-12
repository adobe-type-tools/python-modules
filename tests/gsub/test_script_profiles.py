"""Tests for tag-keyed ScriptProfile registry and abvm/blwm feature routing."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from contextual.gsub.compact_anchor_resolver import (
    MARK_BASES,
    AnchorContextDecoder,
    _is_contextual_compact_candidate,
    anchor_name_conformance_issue,
    build_glyph_name,
    parse_anchor_body,
    refs_from_body_parse,
)
from contextual.gsub.script_profiles import (
    AR_PROFILE,
    HE_PROFILE,
    NASTALIQ_DIALECT,
    ScriptProfile,
    register_script_profile,
    script_tag_for_base,
    target_feature_for_anchor,
    unregister_script_profile,
)
from contextual.io.ufo_reader import GlyphAnchor
from contextual.ckern.ckern_mark_kind import KERN_MARK_STEM_SIDES, mark_side_for_stem
from contextual.cmark.emit_cmark import (
    AnchorGroup,
    _is_contextual_anchor_name,
    _make_plan,
    _render_pre_and_ctx,
    emit_contextual_slice,
    group_chain_lookups_by_feature,
)
from contextual.cmark.mark_anchor_stem import STEM_DIRECTION, ctx_base_re


def _dv_test_profile() -> ScriptProfile:
    return ScriptProfile(
        tag='DV',
        display_name='Devanagari',
        rtl=False,
        has_joining=False,
        glyph_prefixes=('dv',),
        letter_to_code={'dvKa': 'Ka', 'dvGa': 'Ga'},
        code_to_glyph={'Ka': 'dvKa', 'Ga': 'dvGa'},
        mark_literal_codes={},
        anchor_bases=frozenset({'aboveDV', 'belowDV'}),
        stem_direction={'_aboveDV': 'above', '_belowDV': 'below'},
        kern_mark_stem_sides={'aboveDV': 'above', 'belowDV': 'below'},
        direction_features={'above': 'abvm', 'below': 'blwm'},
        default_feature='abvm',
        mkmk_feature='abvm',
        allows_hyphen_variants=False,
        allows_ligature_splitting=False,
        default_seed_position=None,
        outside_contexts=(('', ''),),
        dialect=None,
    )


def test_builtin_ar_and_he_profiles():
    assert AR_PROFILE.has_joining is True
    assert AR_PROFILE.dialect is NASTALIQ_DIALECT
    assert HE_PROFILE.has_joining is False
    assert HE_PROFILE.dialect is None
    assert script_tag_for_base('topAR') == 'AR'
    assert script_tag_for_base('aboveAR1ST') == 'AR'
    assert script_tag_for_base('belowPrimaryHE') == 'HE'
    assert target_feature_for_anchor('topAR.Bf') == 'mark'
    assert target_feature_for_anchor('belowPrimaryHE.A') == 'mark'
    with pytest.raises(ValueError, match="built-in default"):
        unregister_script_profile('AR')


def test_dynamic_dv_profile_registration_and_abvm_blwm_routing():
    profile = _dv_test_profile()
    register_script_profile(profile)
    try:
        assert script_tag_for_base('aboveDV') == 'DV'
        assert ctx_base_re().match('aboveDV') is not None
        assert _is_contextual_anchor_name('aboveDV.Ka') is True
        assert _is_contextual_compact_candidate('aboveDV.Ka+Ga') is True
        assert '_aboveDV' in MARK_BASES
        assert STEM_DIRECTION['_aboveDV'] == 'above'
        assert STEM_DIRECTION['_belowDV'] == 'below'
        assert KERN_MARK_STEM_SIDES['aboveDV'] == 'above'
        assert mark_side_for_stem('_belowDV') == 'below'

        assert build_glyph_name('Ka', None, None, script='DV') == 'dvKa'
        assert build_glyph_name('Ka', 'm', None, script='DV') is None
        assert anchor_name_conformance_issue('aboveDV.Ka+Ga') is None
        assert anchor_name_conformance_issue('aboveDV.Ka-Ga') == 'invalid_anchor_suffix'

        parsed = parse_anchor_body('aboveDV.Ka+Ga')
        assert parsed.parse_error is None
        assert [ref.name for ref in refs_from_body_parse(parsed)] == ['dvKa', 'dvGa']

        assert target_feature_for_anchor('aboveDV.Ka') == 'abvm'
        assert target_feature_for_anchor('belowDV.Ka') == 'blwm'

        above_anchor = GlyphAnchor('dvKa', 'aboveDV.Ga', 100.0, 500.0)
        below_anchor = GlyphAnchor('dvKa', 'belowDV.Ga', 100.0, -50.0)
        decoder = AnchorContextDecoder()
        rewritten, changed = decoder.rewrite_anchor_name('aboveDV.Ga', {'dvGa': 'dvKa'})
        assert (rewritten, changed) == ('aboveDV.Ka', True)
        above_decoded = decoder.decode('aboveDV.Ga')
        below_decoded = decoder.decode('belowDV.Ga')
        glyphs = {'dvKa', 'dvGa'}
        above_slice = emit_contextual_slice('dvKa', above_anchor, above_decoded, glyph_names=glyphs)
        below_slice = emit_contextual_slice('dvKa', below_anchor, below_decoded, glyph_names=glyphs)
        assert 'feature abvm {' in above_slice and '} abvm;' in above_slice
        assert 'feature blwm {' in below_slice and '} blwm;' in below_slice

        above_plan, err1 = _make_plan(
            'aboveDV.Ga', AnchorGroup('aboveDV.Ga', [above_anchor]), above_decoded, glyph_names=glyphs,
        )
        below_plan, err2 = _make_plan(
            'belowDV.Ga', AnchorGroup('belowDV.Ga', [below_anchor]), below_decoded, glyph_names=glyphs,
        )
        assert err1 is None and err2 is None
        grouped = group_chain_lookups_by_feature([above_plan, below_plan])
        assert set(grouped) == {'abvm', 'blwm'}
        assert grouped['abvm'][0][0] == 'ABVM_CHAIN_1'
        assert grouped['blwm'][0][0] == 'BLWM_CHAIN_1'

        fake_ctx = SimpleNamespace(
            stats=SimpleNamespace(mark_base_helpers_before=0, mark_base_helpers_after=0),
            anchor_positions=None,
        )
        with pytest.raises(NotImplementedError, match='abvm'):
            _render_pre_and_ctx(fake_ctx, [above_plan], [], consolidate_mark_helpers=False)
    finally:
        unregister_script_profile('DV')

    assert '_aboveDV' not in STEM_DIRECTION
    assert '_aboveDV' not in MARK_BASES
    assert 'aboveDV' not in KERN_MARK_STEM_SIDES
    assert ctx_base_re().match('aboveDV') is None
