"""Discover RA preview GSUB feature toggles and ``arab`` langsys from ``features.fea``.

Normative: RA_SPEC.md §2.13.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/fea_preview_controls.py
This module is intentionally vendored between the repo tree and the RelationsAdjust.roboFontExt bundle so the extension installs standalone in RoboFont while the CLI/tests still exercise the same logic. Keep both sides in sync.
This is the editable copy. Re-run tools/sync_bundle_mirrors.py in relations-adjust-rf-ext after changing it.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Literal, Optional, Sequence, Tuple
try:
    from ..io.fea_parse import _FEATURE_CLOSE_RE, _FEATURE_OPEN_RE, _LANGUAGESYSTEM_RE, _read_fea_with_includes
    from ..io.font_cache import _features_fea_path
except ImportError:
    from ..io.fea_parse import _FEATURE_CLOSE_RE, _FEATURE_OPEN_RE, _LANGUAGESYSTEM_RE, _read_fea_with_includes
    from ..io.font_cache import _features_fea_path
SHAPING_CORE_ORDER: Tuple[str, ...] = ('stch', 'ccmp', 'locl', 'isol', 'fina', 'fin2', 'fin3', 'medi', 'med2', 'init', 'rlig', 'rclt', 'calt', 'liga', 'dlig', 'cswh', 'mset')
STYLISTIC_EXTRAS: Tuple[str, ...] = ('clig', 'ss01', 'swsh', 'salt', 'case', 'zero', 'pnum', 'fwid', 'aalt')
OT_FEATURE_ORDER: Tuple[str, ...] = SHAPING_CORE_ORDER + STYLISTIC_EXTRAS

def feature_rank(tag: Optional[str]) -> int:
    """Lower rank = runs earlier in the GSUB pipeline (matches ``gsub_resolution_walker``)."""
    if not tag:
        return len(OT_FEATURE_ORDER) + 1
    try:
        return OT_FEATURE_ORDER.index(tag)
    except ValueError:
        return len(OT_FEATURE_ORDER)

def feature_runs_before(producer: Optional[str], consumer: Optional[str]) -> bool:
    return feature_rank(producer) < feature_rank(consumer)

def format_feature_order() -> str:
    return ' → '.join(OT_FEATURE_ORDER)

FeatureTier = Literal['mandatory', 'default_on', 'default_off']
MS_MANDATORY: Tuple[str, ...] = ('ccmp', 'isol', 'fina', 'medi', 'init', 'rlig', 'rclt', 'calt', 'mset')
MS_KNOWN_ORDER: Tuple[str, ...] = SHAPING_CORE_ORDER
GPOS_EXCLUDE: FrozenSet[str] = frozenset({'kern', 'vkrn', 'curs', 'mark', 'mkmk', 'abvm', 'blwm', 'dist'})
NO_BUTTON: FrozenSet[str] = frozenset({'locl', 'aalt'})
DEFAULT_ON_OPTIONAL: FrozenSet[str] = frozenset({'liga', 'clig'})
LANGSYS_CONTROLLED: FrozenSet[str] = frozenset({'locl'})
_FEATURENAMES_NAME_RE = re.compile('name\\s+(?:"([^"]*)"|\\\'([^\\\']*)\\\')\\s*;', re.IGNORECASE)

@dataclass(frozen=True)
class FeatureControl:
    tag: str
    label: str
    tier: FeatureTier
    default_enabled: bool

@dataclass
class PreviewControlsDiscovery:
    """Auto-discovered preview control set for one font's ``features.fea``."""
    optional_features: Tuple[FeatureControl, ...]
    arab_langsys_tags: Tuple[str, ...]
    mandatory_present: Tuple[str, ...]
    all_gsub_tags: Tuple[str, ...]
    pipeline_order: Tuple[str, ...]
    feature_names: Dict[str, str] = field(default_factory=dict)
    ms_order_warning: Optional[str] = None

@dataclass(frozen=True)
class PreviewShapingProfile:
    """Enabled GSUB shaping run for RA preview (RA_SPEC.md §2.13)."""
    enabled_features: FrozenSet[str]
    pipeline_order: Tuple[str, ...]
    arab_langsys: str
    skip_features: FrozenSet[str]

    def cache_fingerprint(self) -> Tuple[Tuple[str, ...], Tuple[str, ...], str]:
        return (tuple(sorted(self.enabled_features)), self.pipeline_order, self.arab_langsys)

def _scan_fea_metadata(path: Path) -> Tuple[List[str], Dict[str, str], List[str], List[str]]:
    """Return declaration order, featureNames, arab langsys, all GSUB feature tags."""
    warnings: List[str] = []
    missing: List[str] = []
    lines = _read_fea_with_includes(path, resolve_includes=True, warnings=warnings, missing=missing)
    declaration_order: List[str] = []
    seen_tags: set[str] = set()
    feature_names: Dict[str, str] = {}
    arab_langsys: List[str] = []
    seen_langsys: set[str] = set()
    cur_feature: Optional[str] = None
    in_featurenames = False
    for _source_file, line, _lineno in lines:
        stripped = line.strip()
        if not stripped:
            continue
        m_ls = _LANGUAGESYSTEM_RE.match(stripped)
        if m_ls:
            script, lang = (m_ls.group(1), m_ls.group(2))
            if script.lower() == 'arab' and lang not in seen_langsys:
                seen_langsys.add(lang)
                arab_langsys.append(lang)
            continue
        m_open = _FEATURE_OPEN_RE.match(stripped)
        if m_open:
            tag = m_open.group(1)
            cur_feature = tag
            in_featurenames = False
            if tag not in GPOS_EXCLUDE and tag not in seen_tags:
                seen_tags.add(tag)
                declaration_order.append(tag)
            continue
        m_close = _FEATURE_CLOSE_RE.match(stripped)
        if m_close and cur_feature == m_close.group(1):
            cur_feature = None
            in_featurenames = False
            continue
        if cur_feature and stripped.lower().startswith('featurenames'):
            in_featurenames = True
            continue
        if in_featurenames and cur_feature:
            m_name = _FEATURENAMES_NAME_RE.search(stripped)
            if m_name:
                feature_names[cur_feature] = m_name.group(1) or m_name.group(2) or ''
            if stripped == '};':
                in_featurenames = False
    gsub_tags = [t for t in declaration_order if t not in GPOS_EXCLUDE]
    return (declaration_order, feature_names, arab_langsys, gsub_tags)

def _classify_tier(tag: str, mandatory_present: Sequence[str]) -> Optional[FeatureTier]:
    if tag in NO_BUTTON or tag in GPOS_EXCLUDE:
        return None
    if tag in MS_MANDATORY:
        return 'mandatory' if tag in mandatory_present else None
    if tag in DEFAULT_ON_OPTIONAL:
        return 'default_on'
    return 'default_off'

def _build_pipeline_order(gsub_tags: Sequence[str], mandatory_present: Sequence[str]) -> Tuple[str, ...]:
    present = set(gsub_tags)
    ms_present = [t for t in MS_KNOWN_ORDER if t in present]
    mandatory_set = set(mandatory_present)
    no_pipeline_slot = NO_BUTTON - LANGSYS_CONTROLLED
    stylistic = [t for t in gsub_tags if t in present and t not in mandatory_set and (t not in no_pipeline_slot) and (t != 'liga') and (t not in MS_KNOWN_ORDER)]
    ordered: List[str] = []
    for t in ms_present:
        if t not in ordered:
            ordered.append(t)
    for t in stylistic:
        if t not in ordered:
            ordered.append(t)
    return tuple(ordered)

def _ms_order_warning(declaration_order: Sequence[str]) -> Optional[str]:
    present_ms = [t for t in declaration_order if t in MS_KNOWN_ORDER]
    if len(present_ms) < 2:
        return None
    canonical_ranks = {t: i for i, t in enumerate(MS_KNOWN_ORDER)}
    ranks = [canonical_ranks[t] for t in present_ms]
    if ranks == sorted(ranks):
        return None
    return 'MS-known feature order in features.fea diverges from MS-canonical; shaping uses fixed pipeline'

def discover_from_fea_path(path: Path) -> PreviewControlsDiscovery:
    """Scan ``features.fea`` (with live includes) and build the control set.

    **Not memoized, deliberately.** The scan reads features.fea with every
    ``include()`` resolved (8 files for AdobeUrduNastaliq-Regular) and regex-matches
    each line — ~9ms — and callers are expected to hold the result for as long as
    they need it rather than call this per item. A stat-keyed memo on this path was
    tried and reverted on 2026-09-14: keying on the root file's stat (the
    convention ``font_cache._fea_sha`` uses for the walker) makes an edited
    include invisible until features.fea itself is touched, and unlike the walker
    this function had no such staleness before. The caller that made the cost
    visible — ``KernEditorPairData._apply_file_ordering``, once per row over a
    10,003-line pair list, 54 seconds per arrow-key nudge — resolves its profile
    once per rebuild instead.
    """
    _declaration, feature_names, arab_langsys, gsub_tags = _scan_fea_metadata(path)
    mandatory_present = tuple((t for t in MS_MANDATORY if t in gsub_tags))
    pipeline_order = _build_pipeline_order(gsub_tags, mandatory_present)
    optional: List[FeatureControl] = []
    for tag in gsub_tags:
        tier = _classify_tier(tag, mandatory_present)
        if tier in ('default_on', 'default_off'):
            optional.append(FeatureControl(tag=tag, label=feature_names.get(tag, tag), tier=tier, default_enabled=tier == 'default_on'))
    if not arab_langsys:
        arab_langsys = ['dflt']
    return PreviewControlsDiscovery(optional_features=tuple(optional), arab_langsys_tags=tuple(arab_langsys), mandatory_present=mandatory_present, all_gsub_tags=tuple(gsub_tags), pipeline_order=pipeline_order, feature_names=dict(feature_names), ms_order_warning=_ms_order_warning(gsub_tags))

def discover_from_font(font: Any) -> Optional[PreviewControlsDiscovery]:
    fea_path = _features_fea_path(font)
    if fea_path is None:
        return None
    return discover_from_fea_path(fea_path)

def _langsys_controlled_present(discovery: PreviewControlsDiscovery) -> FrozenSet[str]:
    """``LANGSYS_CONTROLLED`` tags this font actually declares.

    Always enabled when present: they have no button, but the language selector
    governs them, so the *langsys filter* — not ``skip_features`` — decides which
    of their rules apply. See RA_SPEC.md §2.13 (D1).
    """
    return frozenset((t for t in LANGSYS_CONTROLLED if t in discovery.all_gsub_tags))

def cold_start_enabled(discovery: PreviewControlsDiscovery) -> FrozenSet[str]:
    """Mandatory ∪ default-on optional ∪ langsys-controlled, when present.

    The default-on tags are read off the discovery rather than named here. This
    restated ``{liga}`` until 2026-09-13, so adding ``clig`` to
    ``DEFAULT_ON_OPTIONAL`` left the cold start still shaping without it.
    """
    enabled = set(discovery.mandatory_present)
    enabled |= {c.tag for c in discovery.optional_features if c.default_enabled}
    enabled |= _langsys_controlled_present(discovery)
    return frozenset(enabled)

def cold_start_profile(discovery: PreviewControlsDiscovery) -> PreviewShapingProfile:
    enabled = cold_start_enabled(discovery)
    skip = frozenset((t for t in discovery.all_gsub_tags if t not in enabled))
    return PreviewShapingProfile(enabled_features=enabled, pipeline_order=discovery.pipeline_order, arab_langsys='dflt', skip_features=skip)

def profile_from_ui_state(discovery: PreviewControlsDiscovery, *, enabled_by_tag: Dict[str, bool], arab_langsys: str) -> PreviewShapingProfile:
    """Build profile from session toggle state."""
    enabled = set(discovery.mandatory_present)
    for ctrl in discovery.optional_features:
        if enabled_by_tag.get(ctrl.tag, ctrl.default_enabled):
            enabled.add(ctrl.tag)
    enabled |= _langsys_controlled_present(discovery)
    skip = frozenset((t for t in discovery.all_gsub_tags if t not in enabled))
    lang = arab_langsys if arab_langsys in discovery.arab_langsys_tags else 'dflt'
    return PreviewShapingProfile(enabled_features=frozenset(enabled), pipeline_order=discovery.pipeline_order, arab_langsys=lang, skip_features=skip)

def make_feature_rank_fn(pipeline_order: Sequence[str]):
    """Return sort key: lower = earlier in RA_SPEC.md §2.13 pipeline."""
    rank = {tag: i for i, tag in enumerate(pipeline_order)}
    unknown_base = len(pipeline_order)

    def feature_rank(tag: Optional[str]) -> int:
        if not tag:
            return unknown_base + 1
        return rank.get(tag, unknown_base)
    return feature_rank

def locl_rule_applies(rule_script: Optional[str], rule_language: Optional[str], active_langsys: str, *, include_dflt_langs: Optional[FrozenSet[str]]=None) -> bool:
    """Whether a ``locl`` rule applies under ``arab`` / *active_langsys*."""
    if rule_script is None and rule_language is None:
        return True
    if rule_script and rule_script.lower() != 'arab':
        return False
    if rule_language is None:
        return True
    if rule_language == active_langsys:
        return True
    if rule_language == 'dflt' and active_langsys != 'dflt':
        if include_dflt_langs and active_langsys in include_dflt_langs:
            return True
        if include_dflt_langs is None:
            return True
    return False

def parse_arab_include_dflt_langs(path: Path) -> FrozenSet[str]:
    """Languages under ``locl`` that declare ``include_dflt``."""
    warnings: List[str] = []
    missing: List[str] = []
    lines = _read_fea_with_includes(path, resolve_includes=True, warnings=warnings, missing=missing)
    langs: set[str] = set()
    in_locl = False
    cur_script: Optional[str] = None
    for _sf, line, _ln in lines:
        stripped = line.strip()
        m_open = _FEATURE_OPEN_RE.match(stripped)
        if m_open:
            in_locl = m_open.group(1) == 'locl'
            cur_script = None
            continue
        m_close = _FEATURE_CLOSE_RE.match(stripped)
        if m_close and m_close.group(1) == 'locl':
            in_locl = False
            continue
        if not in_locl:
            continue
        m_script = re.match('^\\s*script\\s+(\\w+)\\s*;', stripped, re.I)
        if m_script:
            cur_script = m_script.group(1)
            continue
        m_lang = re.match('^\\s*language\\s+(\\w+)(?:\\s+(include_dflt))?\\s*;', stripped, re.I)
        if m_lang and cur_script and (cur_script.lower() == 'arab') and m_lang.group(2):
            langs.add(m_lang.group(1))
    return frozenset(langs)
