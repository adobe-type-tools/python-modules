"""
follower_effective_outputs — shaped follower stream via ``shape_sequence``.

Resolves cumulative GSUB (e.g. ``ccmp`` ``sub arYeh by arAlefMaksura B2`` then
``medi`` ``sub arAlefMaksura by arBeh0.m``) for anchor decode and R3 migration
proposals. Do not rely on a single-feature ``sub arYeh by …`` scan alone.

See ``docs/anchors/ANCHOR_FEA_ALIGNMENT_MIGRATION_SPEC.md`` §7.2.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/follower_effective_outputs.py
This module is intentionally vendored between the repo tree and the RelationsAdjust.roboFontExt bundle so the extension installs standalone in RoboFont while the CLI/tests still exercise the same logic. Keep both sides in sync.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set
from .letter_codes import DECOMPOSE_BASE_BY_CODE, joining_type_for_letter_code, load_default_joining_type_map
from .script_profiles import AR_PROFILE, NASTALIQ_DIALECT
_POS_PROD = re.compile('^((?:' + '|'.join(AR_PROFILE.glyph_prefixes) + ')[A-Za-z0-9]+)\\.(i|m|f|s)(?:-.+)?$')

def fea_buffer_names_for_shape_sequence(resolved: Sequence[str], font: Any) -> List[str]:
    """Return names to pass to ``shape_sequence`` (same length as ``resolved``)."""
    out: List[str] = []
    for g in resolved:
        m = _POS_PROD.match(g)
        if not m:
            out.append(g)
            continue
        base = m.group(1)
        try:
            if base != g and base in font:
                out.append(base)
            else:
                out.append(g)
        except Exception:
            out.append(g)
    return out
FOLLOW_CODE_TO_FEA_BASE: Dict[str, str] = DECOMPOSE_BASE_BY_CODE
_MEDI_FOLLOWER_PAD_GLYPH = NASTALIQ_DIALECT.medi_follower_pad_glyph

@dataclass(frozen=True)
class ShapingRuleEvidence:
    """One applied substitution step from ``shape_sequence``."""
    feature: str
    rule_line: int
    phase: str
    step_index: int

@dataclass
class FollowerEffectiveResult:
    """Glyphs in the shaped stream attributed to the follower input slot."""
    outputs: List[str]
    input_sequence: List[str]
    shaped_sequence: List[str]
    follower_input_index: int
    applied_rules: List[ShapingRuleEvidence] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

def fea_base_glyph_for_follow_code(follow_letter_code: str) -> Optional[str]:
    return FOLLOW_CODE_TO_FEA_BASE.get(follow_letter_code)

def _font_membership(walker: Any) -> Optional[Callable[[str], bool]]:
    checker = getattr(walker, 'is_glyph_in_font', None)
    if checker is None:
        return None

    class _Font:

        def __contains__(self, glyph: str) -> bool:
            return bool(checker(glyph))
    return _Font()

def _build_shape_seed(host_glyph: str, follower_base: str, host_position: Optional[str]) -> tuple[List[str], int]:
    """Return (glyph names for ``shape_sequence``, index of follower in seed)."""
    if host_position == 'm':
        return ([host_glyph, follower_base, _MEDI_FOLLOWER_PAD_GLYPH], 1)
    return ([host_glyph, follower_base], 1)

def _joining_types_for_seed(seed: Sequence[str], follower_index: int, host_letter_code: str, follow_letter_code: str, host_position: Optional[str]) -> List[str]:
    jt_map = load_default_joining_type_map()
    host_jt = joining_type_for_letter_code(host_letter_code, jt_map)
    follow_jt = joining_type_for_letter_code(follow_letter_code, jt_map)
    pad_jt = joining_type_for_letter_code('M', jt_map)
    if host_position == 'm' and len(seed) == 3:
        return [host_jt, follow_jt, pad_jt]
    if host_position == 'f' and len(seed) == 2:
        return [host_jt, follow_jt]
    if host_position == 'i' and len(seed) == 2:
        return [host_jt, follow_jt]
    return [host_jt if i != follower_index else follow_jt for i in range(len(seed))]

def _outputs_for_input_index(shaped: Sequence[str], provenance: Sequence[frozenset], input_index: int) -> List[str]:
    out: List[str] = []
    for glyph, prov in zip(shaped, provenance):
        if input_index in prov:
            out.append(glyph)
    return out

def _rules_touching_index(applied: Sequence[Any], input_index: int, provenance: Sequence[frozenset]) -> List[ShapingRuleEvidence]:
    """Rules whose application-time provenance (or fallback slot) traces to ``input_index``."""
    evidence: List[ShapingRuleEvidence] = []
    seen: Set[tuple] = set()
    for ar in applied:
        key = (ar.feature, ar.rule_line, ar.step_index)
        if key in seen:
            continue
        ar_prov = getattr(ar, 'provenance', None)
        if ar_prov is not None:
            touches = input_index in ar_prov
        else:
            idx = ar.step_index
            touches = idx < len(provenance) and input_index in provenance[idx]
        if touches:
            seen.add(key)
            evidence.append(ShapingRuleEvidence(feature=ar.feature, rule_line=ar.rule_line, phase=getattr(ar, 'phase', ''), step_index=ar.step_index))
    if evidence:
        return evidence
    for ar in applied:
        key = (ar.feature, ar.rule_line, ar.step_index)
        if key in seen:
            continue
        if ar.step_index == input_index:
            seen.add(key)
            evidence.append(ShapingRuleEvidence(feature=ar.feature, rule_line=ar.rule_line, phase=getattr(ar, 'phase', ''), step_index=ar.step_index))
    return evidence

def follower_effective_outputs(walker: Any, *, host_glyph: str, follow_letter_code: str, host_position: Optional[str], host_letter_code: Optional[str]=None, joining_types: Optional[Sequence[str]]=None) -> Optional[FollowerEffectiveResult]:
    """Shape ``[host, follower, …]`` and return glyphs produced from the follower slot.

    Uses ``GsubResolutionWalker.shape_sequence`` (full OT feature order), not a
    single ``medi``/``init`` rule scan.
    """
    if not host_glyph or not host_position:
        return None
    follower_base = fea_base_glyph_for_follow_code(follow_letter_code)
    if not follower_base:
        return None
    seed, follow_idx = _build_shape_seed(host_glyph, follower_base, host_position)
    font = _font_membership(walker)
    if font is not None:
        buf = fea_buffer_names_for_shape_sequence(seed, font)
    else:
        buf = list(seed)
    jt = joining_types
    if jt is None and host_letter_code:
        jt = _joining_types_for_seed(buf, follow_idx, host_letter_code, follow_letter_code, host_position)
    shaped = walker.shape_sequence(tuple(buf), joining_types=jt)
    outputs = _outputs_for_input_index(shaped.output_sequence, shaped.output_provenance, follow_idx)
    if not outputs:
        return None
    evidence = _rules_touching_index(shaped.applied_rules, follow_idx, shaped.output_provenance)
    return FollowerEffectiveResult(outputs=outputs, input_sequence=list(buf), shaped_sequence=list(shaped.output_sequence), follower_input_index=follow_idx, applied_rules=evidence, warnings=list(shaped.warnings))

_SURPRISING_SUFFIX = '-U'

def glyph_in_font(walker: Any, glyph: str) -> bool:
    checker = getattr(walker, 'is_glyph_in_font', None)
    if checker is None:
        return True
    return bool(checker(glyph))

def same_decompose_carrier(host_glyph: Optional[str], decomp_glyph: str) -> bool:
    if not host_glyph or not decomp_glyph:
        return False
    host_base = host_glyph.split('.')[0]
    decomp_base = decomp_glyph.split('.')[0]
    return host_base == decomp_base

def filter_decompose_carriers(glyphs: Sequence[str], host_glyph: Optional[str]) -> List[str]:
    out: List[str] = []
    for g in glyphs:
        if host_glyph and same_decompose_carrier(host_glyph, g):
            continue
        out.append(g)
    return out

def _deduplication_scripts_dir() -> Path:
    return Path(__file__).resolve().parent

def _import_follower_effective_outputs():
    return follower_effective_outputs

def shaped_following_glyphs(walker: Any, *, host_glyph: str, host_position: str, host_letter_code: Optional[str], follow_letter_code: str) -> Optional[List[str]]:
    """Shaped follower outputs after carrier filter, or None if shaping unavailable.

    ``follower_effective_outputs`` is the only resolver. It gates on
    ``DECOMPOSE_BASE_BY_CODE`` for the seed base glyph, so a follower code
    outside that table resolves to ``None`` here and the caller keeps the
    lexical follower — which is the right answer for a follower that does not
    decompose.

    No single-feature fallback scan. The one that stood here walked
    ``walker.index.rules`` for a 1-input/>=2-output rule on the seed base
    inside ``POS_TO_FEATURE[host_position]`` alone, and could not fire: both
    seeds decompose in ``ccmp`` (``features.fea:378`` ``sub arYeh by
    arAlefMaksura B2``, ``features.fea:379``), while their positional rules are
    1-to-1 (``features.fea:467-468``). It was also the single-feature scan
    ``follower_effective_outputs.py``'s own docstring warns against relying on,
    so where it had fired it would have answered less correctly than the walker.
    """
    follower_effective_outputs = _import_follower_effective_outputs()
    result = follower_effective_outputs(walker, host_glyph=host_glyph, follow_letter_code=follow_letter_code, host_position=host_position, host_letter_code=host_letter_code)
    if result and result.outputs:
        filtered = filter_decompose_carriers(list(result.outputs), host_glyph)
        if filtered:
            return filtered
    return None

def yeh_shaped_followers(walker: Any, *, host_glyph: str, host_position: str, host_letter_code: Optional[str]) -> Optional[List[str]]:
    follower_effective_outputs = _import_follower_effective_outputs()
    result = follower_effective_outputs(walker, host_glyph=host_glyph, follow_letter_code='Y', host_position=host_position, host_letter_code=host_letter_code)
    if not result or not result.outputs:
        return None
    filtered = filter_decompose_carriers(list(result.outputs), host_glyph)
    return filtered or None

def lexical_following_needs_shaping(walker: Optional[Any], lexical: Optional[str], shaped: Optional[List[str]], hyphen_variant: str) -> bool:
    if _SURPRISING_SUFFIX in hyphen_variant or (lexical and _SURPRISING_SUFFIX in lexical):
        return True
    if not lexical:
        return bool(shaped)
    if walker is not None and (not glyph_in_font(walker, lexical)):
        return True
    if not shaped:
        return False
    return list(shaped) != [lexical]

def resolve_following_glyph_names(walker: Optional[Any], *, hyphen_variant: str, host_letter_code: str, host_position: Optional[str], host_glyph: Optional[str], follow_letter_code: str, decode_following_glyph: Callable[[str], Optional[str]], decode_following_from_hyphen: Callable[[str, str], bool]) -> List[str]:
    if not decode_following_from_hyphen(hyphen_variant, host_letter_code):
        return []
    follow_lex = decode_following_glyph(hyphen_variant)
    shaped: Optional[List[str]] = None
    if walker and host_glyph and host_position:
        shaped = shaped_following_glyphs(walker, host_glyph=host_glyph, host_position=host_position, host_letter_code=host_letter_code, follow_letter_code=follow_letter_code)
    if lexical_following_needs_shaping(walker, follow_lex, shaped, hyphen_variant):
        if shaped:
            return shaped
        if follow_letter_code == 'B0' and host_glyph and host_position:
            yeh = yeh_shaped_followers(walker, host_glyph=host_glyph, host_position=host_position, host_letter_code=host_letter_code)
            if yeh:
                return yeh
    if follow_letter_code == 'B0' and walker and host_glyph and host_position and follow_lex and same_decompose_carrier(host_glyph, follow_lex):
        yeh = yeh_shaped_followers(walker, host_glyph=host_glyph, host_position=host_position, host_letter_code=host_letter_code)
        if yeh and list(yeh) != [follow_lex]:
            return yeh
    if follow_lex:
        return [follow_lex]
    return []
