"""Tag-keyed per-script configuration for ``contextual``.

Replaces binary Arabic/Hebrew switches across anchor parsing, stem direction,
mark-feature routing, and dialect-specific tables so additional scripts (such
as Devanagari ``DV``) can be registered without modifying resolver internals.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/script_profiles.py
This module is intentionally vendored between the repo tree and the
RelationsAdjust.roboFontExt bundle so the extension installs standalone in
RoboFont while the CLI/tests still exercise the same logic. Keep both sides
in sync.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Dict, FrozenSet, Mapping, Optional, Set, Tuple

from .letter_codes import (
    ANCHOR_LETTER_TO_CODE,
    COMPOUND_GLYPH_NAMES,
    HEBREW_CODE_TO_GLYPH,
    HEBREW_LETTER_TO_CODE,
    HEBREW_MARK_LITERAL_CODES,
    IRREGULAR_POSITIONAL_GLYPHS,
    MARK_LITERAL_CODES,
    SPECIAL_MARKERS,
    UNDRAWN_LETTER_CODES,
)

COMPONENT_INDEX_PATTERN = '_?\\d+(?:ST|ND|RD|TH)?'
_TRAILING_COMPONENT_INDEX_RE = re.compile(COMPONENT_INDEX_PATTERN + '$')


@dataclass(frozen=True)
class DialectOverlay:
    """Optional script-dialect specifics layered onto a :class:`ScriptProfile`."""

    name: str
    compound_glyph_names: Mapping[str, str] = field(default_factory=dict)
    irregular_positional_glyphs: Mapping[str, Mapping[Optional[str], str]] = field(default_factory=dict)
    undrawn_letter_codes: FrozenSet[str] = frozenset()
    special_markers: Tuple[str, ...] = ()
    tooth_lookups: Mapping[str, str] = field(default_factory=dict)
    tooth_final_noon: str = ''
    tooth_behreh_run: str = ''
    tooth_behreh_tail: str = ''
    tooth_even_class: str = ''
    declared_ijam: FrozenSet[str] = frozenset()
    declared_harakat: FrozenSet[str] = frozenset()
    medi_follower_pad_glyph: str = ''


@dataclass(frozen=True)
class ScriptProfile:
    """Per-script behavior and anchor-grammar configuration keyed by anchor tag."""

    tag: str
    display_name: str
    rtl: bool
    has_joining: bool
    glyph_prefixes: Tuple[str, ...]
    letter_to_code: Mapping[str, str]
    code_to_glyph: Mapping[str, str]
    mark_literal_codes: Mapping[str, str]
    anchor_bases: FrozenSet[str]
    stem_direction: Mapping[str, Optional[str]]
    kern_mark_stem_sides: Mapping[str, str]
    direction_features: Mapping[str, str] = field(
        default_factory=lambda: {'above': 'mark', 'below': 'mark'},
    )
    default_feature: str = 'mark'
    mkmk_feature: str = 'mkmk'
    allows_hyphen_variants: bool = False
    allows_ligature_splitting: bool = False
    default_seed_position: Optional[str] = None
    outside_contexts: Optional[Tuple[Tuple[str, str], ...]] = None
    dialect: Optional[DialectOverlay] = None


NASTALIQ_DIALECT = DialectOverlay(
    name='nastaliq',
    compound_glyph_names=COMPOUND_GLYPH_NAMES,
    irregular_positional_glyphs=IRREGULAR_POSITIONAL_GLYPHS,
    undrawn_letter_codes=UNDRAWN_LETTER_CODES,
    special_markers=tuple(SPECIAL_MARKERS),
    tooth_lookups={
        'S': 'TOOTH_ANCHOR_ODD (features.fea:815)',
        'N': 'TOOTH_ANCHOR_ODD (features.fea:816)',
        'A': 'TOOTH_ANCHOR_BEHREH (features.fea:840)',
        'Ss': 'TOOTH_ANCHOR_AFTER_SEEN (features.fea:850)',
        'O': 'TOOTH_ANCHOR_AFTER_SEEN (features.fea:851)',
        'F': 'TOOTH_ANCHOR_AFTER_SEEN (features.fea:852)',
        'W': 'TOOTH_ANCHOR_AFTER_SEEN (features.fea:853)',
        'Bf': 'TOOTH_ANCHOR_AFTER_SEEN (features.fea:854)',
        'B': 'TOOTH_ANCHOR_EVEN (features.fea:866)',
    },
    tooth_final_noon='arNoon.f',
    tooth_behreh_run='arBeh0.m',
    tooth_behreh_tail='arReh.f',
    tooth_even_class='B_M_X_EVEN',
    declared_ijam=frozenset({'arHamzaA', 'arHamzaB', 'arHamzaWavyB', 'arTahA', 'arMadda', 'VA'}),
    declared_harakat=frozenset({'arNoonGhunnaA'}),
    medi_follower_pad_glyph='arMeem',
)

AR_BASES: FrozenSet[str] = frozenset({
    'topAR', 'bottomAR', 'aboveAR', 'belowAR', 'commaAR', 'strokeAR', 'centerAR', 'ringAR',
})
HE_BASES: FrozenSet[str] = frozenset({
    'aboveHE', 'aboveLeftHE', 'belowPrimaryHE', 'belowLeftHE', 'belowRightHE',
    'belowSecondaryHE', 'centerHE', 'centerSecondaryHE', 'holamHE', 'shinHE', 'sinHE',
})

NEUTRAL_STEM_DIRECTION: Dict[str, Optional[str]] = {
    '_aboveLC': None,
    '_aboveUC': None,
    '_below': None,
    '_base': None,
}

AR_PROFILE = ScriptProfile(
    tag='AR',
    display_name='Arabic',
    rtl=True,
    has_joining=True,
    glyph_prefixes=('ar', 'fa', 'ur'),
    letter_to_code=ANCHOR_LETTER_TO_CODE,
    code_to_glyph={},
    mark_literal_codes=MARK_LITERAL_CODES,
    anchor_bases=AR_BASES,
    stem_direction={
        '_topAR': 'above',
        '_aboveAR': 'above',
        '_strokeAR': 'above',
        '_bottomAR': 'below',
        '_belowAR': 'below',
        '_commaAR': 'below',
        '_centerAR': None,
    },
    kern_mark_stem_sides={
        'aboveAR': 'above',
        'belowAR': 'below',
        'topAR': 'above',
        'strokeAR': 'above',
        'bottomAR': 'below',
        'commaAR': 'below',
        'ringAR': 'below',
        'centerAR': 'center',
    },
    direction_features={'above': 'mark', 'below': 'mark'},
    default_feature='mark',
    mkmk_feature='mkmk',
    allows_hyphen_variants=True,
    allows_ligature_splitting=True,
    default_seed_position='l',
    outside_contexts=None,
    dialect=NASTALIQ_DIALECT,
)

HE_PROFILE = ScriptProfile(
    tag='HE',
    display_name='Hebrew',
    rtl=True,
    has_joining=False,
    glyph_prefixes=('he',),
    letter_to_code=HEBREW_LETTER_TO_CODE,
    code_to_glyph=HEBREW_CODE_TO_GLYPH,
    mark_literal_codes=HEBREW_MARK_LITERAL_CODES,
    anchor_bases=HE_BASES,
    stem_direction={
        '_aboveHE': 'above',
        '_aboveLeftHE': 'above',
        '_belowPrimaryHE': 'below',
        '_belowLeftHE': 'below',
        '_belowRightHE': 'below',
        '_belowSecondaryHE': 'below',
        '_centerHE': None,
        '_centerSecondaryHE': None,
        '_holamHE': 'above',
        '_shinHE': 'above',
        '_sinHE': 'above',
    },
    kern_mark_stem_sides={
        'aboveHE': 'above',
        'aboveLeftHE': 'above',
        'holamHE': 'above',
        'shinHE': 'above',
        'sinHE': 'above',
        'belowPrimaryHE': 'below',
        'belowLeftHE': 'below',
        'belowRightHE': 'below',
        'belowSecondaryHE': 'below',
        'centerHE': 'center',
        'centerSecondaryHE': 'center',
    },
    direction_features={'above': 'mark', 'below': 'mark'},
    default_feature='mark',
    mkmk_feature='mkmk',
    allows_hyphen_variants=False,
    allows_ligature_splitting=False,
    default_seed_position=None,
    outside_contexts=(('', ''),),
    dialect=None,
)

SCRIPT_PROFILES: Dict[str, ScriptProfile] = {
    AR_PROFILE.tag: AR_PROFILE,
    HE_PROFILE.tag: HE_PROFILE,
}

STEM_DIRECTION: Dict[str, Optional[str]] = {}
KERN_MARK_STEM_SIDES: Dict[str, str] = {}
MARK_BASES: Set[str] = set()
_CTX_BASE_RE_CACHE: Dict[Tuple[Tuple[str, ...], str], re.Pattern[str]] = {}


def _rebuild_derived_maps() -> None:
    STEM_DIRECTION.clear()
    KERN_MARK_STEM_SIDES.clear()
    MARK_BASES.clear()
    for profile in SCRIPT_PROFILES.values():
        STEM_DIRECTION.update(profile.stem_direction)
        KERN_MARK_STEM_SIDES.update(profile.kern_mark_stem_sides)
        MARK_BASES.update('_' + base for base in profile.anchor_bases)
    STEM_DIRECTION.update(NEUTRAL_STEM_DIRECTION)
    _CTX_BASE_RE_CACHE.clear()


_rebuild_derived_maps()


def register_script_profile(profile: ScriptProfile) -> None:
    """Register or replace a :class:`ScriptProfile` and refresh derived maps."""
    SCRIPT_PROFILES[profile.tag] = profile
    _rebuild_derived_maps()


def unregister_script_profile(tag: str) -> Optional[ScriptProfile]:
    """Remove a registered :class:`ScriptProfile` by tag and refresh derived maps."""
    if tag == 'AR':
        raise ValueError("Cannot unregister built-in default script profile 'AR'")
    removed = SCRIPT_PROFILES.pop(tag, None)
    if removed is not None:
        _rebuild_derived_maps()
    return removed


def registered_script_tags() -> Tuple[str, ...]:
    """Registered anchor tags ordered longest-first, then alphabetically."""
    return tuple(sorted(SCRIPT_PROFILES, key=lambda tag: (-len(tag), tag)))


def get_script_profile(tag: str) -> ScriptProfile:
    """Return the :class:`ScriptProfile` registered for ``tag``."""
    return SCRIPT_PROFILES[tag]


def _strip_anchor_stem(name: str) -> str:
    head = name.split('.', 1)[0].split('+', 1)[0].split('*', 1)[0]
    return _TRAILING_COMPONENT_INDEX_RE.sub('', head)


def script_tag_for_base(base: str, *, default: str = 'AR') -> str:
    """Infer the registered script tag from an anchor base name (e.g. ``topAR1`` -> ``'AR'``)."""
    stem = _strip_anchor_stem(base)
    for tag in registered_script_tags():
        if stem.endswith(tag):
            return tag
    return default


def script_profile_for_base(base: str, *, default: str = 'AR') -> ScriptProfile:
    """Return the :class:`ScriptProfile` for an anchor base name."""
    return get_script_profile(script_tag_for_base(base, default=default))


def all_anchor_bases() -> FrozenSet[str]:
    """Union of base anchor stems across all registered script profiles."""
    bases = set()
    for profile in SCRIPT_PROFILES.values():
        bases.update(profile.anchor_bases)
    return frozenset(bases)


def all_mark_bases() -> FrozenSet[str]:
    """Union of ``_``-prefixed mark anchor stems across all registered profiles."""
    return frozenset('_' + base for base in all_anchor_bases())


def ctx_base_regex(component_index_pattern: str = COMPONENT_INDEX_PATTERN) -> re.Pattern[str]:
    """Compile a base-anchor matcher accepting every currently registered script tag."""
    tags = registered_script_tags()
    key = (tags, component_index_pattern)
    pattern = _CTX_BASE_RE_CACHE.get(key)
    if pattern is None:
        tag_alt = '|'.join(re.escape(tag) for tag in tags) or '(?!x)x'
        pattern = re.compile(f'^([A-Za-z]+(?:{tag_alt}))({component_index_pattern})?$')
        _CTX_BASE_RE_CACHE[key] = pattern
    return pattern


def target_feature_for_anchor(anchor_name: str, *, default: str = 'mark') -> str:
    """Return the OpenType feature tag (``mark``, ``abvm``, ``blwm``, ...) for an anchor."""
    stem = _strip_anchor_stem(anchor_name)
    if not stem:
        return default
    tag = script_tag_for_base(stem)
    profile = SCRIPT_PROFILES.get(tag)
    if profile is None:
        return default
    mark_stem = stem if stem.startswith('_') else f'_{stem}'
    direction = profile.stem_direction.get(mark_stem)
    if direction is None:
        return profile.default_feature
    return profile.direction_features.get(direction, profile.default_feature)
