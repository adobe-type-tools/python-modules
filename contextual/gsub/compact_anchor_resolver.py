"""Canonical anchor grammar, resolution, encoding, and compatibility models.

This module is the single contextual-anchor interpreter, including whole-chain OR.
The CLI copy is canonical. RelationsAdjust keeps a standalone mirror, so this
module must remain stdlib-only and free of external checkout imports.

Key public contracts:
- ``parse_anchor_body`` and ``parse_anchor_branches`` parse anchor bodies and
  expand whole-chain OR before per-slot alternatives.
- ``resolve_compact_anchor`` resolves one anchor name and host glyph into a
  ``ResolvedCompactAnchor`` with per-branch slots, preview followers, and
  diagnostics. Pass ``enforce_r7=True`` to reject grammar errors through
  ``resolution_error``.
- ``writer_mark_policy`` computes the effective mark filter, mismatch status,
  and host-input restriction.
- ``shortest_compact_name``, ``compact_anchor_candidates``, and
  ``round_trip_check`` search and verify lossless compact names across hosts.
- ``canonicalize_anchor_name`` and ``encode_context_token`` serialize grammar
  tokens. ``find_compactable_clusters`` reports same-host cluster candidates.

Limits and caching:
- ``MAX_OR_BRANCHES`` is 64; overflow returns an error.
- ``RESOLUTION_CACHE_MAX_ENTRIES`` is 10000; outside-context memoization caps
  at 200000.
- Drawing-aware and outside-context checks bypass resolution caches because
  glyph outlines can change.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/compact_anchor_resolver.py
"""
from __future__ import annotations
import heapq
import itertools
import re
import weakref
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import AbstractSet, Any, Callable, Dict, FrozenSet, Iterator, List, Optional, Sequence, Set, Tuple
from ..cmark.mark_anchor_stem import COMPONENT_INDEX_PATTERN, STEM_DIRECTION, anchor_stem, ctx_base_re
from .letter_codes import ANCHOR_LETTER_TO_CODE, COMPOUND_GLYPH_NAMES, DIGIT_MARK_ALIASES, HEBREW_LETTER_TO_CODE, IRREGULAR_POSITIONAL_GLYPHS, POS_TO_FEATURE as POSITION_TO_FEATURE, POSITION_MARKERS, RIGHT_JOINING_CODES, SPECIAL_MARKERS, build_friendly_base_to_code, compose_context_code, decompose_context_code, get_letter_code_for_glyph_name, is_valid_context_code, is_valid_letter_code, ligature_components
from .follower_effective_outputs import resolve_following_glyph_names
from .script_profiles import AR_BASES, HE_BASES, MARK_BASES, SCRIPT_PROFILES, all_anchor_bases, all_mark_bases, get_script_profile, script_profile_for_base, script_tag_for_base
LETTER_TO_CODE = ANCHOR_LETTER_TO_CODE
POSITION_MAP = {'i': '.i', 'm': '.m', 'f': '.f', 'l': ''}
SPECIAL_VARIANTS = {'swsh', 'alt'}
_CODE_RANK = None
_CODE_TO_LETTER = {code: name for name, code in LETTER_TO_CODE.items()}

def build_glyph_name(letter_code: str, position: Optional[str], variant: Optional[str], *, script: str='AR') -> Optional[str]:
    """Build a glyph name using the registered script profile."""
    profile = get_script_profile(script)
    if not profile.has_joining:
        if position is not None or variant is not None:
            return None
        return profile.code_to_glyph.get(letter_code)
    if position is not None and position not in POSITION_MARKERS:
        return None
    if profile.allows_ligature_splitting:
        components = ligature_components(letter_code)
        if components is not None:
            names = []
            for code in components:
                name = build_glyph_name(code, profile.default_seed_position, None, script=script)
                if name is None:
                    return None
                names.append(name)
            prefix = profile.glyph_prefixes[0]
            base = prefix + ''.join((name[len(prefix):] for name in names)) + POSITION_MAP.get(position, '')
            return base + (f'-{variant}' if variant else '')
    code_to_letter = _CODE_TO_LETTER if profile.letter_to_code is LETTER_TO_CODE else {c: n for n, c in profile.letter_to_code.items()}
    letter = code_to_letter.get(letter_code)
    if letter is None:
        return None
    dialect = profile.dialect
    irregular = dialect.irregular_positional_glyphs if dialect is not None else IRREGULAR_POSITIONAL_GLYPHS
    compounds = dialect.compound_glyph_names if dialect is not None else COMPOUND_GLYPH_NAMES
    positions = irregular.get(letter_code)
    if positions is not None:
        base = positions.get(position, positions[None] + POSITION_MAP.get(position, ''))
    else:
        friendly = compounds.get(letter, letter[0].upper() + letter[1:])
        base = profile.glyph_prefixes[0] + friendly + POSITION_MAP.get(position, '')
    return base + (f'-{variant}' if variant else '')

def _mark_literal_alt(script: str='AR') -> str:
    literals = get_script_profile(script).mark_literal_codes
    return '|'.join(sorted(literals.keys(), key=len, reverse=True)) or '(?!x)x'

_MARK_LITERAL_ALT = _mark_literal_alt('AR')
_TRAILING_MARK_RE = re.compile(f'([\\^v](?:(?:{_MARK_LITERAL_ALT})|-|[0-9:]*))$')
_ABUTTED_MARK_PLUS_INSERT_RE = re.compile(f'(?<=[\\^v])(-?)(?!(?:{_MARK_LITERAL_ALT})(?![A-Za-z0-9]))(?=[A-Z])')
_NONCOMPOSING_MARK_TAIL_RE = re.compile('[\\^v](?:-[0-9]|[0-9][0-9:]*-)')
_ADJACENT_MARK_SLOT_RE = re.compile(f'[\\^v](?:(?:{_MARK_LITERAL_ALT})|-|[0-9][0-9:]*)?(?=[\\^v])')

class _BodyParseError(Exception):
    """Internal signal: an element is ungrammatical. Becomes ``parse_error``.

    Raised from element parsing and caught in ``parse_anchor_body`` so a
    malformed body reports a reason instead of degrading silently.
    """
    code = 'unregistered_input'

class _InvalidAnchorSuffixError(_BodyParseError):
    code = 'invalid_anchor_suffix'

def normalize_abutted_plus_aliases(body: str, *, script: str='AR') -> str:
    """Insert ``+`` between abutted mark slots and following letter codes."""
    if not body:
        return body
    literal_alt = _mark_literal_alt(script)
    if literal_alt == _MARK_LITERAL_ALT:
        return _ABUTTED_MARK_PLUS_INSERT_RE.sub('\\1+', body)
    pattern = re.compile(f'(?<=[\\^v])(-?)(?!(?:{literal_alt})(?![A-Za-z0-9]))(?=[A-Z])')
    return pattern.sub('\\1+', body)

def canonicalize_anchor_name(anchor_name: str) -> str:
    """Collapse `+`-alias spelling variants to one canonical string (§11.3.1).

    ``v+X`` (explicit) and ``vX`` (abutted) parse identically — the trailing
    ``+`` after a bare mark-set indicator is a redundant "acceptable" alias.
    Grouping/lookup-naming code that keys on the raw anchor-name string must
    canonicalize first, or two hosts spelled differently but meaning the same
    chain land in separate groups while still generating the same signature
    (and therefore the same lookup name) — a `makeotf` duplicate-lookup
    FATAL. Delegates to ``normalize_abutted_plus_aliases`` so this stays in
    lockstep with what ``parse_anchor_body`` already normalizes internally.
    """
    if '.' not in anchor_name:
        return anchor_name
    base, _, body = anchor_name.partition('.')
    return f'{base}.{normalize_abutted_plus_aliases(body, script=script_tag_for_base(base))}'

def has_whole_chain_or(anchor_name: str) -> bool:
    """Detect whole-chain OR without reinterpreting a retired lookupflag prefix."""
    if '.' not in anchor_name:
        return False
    _, _, body = anchor_name.partition('.')
    return not has_retired_lookupflag_prefix(anchor_name) and '|' in body

def split_whole_chain_or(anchor_name: str) -> Tuple[str, ...]:
    """Split `family.bodyA|bodyB|...` into `("family.bodyA", "family.bodyB", ...)`.

    Retired lookupflag prefixes stay intact so parsing reports their error.
    Each valid branch retains the anchor family.
    """
    if not has_whole_chain_or(anchor_name):
        return (anchor_name,)
    base, _, body = anchor_name.partition('.')
    return tuple((f'{base}.{branch}' for branch in body.split('|')))

def _reject_abbreviated_inline_or_members(elem: str, extract, *, script: str='AR') -> None:
    """Reject inline OR (`X:Y`) whose members omit their own letter code.

    Per §11.3.6 each `:`-separated member must be a **complete** context code —
    `:` is per-slot OR between fully-formed alternatives, not a suffix-sharing
    shorthand. The tempting abbreviation is to write only the part that differs::

        bottomAR.Km-M:f        <- rejected here; intended "arKaf.m-M or arKaf.m-Mf"

    It does not mean that. Members are decoded independently, so `f` resolves on
    its own: it carries a position marker but no letter code, and the required
    (never-inferred) host letter is simply absent. The old behaviour was worse
    than ambiguous — `refs_from_body_parse` silently returned refs for member 1
    only, dropping member 2 entirely, and the surrounding rule then compiled
    clean against a narrower context than the name claimed.

    The same trap one step along is `Km-M:Mf`, which *is* well-formed and so
    stays legal — but it decodes as `arKaf.m-M` OR `arMeem.f` (`Mf` is a
    complete code for a different letter), not as the intended `arKaf.m-Mf`.
    Only the fully-spelled `Km-M:Km-Mf` expresses "same letter, two variants".
    That one cannot be caught here; it is a documentation matter (§11.3.6).

    A member may legitimately carry a `~` named-class prefix (`K2f:~Km` — the
    class token yields letter code `~K`) or a trailing mark indicator, so the
    check strips the tail before extracting and accepts anything with a code.

    Raises:
        _BodyParseError: naming the member and the full spelling to use instead.
    """
    if ':' not in elem:
        return
    if _trailing_mark_re(script=script).search(elem):
        return
    if elem.startswith('~'):
        return
    members = [p.strip() for p in elem.split(':')]
    for member in members:
        core = member
        if len(core) > 2 and core[-2:] in ('v-', '^-'):
            core = core[:-2]
        elif core and core[-1] in 'v^':
            core = core[:-1]
        if not core:
            continue
        letter_code, _pos, _var, _vi = extract(core)
        if letter_code:
            continue
        raise _BodyParseError(f"element {elem!r}: inline-OR member {member!r} has no letter code, so it cannot be decoded on its own (§11.3.6 — every `:` alternative must be a complete context code; `:` does not share a prefix across members). Spell each alternative in full: `Km-M:Km-Mf`, not `Km-M:f`. No rewrite is suggested because the intended completion is not inferable — `f` could be meant as a new variant or as an extension of the previous member's variant, and those are different glyphs. Note also that a member which merely *looks* abbreviated is read as a different letter: `Km-M:Mf` means `arKaf.m-M` or `arMeem.f`, not `arKaf.m-Mf`.")

def _reject_inline_or_member_marks(elem: str, *, script: str='AR') -> None:
    """Reject inline OR (``X:Y``) when any member carries a trailing mark indicator.

    Inline ``:`` lists alternatives for one chain slot, while a mark indicator
    is its own slot. Member-level tails are ambiguous between a shared trailing
    mark and a sequential mark after one member.

    Allowed shapes that skip rejection:
    - Digit mark payloads such as ``v1:3`` (matched by ``_trailing_mark_re``).
    - An element-level tail after the full OR list, such as ``X:Yv``.

    Raises:
        _BodyParseError: When any OR member ends with ``v``, ``^``, ``v-``, or ``^-``.
    """
    if ':' not in elem:
        return
    if _trailing_mark_re(script=script).search(elem):
        return
    members = elem.split(':')
    tails: List[str] = []
    stripped: List[str] = []
    for part in members:
        if len(part) > 2 and part[-2:] in ('v-', '^-'):
            tails.append(part[-2:])
            stripped.append(part[:-2])
        elif part and part[-1] in 'v^':
            tails.append(part[-1])
            stripped.append(part[:-1])
        else:
            stripped.append(part)
    if not tails:
        return
    tail = tails[0] if len(set(tails)) == 1 else 'v'
    raise _BodyParseError(f"element {elem!r}: mark-set indicator {'/'.join(sorted(set(tails)))!r} sits on an inline-OR member, which is ungrammatical (§11.3.6 — `:` is per-slot OR between complete alternatives; a mark set is its own chain slot). Re-spell for the intended reading: if the chains are genuinely alternatives, use whole-chain OR `|` (§11.3.6b); if the mark is a sequential slot, abut it to its own element (e.g. {stripped[0] + tail + ':'.join(stripped[1:])!r}); or if every alternative shares one mark slot, move the indicator to the element level (e.g. {':'.join(stripped) + tail!r}).")

@dataclass(frozen=True)
class SuffixProvenance:
    """Origin of a resolved glyph suffix (explicit, inferred, or absent)."""
    kind: str
    raw_token: str
    letter_code: str

@dataclass(frozen=True)
class PositionProvenance:
    """Origin of a glyph position marker (explicit, default, or absent)."""
    kind: str
    marker: str

@dataclass(frozen=True)
class MarkProvenance:
    """Parsed mark indicator, direction, literal codes, and narrowing state."""
    scope: str
    indicator: str
    codes: Tuple[str, ...]
    literals: Tuple[str, ...] = ()
    narrowed: bool = False

@dataclass(frozen=True)
class ResolvedElement:
    """One parsed chain slot with host glyph, followers, inline OR, and marks."""
    original_text: str
    host_letter_code: str
    host_glyph: str
    host_suffix: SuffixProvenance
    host_position: PositionProvenance
    following_glyphs: Tuple[str, ...]
    following_suffixes: Tuple[SuffixProvenance, ...]
    inline_members: Tuple[str, ...]
    named_class: Optional[str]
    mark: MarkProvenance
    is_before_star: bool
    variant_index: Optional[str] = None

@dataclass(frozen=True)
class AnchorBodyParse:
    """Structured parse of one contextual anchor body split around ``*``."""
    anchor_name: str
    base: str
    before_star: Tuple[ResolvedElement, ...]
    after_star: Tuple[ResolvedElement, ...]
    parse_error: Optional[str] = None
    parse_error_code: Optional[str] = None

@dataclass(frozen=True)
class AnchorRef:
    """Decode ref shape for contextual anchor references."""
    name: str
    role: str
    element: str

class _BodyParseEngine:

    def __init__(self, walker=None, glyph_names=None) -> None:
        self.walker = walker
        self.glyph_names = frozenset(glyph_names) if glyph_names is not None else None
        self.code_to_letter = dict(_CODE_TO_LETTER)
        self.script = 'AR'
        self.base_to_code = build_friendly_base_to_code(LETTER_TO_CODE, COMPOUND_GLYPH_NAMES)

    @property
    def profile(self):
        return get_script_profile(self.script)

    def parse_anchor_body(self, anchor_name: str) -> AnchorBodyParse:
        self.script = 'AR'
        if '.' not in anchor_name:
            return AnchorBodyParse(anchor_name=anchor_name, base='', before_star=(), after_star=(), parse_error='not contextual')
        base_part, ctx = anchor_name.split('.', 1)
        if not ctx_base_re().match(base_part) or not ctx:
            return AnchorBodyParse(anchor_name=anchor_name, base='', before_star=(), after_star=(), parse_error='not contextual')
        self.script = script_tag_for_base(base_part)
        body = ctx
        if has_retired_lookupflag_prefix(anchor_name):
            return AnchorBodyParse(anchor_name=anchor_name, base=base_part, before_star=(), after_star=(), parse_error='retired v|/^| lookupflag prefix; remove the prefix. The anchor family and body determine mark filtering.', parse_error_code='retired_lookupflag_prefix')
        if '|' in body:
            return AnchorBodyParse(anchor_name=anchor_name, base=base_part, before_star=(), after_star=(), parse_error='top-level | requires split_whole_chain_or first')
        bad_tail = _NONCOMPOSING_MARK_TAIL_RE.search(body)
        if bad_tail:
            return AnchorBodyParse(anchor_name=anchor_name, base=base_part, before_star=(), after_star=(), parse_error=f"non-composing mark tail '{bad_tail.group(0)}': the narrowed tashkil tail (v-/^-) and the digit payload (v2) do not compose (§11.3.5)")
        adjacent_marks = _ADJACENT_MARK_SLOT_RE.search(body)
        if adjacent_marks:
            return AnchorBodyParse(anchor_name=anchor_name, base=base_part, before_star=(), after_star=(), parse_error=f"adjacent mark slots '{body[adjacent_marks.start():adjacent_marks.end() + 1]}': two mark-set slots with no letter code between them are not supported (§11.3.5)")
        if '*' in body:
            before_text, after_text = body.split('*', 1)
        else:
            before_text, after_text = (body, '')
        try:
            before_elems = self._parse_segment(before_text, is_before=True) if before_text else ()
            after_elems = self._parse_segment(after_text, is_before=False) if after_text else ()
        except _BodyParseError as exc:
            return AnchorBodyParse(anchor_name=anchor_name, base=base_part, before_star=(), after_star=(), parse_error=str(exc), parse_error_code=exc.code)
        if not before_elems and (not after_elems):
            return AnchorBodyParse(anchor_name=anchor_name, base=base_part, before_star=(), after_star=(), parse_error='no elements parsed')
        return AnchorBodyParse(anchor_name=anchor_name, base=base_part, before_star=before_elems, after_star=after_elems, parse_error=None)

    def _parse_segment(self, segment: str, *, is_before: bool) -> Tuple[ResolvedElement, ...]:
        norm = normalize_abutted_plus_aliases(segment, script=self.script)
        out: List[ResolvedElement] = []
        for elem in norm.split('+'):
            elem = elem.strip()
            if not elem:
                continue
            resolved = self._parse_element(elem, is_before=is_before)
            if resolved:
                out.append(resolved)
        return tuple(out)

    def _parse_element(self, elem: str, *, is_before: bool) -> Optional[ResolvedElement]:
        profile = self.profile
        script = profile.tag
        if elem[0] in '^v' or is_mark_literal_token(elem, script=script):
            return ResolvedElement(original_text=elem, host_letter_code='', host_glyph='', host_suffix=SuffixProvenance('', '', ''), host_position=PositionProvenance('none', ''), following_glyphs=(), following_suffixes=(), inline_members=(), named_class=None, mark=self._mark_provenance(elem, scope='mark_element'), is_before_star=is_before)
        _reject_inline_or_member_marks(elem, script=script)
        _reject_abbreviated_inline_or_members(elem, self._extract_components, script=script)
        working = elem
        trailing = None
        core = working
        mark_match = _trailing_mark_re(script=script).search(working)
        if mark_match:
            trailing = mark_match.group(1)
            core = working[:mark_match.start()]
        if core.startswith('~'):
            return ResolvedElement(original_text=elem, host_letter_code='', host_glyph='', host_suffix=SuffixProvenance('', '', ''), host_position=PositionProvenance('none', ''), following_glyphs=(), following_suffixes=(), inline_members=(), named_class=core, mark=self._mark_provenance(trailing or '', scope='abutted_mark_slot') if trailing else MarkProvenance('none', '', ()), is_before_star=is_before)
        parts = core.split(':') if ':' in core else [core]
        first_part = parts[0].strip()
        letter_code, host_pos, variant, variant_index = self._extract_components(first_part)
        self._require_valid_hyphen_variant(first_part, variant)
        for extra_part in parts[1:]:
            extra_part = extra_part.strip()
            if not extra_part or extra_part.startswith('~'):
                continue
            if self._parse_single_element(extra_part) is None:
                raise _BodyParseError(f'element {elem!r}: inline-OR member {extra_part!r} does not resolve to a valid glyph token')
        host_variant = variant
        if variant and self._is_letter_code(variant):
            host_variant = variant
        written_position = host_pos
        if profile.has_joining and host_pos is None and (variant is None) and letter_code and (len(letter_code) == 1):
            host_pos = 'f' if letter_code in RIGHT_JOINING_CODES else 'm'
        host_glyph = ''
        if letter_code:
            host_glyph = self.build_glyph_name(letter_code, host_pos, host_variant) or ''
            if host_glyph and variant_index:
                host_glyph += f'-{variant_index}'
        if not profile.has_joining and (not host_glyph):
            raise _BodyParseError(f'element {elem!r}: {first_part!r} does not resolve to a {profile.display_name} letter')
        following: List[str] = []
        follow_prov: List[SuffixProvenance] = []
        if variant and self._is_letter_code(variant) and letter_code:
            following = self._following_glyph_names(variant, letter_code, host_pos, host_glyph or None)
            follow_prov = [SuffixProvenance('written', f'-{variant}', variant)] * len(following)
        host_suffix_kind = 'written' if variant and self._is_letter_code(variant) else ''
        host_suffix = SuffixProvenance('written' if host_suffix_kind else 'inferred_default', f'-{variant}' if variant else '', variant or '')
        pos_kind = 'none' if not profile.has_joining else 'written' if written_position else 'defaulted_final' if letter_code in RIGHT_JOINING_CODES else 'defaulted_medial'
        host_position = PositionProvenance(pos_kind, written_position or '')
        inline_members = tuple((p.strip() for p in parts if p.strip()))
        mark_scope = 'abutted_mark_slot' if trailing else 'none'
        return ResolvedElement(original_text=elem, host_letter_code=letter_code or '', host_glyph=host_glyph, host_suffix=host_suffix, host_position=host_position, following_glyphs=tuple(following), following_suffixes=tuple(follow_prov), inline_members=inline_members if len(inline_members) > 1 else (), named_class=None, mark=self._mark_provenance(trailing or '', scope=mark_scope), is_before_star=is_before, variant_index=variant_index)

    def _mark_provenance(self, token: Optional[str], *, scope: str) -> MarkProvenance:
        if not token:
            return MarkProvenance('none', '', ())
        if token[0] in '^v':
            rest = token[1:]
            literals = self.profile.mark_literal_codes
            if rest and rest in literals:
                return MarkProvenance(scope, token[0], (), (rest,))
            if rest == '-':
                return MarkProvenance(scope, token[0], (), (), narrowed=True)
            codes = tuple((c.strip() for c in rest.split(':') if c.strip().isdigit()))
            return MarkProvenance(scope, token[0], codes)
        if is_mark_literal_token(token, script=self.profile.tag):
            return MarkProvenance(scope, '', (), (token,))
        return MarkProvenance('none', '', ())

    def refs_from_parse(self, parsed: AnchorBodyParse) -> List[AnchorRef]:
        if parsed.parse_error:
            return []
        refs: List[AnchorRef] = []
        for elem in (*parsed.before_star, *parsed.after_star):
            refs.extend(self._refs_from_element(elem))
        return refs

    def _refs_from_element(self, elem: ResolvedElement) -> List[AnchorRef]:
        refs: List[AnchorRef] = []
        ot = elem.original_text
        if elem.mark.scope == 'mark_element':
            refs.extend(self._mark_refs(ot))
            return refs
        if elem.named_class:
            refs.append(AnchorRef(name=elem.named_class, role='named_class', element=ot))
            if elem.mark.indicator:
                trailing = elem.mark.indicator
                if elem.mark.literals:
                    trailing += elem.mark.literals[0]
                elif elem.mark.narrowed:
                    trailing += '-'
                else:
                    trailing += ''.join(elem.mark.codes)
                refs.extend(self._mark_refs(trailing))
            return refs
        if elem.inline_members:
            for member in elem.inline_members:
                name = self._parse_single_element(member)
                if name:
                    refs.append(AnchorRef(name=name, role='inline_member', element=ot))
                letter_code, host_pos, variant, _ = self._extract_components(member)
                if variant and self._is_letter_code(variant):
                    for follow_name in self._following_glyph_names(variant, letter_code, host_pos, name):
                        refs.append(AnchorRef(name=follow_name, role='following', element=ot))
        elif elem.host_glyph:
            refs.append(AnchorRef(name=elem.host_glyph, role='primary', element=ot))
            for follow_name in elem.following_glyphs:
                refs.append(AnchorRef(name=follow_name, role='following', element=ot))
        if elem.mark.indicator and elem.mark.scope == 'abutted_mark_slot':
            trailing = elem.mark.indicator
            if elem.mark.literals:
                trailing += elem.mark.literals[0]
            elif elem.mark.narrowed:
                trailing += '-'
            elif elem.mark.codes:
                trailing += ':'.join(elem.mark.codes)
            refs.extend(self._mark_refs(trailing))
        return refs

    def _mark_refs(self, token: str) -> List[AnchorRef]:
        if not token:
            return []
        literals = self.profile.mark_literal_codes
        if token[0] not in '^v':
            if token in literals:
                return [AnchorRef(name=literals[token], role='mark', element=token)]
            if is_mark_literal_token(token, script=self.profile.tag):
                return [AnchorRef(name=DIGIT_MARK_ALIASES.get(token, token), role='mark', element=token)]
            return []
        prefix = 'A' if token[0] == '^' else 'B'
        rest = token[1:]
        if not rest:
            return []
        if rest == '-':
            return []
        if rest in literals:
            return [AnchorRef(name=literals[rest], role='mark', element=token)]
        refs: List[AnchorRef] = []
        for code in rest.split(':'):
            code = code.strip()
            if code.isdigit():
                glyph = f'{prefix}{code}'
                refs.append(AnchorRef(name=DIGIT_MARK_ALIASES.get(glyph, glyph), role='mark', element=token))
        return refs

    def _parse_single_element(self, element: str) -> Optional[str]:
        if not element or element[0] in '^v' or element.startswith('~'):
            return None
        if is_mark_literal_token(element, script=self.profile.tag):
            return self.profile.mark_literal_codes.get(element, DIGIT_MARK_ALIASES.get(element, element))
        letter_code, position, variant, variant_index = self._extract_components(element)
        self._require_valid_hyphen_variant(element, variant)
        if not letter_code:
            return None
        host_variant = variant
        if variant and self._is_letter_code(variant):
            host_variant = variant
        if self.profile.has_joining and position is None and (variant is None) and (len(letter_code) == 1):
            position = 'f' if letter_code in RIGHT_JOINING_CODES else 'm'
        name = self.build_glyph_name(letter_code, position, host_variant)
        if name and variant_index:
            name += f'-{variant_index}'
        return name

    def _extract_components(self, element: str):
        if '-' in element:
            base, variant = element.split('-', 1)
        else:
            base, variant = (element, None)
        variant_index = None
        idx_match = re.match('^(.*[mfil])([0-9]+|t)$', base)
        if idx_match:
            base, variant_index = (idx_match.group(1), idx_match.group(2))
        profile = self.profile
        if not profile.has_joining:
            letter_code, position = (base, None) if base in profile.code_to_glyph else ('', None)
        elif is_valid_letter_code(base):
            letter_code, position = (base, None)
        else:
            letter_code, position = self._extract_position_marker(base)
        if variant_index is None and letter_code and letter_code[-1].isdigit() and (not is_valid_letter_code(letter_code)):
            match = re.match('(.+?)(\\d+)$', letter_code)
            if match:
                letter_code, variant_index = (match.group(1), match.group(2))
        return (letter_code, position, variant, variant_index)

    @staticmethod
    def _extract_position_marker(text: str):
        if text and text[-1] in POSITION_MARKERS:
            return (text[:-1], text[-1])
        return (text, None)

    @staticmethod
    def _is_letter_code_for_script(variant: str, script: str='AR') -> bool:
        profile = get_script_profile(script)
        if not profile.has_joining:
            return variant in profile.code_to_glyph
        if variant in SPECIAL_VARIANTS:
            return False
        return bool(variant) and variant[0].isupper()

    def _is_letter_code(self, variant: str) -> bool:
        return self._is_letter_code_for_script(variant, self.script)

    def _require_valid_hyphen_variant(self, element: str, variant: Optional[str]) -> None:
        """Reject a hyphen variant that is not a resolvable letter token (§11.3).

        The hyphen-variant slot names a *following letter* (``Cm-Ef`` = hah medial
        before yehbarree final), so the only grammatical payload is a letter code
        with an optional position marker. Anything else has no referent.

        Without this check the variant was appended to the host verbatim by
        ``build_glyph_name`` with no glyph-set test, so ungrammatical tokens
        silently synthesised nonexistent hosts instead of failing:

          ``B0m-B-t``   -> ``arBeh0.m-B-t``   (variant index in the wrong slot;
                                               canonical spelling is ``B0mt-B``)
          ``B0m-B-QQ``  -> ``arBeh0.m-B-QQ``  (``QQ`` is not a letter code)
          ``B0m-Of-t-U``-> ``arBeh0.m-Of-t-U`` (retired ``-U`` dead code)
          ``F0f-swsh``  -> ``arFeh0.f-swsh``  (a real glyph, but ``swsh`` is not a
                                               context code — not nameable here)

        ``anchor_grammar`` already rejects every one of these
        (``unparseable`` / ``unknown_letter_code``); the parser accepting them was
        the divergence. All 14 hyphen variants used by shipping anchors
        (``A Af B Ef F H H2 J M O Rf S Ss Yf``) are valid letter tokens, so this
        tightening rejects nothing in the font.
        """
        if not variant:
            return
        profile = self.profile
        if not profile.allows_hyphen_variants:
            raise _InvalidAnchorSuffixError(f"element {element!r}: {profile.display_name} letters do not support hyphen variants; use '+' for a following letter")
        if variant in SPECIAL_VARIANTS:
            raise _InvalidAnchorSuffixError(f'element {element!r}: swash/alt suffix {variant!r} is not valid in an anchor body')
        if is_valid_letter_code(variant):
            return
        stem, position = self._extract_position_marker(variant)
        if position and is_valid_letter_code(stem):
            return
        raise _BodyParseError(f'element {element!r}: hyphen variant {variant!r} is not a letter code with an optional position marker')

    def _following_glyph_names(self, hyphen_variant: str, host_letter_code: str, host_position: Optional[str], host_glyph: Optional[str]) -> List[str]:
        profile = self.profile
        if not profile.has_joining:
            glyph = profile.code_to_glyph.get(hyphen_variant)
            return [glyph] if glyph else []
        stem, _ = self._extract_position_marker(hyphen_variant)
        follow_code = stem if stem in self.code_to_letter else hyphen_variant
        return resolve_following_glyph_names(self.walker, hyphen_variant=hyphen_variant, host_letter_code=host_letter_code, host_position=host_position, host_glyph=host_glyph, follow_letter_code=follow_code, decode_following_glyph=self._decode_following_glyph, decode_following_from_hyphen=lambda v, _h: self._is_letter_code(v))

    def _decode_following_glyph(self, variant: str) -> Optional[str]:
        profile = self.profile
        if not profile.has_joining:
            return profile.code_to_glyph.get(variant)
        if variant in self.code_to_letter:
            letter_code, position = (variant, None)
        else:
            stem, position = self._extract_position_marker(variant)
            if stem in self.code_to_letter:
                letter_code = stem
            else:
                letter_code = ''
                for char in variant:
                    if char.isupper() or char.isdigit():
                        letter_code += char
                    else:
                        break
        if not letter_code:
            return None
        if position is None:
            position = 'f' if letter_code in RIGHT_JOINING_CODES else 'm'
        return self.build_glyph_name(letter_code, position, None)

    def build_glyph_name(self, letter_code: str, position: Optional[str], variant: Optional[str]) -> Optional[str]:
        base = build_glyph_name(letter_code, position, variant, script=self.script)
        if base is None:
            return None
        return self._suppress_absent_medial_or_initial(self._suppress_absent_final(base))

    def _suppress_absent_medial_or_initial(self, glyph_name: str) -> str:
        """Fall a ``.m``/``.i`` name the font never drew back to its drawn sibling.

        init≡medi coincidence (§11.3.3.2): a dual-joining letter may draw only
        one of ``.i``/``.m`` — ``arHeh2`` draws only ``.i``, yet the bare
        connected-form default builds ``arHeh2.m``, a name the font never had.
        Swap to whichever of ``.i``/``.m`` is genuinely drawn — only when the
        built form is absent, so a real distinct ``.i``/``.m`` pair is never
        shadowed. This can never mask a right-joining letter's impossible
        ``.m``/``.i`` request: those letters draw neither form, so the sibling
        check fails and the name is left to surface downstream, same as
        ``_suppress_absent_final``.
        """
        if self.glyph_names is None:
            return glyph_name
        for suffix, sibling_suffix in (('.m', '.i'), ('.i', '.m')):
            if not glyph_name.endswith(suffix):
                continue
            sibling = glyph_name[:-len(suffix)] + sibling_suffix
            if glyph_name not in self.glyph_names and sibling in self.glyph_names:
                return sibling
            return glyph_name
        return glyph_name

    def _suppress_absent_final(self, glyph_name: str) -> str:
        """Collapse an undrawn ``.f`` name back to its drawn bare base.

        Applies only when ``glyph_name`` is absent from ``self.glyph_names``
        and the bare base is present. When both are absent, or when no
        ``glyph_names`` set is supplied, returns ``glyph_name`` unchanged.

        ``self.glyph_names`` must be the drawn glyph set, not the GOADB-active
        set, so drawn-but-inactive ``.f`` forms keep their suffix.
        """
        if self.glyph_names is None or not glyph_name.endswith('.f'):
            return glyph_name
        bare = glyph_name[:-len('.f')]
        if glyph_name not in self.glyph_names and bare in self.glyph_names:
            return bare
        return glyph_name

def parse_anchor_body(anchor_name: str, walker=None, glyph_names: Optional[AbstractSet[str]]=None) -> AnchorBodyParse:
    """Parse a contextual anchor name into structured body elements (§6.7).

    ``glyph_names`` is the font's **drawn** glyph set; when supplied, a decoded
    ``.f`` form the font never drew falls back to its bare base (see
    ``_BodyParseEngine._suppress_absent_final``).
    """
    return _BodyParseEngine(walker=walker, glyph_names=glyph_names).parse_anchor_body(anchor_name)

def parse_anchor_branches(anchor_name: str, walker=None, glyph_names: Optional[AbstractSet[str]]=None) -> Tuple[AnchorBodyParse, ...]:
    """Parse each whole-chain alternative without hiding invalid or empty branches."""
    return tuple((parse_anchor_body(name, walker=walker, glyph_names=glyph_names) for name in split_whole_chain_or(anchor_name)))

def refs_from_body_parse(parsed: AnchorBodyParse, walker=None, glyph_names: Optional[AbstractSet[str]]=None) -> List[AnchorRef]:
    """Map ``AnchorBodyParse`` to decode refs (CLI / parity adapter).

    ``_refs_from_element`` re-decodes inline-OR members and their followers
    from scratch (rather than reusing ``parsed``'s already-collapsed
    ``following_glyphs``), so the engine built here needs the same ``.f``/
    ``.m``/``.i`` drawn-set fallbacks the original parse used — otherwise an
    inline-member follower like ``bottomAR.Km-H2:Lm-H2``'s ``arHeh2`` stays an
    unrepaired ``arHeh2.m`` phantom even though ``parsed`` itself resolved it
    correctly. Callers that pass a font's drawn glyph set to
    ``parse_anchor_body`` must pass the same set here (see
    ``AnchorContextDecoder.decode``).
    """
    engine = _BodyParseEngine(walker=walker, glyph_names=glyph_names)
    engine.script = script_tag_for_base(parsed.base)
    return engine.refs_from_parse(parsed)

def semantic_chains(anchor_name: str, parsed: AnchorBodyParse) -> Tuple[Tuple[ResolvedElement, ...], Tuple[ResolvedElement, ...]]:
    """Return ``(before_chain, after_chain)`` using naming-spec §11.3.7 direction.

    ``parse_anchor_body`` splits on the literal ``*``; when no ``*`` is present
    it puts the entire body into ``before_star``. But §11.3.7 says a name
    without ``*`` is an **after-context** anchor (``bottomAR.Abf`` = ``* [Abf]``).
    """
    suffix = anchor_name.split('.', 1)[1] if '.' in anchor_name else ''
    if '*' not in suffix:
        return ((), parsed.before_star)
    return (parsed.before_star, parsed.after_star)
HIGH_CONFIDENCE_DELTA = 20.0
LOW_CONFIDENCE_DELTA = 30.0
MIN_CLUSTER_MEMBER_COUNT = 2
MAX_OR_BRANCHES = 64
RESOLUTION_CACHE_MAX_ENTRIES = 10000
OUTSIDE_SHAPE_MEMO_MAX_ENTRIES = 200000
_HYPHEN_SUFFIX_RE = re.compile('(-[A-Za-z][A-Za-z0-9]*)$')
_resolution_cache: 'OrderedDict[Tuple[Any, ...], Tuple[Any, ResolvedCompactAnchor]]' = OrderedDict()
_font_resolution_memo: Any = None
_outside_shape_memos: 'weakref.WeakKeyDictionary[Any, OrderedDict]' = weakref.WeakKeyDictionary()
_FONT_RESOLUTION_CACHE_KEY = 'compact_anchor_resolutions'
_FONT_RESOLUTION_WALKER_KEY = 'compact_anchor_walker'

@dataclass(frozen=True)
class ResolutionDiagnostic:
    """Diagnostic message attached to an anchor or branch resolution."""
    code: str
    severity: str
    element: str
    message: str

@dataclass(frozen=True)
class ResolvedSlot:
    """One resolved writer slot with its source, glyphs, and mark policy."""
    kind: str
    side: str
    source_text: str
    glyphs: Tuple[str, ...] = ()
    named_class: Optional[str] = None
    mark_filter: Optional[MarkProvenance] = None
    intrinsic_riders: Tuple[str, ...] = ()

@dataclass(frozen=True)
class ResolvedBranch:
    """Shaped chains, writer slots, preview followers, and diagnostics for one OR branch."""
    before_chain: Tuple[str, ...]
    after_chain: Tuple[str, ...]
    branch_label: str
    host_glyph: str = ''
    writer_slots: Tuple[ResolvedSlot, ...] = ()
    preview_followers: Tuple[str, ...] = ()
    diagnostics: Tuple[ResolutionDiagnostic, ...] = ()
    positions: Tuple[str, ...] = ()
    shaped_host_glyph: str = ''

@dataclass(frozen=True)
class OverrideDisagreement:
    """Record where an authored glyph disagrees with GSUB shaping output."""
    segment_index: int
    position_in_chain: int
    designer_wrote: str
    gsub_would_produce: str
    severity: str = 'warn'
    note: str = ''

@dataclass(frozen=True)
class ResolvedCompactAnchor:
    """Complete resolution output for one contextual anchor on one host glyph.

    ``alternatives`` always contains every branch, including a single branch.
    For multi-branch anchors, ``before_chain`` and ``after_chain`` are empty;
    read ``alternatives`` instead. ``is_lossless_compression`` is True only for
    complete ``phase_1`` resolution without overrides or errors.
    """
    host_glyph: str
    anchor_name: str
    base: str
    compact_body: str
    before_chain: Tuple[str, ...]
    after_chain: Tuple[str, ...]
    alternatives: Tuple[ResolvedBranch, ...]
    phase: str
    walker_warnings: Tuple[str, ...]
    applied_rules: Tuple[Any, ...]
    override_disagreements: Tuple[OverrideDisagreement, ...]
    explicit_form: str
    is_lossless_compression: bool
    resolution_error: Optional[str] = None
    diagnostics: Tuple[ResolutionDiagnostic, ...] = ()

    @property
    def is_branched(self) -> bool:
        return len(self.alternatives) > 1

@dataclass(frozen=True)
class RoundTripResult:
    """Equivalence check comparing an original anchor against its shortest compact form."""
    original_anchor_name: str
    host_glyph: str
    proposed_compact_body: str
    original_chain: Tuple[str, ...]
    compact_chain: Tuple[str, ...]
    chains_match: bool
    is_lossless: bool
    notes: Tuple[str, ...]
    original_branches: Tuple[ResolvedBranch, ...] = ()
    compact_branches: Tuple[ResolvedBranch, ...] = ()
    proposed_anchor_name: str = ''

@dataclass(frozen=True)
class Edit:
    """Single qualifier removal applied during compact-name search."""
    kind: str
    removed: str
    name: str

@dataclass(frozen=True)
class MemberAnchor:
    """One member anchor inside a compactable cluster candidate."""
    anchor_name: str
    host_glyph: str
    x: float
    y: float
    is_lossless_for_member: bool

@dataclass(frozen=True)
class CompactClusterCandidate:
    """Review-only candidate grouping same-host anchors under one compact name."""
    compact_form: str
    base: str
    compact_body: str
    members: Tuple[MemberAnchor, ...]
    member_count: int
    all_lossless: bool
    coord_spread_x: float
    coord_spread_y: float
    confidence: str
    concessions: Tuple[str, ...] = ()

def _fea_hash(walker: Any) -> str:
    return str(getattr(walker, 'fea_hash', '') or getattr(walker, '_fea_hash', '') or 'unknown')

def _cache_get(cache: 'OrderedDict[Tuple[Any, ...], Tuple[Any, ResolvedCompactAnchor]]', key: Tuple[Any, ...], walker: Any) -> Optional[ResolvedCompactAnchor]:
    held = cache.get(key)
    if held is None or held[0]() is not walker:
        return None
    return held[1]

def _cache_put(cache: 'OrderedDict[Tuple[Any, ...], Tuple[Any, ResolvedCompactAnchor]]', key: Tuple[Any, ...], walker: Any, value: ResolvedCompactAnchor) -> None:
    if value.resolution_error:
        return
    try:
        walker_ref = weakref.ref(walker)
    except TypeError:
        return
    cache[key] = (walker_ref, value)
    cache.move_to_end(key)
    while len(cache) > RESOLUTION_CACHE_MAX_ENTRIES:
        cache.popitem(last=False)

def _font_cache(font: Any, walker: Any) -> Optional[OrderedDict]:
    """Return this font's resolution answers, or disable caching if unstorable."""
    global _font_resolution_memo
    if _font_resolution_memo is None:
        try:
            from ..io.font_cache import FontScopedMemo
        except ImportError:
            return None
        _font_resolution_memo = FontScopedMemo(attr='_ra_compact_anchor_resolution_memo')
    try:
        walker_ref = weakref.ref(walker)
    except TypeError:
        return None
    memo = _font_resolution_memo.memo(font, extra=(_fea_hash(walker),))
    if memo is None:
        return None
    held_walker = memo.get(_FONT_RESOLUTION_WALKER_KEY)
    if held_walker is None or held_walker() is not walker:
        memo.clear()
        memo[_FONT_RESOLUTION_WALKER_KEY] = walker_ref
    cache = memo.get(_FONT_RESOLUTION_CACHE_KEY)
    if not isinstance(cache, OrderedDict):
        cache = OrderedDict()
        memo[_FONT_RESOLUTION_CACHE_KEY] = cache
    return cache

def invalidate_resolution_cache() -> None:
    """Clear the legacy walker-only cache; font-scoped answers self-invalidate."""
    _resolution_cache.clear()

def _split_anchor_name(anchor_name: str) -> Tuple[str, str]:
    base, body = anchor_name.split('.', 1)
    return (base, body)

def _anchor_name_from_parts(base: str, body: str) -> str:
    return f'{base}.{body}'

def _element_seed_glyphs(elem: ResolvedElement, *, with_following: bool=True) -> List[str]:
    if elem.mark.scope == 'mark_element':
        return []
    out: List[str] = []
    if elem.host_glyph:
        out.append(elem.host_glyph)
    if with_following:
        out.extend(elem.following_glyphs)
    return out

def element_holds_a_seed_slot(elem: ResolvedElement) -> bool:
    """True when the element occupies a glyph slot of its own in the seed."""
    return elem.mark.scope != 'mark_element' and bool(elem.host_glyph or elem.named_class)

def chain_seed_glyphs(chain: Sequence[ResolvedElement], *, materialize_tail: bool) -> List[str]:
    """Seed glyphs for one chain half, one slot per element.

    A follower-class suffix is a joining commitment, and the glyph that keeps it is
    the *next* element — not a second slot. ``bottomAR.B0m-SsvTti-Ef`` names two
    context slots, not three: ``-Ss`` on ``arBeh0.m-Ss`` is kept by ``arTah.i-Ef``,
    which is a member of that form's own lookahead class (``features.fea``'s
    ``sub @PRE_ALL' [arSad arTah arZah arTahReh @SAD_M @TAH_M] by @TO_SAD_TAH_POST``,
    quoted at ``NAMING_IMPLEMENTATION.md:1345``). Materializing it anyway inserted a
    representative member of the class between the two, and the seed then read
    Beh-Beh-Sad-Tah-YehBarree for a body that means Beh-Beh-Tah-YehBarree.

    Only the element at the very end of the seed has nothing after it to keep its
    commitment, so only that one contributes ``following_glyphs``. The before half
    never does: its last slot is kept by the host glyph.
    """
    elems = list(chain)
    tail = -1
    if materialize_tail:
        for i in range(len(elems) - 1, -1, -1):
            if element_holds_a_seed_slot(elems[i]):
                tail = i
                break
    out: List[str] = []
    for i, elem in enumerate(elems):
        out.extend(_element_seed_glyphs(elem, with_following=i == tail))
    return out

def _build_seed_sequence(anchor_name: str, parsed: AnchorBodyParse, host_glyph: str, *, class_choices=()) -> _SeedSequence:
    from .letter_codes import ligature_components
    before_chain, after_chain = semantic_chains(anchor_name, parsed)
    profile = script_profile_for_base(parsed.base)
    script = profile.tag
    glyphs: List[str] = []
    slots: List[_SeedSlot] = []
    class_index = 0

    def append(glyph, element, side, role, position, code=''):
        components = ligature_components(code) if profile.allows_ligature_splitting else None
        roots = [build_glyph_name(part, profile.default_seed_position, None, script=script) for part in components] if components else [glyph]
        inputs = _input_seed_glyphs(roots)
        indices = frozenset(range(len(glyphs), len(glyphs) + len(inputs)))
        glyphs.extend(inputs)
        slots.append(_SeedSlot(element, side, role, position, indices))
        return indices

    def append_chain(chain, side):
        nonlocal class_index
        tail = next((i for i in range(len(chain) - 1, -1, -1) if element_holds_a_seed_slot(chain[i])), -1)
        for i, element in enumerate(chain):
            if element.named_class:
                if class_index >= len(class_choices):
                    raise ValueError(f'unexpanded named class {element.named_class!r}')
                append(class_choices[class_index], element, side, 'named_class', '')
                class_index += 1
                continue
            if not element.host_glyph:
                if element.host_letter_code:
                    raise ValueError(f'no registered glyph for code {element.host_letter_code!r}')
                continue
            append(build_glyph_name(element.host_letter_code, profile.default_seed_position, None, script=script), element, side, 'letter', element.host_position.marker if element.host_position.kind == 'written' else '', element.host_letter_code)
            if side == 'after' and i == tail:
                token = element.host_suffix.letter_code
                if token:
                    follower_parse = parse_anchor_body(f'{parsed.base}.{token}')
                    if follower_parse.parse_error or len(follower_parse.before_star) != 1:
                        raise ValueError(f'unparseable preview follower {token!r}')
                    follower = follower_parse.before_star[0]
                    append(build_glyph_name(follower.host_letter_code, profile.default_seed_position, None, script=script), element, side, 'preview', follower.host_position.marker if follower.host_position.kind == 'written' else '', follower.host_letter_code)
    append_chain(before_chain, 'before')
    host_indices = append(host_glyph, None, 'host', 'host', '')
    append_chain(after_chain, 'after')
    return _SeedSequence(glyphs, host_indices, tuple(slots))

@dataclass(frozen=True)
class _SeedSlot:
    element: Optional[ResolvedElement]
    side: str
    role: str
    position: str
    input_indices: frozenset[int]

class _SeedSequence(list):

    def __init__(self, glyphs, host_input_indices, slots=()):
        super().__init__(glyphs)
        self.host_input_indices = host_input_indices
        self.slots = slots

class _ShapedChain(tuple):

    def __new__(cls, glyphs, host_index):
        result = super().__new__(cls, glyphs)
        result.host_index = host_index
        result.branches = ()
        result.diagnostics = ()
        return result

@lru_cache(maxsize=1)
def _seed_context():
    from .letter_codes import ANCHOR_LETTER_TO_CODE, LETTER_CODE_TO_CP
    atoms = {}
    ligatures = []
    for code in ANCHOR_LETTER_TO_CODE.values():
        glyph = build_glyph_name(code, 'l', None)
        if glyph is None:
            continue
        if code in LETTER_CODE_TO_CP:
            atoms[glyph] = code
        else:
            ligatures.append(glyph)
    inputs = {glyph: (glyph,) for glyph in atoms}
    for glyph in ligatures:
        candidates = [(first, second) for first in atoms if first.startswith('ar') for second in atoms if second.startswith('ar') if first + second[2:] == glyph]
        if len(candidates) == 1:
            inputs[glyph] = candidates[0]
        elif candidates:
            raise ValueError(f"ambiguous ligature input for '{glyph}'")
    return (inputs, atoms)

def _input_seed_glyphs(glyphs: Sequence[str]) -> List[str]:
    if all((glyph in HEBREW_LETTER_TO_CODE for glyph in glyphs)):
        return list(glyphs)
    inputs, _codes = _seed_context()
    expanded = []
    for glyph in glyphs:
        if glyph in HEBREW_LETTER_TO_CODE:
            expanded.append(glyph)
            continue
        components = inputs.get(_glyph_base_identity(glyph))
        if components is None:
            candidates = [(first, second) for first in _codes if first.startswith('ar') for second in _codes if second.startswith('ar') if first + second[2:] == _glyph_base_identity(glyph)]
            if len(candidates) != 1:
                raise ValueError(f"no unique registered input sequence for '{glyph}': {candidates!r}")
            components = candidates[0]
        expanded.extend(components)
    return expanded

def _seed_joining_types(seeds: Sequence[str]) -> Tuple[str, ...]:
    if all((seed in HEBREW_LETTER_TO_CODE for seed in seeds)):
        return ('U',) * len(seeds)
    from .letter_codes import default_joining_type_map_available, joining_type_for_letter_code
    if not default_joining_type_map_available():
        raise ValueError('Unicode joining data is unavailable')
    _inputs, codes = _seed_context()
    return tuple(('U' if seed in HEBREW_LETTER_TO_CODE else joining_type_for_letter_code(codes[seed]) for seed in seeds))

def _slot_position(joining_types, indices):
    from .letter_codes import would_join_cursive
    first, last = (min(indices), max(indices))
    incoming = first > 0 and would_join_cursive(joining_types[first - 1], joining_types[first])
    outgoing = last + 1 < len(joining_types) and would_join_cursive(joining_types[last], joining_types[last + 1])
    return ('m' if incoming else 'i') if outgoing else 'f' if incoming else 'l'

def _position_matches_shaped_slot(slot, position, shaped, walker, glyph_set):
    if not slot.position or position == slot.position:
        return True
    element = slot.element
    if slot.role == 'preview':
        parsed = parse_anchor_body('bottomAR.' + element.host_suffix.letter_code)
        if parsed.parse_error or not parsed.before_star:
            return False
        element = parsed.before_star[0]
    sibling = position
    written = build_glyph_name(element.host_letter_code, slot.position, None)
    other = build_glyph_name(element.host_letter_code, sibling, None)
    if glyph_set is not None and (written in glyph_set) != (other in glyph_set):
        return True
    is_mark = getattr(walker, '_is_mark_glyph', lambda _glyph: False)
    glyphs = [glyph for glyph, provenance in zip(shaped.output_sequence, shaped.output_provenance) if slot.input_indices & provenance and (not is_mark(glyph))]
    if len(glyphs) != 1:
        return False
    expected = _written_glyph(element, glyphs[0], glyph_set=glyph_set)
    if element.host_suffix.kind == 'written' or element.variant_index:
        return glyphs[0] == expected
    return glyphs[0].split('-', 1)[0] == expected

def _position_contexts(seeds, outside_contexts=None, glyph_set=None, *, widen=False):
    if all((seed in HEBREW_LETTER_TO_CODE for seed in seeds)):
        return [(seeds, _seed_joining_types(seeds))]
    atoms = sorted(_seed_context()[1])
    witness = next((glyph for glyph in atoms if _seed_joining_types((glyph,)) == ('D',)), None)
    if witness is None:
        raise ValueError('the registry has no dual-joining outside neighbour')
    allowed = []
    for slot in seeds.slots:
        positions = {slot.position}
        if slot.position and slot.element is not None:
            sibling = {'i': 'm', 'm': 'i', 'l': 'f', 'f': 'l'}[slot.position]
            if widen:
                positions.add(sibling)
            elif glyph_set is not None:
                written = build_glyph_name(slot.element.host_letter_code, slot.position, None)
                other = build_glyph_name(slot.element.host_letter_code, sibling, None)
                if (written in glyph_set) != (other in glyph_set):
                    positions.add(sibling)
        allowed.append(positions)
    contexts = []
    pairs = outside_contexts if outside_contexts is not None else itertools.product(('', witness), repeat=2)
    for left, right in pairs:
        offset = int(bool(left))
        shifted = tuple((replace(slot, input_indices=frozenset((i + offset for i in slot.input_indices))) for slot in seeds.slots))
        candidate = _SeedSequence(([left] if left else []) + list(seeds) + ([right] if right else []), frozenset((i + offset for i in seeds.host_input_indices)), shifted)
        joining_types = _seed_joining_types(candidate)
        if all((not slot.position or _slot_position(joining_types, slot.input_indices) in positions for slot, positions in zip(shifted, allowed))):
            contexts.append((candidate, joining_types))
    return contexts

@lru_cache(maxsize=1)
def _outside_contexts():
    """Vary each boundary against absent and dual-joining opposite witnesses."""
    from .letter_codes import UNDRAWN_LETTER_CODES
    atoms = sorted((glyph for glyph, code in _seed_context()[1].items() if code not in UNDRAWN_LETTER_CODES))
    witness = next((glyph for glyph in atoms if _seed_joining_types((glyph,)) == ('D',)))
    return tuple(dict.fromkeys([(left, right) for left in ['', *atoms] for right in ('', witness)] + [(left, right) for left in ('', witness) for right in ['', *atoms]]))

def _code_diagnostics(parsed):
    from .letter_codes import POSITION_MARKERS, UNDRAWN_LETTER_CODES, ligature_components
    diagnostics = []
    for element in (*parsed.before_star, *parsed.after_star):
        for token in (element.host_letter_code, element.host_suffix.letter_code):
            code = token
            if code[-1:] in POSITION_MARKERS:
                code = code[:-1]
            components = ligature_components(code) or (code,)
            if any((part in UNDRAWN_LETTER_CODES for part in components)):
                diagnostics.append(ResolutionDiagnostic('undrawn_code', 'error', element.original_text, f'Code {code!r} names an undrawn letter.'))
    return tuple(diagnostics)

def _inline_or_diagnostics(parsed, walker):
    diagnostics = []
    for element in (*parsed.before_star, *parsed.after_star):
        seen = {}
        for member in element.inline_members:
            member_parse = parse_anchor_body(f'{parsed.base}.{member}', walker=walker)
            if member_parse.parse_error or not member_parse.before_star:
                continue
            glyph = member_parse.before_star[0].host_glyph
            if not glyph:
                continue
            if glyph in seen:
                diagnostics.append(ResolutionDiagnostic('duplicate_or_glyph', 'error', element.original_text, f'OR members {seen[glyph]!r} and {member!r} name the same glyph {glyph!r}.'))
            seen[glyph] = member
    return tuple(diagnostics)

def _named_class_members(element, walker):
    from ..io.named_class_map import fea_class_key_for_token
    fea_classes = getattr(getattr(getattr(walker, 'index', None), 'fea', None), 'classes_expanded', None)
    key = fea_class_key_for_token(element.named_class, fea_classes=fea_classes)
    if key is None:
        raise ValueError(f'unknown named class {element.named_class!r}')
    if not hasattr(walker, 'index'):
        raise ValueError(f'no FEA index for named class {element.named_class!r}')
    members = tuple(sorted(walker.index.fea.classes_expanded.get(key, ())))
    if not members:
        raise ValueError(f'empty or undefined named class {element.named_class!r}')
    return members

def _is_direct_fea_class_chain(parsed: AnchorBodyParse) -> bool:
    """True when every non-mark slot is a direct FEA ``~CLASS`` not in ``NAMED_CLASS_MAP``."""
    from ..io.named_class_map import NAMED_CLASS_MAP, normalize_named_class_token
    elements = (*parsed.before_star, *parsed.after_star)
    has_direct_class = False
    for element in elements:
        if element.named_class:
            if normalize_named_class_token(element.named_class) in NAMED_CLASS_MAP:
                return False
            has_direct_class = True
        elif element.host_glyph or element.host_letter_code:
            return False
    return has_direct_class

def _resolve_direct_fea_class_chain(anchor_name: str, parsed: AnchorBodyParse, host_glyph: str, walker: Any, diagnostics: Sequence[ResolutionDiagnostic]) -> Tuple[_ShapedChain, str, Tuple[str, ...], Tuple[Any, ...], Tuple[OverrideDisagreement, ...]]:
    """Resolve a chain whose non-mark slots are all direct FEA ``~CLASS`` tokens."""
    before, after = semantic_chains(anchor_name, parsed)
    slots: List[ResolvedSlot] = []
    for side, elements in (('before', before), ('after', after)):
        for element in elements:
            if element.named_class:
                try:
                    members = _named_class_members(element, walker)
                except ValueError:
                    members = ()
                if not members:
                    msg = f"compact_resolver: undefined or empty FEA class '{element.named_class}'"
                    empty = _ShapedChain((), 0)
                    empty.diagnostics = tuple(diagnostics) + (ResolutionDiagnostic('undefined_class', 'error', anchor_name, msg),)
                    return (empty, 'phase_1', (msg,), (), ())
                slots.append(ResolvedSlot('named_class', side, element.original_text, glyphs=members, named_class=element.named_class))
            mark = element.mark
            if mark.indicator:
                token = _mark_token(mark)
                slots.append(ResolvedSlot('mark_set', side, element.original_text, mark_filter=mark, glyphs=tuple((ref.name for ref in _BodyParseEngine()._mark_refs(token)))))
    before_glyphs = tuple((slot.glyphs[0] for slot in slots if slot.side == 'before' and slot.glyphs))
    after_glyphs = tuple((slot.glyphs[0] for slot in slots if slot.side == 'after' and slot.glyphs))
    sequence = (*before_glyphs, host_glyph, *after_glyphs)
    branch = ResolvedBranch(before_glyphs, after_glyphs, anchor_name.split('.', 1)[1], host_glyph, tuple(slots), (), tuple(diagnostics), (), host_glyph)
    full = _ShapedChain(sequence, len(before_glyphs))
    full.branches = (branch,)
    full.diagnostics = tuple(diagnostics)
    return (full, 'phase_1', (), (), ())

def _named_class_choices(parsed, walker):
    before, after = semantic_chains(parsed.anchor_name, parsed)
    choices = []
    for element in (*before, *after):
        if not element.named_class:
            continue
        roots = {}
        for member in _named_class_members(element, walker):
            roots.setdefault(tuple(_input_seed_glyphs((member,))), member)
        choices.append(tuple(roots.values()))
    count = 1
    for choice in choices:
        count *= len(choice)
    if count > MAX_OR_BRANCHES:
        raise ValueError(f'named-class expansion exceeds {MAX_OR_BRANCHES} branches')
    return tuple(itertools.product(*choices)) if choices else ()

def _merge_shaped_branches(results, *, require_all=False):
    successful = [result[0] for result in results if result[0]]
    accepted = [result for result in results if result[0]] if successful else results
    if require_all:
        accepted = results
        if len(successful) != len(results):
            successful = []
    diagnostics = tuple(dict.fromkeys((diagnostic for chain, *_rest in accepted if isinstance(chain, _ShapedChain) for diagnostic in chain.diagnostics)))
    full = _ShapedChain(successful[0], successful[0].host_index) if successful else _ShapedChain((), 0)
    full.branches = tuple(dict.fromkeys((branch for chain in successful for branch in chain.branches)))
    full.diagnostics = diagnostics
    return (full, 'phase_2' if any((result[1] == 'phase_2' for result in accepted)) else 'phase_1', tuple(dict.fromkeys((warning for result in accepted for warning in result[2]))), tuple((rule for result in accepted for rule in result[3])), tuple(dict.fromkeys((disagreement for result in accepted for disagreement in result[4]))))

def drawing_identity(font, glyph_name):
    """Return decomposed outline and width identity, independent of contour start points."""
    from fontTools.pens.recordingPen import DecomposingRecordingPointPen
    glyph = font[glyph_name]
    pen = DecomposingRecordingPointPen(font)
    glyph.drawPoints(pen)
    contours = []
    points = []
    for operation, args, kwargs in pen.value:
        if operation == 'beginPath':
            points = []
        elif operation == 'addPoint':
            points.append((args[0], args[1]))
        elif operation == 'endPath':
            if points and points[0][1] == 'move':
                contours.append(tuple(points))
            elif points:
                rotations = [tuple(points[i:] + points[:i]) for i in range(len(points))]
                contours.append(min(rotations, key=repr))
    return (glyph.width, tuple(sorted(contours, key=repr)))

def _mark_token(mark):
    tail = mark.literals[0] if mark.literals else ':'.join(mark.codes)
    return mark.indicator + ('-' if mark.narrowed else tail)

def _written_glyph(element, shaped_glyph: str, *, glyph_set=None) -> str:
    """Return the glyph a written ``-X`` names in one shaped context.

    A token with no written position takes the position of the glyph that
    GSUB shapes in its slot (R1), so ``B0-Ef`` before a joining letter names
    ``arBeh0.m-Ef``.
    If the literal glyph is absent, GSUB can supply an omitted following-letter
    position. The letter code must match, and the completed glyph must be drawn.
    Without a written ``-X``, a tooth or clone index retains the GSUB-derived contextual suffix.
    """
    from .letter_codes import host_position
    variant = element.host_suffix.letter_code if element.host_suffix.kind == 'written' else None
    written = element.host_glyph
    if element.host_position.kind != 'written' and shaped_glyph:
        name = build_glyph_name(element.host_letter_code, host_position(shaped_glyph), variant)
        if name:
            written = f'{name}-{element.variant_index}' if element.variant_index else name
    if not variant and element.variant_index and shaped_glyph and (glyph_set is None or written not in glyph_set):
        stem, _, index = shaped_glyph.rpartition('-')
        if index not in VARIANT_INDEXES:
            stem = shaped_glyph
        candidate = f'{stem}-{element.variant_index}'
        if candidate.split('-', 1)[0] == written.split('-', 1)[0] and (glyph_set is None or candidate in glyph_set):
            return candidate
    if glyph_set is None or written in glyph_set or (not variant) or (not shaped_glyph):
        return written
    shaped_base, separator, shaped_variant = shaped_glyph.partition('-')
    engine = _BodyParseEngine()
    code, position, nested, index = engine._extract_components(variant)
    full_code, full_position, full_nested, full_index = engine._extract_components(shaped_variant)
    position_base = written.split('-', 1)[0]
    if separator and shaped_base == position_base and is_valid_letter_code(code) and (position is None) and (nested is None) and (index is None) and (full_code == code) and (full_position is not None) and (full_nested is None) and (full_index is None):
        candidate = f'{position_base}-{shaped_variant}'
        if element.variant_index:
            candidate += f'-{element.variant_index}'
        if candidate in glyph_set:
            return candidate
    return written

def _writer_slots(anchor_name, parsed, seeds, shaped, walker, *, glyph_set=None):
    is_mark = getattr(walker, '_is_mark_glyph', lambda _glyph: False)
    engine = _BodyParseEngine()
    engine.script = script_tag_for_base(parsed.base)
    slots = []
    before, after = semantic_chains(anchor_name, parsed)
    for side, elements in (('before', before), ('after', after)):
        for element in elements:
            if element.named_class:
                slots.append(ResolvedSlot('named_class', side, element.original_text, glyphs=_named_class_members(element, walker), named_class=element.named_class))
            elif element.host_glyph:
                source = next((slot for slot in seeds.slots if slot.element is element and slot.role == 'letter'))
                realized = [index for index, (glyph, provenance) in enumerate(zip(shaped.output_sequence, shaped.output_provenance)) if source.input_indices & provenance and (not is_mark(glyph))]
                glyphs = tuple((shaped.output_sequence[index] for index in realized))
                riders = []
                if len(realized) == 1 and shaped.output_provenance[realized[0]] <= source.input_indices:
                    index = realized[0]
                    provenance = shaped.output_provenance[index]
                    follower = index + 1
                    while follower < len(shaped.output_sequence) and follower < len(shaped.output_provenance) and (shaped.output_provenance[follower] == provenance) and is_mark(shaped.output_sequence[follower]):
                        riders.append(shaped.output_sequence[follower])
                        follower += 1
                if element.host_suffix.kind == 'written' or element.variant_index:
                    glyphs = (_written_glyph(element, glyphs[0] if glyphs else '', glyph_set=glyph_set),)
                slots.append(ResolvedSlot('letter', side, element.original_text, glyphs, intrinsic_riders=tuple(riders)))
            mark = element.mark
            if mark.indicator:
                token = _mark_token(mark)
                slots.append(ResolvedSlot('mark_set', side, element.original_text, mark_filter=mark, glyphs=tuple((ref.name for ref in engine._mark_refs(token)))))
    return tuple(slots)

def _branch_signature(branch):
    return (branch.host_glyph, tuple(((slot.kind, slot.side, slot.glyphs, slot.named_class, slot.mark_filter, slot.intrinsic_riders) for slot in branch.writer_slots)))

def _or_branch_choices(parsed: AnchorBodyParse) -> List[List[str]]:
    """Return complete tokens for each inline-OR member."""
    segments = list(parsed.before_star) + list(parsed.after_star)
    choices: List[List[str]] = []
    for elem in segments:
        if elem.inline_members:
            mark = _trailing_mark_re(script=script_tag_for_base(parsed.base)).search(elem.original_text)
            suffix = mark.group(1) if mark else ''
            choices.append([member + suffix for member in elem.inline_members])
        else:
            choices.append([elem.original_text])
    return choices

def _inline_branch_names(anchor_name: str, parsed: AnchorBodyParse) -> List[str]:
    elements = list(getattr(parsed, 'before_star', ())) + list(getattr(parsed, 'after_star', ()))
    if not any((elem.inline_members for elem in elements)):
        return [anchor_name]
    choices = _or_branch_choices(parsed)
    count = 1
    for choice in choices:
        count *= len(choice)
    if count > MAX_OR_BRANCHES:
        raise ValueError(f'OR Cartesian product exceeds {MAX_OR_BRANCHES} branches')
    base, body = _split_anchor_name(anchor_name)
    split = len(parsed.before_star)
    names = []
    for combo in itertools.product(*choices):
        if '*' in body:
            branch = '+'.join(combo[:split]) + '*' + '+'.join(combo[split:])
        else:
            branch = '+'.join(combo)
        names.append(_anchor_name_from_parts(base, branch))
    return names

def _detect_phase(shaped: Any) -> str:
    from .gsub_resolution_walker import _classify_rule_phase
    for rule in getattr(shaped, 'applied_rules', ()) or ():
        rec = getattr(rule, 'rule', None)
        if rec is not None and _classify_rule_phase(rec) == 'phase_2':
            return 'phase_2'
    return 'phase_1'

def _split_chain_around_host(output_sequence: Sequence[str], host_glyph: str, *, output_provenance: Sequence[Any]=(), host_input_indices: Any=frozenset(), is_mark_glyph: Any=None) -> Tuple[Tuple[str, ...], Tuple[str, ...], Optional[str]]:
    indices = [i for i, provenance in enumerate(output_provenance) if host_input_indices and provenance == host_input_indices and (not (is_mark_glyph and is_mark_glyph(output_sequence[i])))] if len(output_provenance) == len(output_sequence) else []
    if len(indices) != 1:
        return ((), (), f"compact_resolver: host glyph '{host_glyph}' has no unique non-mark output with its input provenance")
    idx = indices[0]
    return (tuple(output_sequence[:idx]), tuple(output_sequence[idx + 1:]), None)

def _shape_outside_context(walker, seeds, joining_types):
    """Memoize outside-context shaping per walker.

    Batch and interactive callers share unchanged seed contexts.
    Font-aware callers replace the walker when its dependencies change.
    """
    key = (tuple(seeds), tuple(joining_types))
    try:
        memo = _outside_shape_memos.setdefault(walker, OrderedDict())
    except TypeError:
        return walker.shape_sequence(seeds, joining_types=joining_types)
    shaped = memo.get(key)
    if shaped is None:
        shaped = walker.shape_sequence(seeds, joining_types=joining_types)
        memo[key] = shaped
        if len(memo) > OUTSIDE_SHAPE_MEMO_MAX_ENTRIES:
            memo.popitem(last=False)
    return shaped

def _collect_shaped_contexts(anchor_name: str, seeds: Any, joining_types: Any, walker: Any, outside_contexts: Any, glyph_set: Any, diagnostics: List[ResolutionDiagnostic]) -> List[Tuple[Any, Any, Any]]:
    contexts = _position_contexts(seeds, outside_contexts, glyph_set) if seeds.slots else [(seeds, joining_types)]
    shaped_contexts: List[Tuple[Any, Any, Any]] = []
    shaped_by_seed: Dict[Tuple[Tuple[str, ...], Tuple[Any, ...]], Any] = {}

    def collect(candidates):
        for candidate, types in candidates:
            key = (tuple(candidate), tuple(types))
            if key not in shaped_by_seed:
                shaped_by_seed[key] = walker.shape_sequence(candidate, joining_types=types) if outside_contexts is None else _shape_outside_context(walker, candidate, types)
            shaped = shaped_by_seed[key]
            if all((_position_matches_shaped_slot(slot, _slot_position(types, slot.input_indices), shaped, walker, glyph_set) for slot in candidate.slots if slot.position)):
                shaped_contexts.append((candidate, types, shaped))

    collect(contexts)
    if not shaped_contexts and seeds.slots:
        collect(_position_contexts(seeds, outside_contexts, glyph_set, widen=True))
    if not shaped_contexts:
        diagnostics.append(ResolutionDiagnostic('contradictory_position', 'error', anchor_name, 'Written positions cannot coexist with the host position and joining context.'))
        key = (tuple(seeds), tuple(joining_types))
        shaped = shaped_by_seed.get(key)
        if shaped is None:
            shaped = walker.shape_sequence(seeds, joining_types=joining_types)
        shaped_contexts = [(seeds, joining_types, shaped)]
    return shaped_contexts

@dataclass
class _EvaluatedContext:
    branch: Optional[ResolvedBranch] = None
    full: Optional['_ShapedChain'] = None
    disagreements: Tuple[OverrideDisagreement, ...] = ()
    pos_mismatch: bool = False
    warnings: Tuple[str, ...] = ()
    unresolved_ligatures: Tuple[ResolutionDiagnostic, ...] = ()
    unmatched_classes: Tuple[ResolutionDiagnostic, ...] = ()

def _evaluate_shaped_context(anchor_name: str, parsed: AnchorBodyParse, host_glyph: str, walker: Any, candidate: Any, types: Any, shaped: Any, glyph_set: Any, diagnostics: Sequence[ResolutionDiagnostic]) -> _EvaluatedContext:
    """Evaluate one shaped candidate into a branch or refusal diagnostics."""
    sequence = tuple(shaped.output_sequence)
    provenance = tuple(getattr(shaped, 'output_provenance', ()))
    if candidate.slots:
        owned = frozenset().union(*(slot.input_indices for slot in candidate.slots))
        retained = [i for i, sources in enumerate(provenance) if sources & owned]
        sequence = tuple((sequence[i] for i in retained))
        provenance = tuple((provenance[i] for i in retained))
    is_mark_opt = getattr(walker, '_is_mark_glyph', None)
    is_mark = is_mark_opt or (lambda _glyph: False)
    before, after, host_error = _split_chain_around_host(sequence, host_glyph, output_provenance=provenance, host_input_indices=candidate.host_input_indices, is_mark_glyph=is_mark_opt)
    if host_error:
        return _EvaluatedContext(warnings=(host_error,))
    merged_slots = any((sum((bool(source.input_indices & sources) for source in candidate.slots if source.role != 'host')) > 1 for sources in provenance))
    if merged_slots:
        diagnostic = ResolutionDiagnostic('unresolved_ligature', 'error', anchor_name, 'GSUB combines distinct context slots. Use one generic ligature token for the combined glyph.')
        return _EvaluatedContext(unresolved_ligatures=(diagnostic,))
    unmatched: List[ResolutionDiagnostic] = []
    for source in candidate.slots:
        if source.role != 'named_class':
            continue
        bases = [glyph for glyph, prov in zip(shaped.output_sequence, shaped.output_provenance) if source.input_indices & prov and (not is_mark(glyph))]
        if len(bases) != 1 or bases[0] not in _named_class_members(source.element, walker):
            unmatched.append(ResolutionDiagnostic('class_context_mismatch', 'error', source.element.named_class, 'The named class has no matching drawn member in this shaped context.'))
    if unmatched:
        return _EvaluatedContext(unmatched_classes=tuple(unmatched))
    full = _ShapedChain(sequence, len(before))
    candidate_disagreements = tuple(_detect_override_disagreements(anchor_name, parsed, shaped.output_sequence, seed_slots=candidate.slots, output_provenance=shaped.output_provenance, is_mark_glyph=is_mark_opt, glyph_set=glyph_set))
    writer_slots = _writer_slots(anchor_name, parsed, candidate, shaped, walker, glyph_set=glyph_set) if candidate.slots else ()
    bad_ligatures: List[ResolutionDiagnostic] = []
    if candidate.slots:
        from .letter_codes import ligature_components
        for source in candidate.slots:
            if source.role != 'letter' or ligature_components(source.element.host_letter_code) is None:
                continue
            bases = [glyph for glyph, prov in zip(shaped.output_sequence, shaped.output_provenance) if source.input_indices & prov and (not is_mark(glyph))]
            if len(bases) != 1:
                diagnostic = ResolutionDiagnostic('unresolved_ligature', 'error', source.element.original_text, 'The ligature code does not shape to a single drawn base glyph.')
                if diagnostic not in bad_ligatures:
                    bad_ligatures.append(diagnostic)
    if bad_ligatures:
        return _EvaluatedContext(unresolved_ligatures=tuple(bad_ligatures))
    followers = tuple((glyph for source in candidate.slots if source.role == 'preview' for glyph, prov in zip(shaped.output_sequence, shaped.output_provenance) if source.input_indices & prov and (not is_mark(glyph))))
    branch = ResolvedBranch(before, after, anchor_name.split('.', 1)[1], host_glyph, writer_slots, followers, tuple(diagnostics), tuple((_slot_position(types, slot.input_indices) for slot in candidate.slots if slot.role == 'letter')), sequence[len(before)])
    pos_mismatch = False
    if candidate.slots:
        from .letter_codes import host_position
        pos_mismatch = host_position(branch.shaped_host_glyph) != host_position(host_glyph)
    return _EvaluatedContext(branch=branch, full=full, disagreements=candidate_disagreements, pos_mismatch=pos_mismatch)

def _collect_outside_context_diagnostics(anchor_name: str, seeds: Any, branches: Sequence[ResolvedBranch], phase: str, glyph_set: Any, diagnostics: List[ResolutionDiagnostic]) -> None:
    groups: Dict[Tuple[int, Any], Set[Any]] = {}
    positions: Dict[int, Set[Any]] = {}
    drawings: Dict[str, Any] = {}
    if glyph_set is None:
        diagnostics.append(ResolutionDiagnostic('drawing_identity_unavailable', 'note', anchor_name, 'Outside-context comparison uses glyph names because no drawn glyph set was supplied.'))
    for branch in branches:
        letters = [slot for slot in branch.writer_slots if slot.kind == 'letter']
        for i, (slot, position) in enumerate(zip(letters, branch.positions)):
            identity = slot.glyphs
            if glyph_set is not None:
                missing = [glyph for glyph in slot.glyphs if glyph not in glyph_set]
                if missing:
                    diagnostics.append(ResolutionDiagnostic('undrawn_glyph', 'error', slot.source_text, f'Resolved glyphs are absent from the drawn repertoire: {missing!r}.'))
                else:
                    for glyph in slot.glyphs:
                        if glyph not in drawings:
                            drawings[glyph] = drawing_identity(glyph_set, glyph)
                    identity = tuple((drawings[glyph] for glyph in slot.glyphs))
            groups.setdefault((i, position), set()).add(identity)
            positions.setdefault(i, set()).add(position)
    letters = [slot for slot in seeds.slots if slot.role == 'letter']
    for i, slot in enumerate(letters):
        element = slot.element
        if element.host_suffix.kind != 'written' and (any((len(glyphs) > 1 for (index, _position), glyphs in groups.items() if index == i)) or phase == 'phase_2'):
            diagnostics.append(ResolutionDiagnostic('missing_required_suffix', 'note', element.original_text, 'Outside context changes the drawing within one position, or requires Phase 2 resolution.'))
        if not slot.position and len(positions.get(i, ())) > 1:
            diagnostics.append(ResolutionDiagnostic('edge_expansion', 'note', element.original_text, 'The bare edge token covers more than one positional form.'))

def _shape_full_chain(anchor_name: str, host_glyph: str, walker: Any, *, parsed: Optional[AnchorBodyParse]=None, outside_contexts=None, glyph_set=None, class_choices=None) -> Tuple[Tuple[str, ...], str, Tuple[str, ...], Tuple[Any, ...], Tuple[OverrideDisagreement, ...]]:
    """Return chain and evidence, reusing the parsed body when supplied."""
    if parsed is None:
        parsed_branches = parse_anchor_branches(anchor_name, walker=walker)
        try:
            branch_count = sum((len(_inline_branch_names(branch.anchor_name, branch)) for branch in parsed_branches))
        except ValueError:
            branch_count = MAX_OR_BRANCHES + 1
        if branch_count > MAX_OR_BRANCHES:
            empty = _ShapedChain((), 0)
            message = f'OR expansion exceeds {MAX_OR_BRANCHES} branches'
            empty.diagnostics = (ResolutionDiagnostic('branch_limit', 'error', anchor_name, message),)
            return (empty, 'phase_1', (message,), (), ())
        if len(parsed_branches) > 1:
            return _merge_shaped_branches([_shape_full_chain(branch.anchor_name, host_glyph, walker, parsed=branch, outside_contexts=outside_contexts, glyph_set=glyph_set) for branch in parsed_branches], require_all=True)
        parsed = parsed_branches[0]
    if parsed.parse_error:
        empty = _ShapedChain((), 0)
        empty.diagnostics = (ResolutionDiagnostic(parsed.parse_error_code or 'unregistered_input', 'error', anchor_name, parsed.parse_error),)
        return (empty, 'phase_1', (parsed.parse_error,), (), ())
    if any((elem.inline_members for elem in list(getattr(parsed, 'before_star', ())) + list(getattr(parsed, 'after_star', ())))):
        try:
            branch_names = _inline_branch_names(anchor_name, parsed)
        except ValueError as error:
            empty = _ShapedChain((), 0)
            empty.diagnostics = (ResolutionDiagnostic('branch_limit', 'error', anchor_name, str(error)),)
            return (empty, 'phase_1', (str(error),), (), ())
        return _merge_shaped_branches([_shape_full_chain(name, host_glyph, walker, outside_contexts=outside_contexts, glyph_set=glyph_set) for name in branch_names], require_all=True)
    diagnostics = list(_code_diagnostics(parsed))
    try:
        if class_choices is None and _is_direct_fea_class_chain(parsed):
            return _resolve_direct_fea_class_chain(anchor_name, parsed, host_glyph, walker, diagnostics)
        if class_choices is None and any((element.named_class for element in (*parsed.before_star, *parsed.after_star))):
            choices = _named_class_choices(parsed, walker)
            return _merge_shaped_branches([_shape_full_chain(anchor_name, host_glyph, walker, parsed=parsed, outside_contexts=outside_contexts, glyph_set=glyph_set, class_choices=choice) for choice in choices])
        seed_options = {'class_choices': class_choices} if class_choices is not None else {}
        seeds = _build_seed_sequence(anchor_name, parsed, host_glyph, **seed_options)
        joining_types = _seed_joining_types(seeds)
    except (ImportError, OSError, ValueError) as error:
        empty = _ShapedChain((), 0)
        empty.diagnostics = tuple(diagnostics) + (ResolutionDiagnostic('unregistered_input', 'error', anchor_name, str(error)),)
        return (empty, 'phase_1', (f'compact_resolver: seed failure — {error}',), (), ())
    shaped_contexts = _collect_shaped_contexts(anchor_name, seeds, joining_types, walker, outside_contexts, glyph_set, diagnostics)
    branches: List[ResolvedBranch] = []
    full_chains: List[_ShapedChain] = []
    rejected: List[Tuple[ResolvedBranch, _ShapedChain]] = []
    unresolved_ligatures: List[ResolutionDiagnostic] = []
    unmatched_classes: List[ResolutionDiagnostic] = []
    warnings: List[str] = []
    rules: List[Any] = []
    disagreements: List[OverrideDisagreement] = []
    phase = 'phase_1'
    for candidate, types, shaped in shaped_contexts:
        candidate_phase = _detect_phase(shaped)
        warnings.extend(getattr(shaped, 'warnings', ()) or ())
        rules.extend(getattr(shaped, 'applied_rules', ()) or ())
        if candidate_phase == 'phase_2':
            phase = 'phase_2'
            warnings.append(f"compact_resolver: anchor '{anchor_name}' requires Phase 2 walker — resolution incomplete")
        evaluated = _evaluate_shaped_context(anchor_name, parsed, host_glyph, walker, candidate, types, shaped, glyph_set, diagnostics)
        warnings.extend(evaluated.warnings)
        for diag in evaluated.unresolved_ligatures:
            if diag not in unresolved_ligatures:
                unresolved_ligatures.append(diag)
        unmatched_classes.extend(evaluated.unmatched_classes)
        if evaluated.branch is None or evaluated.full is None:
            continue
        if evaluated.pos_mismatch:
            rejected.append((evaluated.branch, evaluated.full))
            continue
        disagreements.extend(evaluated.disagreements)
        if evaluated.branch not in branches:
            branches.append(evaluated.branch)
            full_chains.append(evaluated.full)
    if not branches and rejected:
        diagnostics.append(ResolutionDiagnostic('contradictory_position', 'error', anchor_name, "No shaped context preserves the host's drawn positional form."))
        branches, full_chains = map(list, zip(*rejected))
        branches = [replace(branch, diagnostics=tuple(diagnostics)) for branch in branches]
    if outside_contexts is not None and seeds.slots:
        _collect_outside_context_diagnostics(anchor_name, seeds, branches, phase, glyph_set, diagnostics)
    before_elements, after_elements = semantic_chains(anchor_name, parsed)
    elements = (*before_elements, *after_elements)
    diagnostics.extend((ResolutionDiagnostic('designer_override', 'note', elements[item.segment_index].original_text, f'Written glyph {item.designer_wrote!r} overrides GSUB output {item.gsub_would_produce!r}.') for item in disagreements))
    diagnostics = list(dict.fromkeys(diagnostics))
    branches = [replace(branch, diagnostics=tuple(diagnostics)) for branch in branches]
    warnings.extend((diagnostic.message for diagnostic in diagnostics))
    if not full_chains:
        empty = _ShapedChain((), 0)
        refused = tuple(dict.fromkeys(unresolved_ligatures + unmatched_classes))
        empty.diagnostics = tuple(diagnostics) + refused
        warnings.extend((diagnostic.message for diagnostic in refused))
        return (empty, phase, tuple(warnings), tuple(rules), tuple(disagreements))
    full = full_chains[0]
    full.branches = tuple(branches)
    full.diagnostics = tuple(diagnostics)
    return (full, phase, tuple(dict.fromkeys(warnings)), tuple(rules), tuple(dict.fromkeys(disagreements)))

def _glyph_base_identity(glyph_name: str) -> str:
    """Base letter identity of a production glyph name (the part before ``.``).

    ``arBeh0.m-A`` → ``arBeh0``. Used to match a written host element to its
    GSUB-inferred form by *exact* base identity — GSUB may rewrite the
    positional suffix but keeps the base letter — without conflating
    dotted/dotless families (``arBeh`` vs ``arBeh0``) the way a fixed-width
    string prefix would.
    """
    return glyph_name.split('.', 1)[0]

def _inferred_host_for_element(elem: ResolvedElement, output_sequence: Sequence[str]) -> str:
    """First shaped-output glyph sharing this element's base identity.

    Defaults to the element's own written ``host_glyph`` when nothing in the
    output matches (i.e. GSUB left it unchanged / it is absent).
    """
    want = _glyph_base_identity(elem.host_glyph)
    for g in output_sequence:
        if _glyph_base_identity(g) == want:
            return g
    return elem.host_glyph

def _detect_override_disagreements(anchor_name: str, parsed: AnchorBodyParse, output_sequence: Sequence[str], *, seed_slots=(), output_provenance=(), is_mark_glyph=None, glyph_set=None) -> Tuple[OverrideDisagreement, ...]:
    out: List[OverrideDisagreement] = []
    seg_idx = 0
    before_chain, after_chain = semantic_chains(anchor_name, parsed)
    for elem in list(before_chain) + list(after_chain):
        if (elem.host_suffix.kind == 'written' or elem.variant_index) and elem.host_glyph:
            if seed_slots:
                source = next((slot for slot in seed_slots if slot.element is elem and slot.role == 'letter'))
                inferred_glyphs = [glyph for glyph, provenance in zip(output_sequence, output_provenance) if source.input_indices & provenance and (not (is_mark_glyph is not None and is_mark_glyph(glyph)))]
                inferred = ' '.join(inferred_glyphs)
                written = _written_glyph(elem, inferred_glyphs[0] if inferred_glyphs else '', glyph_set=glyph_set)
            else:
                inferred = _inferred_host_for_element(elem, output_sequence)
                written = elem.host_glyph
            if inferred != written:
                out.append(OverrideDisagreement(segment_index=seg_idx, position_in_chain=0, designer_wrote=written, gsub_would_produce=inferred, note=f'designer override at element {seg_idx} differs from GSUB inference'))
        seg_idx += 1
    return tuple(out)

def _strip_host_calt_suffixes(body: str) -> str:
    branches = split_whole_chain_or(f'bottomAR.{body}')
    if len(branches) > 1:
        return '|'.join((_strip_host_calt_suffixes(_split_anchor_name(name)[1]) for name in branches))
    parts = []
    for segment in body.split('*'):
        elems = []
        for elem in normalize_abutted_plus_aliases(segment).split('+'):
            elem = elem.strip()
            if not elem or elem[0] in '^v' or elem.startswith('~'):
                elems.append(elem)
                continue
            core = elem
            trailing = ''
            m = _TRAILING_MARK_RE.search(elem)
            if m:
                trailing = m.group(1)
                core = elem[:m.start()]
            if ':' in core:
                opts = [_HYPHEN_SUFFIX_RE.sub('', opt.strip()) for opt in core.split(':')]
                elems.append(':'.join(opts) + trailing)
            else:
                elems.append(_HYPHEN_SUFFIX_RE.sub('', core) + trailing)
        parts.append('+'.join(elems))
    return '*'.join(parts)

def _strip_all_hyphen_suffixes(body: str) -> str:
    branches = split_whole_chain_or(f'bottomAR.{body}')
    if len(branches) > 1:
        return '|'.join((_strip_all_hyphen_suffixes(_split_anchor_name(name)[1]) for name in branches))
    parts = []
    for segment in body.split('*'):
        elems = []
        for elem in normalize_abutted_plus_aliases(segment).split('+'):
            elem = elem.strip()
            if not elem or elem[0] in '^v' or elem.startswith('~'):
                elems.append(elem)
                continue
            core = elem
            trailing = ''
            m = _TRAILING_MARK_RE.search(elem)
            if m:
                trailing = m.group(1)
                core = elem[:m.start()]
            if ':' in core:
                opts = []
                for opt in core.split(':'):
                    o = opt.strip()
                    if '-' in o:
                        o = o.split('-', 1)[0]
                    opts.append(o)
                elems.append(':'.join(opts) + trailing)
            else:
                c = core.split('-', 1)[0] if '-' in core else core
                elems.append(c + trailing)
        parts.append('+'.join(elems))
    return '*'.join(parts)

def _split_body_elements(body: str) -> Tuple[str, List[str]]:
    """Return (star_suffix, plus_elements) preserving optional trailing ``*``."""
    star_suffix = ''
    if body.endswith('*'):
        star_suffix = '*'
        body = body[:-1]
    elems = [e.strip() for e in normalize_abutted_plus_aliases(body).split('+') if e.strip()]
    return (star_suffix, elems)

def _tier_c_element(elem: str) -> str:
    return _strip_all_hyphen_suffixes(elem)

def _encoded_following_suffix(token: str, walker: Any=None) -> Optional[str]:
    """Return trailing context suffix (``Ef``, ``Bf``, ``Mf``, ``Of``, …) when encoded on the host token.

    A hyphen letter-code encodes **both** the host's contextual form
    *and* a following letter's join form — uniformly, with "no letter-specific
    peeling." So every two-plus-char position-marked letter code (``Ef``, ``Bf``,
    ``Mf``, …) names a following glyph; there is no host-only subset to deny.
    (This mirrors ``AnchorContextDecoder._decode_following_from_hyphen``,
    which likewise treats every letter-code suffix as a follower.)

    Structural exclusions only: a variant marker (``…v``/``…^``) is a mark scope,
    not a following letter, and a bare single-char code carries no ``.pos`` form.
    """
    probe = parse_anchor_body(f'bottomAR.{token}', walker=walker)
    segs = list(probe.after_star) or list(probe.before_star)
    if not segs:
        return None
    seg = segs[0]
    code = seg.host_suffix.letter_code
    if not code:
        return None
    if code.endswith('v') or code.endswith('^'):
        return None
    if code[-1] in 'mif' and len(code) >= 2:
        return code
    return None

def _element_parts_for_merge(elem: str, walker: Any=None, *, is_leading: bool=False) -> List[str]:
    """Split a ``+`` element into compact merge tokens (e.g. ``B0m-Ef`` → ``B0m``, ``Ef``).

    Contract: ``elem`` is a single slot — callers must ``.split("+")`` first
    (see ``_split_body_elements``). A full body would flatten slots into a
    cross-product OR.

    Merger-layout rule (not grammar): a following glyph is **never** peeled into
    a separate comparison column out of the *leading* logical letter slot
    (``is_leading``). The grammar still says the token carries a follower (e.g.
    ``Hm-Afv`` does shape ``arAlef.f``); the merger simply keeps that follower
    folded into the host column here so the leading slot stays a single unit.
    Peeling *is* applied to non-leading slots, where a shared trailing follower
    is a genuine cross-member column (``+Ef`` in ``…+Om-Ef``/``…+B0m-Ef``).
    """
    core = elem.strip()
    assert '+' not in core, f'_element_parts_for_merge expects a single slot, got {core!r}'
    trailing_mark = ''
    m = _TRAILING_MARK_RE.search(core)
    if m:
        trailing_mark = m.group(1)
        core = core[:m.start()]
    if is_leading:
        if ':' in core:
            return [':'.join((_tier_c_element(o.strip()) + trailing_mark for o in core.split(':')))]
        return [_tier_c_element(core) + trailing_mark]
    if ':' in core:
        opts = []
        common_suffix: Optional[str] = None
        for opt in core.split(':'):
            o = opt.strip()
            suf = _encoded_following_suffix(o, walker)
            if suf and '-' in o:
                host = o[:o.rfind(f'-{suf}')]
                opts.append(_tier_c_element(host) + trailing_mark)
                common_suffix = common_suffix or suf
            else:
                opts.append(_tier_c_element(o) + trailing_mark)
        out: List[str] = [':'.join(opts)]
        if common_suffix:
            out.append(common_suffix)
        return out
    suf = _encoded_following_suffix(core, walker)
    if suf and f'-{suf}' in core:
        host = core[:core.rfind(f'-{suf}')]
        return [_tier_c_element(host) + trailing_mark, suf]
    return [_tier_c_element(core) + trailing_mark]

def _expand_or_element(elem: str) -> List[str]:
    """Split an OR element (``a:b``) into per-branch explicit elements.

    Status: unfinished wiring — OR-branch half of :func:`expand_to_explicit`
    Unused for the same reason and retires with it. Note this is *not* the
    resolver's live OR path: branch resolution during ``resolve_compact_anchor``
    goes through ``_synthesize_merged_compact`` and the ``MAX_OR_BRANCHES`` gate.
    This one exists for the serializer direction (explicit-form reconstruction),
    which has no caller yet.
    """
    core = elem
    trailing = ''
    m = _TRAILING_MARK_RE.search(elem)
    if m:
        trailing = m.group(1)
        core = elem[:m.start()]
    if ':' not in core:
        return [_tier_c_element(elem)]
    opts = []
    for opt in core.split(':'):
        opts.append(_tier_c_element(opt.strip() + trailing))
    return opts

def _rec_attr(rec: Any, attr: str, default: Any='') -> Any:
    if isinstance(rec, dict):
        return rec.get(attr, default)
    return getattr(rec, attr, default)

def _chain_signature(base: str, chain: Any):
    if isinstance(chain, _ShapedChain) and chain.branches:
        return frozenset((_resolved_branch_signature(base, branch) for branch in chain.branches))
    return tuple(chain)

def _synthesize_merged_compact(members: Sequence[Any], walker: Any, *, glyph_set=None, check_outside_context: bool=False) -> Optional[Tuple[str, str, Dict[str, bool]]]:
    """Build cross-member OR compact form when members differ at one + slot."""
    bodies: List[Tuple[str, str, str, str]] = []
    for rec in members:
        name = _rec_attr(rec, 'name', '')
        glyph = _rec_attr(rec, 'glyph', '')
        base, body = _split_anchor_name(name)
        bodies.append((name, glyph, base, body))
    if not bodies:
        return None
    base = bodies[0][2]
    element_rows: List[List[str]] = []
    star_suffix = ''
    for _name, _glyph, _base, body in bodies:
        ss, elems = _split_body_elements(body)
        if ss:
            star_suffix = ss
        row: List[str] = []
        for slot_idx, elem in enumerate(elems):
            row.extend(_element_parts_for_merge(elem, walker, is_leading=slot_idx == 0))
        element_rows.append(row)
    widths = {len(r) for r in element_rows}
    if len(widths) != 1:
        return None
    width = widths.pop()
    merged_elems: List[str] = []
    for col in range(width):
        tokens: List[str] = []
        for row in element_rows:
            tok = row[col]
            if tok not in tokens:
                tokens.append(tok)
        if len(tokens) == 1:
            merged_elems.append(tokens[0])
        else:
            merged_elems.append(':'.join(tokens))
    merged_body = '+'.join(merged_elems) + star_suffix
    cand = _anchor_name_from_parts(base, merged_body)
    lossless_map: Dict[str, bool] = {}
    shape_options = {'glyph_set': glyph_set} if glyph_set is not None else {}
    if check_outside_context:
        shape_options['outside_contexts'] = _outside_contexts()
    shaped_members: List[Tuple[str, Any, str, Any, str]] = []
    union_orig_branches: Set[Any] = set()
    all_have_branches = True
    for name, glyph, _base, _orig in bodies:
        orig_chain, phase, _w, _a, _d = _shape_full_chain(name, glyph, walker, **shape_options)
        cand_chain, phase2, _w2, _a2, _d2 = _shape_full_chain(cand, glyph, walker, **shape_options)
        orig_sig = _chain_signature(base, orig_chain)
        if isinstance(orig_sig, frozenset):
            union_orig_branches.update(orig_sig)
        else:
            all_have_branches = False
        shaped_members.append((name, orig_chain, phase, cand_chain, phase2))
    for name, orig_chain, phase, cand_chain, phase2 in shaped_members:
        orig_sig = _chain_signature(base, orig_chain)
        cand_sig = _chain_signature(base, cand_chain)
        if isinstance(orig_sig, frozenset) and isinstance(cand_sig, frozenset):
            sig_match = bool(orig_sig) and orig_sig <= cand_sig and all_have_branches and (cand_sig <= union_orig_branches)
        else:
            sig_match = orig_sig == cand_sig
        lossless_map[name] = sig_match and phase == 'phase_1' and (phase2 == 'phase_1') and bool(orig_chain)
    if len(lossless_map) < MIN_CLUSTER_MEMBER_COUNT:
        return None
    return (merged_body, base, lossless_map)

def resolve_compact_anchor(anchor_name: str, host_glyph: str, walker: Any, *, use_cache: bool=True, font: Any=None, enforce_r7: bool=False, check_outside_context: bool=False, glyph_set=None) -> ResolvedCompactAnchor:
    """Resolve one anchor; font-aware callers can scope memoized answers to *font*.

    Walker-only CLI callers retain caching under their walker identity, while
    font-aware callers use the shared font-dependency contract. Drawing-aware
    and outside-context checks bypass caches because outlines can change.
    """
    use_cache = use_cache and (not check_outside_context) and (glyph_set is None)
    cache = None
    if use_cache:
        if font is None:
            cache = _resolution_cache
            cache_key = (id(walker), _fea_hash(walker), host_glyph, anchor_name, enforce_r7, check_outside_context, id(glyph_set))
        else:
            cache = _font_cache(font, walker)
            cache_key = (host_glyph, anchor_name, enforce_r7, check_outside_context, id(glyph_set))
    else:
        cache_key = ()
    if use_cache:
        hit = _cache_get(cache, cache_key, walker) if cache is not None else None
        if hit is not None:
            return hit
    base, body = _split_anchor_name(anchor_name)
    branch_names: List[str] = []
    branch_diagnostics = []
    for parsed in parse_anchor_branches(anchor_name, walker=walker):
        branch_name = parsed.anchor_name
        if parsed.parse_error:
            break
        branch_diagnostics.extend(_inline_or_diagnostics(parsed, walker))
        try:
            branch_names.extend(_inline_branch_names(branch_name, parsed))
            if len(branch_names) > MAX_OR_BRANCHES:
                raise ValueError(f'OR expansion exceeds {MAX_OR_BRANCHES} branches')
        except ValueError as error:
            parsed = replace(parsed, parse_error=str(error))
            break
    if parsed.parse_error:
        return ResolvedCompactAnchor(host_glyph=host_glyph, anchor_name=anchor_name, base=base, compact_body=body, before_chain=(), after_chain=(), alternatives=(), phase='phase_1', walker_warnings=(), applied_rules=(), override_disagreements=(), explicit_form=body, is_lossless_compression=False, resolution_error=f"compact_resolver: parse failure on '{anchor_name}' — {parsed.parse_error}", diagnostics=(ResolutionDiagnostic(parsed.parse_error_code or 'unregistered_input', 'error', branch_name, parsed.parse_error),))
    if branch_names != [anchor_name]:
        branches = [resolve_compact_anchor(name, host_glyph, walker, use_cache=use_cache, font=font, enforce_r7=enforce_r7, check_outside_context=check_outside_context, glyph_set=glyph_set) for name in branch_names]
        out = replace(branches[0], anchor_name=anchor_name, base=base, compact_body=body, explicit_form=body, before_chain=(), after_chain=(), alternatives=tuple((alternative for name, branch in zip(branch_names, branches) for alternative in branch.alternatives)), phase='phase_2' if any((branch.phase == 'phase_2' for branch in branches)) else 'phase_1', walker_warnings=tuple((w for branch in branches for w in branch.walker_warnings)), applied_rules=tuple((rule for branch in branches for rule in branch.applied_rules)), override_disagreements=tuple((d for branch in branches for d in branch.override_disagreements)), diagnostics=tuple(dict.fromkeys([d for branch in branches for d in branch.diagnostics] + branch_diagnostics)), is_lossless_compression=all((branch.is_lossless_compression for branch in branches)), resolution_error=next((branch.resolution_error for branch in branches if branch.resolution_error), None))
        seen = {}
        duplicates = list(branch_diagnostics)
        for name, branch in zip(branch_names, branches):
            for alternative in branch.alternatives:
                key = _branch_signature(alternative)
                if key in seen and seen[key] != name:
                    duplicates.append(ResolutionDiagnostic('duplicate_or_glyph', 'error', name, f'OR alternatives {seen[key]!r} and {name!r} resolve to the same glyph slots.'))
                seen[key] = name
        if duplicates:
            out = replace(out, diagnostics=tuple(dict.fromkeys(out.diagnostics + tuple(duplicates))), walker_warnings=out.walker_warnings + tuple((d.message for d in duplicates)), resolution_error=duplicates[0].message if enforce_r7 else out.resolution_error)
        if cache is not None:
            _cache_put(cache, cache_key, walker, out)
        return out
    shape_options = {'glyph_set': glyph_set} if glyph_set is not None else {}
    if check_outside_context:
        profile = script_profile_for_base(base)
        outside = profile.outside_contexts if profile.outside_contexts is not None else _outside_contexts()
        shape_options.update(outside_contexts=outside, glyph_set=glyph_set if glyph_set is not None else font)
    full_chain, phase, warnings, applied_rules, disagreements = _shape_full_chain(anchor_name, host_glyph, walker, parsed=parsed, **shape_options)
    if not full_chain:
        out = ResolvedCompactAnchor(host_glyph=host_glyph, anchor_name=anchor_name, base=base, compact_body=body, before_chain=(), after_chain=(), alternatives=(), phase=phase, walker_warnings=warnings, applied_rules=applied_rules, override_disagreements=disagreements, explicit_form=body, is_lossless_compression=False, resolution_error=warnings[-1] if warnings else 'compact_resolver: no shaped chain', diagnostics=full_chain.diagnostics if isinstance(full_chain, _ShapedChain) else ())
        if cache is not None:
            _cache_put(cache, cache_key, walker, out)
        return out
    host_idx = full_chain.host_index if isinstance(full_chain, _ShapedChain) else full_chain.index(host_glyph)
    before_chain = full_chain[:host_idx]
    after_chain = full_chain[host_idx + 1:]
    alternatives = full_chain.branches if isinstance(full_chain, _ShapedChain) else ()
    if len(alternatives) > 1:
        before_chain, after_chain = ((), ())
    out = ResolvedCompactAnchor(host_glyph=host_glyph, anchor_name=anchor_name, base=base, compact_body=body, before_chain=before_chain, after_chain=after_chain, alternatives=tuple(alternatives), phase=phase, walker_warnings=warnings, applied_rules=applied_rules, override_disagreements=disagreements, explicit_form=body, is_lossless_compression=phase == 'phase_1' and (not disagreements) and (not any((d.severity == 'error' for d in getattr(full_chain, 'diagnostics', ())))), resolution_error=None, diagnostics=full_chain.diagnostics if isinstance(full_chain, _ShapedChain) else ())
    if enforce_r7 and any((d.severity == 'error' for d in out.diagnostics)):
        out = replace(out, resolution_error=next((d.message for d in out.diagnostics if d.severity == 'error')))
    if cache is not None:
        _cache_put(cache, cache_key, walker, out)
    return out

def _element_spans(body: str) -> List[Tuple[int, int]]:
    normalized = normalize_abutted_plus_aliases(body)
    origin: List[Optional[int]] = []
    j = 0
    for ch in normalized:
        if j < len(body) and body[j] == ch:
            origin.append(j)
            j += 1
        else:
            origin.append(None)
    spans = []
    start = 0
    for i, ch in enumerate(normalized + '+'):
        if ch in '+*|':
            if i > start:
                spans.append((origin[start], origin[i - 1] + 1))
            start = i + 1
    return spans

def _member_spans(element: str) -> List[Tuple[int, str]]:
    match = _TRAILING_MARK_RE.search(element)
    core = element[:match.start()] if match else element
    out, offset = ([], 0)
    for member in core.split(':'):
        out.append((offset, member))
        offset += len(member) + 1
    return out

def infer_anchor_positions(name: str, parsed: Any, host_glyph: str, walker: Any, *, glyph_names: Optional[AbstractSet[str]]=None) -> Tuple[List[str], str]:
    """Return positioned branches for written suffixes whose positions were omitted."""
    from .letter_codes import host_position
    elements = [*parsed.before_star, *parsed.after_star]
    if not any((e.host_letter_code and e.host_position.kind != 'written' and (e.host_suffix.kind == 'written') for e in elements)):
        return ([name], '')
    base, body = _split_anchor_name(name)
    pieces = re.split('([+*])', normalize_abutted_plus_aliases(body))
    tokens = [i for i, piece in enumerate(pieces) if piece not in ('+', '*', '')]
    if len(tokens) != len(elements) or any((pieces[i] != e.original_text for i, e in zip(tokens, elements))):
        return ([], f'position not inferred: {name!r} tokens do not match its parse')
    resolved = resolve_compact_anchor(name, host_glyph, walker, glyph_set=glyph_names)
    if resolved.resolution_error or not resolved.alternatives:
        reason = resolved.resolution_error or 'no resolved branch'
        return ([], f'position not inferred for {name!r}: {reason}')
    out = []
    for branch in resolved.alternatives:
        letters = [s for s in branch.writer_slots if s.kind == 'letter']
        holders = [e for e in elements if e.host_letter_code]
        if len(letters) != len(holders) or any((s.source_text != e.original_text for s, e in zip(letters, holders))):
            return ([], f'position not inferred for {name!r}: slots do not match tokens')
        slot_of = {id(e): s for e, s in zip(holders, letters)}
        rewritten = list(pieces)
        for i, element in zip(tokens, elements):
            slot = slot_of.get(id(element))
            if slot is None or element.host_position.kind == 'written' or element.host_suffix.kind != 'written':
                continue
            position = host_position(slot.glyphs[0]) if slot.glyphs else ''
            code = element.host_letter_code
            if not position or not element.original_text.startswith(code):
                return ([], f'position not inferred for {name!r}: no shaped position for {element.original_text!r}')
            rewritten[i] = code + position + element.original_text[len(code):]
        full = _anchor_name_from_parts(base, ''.join(rewritten))
        if full not in out:
            out.append(full)
    return (out, '')

def remove_override_suffixes(anchor_name: str, tokens: Sequence[str]) -> str:
    """Remove diagnosed suffixes while retaining positions, marks and unselected members."""
    family, separator, body = anchor_name.partition('.')
    if not separator:
        raise ValueError(f'No contextual body in {anchor_name}')
    requested = {split_element_mark(token)[0] for token in tokens}
    matched = set()
    cuts = []
    for start, end in _element_spans(body):
        for offset, member in _member_spans(body[start:end]):
            if member not in requested:
                continue
            if '-' not in member:
                raise ValueError(f'No explicit suffix in override member {member}')
            cuts.append((start + offset + member.index('-'), start + offset + len(member)))
            matched.add(member)
    if requested != matched:
        raise ValueError(f'Override members not found in {anchor_name}: {requested - matched}')
    for start, end in sorted(cuts, reverse=True):
        body = body[:start] + body[end:]
    return f'{family}.{body}'

def edit_candidates(anchor_name: str, *, preserve_yehbarree_final: bool=True) -> List[Edit]:
    """Return supported single-step qualifier removals for a valid anchor."""
    family, separator, ctx = anchor_name.partition('.')
    if not separator or has_retired_lookupflag_prefix(anchor_name):
        return []
    body = ctx
    suffixes, positions = ([], [])
    engine = AnchorContextDecoder()

    def rebuilt(new_body: str) -> str:
        return f'{family}.{new_body}'
    for start, end in _element_spans(body):
        element = body[start:end]
        if not element or element[0] in '^v' or element.startswith('~'):
            continue
        for offset, member in _member_spans(element):
            if not member or member.startswith('~'):
                continue
            at = start + offset
            code, position, variant, index = engine.extract_components(member)
            if not code:
                continue
            if variant and variant[:1].isupper():
                cut = member.index('-')
                suffixes.append(Edit('suffix', member[cut:], rebuilt(body[:at + cut] + body[at + len(member):])))
                following, following_pos, nested, following_index = engine.extract_components(variant)
                if following_pos and nested is None and (following_index is None) and (variant != 'Ef' or not preserve_yehbarree_final):
                    cut = at + member.index('-') + 1 + len(following)
                    positions.append(Edit('suffix_position', f'{variant} -> {following}', rebuilt(body[:cut] + body[cut + 1:])))
            if position and index is None and member.startswith(code + position):
                cut = at + len(code)
                positions.append(Edit('position', f'{member[:len(code) + 1]} -> {code}', rebuilt(body[:cut] + body[cut + 1:])))
    return suffixes + positions

@lru_cache(maxsize=256)
def _element_compaction_candidates(anchor_name: str, kinds: Optional[FrozenSet[str]]=None, preserve_yehbarree_final: bool=True) -> Tuple[Tuple[str, Tuple[Edit, ...]], ...]:
    paths: Dict[str, Tuple[Edit, ...]] = {anchor_name: ()}
    pending = deque([anchor_name])
    while pending:
        current = pending.popleft()
        for edit in edit_candidates(current, preserve_yehbarree_final=preserve_yehbarree_final):
            if kinds is not None and edit.kind not in kinds:
                continue
            if len(edit.name) >= len(current):
                raise ValueError(f'Compaction edit does not shorten {current!r}: {edit!r}')
            if edit.name not in paths:
                paths[edit.name] = paths[current] + (edit,)
                pending.append(edit.name)
    return tuple(((name, paths[name]) for name in sorted(paths, key=lambda n: (len(n), n))))

@dataclass(frozen=True)
class _CompactionGrid:
    family: str
    separators: Tuple[str, ...]
    options: Tuple[Tuple[Tuple[str, Tuple[Edit, ...]], ...], ...]
    originals: Tuple[str, ...]

    def compose(self, texts: Sequence[str]) -> str:
        return self.family + '.' + self.separators[0] + ''.join((text + self.separators[i + 1] for i, text in enumerate(texts)))

def compact_name_candidates(anchor_name: str, kinds: Optional[FrozenSet[str]]=None, *, preserve_yehbarree_final: bool=True) -> Iterator[Tuple[str, Tuple[Edit, ...]]]:
    """Yield every supported shortening, ordered by character count and spelling.

    A shortest-first Cartesian traversal avoids materializing the full product.
    Semantic rejection never prunes descendants or imposes a candidate limit.
    Disable ``preserve_yehbarree_final`` only for compatibility comparisons, not name generation.
    """
    family, separator, body = anchor_name.partition('.')
    if not separator or has_retired_lookupflag_prefix(anchor_name):
        yield (anchor_name, ())
        return
    separators, originals, options = ([], [], [])
    end = 0
    for start, stop in _element_spans(body):
        separators.append(body[end:start])
        text = body[start:stop]
        originals.append(text)
        options.append(_element_compaction_candidates(family + '.' + text, kinds, preserve_yehbarree_final))
        end = stop
    separators.append(body[end:])
    grid = _CompactionGrid(family, tuple(separators), tuple(options), tuple(originals))
    heap: List[Tuple[int, str, Tuple[int, ...]]] = []
    queued: Set[Tuple[int, ...]] = set()

    def enqueue(indices: Tuple[int, ...]) -> None:
        if indices not in queued:
            queued.add(indices)
            name = grid.compose([grid.options[i][at][0].partition('.')[2] for i, at in enumerate(indices)])
            heapq.heappush(heap, (len(name), name, indices))
    enqueue((0,) * len(options))
    emitted: Set[str] = set()
    while heap:
        _, name, indices = heapq.heappop(heap)
        if name not in emitted:
            emitted.add(name)
            texts, edits = (list(grid.originals), [])
            for i, at in enumerate(indices):
                for edit in grid.options[i][at][1]:
                    texts[i] = edit.name.partition('.')[2]
                    edits.append(Edit(edit.kind, edit.removed, grid.compose(texts)))
            yield (name, tuple(edits))
        for i, at in enumerate(indices):
            if at + 1 < len(grid.options[i]):
                enqueue(indices[:i] + (at + 1,) + indices[i + 1:])

def accepted_compact_names(anchor_name: str, accept: Callable[[str], bool], *, kinds: Optional[FrozenSet[str]]=None) -> Iterator[Tuple[str, Tuple[Edit, ...]]]:
    """Yield accepted spellings in canonical shortest-first order, then identity."""
    for name, edits in compact_name_candidates(anchor_name, kinds):
        if name == anchor_name or accept(name):
            yield (name, edits)

def shortest_compact_name(anchor_name: str, accept: Callable[[str], bool], *, kinds: Optional[FrozenSet[str]]=None) -> Tuple[str, Tuple[Edit, ...]]:
    """Return the shortest accepted spelling, with a stable lexical tie-break.

    The caller supplies context and emission acceptance, not another search.
    The unchanged spelling is returned if no shorter candidate is accepted.
    """
    return next(accepted_compact_names(anchor_name, accept, kinds=kinds))

def _resolved_branch_signature(base: str, branch: ResolvedBranch):
    return (_branch_signature(branch), branch.preview_followers, branch.shaped_host_glyph, writer_mark_policy(parse_anchor_body(base + '.' + branch.branch_label)))

def resolution_signature(result: ResolvedCompactAnchor):
    """Return canonical context semantics, independent of the written spelling."""
    return (result.phase, result.resolution_error, tuple(sorted({d.code for d in result.diagnostics if d.severity == 'error'})), frozenset((_resolved_branch_signature(result.base, branch) for branch in result.alternatives)))

def context_signature(anchor_name: str, host_glyph: str, walker: Any, *, check_outside_context: bool=False, glyph_set=None, memo: Optional[Dict[Tuple, Any]]=None):
    """Compare every OR branch using canonical resolution and writer mark policy.

    Supply a fresh memo for one search over unchanged font and shaping inputs.
    Branch-local reuse does not skip final combinations or outside-context checks.
    """
    memo = {} if memo is None else memo
    signatures, seen = ([], {})
    count = 0
    for name in split_whole_chain_or(anchor_name):
        key = (id(walker), _fea_hash(walker), host_glyph, name, check_outside_context, id(glyph_set))
        if key not in memo:
            result = resolve_compact_anchor(name, host_glyph, walker, enforce_r7=True, check_outside_context=check_outside_context, glyph_set=glyph_set)
            if result.resolution_error or result.phase != 'phase_1' or (not result.alternatives) or any((d.severity == 'error' for d in result.diagnostics)):
                memo[key] = None
            else:
                memo[key] = (resolution_signature(result), tuple((_branch_signature(branch) for branch in result.alternatives)), len(_inline_branch_names(name, parse_anchor_body(name))))
        evidence = memo[key]
        if evidence is None:
            return None
        signature, branch_keys, branch_count = evidence
        count += branch_count
        if count > MAX_OR_BRANCHES:
            return None
        for branch_key in branch_keys:
            if branch_key in seen and seen[branch_key] != name:
                return None
            seen[branch_key] = name
        signatures.append(signature)
    return tuple(signatures)

def compact_anchor_candidates(anchor_name: str, hosts: Sequence[str], walker: Any, *, glyph_set=None, check_outside_context: bool=False, memo: Optional[Dict[Tuple, Any]]=None) -> Iterator[Tuple[str, Tuple[Edit, ...]]]:
    """Yield the shortest equivalent names across every supplied host.

    The final candidate is the original name. Consumers can apply additional
    font-wide writer checks while retaining the rest of this iterator.
    A supplied ``memo`` follows the ``context_signature`` contract.
    """
    if not hosts:
        raise ValueError('Compaction requires at least one host')
    memo = {} if memo is None else memo
    reference = {host: context_signature(anchor_name, host, walker, glyph_set=glyph_set, check_outside_context=check_outside_context, memo=memo) for host in hosts}
    if any((value is None for value in reference.values())):
        yield (anchor_name, ())
        return

    def accept(candidate):
        return all((context_signature(candidate, host, walker, glyph_set=glyph_set, check_outside_context=check_outside_context, memo=memo) == reference[host] for host in hosts))
    yield from accepted_compact_names(anchor_name, accept)

def round_trip_check(anchor_name: str, host_glyph: str, walker: Any, *, check_outside_context: bool=False, glyph_set=None) -> RoundTripResult:
    """Find the shortest lossless compact name for one anchor and verify branch parity."""
    base, body = _split_anchor_name(anchor_name)
    shape_options = {'glyph_set': glyph_set} if glyph_set is not None else {}
    if check_outside_context:
        shape_options['outside_contexts'] = _outside_contexts()
    original_chain, phase, _w, _a, disagreements = _shape_full_chain(anchor_name, host_glyph, walker, **shape_options)
    original_branches = original_chain.branches if isinstance(original_chain, _ShapedChain) else ()

    def signature(chain):
        if isinstance(chain, _ShapedChain) and chain.branches:
            return frozenset((_resolved_branch_signature(base, branch) for branch in chain.branches))
        return tuple(chain)

    def compatibility_chain(chain):
        return () if isinstance(chain, _ShapedChain) and len(chain.branches) > 1 else tuple(chain)
    if not original_chain or phase == 'phase_2' or any((d.severity == 'error' for d in getattr(original_chain, 'diagnostics', ()))):
        return RoundTripResult(original_anchor_name=anchor_name, host_glyph=host_glyph, proposed_compact_body=body, original_chain=compatibility_chain(original_chain), compact_chain=compatibility_chain(original_chain), chains_match=bool(original_chain), is_lossless=False, notes=tuple(_w), original_branches=original_branches, compact_branches=original_branches, proposed_anchor_name=anchor_name)
    notes: List[str] = []
    memo: Dict[Tuple, Any] = {}
    reference = context_signature(anchor_name, host_glyph, walker, check_outside_context=check_outside_context, glyph_set=glyph_set, memo=memo)
    proposed, _edits = next(compact_anchor_candidates(anchor_name, [host_glyph], walker, check_outside_context=check_outside_context, glyph_set=glyph_set, memo=memo))
    if proposed == anchor_name:
        cand_chain, cand_phase, cand_dis = (original_chain, phase, disagreements)
    else:
        cand_chain, cand_phase, _cw, _ca, cand_dis = _shape_full_chain(proposed, host_glyph, walker, **shape_options)
    match = signature(cand_chain) == signature(original_chain)
    lossless = reference is not None and match and (cand_phase == 'phase_1') and (not disagreements) and (not cand_dis)
    if not lossless:
        notes.append(f"compact_resolver: '{anchor_name}' needs context or override review")
    return RoundTripResult(original_anchor_name=anchor_name, host_glyph=host_glyph, proposed_compact_body=_split_anchor_name(proposed)[1], original_chain=compatibility_chain(original_chain), compact_chain=compatibility_chain(cand_chain), chains_match=match, is_lossless=lossless, notes=tuple(notes), original_branches=original_branches, compact_branches=cand_chain.branches if isinstance(cand_chain, _ShapedChain) else (), proposed_anchor_name=proposed)

def compress_to_compact(explicit_body: str, host_glyph: str, walker: Any, *, base: str='bottomAR', check_outside_context: bool=False, glyph_set=None) -> Tuple[str, bool]:
    """Return ``(body, is_lossless)`` through the canonical shortest-name search.

    The full-name API is ``round_trip_check``.
    See docs/naming/NAMING_IMPLEMENTATION.md section 11.3.11.
    Flat bodies return ``(explicit_body, False)`` because they have no context.
    """
    anchor_name = _anchor_name_from_parts(base, explicit_body)
    rt = round_trip_check(anchor_name, host_glyph, walker, check_outside_context=check_outside_context, glyph_set=glyph_set)
    return (rt.proposed_compact_body, rt.is_lossless)

def expand_to_explicit(compact_body: str, host_glyph: str, walker: Any, *, base: str='bottomAR', font: Any=None) -> str:
    """Return the resolver's ``explicit_form``, or the unchanged compact body.

    Status: deferred production integration; retained public serializer API.
    ``font`` selects font-scoped resolution.
    See docs/naming/NAMING_IMPLEMENTATION.md section 11.3.11 for grammar equivalence.
    """
    anchor_name = _anchor_name_from_parts(base, compact_body)
    resolved = resolve_compact_anchor(anchor_name, host_glyph, walker, font=font)
    return resolved.explicit_form or compact_body

def _side_partition(anchor_name: str) -> str:
    _, body = _split_anchor_name(anchor_name)
    if body.endswith('*'):
        return 'before'
    if '*' in body:
        return 'both'
    return 'after'

def _plus_arity(anchor_name: str) -> int:
    _, body = _split_anchor_name(anchor_name)
    body = body.rstrip('*')
    return body.count('+') + 1 if '+' in body or body else 1

def _is_contextual_compact_candidate(name: str) -> bool:
    if has_retired_lookupflag_prefix(name):
        return False
    if '.' not in name:
        return False
    base, ctx = name.split('.', 1)
    if not ctx_base_re().match(base):
        return False
    return '+' in ctx

def _build_concessions(*, chebyshev: float, centroid_x: float, centroid_y: float, confidence: str, max_shift: float) -> Tuple[str, ...]:
    """Describe centroid displacement, confidence and possible suffix changes.

    The suffix concession is unconditional; per-member suffix metadata remains deferred.
    This metadata belongs to the diagnostic API, not a rename approval.
    """
    out = [f'Centroid coord (Δ = {chebyshev:.0f}): proposed position is ({centroid_x:.0f}, {centroid_y:.0f}). Each member shifts by up to {max_shift:.0f} units from its original position.']
    if confidence == 'low':
        out.append(f'Coord spread exceeds {HIGH_CONFIDENCE_DELTA:.0f}-unit safe threshold. Visual review of mark placement recommended.')
    out.append('Variant suffixes may become walker-derived in compact form.')
    return tuple(out)

def _cluster_from_members(compact_form: str, cluster_members: Sequence[Tuple[Any, bool]]) -> Optional[CompactClusterCandidate]:
    if len(cluster_members) < MIN_CLUSTER_MEMBER_COUNT:
        return None
    xs = [float(_rec_attr(m[0], 'x', 0)) for m in cluster_members]
    ys = [float(_rec_attr(m[0], 'y', 0)) for m in cluster_members]
    spread_x = max(xs) - min(xs) if xs else 0.0
    spread_y = max(ys) - min(ys) if ys else 0.0
    cheb = max(spread_x, spread_y)
    if cheb > LOW_CONFIDENCE_DELTA:
        return None
    confidence = 'high' if cheb <= HIGH_CONFIDENCE_DELTA else 'low'
    base, compact_body = _split_anchor_name(compact_form)
    centroid_x = sum(xs) / len(xs)
    centroid_y = sum(ys) / len(ys)
    max_shift = max(max((abs(x - centroid_x) for x in xs)), max((abs(y - centroid_y) for y in ys)))
    member_objs = tuple((MemberAnchor(anchor_name=_rec_attr(rec, 'name', ''), host_glyph=_rec_attr(rec, 'glyph', ''), x=float(_rec_attr(rec, 'x', 0)), y=float(_rec_attr(rec, 'y', 0)), is_lossless_for_member=lossless) for rec, lossless in cluster_members))
    return CompactClusterCandidate(compact_form=compact_form, base=base, compact_body=compact_body, members=member_objs, member_count=len(member_objs), all_lossless=all((m.is_lossless_for_member for m in member_objs)), coord_spread_x=spread_x, coord_spread_y=spread_y, confidence=confidence, concessions=_build_concessions(chebyshev=cheb, centroid_x=centroid_x, centroid_y=centroid_y, confidence=confidence, max_shift=max_shift))

def find_compactable_clusters(ufo_anchors: Sequence[Any], walker: Any, *, glyph_set=None, check_outside_context: bool=False, require_lossless: bool=True, min_member_count: int=MIN_CLUSTER_MEMBER_COUNT) -> List[CompactClusterCandidate]:
    """Find same-host clusters using the caller's drawing and boundary checks."""
    groups: Dict[Tuple[str, str, str, int], List[Any]] = {}
    for rec in ufo_anchors:
        name = _rec_attr(rec, 'name', '')
        if not _is_contextual_compact_candidate(name):
            continue
        glyph = _rec_attr(rec, 'glyph', '')
        base, _ = _split_anchor_name(name)
        key = (glyph, base, _side_partition(name), _plus_arity(name))
        groups.setdefault(key, []).append(rec)
    candidates: List[CompactClusterCandidate] = []
    seen_keys: set = set()
    for _key, members in groups.items():
        if len(members) < min_member_count:
            continue
        by_compact: Dict[str, List[Tuple[Any, bool]]] = {}
        for rec in members:
            name = _rec_attr(rec, 'name', '')
            glyph = _rec_attr(rec, 'glyph', '')
            base, body = _split_anchor_name(name)
            rt = round_trip_check(name, glyph, walker, glyph_set=glyph_set, check_outside_context=check_outside_context)
            if require_lossless and (not rt.is_lossless):
                continue
            compact_body = rt.proposed_compact_body
            compact_form = _anchor_name_from_parts(base, compact_body)
            by_compact.setdefault(compact_form, []).append((rec, rt.is_lossless))
        for compact_form, cluster_members in by_compact.items():
            if len(cluster_members) < min_member_count:
                continue
            cand = _cluster_from_members(compact_form, cluster_members)
            if cand is not None:
                candidates.append(cand)
                seen_keys.add(tuple((m.anchor_name for m in cand.members)))
        synth = _synthesize_merged_compact(members, walker, glyph_set=glyph_set, check_outside_context=check_outside_context)
        if synth is not None:
            merged_body, base, lossless_map = synth
            compact_form = _anchor_name_from_parts(base, merged_body)
            member_key = tuple(sorted(lossless_map.keys()))
            if member_key in seen_keys:
                continue
            cluster_members = [(rec, lossless_map.get(_rec_attr(rec, 'name', ''), False)) for rec in members if _rec_attr(rec, 'name', '') in lossless_map]
            if len(cluster_members) < min_member_count:
                continue
            cand = _cluster_from_members(compact_form, cluster_members)
            if cand is not None:
                candidates.append(cand)
                seen_keys.add(member_key)
    candidates.sort(key=lambda c: (0 if c.confidence == 'high' else 1, -c.member_count, -len(c.compact_body)))
    return candidates

AFDKO_ANCHOR_CHARS_RE = re.compile('^[a-zA-Z0-9._*+\\-:^|~]+$')
CURS_BASES = frozenset({'entry', 'exit'})
MULTI_COMPONENT_RE = re.compile('^(topAR|bottomAR|entry|exit)(?:' + COMPONENT_INDEX_PATTERN + ')$')
RING_AR_RE = re.compile('^ringAR(\\d+)?$')
VARIANT_INDEXES = frozenset({'1', '2', 't'})
MARK_GLYPH_RE = re.compile(f'^[\\^v](?:(?:{_MARK_LITERAL_ALT})|-|[0-9:]*)$')
MARK_DIGIT_FILTER_RE = re.compile('^[\\^v][0-9]+(?::[0-9]+)*$')
_LAM_ALEF_VARIANT_KEYS = {'': 'lamalef', 'h': 'lamalefhamza', 'b': 'lamalefhamzab', 'm': 'lamalefmadda', 'w': 'lamalefwasla'}
LAM_ALEF_TOKEN_RE = re.compile('^LA([hbmw]?)([imlf]?)$')

def _lam_alef_friendly_base(variant_char: str) -> Optional[str]:
    """Return the friendly UFO base (``LamAlef``, ``LamAlefHamza``, …) for a
    Lam-Alef variant character (``''`` / ``h`` / ``b`` / ``m`` / ``w``)."""
    key = _LAM_ALEF_VARIANT_KEYS.get(variant_char)
    if not key:
        return None
    from .letter_codes import COMPOUND_GLYPH_NAMES
    return COMPOUND_GLYPH_NAMES.get(key)

def lam_alef_token_to_glyph(token: str) -> Optional[str]:
    """Return ``arLamAlefHamza.f`` etc. for a Lam-Alef anchor token.

    Recognises ``LAf``, ``LAhf``, ``LAbi``, … per ``LAM_ALEF_TOKEN_RE``.
    Falls back to ``.f`` when the position marker is absent (final is the
    only stable form for the LA ligature family). Returns ``None`` when the
    token is not a Lam-Alef composite or the friendly base is unregistered.
    """
    m = LAM_ALEF_TOKEN_RE.fullmatch(token)
    if not m:
        return None
    var_char, pos = (m.group(1), m.group(2))
    if not pos:
        pos = 'f'
    friendly = _lam_alef_friendly_base(var_char)
    if not friendly:
        return None
    glyph = f'ar{friendly}'
    if pos:
        glyph += POSITION_MAP.get(pos, f'.{pos}')
    return glyph

def is_valid_letter_token(code: str, *, script: str='AR') -> bool:
    """True if ``code`` is a §11 letter-slot token (base + optional position).

    Accepts:
      * Standard letter codes and their positional variants (``B``, ``Bm``,
        ``B0i``, …) — via ``is_valid_context_code``.
      * An isolated form (``Rl``), with the position marker ``l``.
      * Lam-Alef composites (``LAf``, ``LAhf``, …) — via
        ``LAM_ALEF_TOKEN_RE``.
    """
    if not code:
        return False
    profile = get_script_profile(script)
    if not profile.has_joining:
        return code in profile.code_to_glyph
    if is_valid_context_code(code):
        return True
    if LAM_ALEF_TOKEN_RE.fullmatch(code):
        return True
    return False

def longest_letter_code(text: str, *, script: str='AR') -> Tuple[str, str]:
    """Split ``text`` at the boundary of the longest valid letter-token prefix.

    Returns ``(prefix, remainder)``; ``("", text)`` when no valid prefix is
    found.
    """
    for length in range(len(text), 0, -1):
        prefix = text[:length]
        if is_valid_letter_token(prefix, script=script):
            return (prefix, text[length:])
    return ('', text)

def is_valid_bare_base(name: str) -> bool:
    """True if ``name`` is a bare base anchor (``bottomAR``, ``_topAR``,
    ``entry_2``, ``ringAR1``, …) — no context suffix."""
    if name in all_anchor_bases() or name in all_mark_bases() or (name in CURS_BASES):
        return True
    if RING_AR_RE.match(name):
        return True
    return MULTI_COMPONENT_RE.match(name) is not None

def is_mark_literal_token(token: str, *, script: str='AR') -> bool:
    """Literal mark-glyph production name in chain (HG, B2, A3, …) — §11.3.5.

    Distinguishes literal mark-glyph tokens (``vHG`` / ``HG`` / ``B2``) from
    letter-code slots (``B``, ``Bm``, ``B0``). Returns ``True`` for tokens
    that shape like an alphabetic mark literal but are **not** a
    letter+position combination.
    """
    if MARK_GLYPH_RE.match(token):
        return True
    if not re.fullmatch('[A-Z][A-Z0-9]{0,4}', token):
        return False
    code, rest = longest_letter_code(token, script=script)
    if code and (not rest):
        return False
    return not is_valid_letter_token(token, script=script)

def _trailing_mark_re(*, script: str='AR'):
    literal_alt = _mark_literal_alt(script)
    if literal_alt == _MARK_LITERAL_ALT:
        return _TRAILING_MARK_RE
    return re.compile(f'([\\^v](?:(?:{literal_alt})|-|[0-9:]*))$')

def _validate_mark_glyph(token: str, *, script: str='AR') -> Optional[str]:
    if token in ('^', 'v'):
        return None
    if MARK_GLYPH_RE.match(token):
        return None
    literals = get_script_profile(script).mark_literal_codes
    if token[:1] in ('^', 'v') and (token[1:] in literals):
        return None
    return 'unparseable'

def _validate_named_class(token: str, *, script: str='AR') -> Optional[str]:
    if not token.startswith('~'):
        return 'unparseable'
    core = token[1:]
    if not core:
        return 'empty_context'
    if re.fullmatch('[A-Za-z][A-Za-z0-9_]*', core) and ('_' in core or core.isupper()):
        return None
    return _validate_letter_core(core, allow_hyphen_variant=False, script=script)

def _validate_letter_core(text: str, *, allow_hyphen_variant: bool, script: str='AR') -> Optional[str]:
    if not text:
        return 'empty_context'
    if '.' in text:
        return 'bad_separator'
    code, rest = longest_letter_code(text, script=script)
    if not code:
        return 'unknown_letter_code'
    profile = get_script_profile(script)
    if not profile.has_joining:
        if not rest:
            return None
        if rest.startswith('-'):
            return 'invalid_anchor_suffix'
        if rest[0] in '^v':
            return _validate_mark_glyph(rest, script=script)
        if rest[0].isupper():
            return 'missing_context_separator'
        return 'unparseable'
    if rest and rest[0] in POSITION_MARKERS:
        rest = rest[1:]
    elif rest and rest[0] not in ('-', ':', '^', 'v') and (rest[0] not in VARIANT_INDEXES):
        if rest[0].isupper():
            return 'missing_context_separator'
    if rest and rest[0] in VARIANT_INDEXES:
        rest = rest[1:]
    if not rest:
        return None
    if allow_hyphen_variant and rest.startswith('-'):
        variant = rest[1:]
        if not variant:
            return 'bad_separator'
        return _validate_letter_core(variant, allow_hyphen_variant=False, script=script)
    if rest[0] in '^v':
        return _validate_mark_glyph(rest, script=script)
    return 'unparseable'

def _validate_letter_slot(token: str, *, script: str='AR') -> Optional[str]:
    if not token:
        return 'empty_context'
    if token in ('^', 'v'):
        return None
    if is_mark_literal_token(token, script=script):
        return None
    if token.startswith('^') or token.startswith('v'):
        return _validate_mark_glyph(token, script=script)
    if token.startswith('~'):
        return _validate_named_class(token, script=script)
    trailing_mark_re = _trailing_mark_re(script=script)
    trailing = None
    core = token
    mark_match = trailing_mark_re.search(token)
    if mark_match:
        trailing = mark_match.group(1)
        core = token[:mark_match.start()]
    if ':' in core:
        parts = core.split(':')
        if not parts or not any((p.strip() for p in parts)):
            return 'empty_context'
        trailing_marks: Set[str] = set()
        for part in parts:
            part = part.strip()
            if not part:
                return 'empty_context'
            if part.startswith('~'):
                issue = _validate_named_class(part, script=script)
                if issue:
                    return issue
                continue
            if part[-1] in '^v' and len(part) > 1 and (not MARK_GLYPH_RE.match(part)):
                trailing_marks.add(part[-1])
                part = part[:-1]
            issue = _validate_letter_core(part, allow_hyphen_variant=True, script=script)
            if issue:
                return issue
        if len(trailing_marks) > 1:
            return 'unparseable'
        if trailing_marks and trailing and (trailing_marks != {trailing[0]}):
            return 'unparseable'
        if trailing:
            return _validate_mark_glyph(trailing, script=script)
        return None
    issue = _validate_letter_core(core, allow_hyphen_variant=True, script=script)
    if issue:
        return issue
    if trailing:
        return _validate_mark_glyph(trailing, script=script)
    return None

def _validate_chain_segment(segment: str, *, script: str='AR') -> Optional[str]:
    norm = normalize_abutted_plus_aliases(segment, script=script)
    if '++' in norm:
        return 'bad_separator'
    parts = [p.strip() for p in norm.split('+')]
    if not any(parts):
        return 'empty_context'
    for part in parts:
        if not part:
            return 'bad_separator'
        issue = _validate_letter_slot(part, script=script)
        if issue:
            return issue
    return None

def _validate_branch(body: str, *, script: str='AR') -> Optional[str]:
    """Validate one whole-chain-OR branch: partition on ``*``, then per segment."""
    if '*' in body:
        before, after = body.split('*', 1)
    else:
        before, after = (body, '')
    if '*' in after:
        return 'bad_separator'
    for segment in (before, after):
        if not segment:
            continue
        issue = _validate_chain_segment(segment, script=script)
        if issue:
            return issue
    if not before and (not after):
        return 'empty_context'
    return None

def _validate_context_body(ctx: str, *, script: str='AR') -> Optional[str]:
    if not ctx:
        return 'empty_context'
    if '.' in ctx:
        return 'bad_separator'
    body = ctx
    if body.startswith(('v|', '^|')):
        return 'retired_lookupflag_prefix'
    for branch in body.split('|'):
        if not branch:
            return 'bad_separator'
        issue = _validate_branch(branch, script=script)
        if issue:
            return issue
    return None

def anchor_name_conformance_issue(name: str) -> Optional[str]:
    """Return the §11 grammar issue code for ``name``, or ``None`` when it
    conforms.

    Issue codes: ``"unparseable"``, ``"unknown_base_anchor"``,
    ``"bad_separator"``, ``"empty_context"``, ``"unknown_letter_code"``,
    ``"missing_context_separator"``, ``"mark_on_or_member"``,
    ``"invalid_anchor_suffix"``, ``"retired_lookupflag_prefix"``.
    """
    if not AFDKO_ANCHOR_CHARS_RE.match(name):
        return 'unparseable'
    if '.' not in name:
        return None if is_valid_bare_base(name) else 'unknown_base_anchor'
    if name.count('.') != 1:
        return 'bad_separator'
    base, ctx = name.split('.', 1)
    if base not in all_anchor_bases():
        return 'unknown_base_anchor'
    parsed_branches = tuple((parse_anchor_body(branch) for branch in split_whole_chain_or(name)))
    for parsed in parsed_branches:
        if parsed.parse_error_code == 'invalid_anchor_suffix':
            return parsed.parse_error_code
    issue = _validate_context_body(ctx, script=script_tag_for_base(base))
    if issue:
        return issue
    for parsed in parsed_branches:
        if parsed.parse_error == 'no elements parsed':
            return 'empty_context'
        if parsed.parse_error:
            if 'inline-OR member' in parsed.parse_error:
                return 'mark_on_or_member'
            return 'unparseable'
    return None
WALKER_REMAP_MAX_DEPTH = 5

def _pick_letter_glyph_from_rhs(rhs, base_name: str) -> Optional[str]:
    """Return the first RHS output that looks like a letter glyph (not a mark).

    Mirrors the original single-hop heuristic: prefer names containing ``.``
    (positional forms like ``arFeh0.m``) or names starting with ``ar``/``fa``.
    Short uppercase mark literals (``B1``, ``A2``, ``HG``) are skipped.
    """
    for g in rhs:
        if not g or g == base_name:
            continue
        if '.' in g or g.startswith('ar') or g.startswith('fa'):
            return g
    return None

def walker_remap_glyph(dead_glyph: str, walker: Any, present: Set[str]) -> Optional[str]:
    """Ask the GSUB walker what glyph replaces ``dead_glyph`` at runtime.

    Strips the position suffix (``arJeem.m`` → ``arJeem`` + feature ``medi``),
    then iterates through ``rules_consuming_as_marked``:

    * At each hop, first look for a rule in the target position feature
      (``init``/``medi``/``fina``/``isol``). If its RHS letter-glyph is in
      ``present`` and has a resolvable letter code, return it.
    * If no feature-match rule fires, follow a decomposition-style rule
      (ccmp / basics / no-feature — ``sub arQaf by arQaf0 A2``) whose RHS
      contains a letter glyph, and loop from that intermediate glyph.

    Iteration terminates at ``WALKER_REMAP_MAX_DEPTH`` hops or on cycle
    detection. Returns ``None`` when no live rewrite is available (glyph
    decomposed via commented rules, unresolvable, etc.).

    The Qaf family requires this transitive pass: ``arQaf.m`` → strip to
    ``arQaf`` → ccmp decomposes to ``arQaf0`` → medi rewrites to ``arFeh0.m``.
    A single-hop lookup on ``arQaf`` with feature ``medi`` finds nothing
    because the medi rule is on ``arQaf0``.
    """
    if walker is None or '.' not in dead_glyph:
        return None
    base_name, suffix = dead_glyph.split('.', 1)
    if suffix not in POSITION_TO_FEATURE:
        return None
    feature = POSITION_TO_FEATURE[suffix]
    try:
        rules_index = walker.index.rules_consuming_as_marked
    except AttributeError:
        return None
    current = base_name
    visited: Set[str] = set()
    for _hop in range(WALKER_REMAP_MAX_DEPTH):
        if current in visited:
            return None
        visited.add(current)
        rules = rules_index.get(current, [])
        for rule in rules:
            if getattr(rule, 'marked_idx', None) is not None:
                continue
            rec = getattr(rule, 'record', None)
            if rec is None or rec.feature != feature:
                continue
            rhs = list(getattr(rule, 'rhs_outputs', []) or [])
            rhs = [g for g in rhs if g and g != current]
            if not rhs:
                continue
            letter_glyph = _pick_letter_glyph_from_rhs(rhs, current)
            if letter_glyph is None or letter_glyph not in present:
                continue
            if get_letter_code_for_glyph_name(letter_glyph):
                return letter_glyph
        next_glyph: Optional[str] = None
        for rule in rules:
            if getattr(rule, 'marked_idx', None) is not None:
                continue
            rec = getattr(rule, 'record', None)
            if rec is None:
                continue
            rule_feature = rec.feature or ''
            if rule_feature in POSITION_TO_FEATURE.values():
                continue
            rhs = list(getattr(rule, 'rhs_outputs', []) or [])
            rhs = [g for g in rhs if g and g != current]
            if not rhs:
                continue
            candidate = _pick_letter_glyph_from_rhs(rhs, current)
            if candidate is None:
                continue
            next_glyph = candidate
            break
        if next_glyph is None or next_glyph == current:
            return None
        current = next_glyph
    return None

def letter_code_and_position_from_glyph(glyph: str) -> Optional[Tuple[str, str]]:
    """Split a production glyph into (letter_code, position_marker).

    ``arHah.m`` -> ``('C', 'm')``; ``arSad.i`` -> ``('Ss', 'i')``; no suffix
    returns position ``''``. Returns ``None`` when the letter code is
    unknown (unregistered glyph).
    """
    code = get_letter_code_for_glyph_name(glyph)
    if not code:
        return None
    if '.' in glyph:
        suffix = glyph.split('.', 1)[1]
        if suffix in POSITION_TO_FEATURE:
            return (code, suffix)
        return None
    return (code, '')

@dataclass
class DecodeAnchorRef:
    """A single glyph (or class) reference decoded from an anchor context."""
    name: str
    role: str
    element: str

@dataclass
class DecodeResult:
    """Decoded contextual anchor with base name, glyph references, and parse error."""
    is_contextual: bool
    base: Optional[str] = None
    raw_context: Optional[str] = None
    refs: List[DecodeAnchorRef] = field(default_factory=list)
    parse_error: Optional[str] = None
    parse_error_code: Optional[str] = None

class AnchorContextDecoder:
    """Decode a contextual anchor name into structured glyph references."""

    def _engine(self, script: str='AR') -> _BodyParseEngine:
        cached = getattr(self, '_cached_engine', None)
        if cached is not None:
            cached_walker, cached_gn, cached_script, engine = cached
            if cached_walker is self.walker and cached_gn == self.glyph_names and cached_script == script:
                return engine
        engine = _BodyParseEngine(walker=self.walker, glyph_names=self.glyph_names)
        engine.script = script
        self._cached_engine = (self.walker, self.glyph_names, script, engine)
        return engine

    def extract_components(self, text):
        return self._extract_components(text)

    def parse_single_element(self, text):
        return self._parse_single_element(text)

    def __init__(self, walker=None, glyph_names=None):
        """Optional :class:`GsubResolutionWalker` for medi/init yeh decomposition.

        ``glyph_names`` is the font's **drawn** glyph set (never the
        GOADB-active one). When supplied, a decoded ``.f`` form the font never
        drew falls back to its bare base — see
        ``_BodyParseEngine._suppress_absent_final``.
        """
        self.walker = walker
        self.parse_error = None
        self.parse_error_code = None
        self.glyph_names = frozenset(glyph_names) if glyph_names is not None else None
        self.code_to_letter = {v: k for k, v in LETTER_TO_CODE.items()}
        self.base_to_code = build_friendly_base_to_code(LETTER_TO_CODE, COMPOUND_GLYPH_NAMES)

    def decode(self, anchor_name: str) -> DecodeResult:
        """Decode an anchor name. Non-contextual anchors return is_contextual=False."""
        branches = parse_anchor_branches(anchor_name, walker=self.walker, glyph_names=self.glyph_names)
        if not branches:
            parsed = parse_anchor_body(anchor_name, walker=self.walker, glyph_names=self.glyph_names)
            self.parse_error = parsed.parse_error
            self.parse_error_code = parsed.parse_error_code
            return DecodeResult(is_contextual=False, parse_error=parsed.parse_error, parse_error_code=parsed.parse_error_code)
        err_branch = next((b for b in branches if b.parse_error_code == 'invalid_anchor_suffix'), None)
        if err_branch is None:
            err_branch = next((b for b in branches if b.parse_error), None)
        if err_branch is not None:
            self.parse_error = err_branch.parse_error
            self.parse_error_code = err_branch.parse_error_code
            return DecodeResult(is_contextual=False, parse_error=err_branch.parse_error, parse_error_code=err_branch.parse_error_code)
        self.parse_error = None
        self.parse_error_code = None
        raw_context = anchor_name.split('.', 1)[1]
        refs: List[DecodeAnchorRef] = []
        seen_refs: Set[Tuple[str, str, str]] = set()
        for branch in branches:
            for r in refs_from_body_parse(branch, walker=self.walker, glyph_names=self.glyph_names):
                if len(branches) > 1:
                    key = (r.name, r.role, r.element)
                    if key in seen_refs:
                        continue
                    seen_refs.add(key)
                refs.append(DecodeAnchorRef(name=r.name, role=r.role, element=r.element))
        return DecodeResult(is_contextual=True, base=branches[0].base, raw_context=raw_context, refs=refs)

    def _parse_single_element(self, element: str, *, base_part: str='bottomAR') -> Optional[str]:
        """Parse one element to a friendly glyph name (first glyph, with variant)."""
        if not element or element[0] in '^v' or element.isdigit() or element.startswith('~'):
            return None
        parsed = parse_anchor_body(f'{base_part}.{element}', walker=self.walker, glyph_names=self.glyph_names)
        self.parse_error = parsed.parse_error
        self.parse_error_code = parsed.parse_error_code
        if parsed.parse_error:
            return None
        profile = script_profile_for_base(base_part)
        if not profile.has_joining:
            refs = refs_from_body_parse(parsed)
            return refs[0].name if refs else profile.code_to_glyph.get(element)
        try:
            return self._engine(profile.tag)._parse_single_element(element)
        except _BodyParseError as exc:
            self.parse_error = str(exc)
            self.parse_error_code = exc.code
            return None

    def _extract_components(self, element: str):
        return self._engine()._extract_components(element)

    @staticmethod
    def _extract_position_marker(text: str):
        return _BodyParseEngine._extract_position_marker(text)

    @staticmethod
    def _is_letter_code(variant: str) -> bool:
        return _BodyParseEngine._is_letter_code_for_script(variant)

    @staticmethod
    def _decode_following_from_hyphen(hyphen_variant: str, host_letter_code: str) -> bool:
        return bool(hyphen_variant and AnchorContextDecoder._is_letter_code(hyphen_variant))

    def _host_context_variant(self, hyphen_variant: Optional[str], host_letter_code: str) -> Optional[str]:
        return hyphen_variant

    def _following_glyph_names(self, hyphen_variant: str, host_letter_code: str, host_position: Optional[str], host_glyph: Optional[str]) -> List[str]:
        return self._engine()._following_glyph_names(hyphen_variant, host_letter_code, host_position, host_glyph)

    def _decode_following_glyph(self, variant: str) -> Optional[str]:
        return self._engine()._decode_following_glyph(variant)

    def build_glyph_name(self, letter_code: str, position: Optional[str], variant: Optional[str]) -> Optional[str]:
        return self._engine().build_glyph_name(letter_code, position, variant)

    def encode_glyph(self, glyph_name: str, *, script: Optional[str]=None) -> Optional[str]:
        """Inverse of ``build_glyph_name``: a friendly glyph name -> context token.

        ``arKaf.m-M-1`` -> ``Km1-M``; ``arKeheh.f`` -> ``K2f``;
        ``arBeh0.m-B-t`` -> ``B0mt-B``. Returns None when the name is not an
        encodable glyph for the active script profile. The result is the token
        spelling that ``decode``/``_parse_single_element`` maps back to
        ``glyph_name`` (verified by the caller via a round-trip check).
        """
        if script is not None:
            profile = get_script_profile(script)
            if not profile.has_joining:
                return profile.letter_to_code.get(glyph_name)
        else:
            for profile in SCRIPT_PROFILES.values():
                if not profile.has_joining and glyph_name in profile.letter_to_code:
                    return profile.letter_to_code[glyph_name]
        for code, positions in IRREGULAR_POSITIONAL_GLYPHS.items():
            if glyph_name == positions[None]:
                return code + 'l'
        if not glyph_name.startswith(('ar', 'ks')):
            return None
        rest = glyph_name[2:] if glyph_name.startswith('ar') else glyph_name
        variant_index = None
        idx = re.search('-(\\d+|t)$', rest)
        if idx:
            variant_index = idx.group(1)
            rest = rest[:idx.start()]
        following = None
        if '-' in rest:
            head, following = rest.split('-', 1)
        else:
            head = rest
        if '.' in head:
            base, position = head.split('.', 1)
        else:
            base, position = (head, '')
        if position and position not in POSITION_MARKERS:
            return None
        code = get_letter_code_for_glyph_name('ar' + base)
        if not code:
            return None
        if not position:
            position = 'l'
        token = f"{code}{position}{variant_index or ''}"
        if following:
            token += f'-{following}'
        return token

    def rewrite_anchor_name(self, anchor_name: str, repoint: 'dict') -> 'tuple':
        """Rewrite an anchor name, repointing tokens whose decoded primary glyph
        is a key in ``repoint`` (glyph -> target glyph) to the target's token.

        Duplicate inline ``:`` members produced by a rewrite are collapsed
        (order-preserving). Returns ``(new_name, changed)``; for a non-contextual
        name returns ``(anchor_name, False)``. The caller should round-trip
        verify the result with ``decode``.
        """
        if '.' not in anchor_name:
            return (anchor_name, False)
        base_part, ctx = anchor_name.split('.', 1)
        if not ctx_base_re().match(base_part) or not ctx:
            return (anchor_name, False)
        parsed = parse_anchor_body(anchor_name)
        if parsed.parse_error:
            raise ValueError(parsed.parse_error)
        body = ctx
        changed = False
        out_segments = []
        for segment in body.split('*'):
            out_elements = []
            for elem in segment.split('+'):
                new_elem, ch = self._rewrite_element(elem, repoint, base_part=base_part)
                out_elements.append(new_elem)
                changed = changed or ch
            out_segments.append('+'.join(out_elements))
        return (f"{base_part}.{'*'.join(out_segments)}", changed)

    def _rewrite_element(self, elem: str, repoint: 'dict', *, base_part: str='bottomAR') -> 'tuple':
        if not elem or elem[0] in '^v':
            return (elem, False)
        trailing = ''
        core = elem
        mark_match = _TRAILING_MARK_RE.search(elem)
        if mark_match:
            trailing = mark_match.group(1)
            core = elem[:mark_match.start()]
        if core.startswith('~'):
            return (elem, False)
        script = script_tag_for_base(base_part)
        parts = core.split(':')
        new_parts: List[str] = []
        changed = False
        for part in parts:
            stripped = part.strip()
            if not stripped:
                new_parts.append(part)
                continue
            glyph = self._parse_single_element(stripped, base_part=base_part)
            if glyph and glyph in repoint:
                new_part, part_changed = self._rewrite_part(stripped, glyph, repoint[glyph], script=script)
                if part_changed:
                    new_parts.append(new_part)
                    changed = True
                    continue
            new_parts.append(stripped)
        seen: set = set()
        dedup: List[str] = []
        for p in new_parts:
            if p not in seen:
                seen.add(p)
                dedup.append(p)
        if len(dedup) != len(new_parts):
            changed = True
        return (':'.join(dedup) + trailing, changed)

    @staticmethod
    def _glyph_context_suffix(glyph_name: str) -> Optional[str]:
        """Context suffix on the host glyph after its position (``arBeh0.m-A`` -> ``Af``)."""
        if '.' not in glyph_name:
            return None
        tail = glyph_name.split('.', 1)[1]
        if '-' in tail:
            return tail.rsplit('-', 1)[-1]
        return tail if tail in POSITION_MARKERS else None

    def _rewrite_part(self, part: str, old_glyph: str, target_glyph: str, *, script: Optional[str]=None) -> 'tuple':
        """Rewrite one ``:`` member, preserving a letter-code hyphen suffix when present."""
        if script is not None and not get_script_profile(script).has_joining:
            enc = self.encode_glyph(target_glyph, script=script)
            if enc and enc != part:
                return (enc, True)
            return (part, False)
        letter_code, position, hyphen_variant, variant_index = self._extract_components(part)
        if hyphen_variant and self._is_letter_code(hyphen_variant):
            host_sfx = self._glyph_context_suffix(target_glyph)
            host_var = self._host_context_variant(hyphen_variant, letter_code)
            enc = self.encode_glyph(target_glyph, script=script)
            if enc and enc != part and host_sfx and (host_sfx not in (hyphen_variant, host_var or '')):
                _, _, enc_hyphen, _ = self._extract_components(enc)
                if enc_hyphen and len(enc_hyphen) >= len(hyphen_variant):
                    return (enc, True)
            return (part, False)
        enc = self.encode_glyph(target_glyph, script=script)
        if enc and enc != part:
            return (enc, True)
        return (part, False)

def decode_anchor_references(anchor_name: str) -> DecodeResult:
    """Convenience wrapper: decode a single anchor name."""
    return AnchorContextDecoder().decode(anchor_name)

def is_connection_code(code: str) -> bool:
    """True for a letter code with an optional position marker (``B``, ``Ef``).

    Narrower than ``letter_codes.is_valid_context_code``, which also admits
    ``SPECIAL_MARKERS`` (``t``, ``X``) — neither of which is nameable in the
    connection-code slot. See ``encode_context_token``.
    """
    if is_valid_letter_code(code):
        return True
    base, position = decompose_context_code(code)
    return is_valid_letter_code(base) and position in POSITION_MARKERS

def encode_context_token(friendly: str) -> Optional[str]:
    """Encode a production glyph name into an anchor context token, or ``None``.

    Examples: ``arLam.m-B`` -> ``Lm-B``; ``arReh.f`` -> ``Rf``.

    Trailing variant indexes (``t``, ``1``, ``2``) move directly onto the
    position marker rather than staying hyphen-separated: ``arBeh0.m-B-t`` ->
    ``B0mt-B`` and ``arYehTail.f-1`` -> ``Ytf1``. Connection codes stay
    verbatim after the hyphen (``arAin.m-Mf`` -> ``Om-Mf``).

    Returns ``None`` when the base has no registered letter code, the suffix
    uses an unsupported marker, or the hyphen part is ``-X`` (unenumerated
    glyph-name context, which anchor tokens cannot represent).
    """
    base, _, suffix = friendly.partition('.')
    code = get_letter_code_for_glyph_name(base)
    if not code:
        return None
    if not suffix:
        return code
    head, _, rest = suffix.partition('-')
    if head not in POSITION_TO_FEATURE:
        return None
    variant_index = ''
    if rest:
        remainder, _, tail = rest.rpartition('-')
        if tail in VARIANT_INDEXES:
            rest, variant_index = (remainder, tail)
    if rest and (not is_connection_code(rest)):
        return None
    token = code + head + variant_index
    if rest:
        token += '-' + rest
    return token

def _has_toplevel_whole_chain_or(context_suffix: str) -> bool:
    """Reject pipes in the single-branch preview parser."""
    return '|' in context_suffix

def split_element_core_and_trailing_mark(elem_text: str) -> Tuple[str, Optional[str]]:
    """Split a chain slot into letter core and trailing mark-set/mark-glyph suffix (§11.3.1)."""
    m = _TRAILING_MARK_RE.search(elem_text)
    if m:
        return (elem_text[:m.start()], m.group(1))
    return (elem_text, None)

def strip_trailing_mark_indicator(elem_text: str) -> str:
    """Remove trailing ^/v mark slot from a letter token; do not strip interior digits."""
    core, _ = split_element_core_and_trailing_mark(elem_text)
    return core

@dataclass
class ContextSpec:
    """Single-element preview specification for a contextual anchor."""
    base: str
    context_glyphs: List[str]
    is_before: bool
    has_marks: bool
    original_context: str
    is_inline_class: bool = False
    needs_expansion: bool = False
    is_named_class: bool = False
    named_class_token: str = ''
    named_class_empty: bool = False

@dataclass
class ContextElement:
    """Single slot in a multi-element preview context chain."""
    type: str
    glyph_options: List[str]
    selected_index: int = 0
    is_before: bool = False
    mark_type: Optional[str] = None
    mark_codes: Optional[List[str]] = None
    original_text: str = ''
    is_named_class: bool = False
    named_class_token: str = ''
    named_class_empty: bool = False
    _resolved: bool = False

@dataclass
class MultiElementContextSpec:
    """Multi-element preview context specification split into before/after slots."""
    base: str
    elements: List[ContextElement]
    has_before: bool
    has_after: bool
    original_context: str

    @property
    def before_elements(self) -> List[ContextElement]:
        """Return elements that precede the host glyph."""
        return [e for e in self.elements if e.is_before]

    @property
    def after_elements(self) -> List[ContextElement]:
        """Return elements that follow the host glyph."""
        return [e for e in self.elements if not e.is_before]

def letter_slot_decode_sequence(elem, parser, font=None, selected_index=None, *, expand_followers=False):
    """Return the glyph sequence for one preview letter slot at ``selected_index``."""
    idx = elem.selected_index if selected_index is None else selected_index
    if isinstance(elem, ContextElement) and elem._resolved:
        return [elem.glyph_options[idx]] if 0 <= idx < len(elem.glyph_options) else []
    if getattr(elem, 'is_named_class', False):
        if getattr(elem, 'named_class_empty', False):
            return []
        return [elem.glyph_options[idx]] if elem.glyph_options and idx < len(elem.glyph_options) else []
    core, _ = split_element_core_and_trailing_mark(elem.original_text or '')
    if ':' in core:
        parts = [part.strip() for part in core.split(':') if part.strip()]
        slot_text = parts[idx] if idx < len(parts) else parts[0] if parts else ''
    else:
        slot_text = core
    if slot_text:
        if expand_followers:
            expanded = parser._parse_and_expand_element(slot_text, font=font)
            if expanded:
                return list(expanded)
        glyph = parser._parse_single_element(slot_text)
        if glyph:
            return [glyph]
    return [elem.glyph_options[idx]] if elem.glyph_options and idx < len(elem.glyph_options) else []

class PreviewGrammar:
    """Shared lexical context parsing for bundle preview adapters.

    Element, component, and glyph-name parsing delegates directly to
    ``_BodyParseEngine``; subclasses should not override ``_is_letter_code``,
    ``_host_context_variant``, or ``build_glyph_name`` expecting
    ``_parse_single_element`` to dispatch through them.
    """

    def extract_position_marker(self, text):
        return self._extract_position_marker(text)

    def decode_following_glyph(self, variant):
        return self._decode_following_glyph(variant)

    def decode_following_from_hyphen(self, *args, **kwargs):
        return self._decode_following_from_hyphen(*args, **kwargs)

    def is_letter_code(self, code):
        return self._is_letter_code(code)

    def parse_single_element(self, text):
        return self._parse_single_element(text)

    def parse_and_expand_element(self, text, font=None):
        return self._parse_and_expand_element(text, font=font)

    def parse_context(self, anchor_name: str) -> Optional[ContextSpec]:
        """
            Parse anchor name into context specification.

            Args:
                anchor_name: e.g., "topAR.Km-M", "bottomAR.Of", "topAR.Dt:Dh*".

            Returns:
                ContextSpec or None if not a contextual anchor
            """
        if not self._validate_anchor_suffix(anchor_name):
            return None
        if self._preview_debug:
            self._parser_logger.debug(f'[CONTEXT-PARSER] Parsing anchor: {anchor_name}')
        if 'AR.' not in anchor_name:
            if self._preview_debug:
                self._parser_logger.debug(f'[CONTEXT-PARSER] Not contextual (no AR.): {anchor_name}')
            return None
        parts = anchor_name.split('.', 1)
        if len(parts) != 2:
            return None
        base = parts[0]
        context_suffix = parts[1]
        if self._preview_debug:
            self._parser_logger.debug(f'[CONTEXT-PARSER] Base: {base}, Context: {context_suffix}')
        if _has_toplevel_whole_chain_or(context_suffix):
            if self._preview_debug:
                self._parser_logger.debug(f'[CONTEXT-PARSER] Top-level | not previewable: {anchor_name}')
            return None
        is_before = context_suffix.endswith('*')
        if is_before:
            context_suffix = context_suffix[:-1]
        context_suffix = normalize_abutted_plus_aliases(context_suffix)
        has_marks = '^' in context_suffix or 'v' in context_suffix
        context_glyphs, is_inline_class = self._parse_context_elements(context_suffix)
        is_named_class = bool(is_inline_class and len(context_glyphs) == 1 and str(context_glyphs[0]).startswith('~'))
        named_class_token = context_glyphs[0] if is_named_class else ''
        if not context_glyphs and (not is_named_class):
            if self._preview_debug:
                self._parser_logger.debug(f'[CONTEXT-PARSER] No glyphs parsed from: {context_suffix}')
            return None
        needs_expansion = not (is_inline_class and is_before)
        spec = ContextSpec(base=base, context_glyphs=context_glyphs, is_before=is_before, has_marks=has_marks, original_context=context_suffix, is_inline_class=is_inline_class, needs_expansion=needs_expansion, is_named_class=is_named_class, named_class_token=named_class_token)
        if self._preview_debug:
            self._parser_logger.debug(f'[CONTEXT-PARSER] ✓ Parsed: {spec}')
        return spec

    def parse_multi_element_context(self, anchor_name: str) -> Optional['MultiElementContextSpec']:
        """
            Parse anchor name into multi-element context specification (Phase 6).

            Args:
                anchor_name: e.g., "topAR.F0m-A^+Km-M:Km-Mf^", "bottomAR.B0i-Y*v2:3".

            Returns:
                MultiElementContextSpec with full element chain, or None if not contextual

            Examples:
                topAR.F0m-A^+Km-M:Km-Mf^ → 4 elements:
                    1. Letter: F0m-A → arFeh0.m-A
                    2. Mark: ^ → arFatha (top mark)
                    3. Letter: Km-M:Km-Mf → [arKaf.m-M, arKaf.m-Mf] (inline class)
                    4. Mark: ^ → arFatha (top mark)

                bottomAR.B0i-Y*v2:3 → 2 elements:
                    1. Letter (before): B0i-Y → arBeh0.i-Y
                    2. Mark (after): v2:3 → arKasra (bottom mark, codes 2,3)

            """
        if not self._validate_anchor_suffix(anchor_name):
            return None
        if self._multi_element_debug:
            self._parser_logger.debug(f'[MULTI-ELEM] ========== PARSING: {anchor_name} ==========')
        if 'AR.' not in anchor_name:
            return None
        parts = anchor_name.split('.', 1)
        if len(parts) != 2:
            return None
        base = parts[0]
        context_suffix = parts[1]
        if self._multi_element_debug:
            self._parser_logger.debug(f'[MULTI-ELEM] Base: {base}')
            self._parser_logger.debug(f'[MULTI-ELEM] Context suffix: {context_suffix}')
        if _has_toplevel_whole_chain_or(context_suffix):
            if self._multi_element_debug:
                self._parser_logger.debug(f'[MULTI-ELEM] Top-level | not previewable: {anchor_name}')
            return None
        context_suffix = normalize_abutted_plus_aliases(context_suffix)
        if '*' in context_suffix:
            parts = context_suffix.split('*')
            before_text = parts[0] if parts[0] else None
            after_text = parts[1] if len(parts) > 1 and parts[1] else None
        else:
            before_text = None
            after_text = context_suffix
        if self._multi_element_debug:
            self._parser_logger.debug(f"[MULTI-ELEM] Before '*': {before_text}")
            self._parser_logger.debug(f"[MULTI-ELEM] After '*': {after_text}")
        elements = []
        if before_text:
            before_elements = self._parse_element_chain(before_text, is_before=True)
            elements.extend(before_elements)
            if self._multi_element_debug:
                self._parser_logger.debug(f'[MULTI-ELEM] Parsed {len(before_elements)} BEFORE elements')
        if after_text:
            after_elements = self._parse_element_chain(after_text, is_before=False)
            elements.extend(after_elements)
            if self._multi_element_debug:
                self._parser_logger.debug(f'[MULTI-ELEM] Parsed {len(after_elements)} AFTER elements')
        if not elements:
            if self._multi_element_debug:
                self._parser_logger.debug(f'[MULTI-ELEM] No elements parsed, returning None')
            return None
        spec = MultiElementContextSpec(base=base, elements=elements, has_before=before_text is not None, has_after=after_text is not None, original_context=context_suffix)
        if self._multi_element_debug:
            self._parser_logger.debug(f'[MULTI-ELEM] ✓ Created spec with {len(elements)} total elements')
            self._parser_logger.debug(f'[MULTI-ELEM] ========== PARSING COMPLETE ==========')
        return spec

    def _parse_element_chain(self, chain_text: str, is_before: bool) -> List[ContextElement]:
        """
            Parse a chain of elements separated by +.

            Args:
                chain_text: e.g., "F0m-A^+Km-M:Km-Mf^"
                is_before: True if these elements are before current glyph

            Returns:
                List of ContextElement objects
            """
        if self._multi_element_debug:
            self._parser_logger.debug(f"[MULTI-ELEM] _parse_element_chain: '{chain_text}' (is_before={is_before})")
        elements = []
        chain_text = normalize_abutted_plus_aliases(chain_text)
        raw_elements = chain_text.split('+')
        if self._multi_element_debug:
            self._parser_logger.debug(f'[MULTI-ELEM] Split into {len(raw_elements)} raw elements: {raw_elements}')
        for i, elem_text in enumerate(raw_elements):
            elem_text = elem_text.strip()
            if not elem_text:
                continue
            if self._multi_element_debug:
                self._parser_logger.debug(f"[MULTI-ELEM] --- Element {i}: '{elem_text}' ---")
            if elem_text.startswith('^') or elem_text.startswith('v'):
                mark_elem = self._parse_mark_element(elem_text, is_before)
                if mark_elem:
                    elements.append(mark_elem)
                    if self._multi_element_debug:
                        self._parser_logger.debug(f'[MULTI-ELEM] ✓ Mark element: {mark_elem.mark_type}, codes: {mark_elem.mark_codes}')
            else:
                slot_elems = self._parse_slot_elements(elem_text, is_before)
                elements.extend(slot_elems)
                if self._multi_element_debug and slot_elems:
                    self._parser_logger.debug(f'[MULTI-ELEM] ✓ Slot elements: {[e.type for e in slot_elems]}')
        return elements

    def _parse_mark_element(self, elem_text: str, is_before: bool) -> Optional[ContextElement]:
        """
            Parse mark indicator into ContextElement.

            Args:
                elem_text: e.g., "^", "^3", "^2:3", "v", "v2:3"
                is_before: Position relative to current glyph

            Returns:
                ContextElement for mark, or None if invalid
            """
        mark_type = elem_text[0]
        codes_text = elem_text[1:]
        if codes_text:
            if ':' in codes_text:
                mark_codes = codes_text.split(':')
            else:
                mark_codes = [codes_text]
        else:
            mark_codes = None
        if self._multi_element_debug:
            self._parser_logger.debug(f'[MULTI-ELEM] Mark parsed: type={mark_type}, codes={mark_codes}')
        return ContextElement(type='mark', glyph_options=[], selected_index=0, is_before=is_before, mark_type=mark_type, mark_codes=mark_codes, original_text=elem_text)

    def _parse_slot_elements(self, elem_text: str, is_before: bool) -> List[ContextElement]:
        """
            Parse one ``+``-separated chain slot into letter and optional mark elements.

            Abutted mark-set notation (``Hm-Ssv``, ``Hm-Hv``, ``B0m-Bv``) decodes as
            letter core + separate mark ``ContextElement`` — mirroring
            ``_BodyParseEngine._parse_element`` (§11.3.1).
            """
        if self._multi_element_debug:
            self._parser_logger.debug(f"[MULTI-ELEM] Parsing slot: '{elem_text}'")
        core, trailing_mark = split_element_core_and_trailing_mark(elem_text)
        elements: List[ContextElement] = []
        if core.startswith('~'):
            elements.append(ContextElement(type='letter', glyph_options=[], selected_index=0, is_before=is_before, mark_type=None, mark_codes=None, original_text=elem_text, is_named_class=True, named_class_token=core))
        elif ':' in core:
            inline_parts = core.split(':')
            glyph_options = []
            for part in inline_parts:
                part = part.strip()
                if not part:
                    continue
                part_core, _ = split_element_core_and_trailing_mark(part)
                glyph = self._parse_single_element(part_core)
                if glyph:
                    glyph_options.append(glyph)
            if self._multi_element_debug:
                self._parser_logger.debug(f'[MULTI-ELEM] Inline class parsed: {len(glyph_options)} options: {glyph_options}')
            if glyph_options:
                elements.append(ContextElement(type='letter', glyph_options=glyph_options, selected_index=0, is_before=is_before, mark_type=None, mark_codes=None, original_text=elem_text))
        else:
            glyph = self._parse_single_element(core)
            if glyph:
                if self._multi_element_debug:
                    self._parser_logger.debug(f'[MULTI-ELEM] Single letter parsed: {glyph}')
                elements.append(ContextElement(type='letter', glyph_options=[glyph], selected_index=0, is_before=is_before, mark_type=None, mark_codes=None, original_text=elem_text))
        if trailing_mark:
            mark_elem = self._parse_mark_element(trailing_mark, is_before)
            if mark_elem:
                elements.append(mark_elem)
        return elements

    def _parse_context_elements(self, context_suffix: str) -> Tuple[List[str], bool]:
        """
            Parse context suffix into production glyph names.

            CRITICAL (Dec 5, 2025):
            - Variant expansion ONLY on LAST element
            - Inline classes return alternatives (no expansion during parsing)
            - Full chain parsing (all + elements)

            Args:
                context_suffix: e.g., "Km-M", "O:E", "Km+Lm-E"

            Returns:
                Tuple of (glyph_list, is_inline_class)
                - glyph_list: Production names
                - is_inline_class: True if glyphs are alternatives, False if chain/single
            """
        context_suffix = normalize_abutted_plus_aliases(context_suffix)
        body_core, _ = split_element_core_and_trailing_mark(context_suffix)
        if body_core.startswith('~') and '+' not in context_suffix and (':' not in context_suffix):
            self._console_debug(f'[PARSER] Named class detected (no expansion): {context_suffix}')
            return ([body_core], True)
        if '+' in context_suffix:
            self._console_debug(f'[PARSER] Chain detected: {context_suffix}')
            elements = context_suffix.split('+')
            glyphs = []
            has_end_inline_class = False
            for i, elem in enumerate(elements):
                is_last = i == len(elements) - 1
                core, _ = split_element_core_and_trailing_mark(elem)
                if ':' in core:
                    options = core.split(':')
                    if is_last:
                        self._console_debug(f'[PARSER] Last element is inline class: {elem} (alternatives, no expansion)')
                        for opt in options:
                            opt_core, _ = split_element_core_and_trailing_mark(opt)
                            glyph = self._parse_single_element(opt_core)
                            if glyph:
                                glyphs.append(glyph)
                        has_end_inline_class = True
                    else:
                        self._console_debug(f'[PARSER] Intermediate inline class: {elem} (first option only)')
                        first_core, _ = split_element_core_and_trailing_mark(options[0])
                        glyph = self._parse_single_element(first_core)
                        if glyph:
                            glyphs.append(glyph)
                elif is_last:
                    self._console_debug(f'[PARSER] Last element in chain: {elem} (will expand)')
                    expanded = self._parse_and_expand_element(elem)
                    glyphs.extend(expanded)
                else:
                    self._console_debug(f'[PARSER] Intermediate element: {elem} (no expansion)')
                    glyph = self._parse_single_element(core)
                    if glyph:
                        glyphs.append(glyph)
            return (glyphs, has_end_inline_class)
        if ':' in context_suffix:
            self._console_debug(f'[PARSER] Inline class detected (no expansion): {context_suffix}')
            body_core, _ = split_element_core_and_trailing_mark(context_suffix)
            elements = body_core.split(':')
            glyphs = []
            for elem in elements:
                elem_core, _ = split_element_core_and_trailing_mark(elem)
                glyph = self._parse_single_element(elem_core)
                if glyph:
                    glyphs.append(glyph)
            return (glyphs, True)
        self._console_debug(f'[PARSER] Single element: {context_suffix} (will expand)')
        expanded = self._parse_and_expand_element(context_suffix)
        return (expanded, False)

    def _parse_and_expand_element(self, element: str, font=None) -> List[str]:
        """
            Parse element and expand if variant suffix encodes following glyph.

            CRITICAL: Variant suffixes serve dual purpose:
            1. Variant of first glyph (e.g., arAin.m-M)
            2. Indication of following glyph (e.g., -M → arMeem)

            Args:
                element: e.g., "Om-M", "Om-Mf", "Km"

            Returns:
                List of production names: ["arAin.m-M", "arMeem"] or ["arKaf.m"]
            """
        core, _ = split_element_core_and_trailing_mark(element)
        first_glyph = self._parse_single_element(core)
        if not first_glyph:
            return []
        letter_code, position, variant, variant_index = self._extract_components(core)
        if variant and self._is_letter_code(variant):
            if self._decode_following_from_hyphen(variant, letter_code):
                self._console_debug(f'[PARSER] Variant suffix detected: -{variant}')
                followers = self._following_glyph_names(variant, letter_code, position, first_glyph, font=font)
                if followers:
                    self._console_debug(f'[PARSER] First glyph: {first_glyph}; followers: {followers}')
                    return [first_glyph] + followers
                following_glyph = self._decode_following_glyph(variant)
                if following_glyph:
                    self._console_debug(f'[PARSER] First glyph: {first_glyph}; follower (lexical): {following_glyph}')
                    return [first_glyph, following_glyph]
        return [first_glyph]

    def _engine(self) -> _BodyParseEngine:
        gn = getattr(self, 'glyph_names', None)
        cached = getattr(self, '_cached_body_engine', None)
        if cached is not None:
            if gn is None and cached.glyph_names is None:
                return cached
            if gn is not None and cached.glyph_names is not None and (gn is cached.glyph_names or cached.glyph_names == gn):
                return cached
        engine = _BodyParseEngine(glyph_names=gn)
        self._cached_body_engine = engine
        return engine

    def _decode_following_from_hyphen(self, hyphen_variant: str, host_letter_code: str) -> bool:
        """Whether a hyphen letter-code suffix adds a following glyph (§11.3.3)."""
        return bool(hyphen_variant and self._is_letter_code(hyphen_variant))

    def _host_context_variant(self, hyphen_variant: Optional[str], host_letter_code: str) -> Optional[str]:
        """Host calt suffix: append hyphen token verbatim (§11.3.3)."""
        return hyphen_variant

    def _is_letter_code(self, variant: str) -> bool:
        return _BodyParseEngine._is_letter_code_for_script(variant)

    def _decode_following_glyph(self, variant: str) -> Optional[str]:
        return self._engine()._decode_following_glyph(variant)

    def _extract_position_marker(self, text: str) -> Tuple[str, Optional[str]]:
        return _BodyParseEngine._extract_position_marker(text)

    def _validate_anchor_suffix(self, anchor_name: str) -> bool:
        self.parse_error = None
        self.parse_error_code = None
        glyph_names = getattr(self, 'glyph_names', None)
        for parsed in parse_anchor_branches(anchor_name, glyph_names=glyph_names):
            if parsed.parse_error_code in ('invalid_anchor_suffix', 'retired_lookupflag_prefix'):
                self.parse_error = parsed.parse_error
                self.parse_error_code = parsed.parse_error_code
                return False
        return True

    def _parse_single_element(self, element: str) -> Optional[str]:
        """Parse a single context element into a production name (first glyph only)."""
        self._console_debug(f"[PARSER] _parse_single_element: '{element}'")
        if not self._validate_anchor_suffix(f'bottomAR.{element}'):
            return None
        if not element or element[0] in '^v' or element.isdigit() or element.startswith('~'):
            return None
        try:
            glyph_name = self._engine()._parse_single_element(element)
        except _BodyParseError as exc:
            self.parse_error = str(exc)
            self.parse_error_code = exc.code
            glyph_name = None
        if self._preview_debug:
            if glyph_name:
                self._parser_logger.debug(f'[CONTEXT-PARSER] {element} → {glyph_name}')
            else:
                self._parser_logger.debug(f'[CONTEXT-PARSER] {element} → (failed to build glyph name)')
        return glyph_name

    def _extract_components(self, element: str) -> tuple:
        return self._engine()._extract_components(element)

    def build_glyph_name(self, letter_code: str, position: Optional[str], variant: Optional[str]) -> Optional[str]:
        return self._engine().build_glyph_name(letter_code, position, variant)

def split_element_mark(element: str) -> Tuple[str, str]:
    """Return ``(core, trailing_mark_suffix)`` per PRODUCTION_NAMES_GUIDE §11.3."""
    mark_match = _TRAILING_MARK_RE.search(element)
    if not mark_match:
        return (element, '')
    return (element[:mark_match.start()], mark_match.group(1))

def split_chain_and_mark_chain(core: str) -> Tuple[str, str]:
    """Split element core into ``(chain_before_star, mark_chain_after_star)``."""
    if '*' in core:
        chain, mark_chain = core.split('*', 1)
        return (chain, mark_chain)
    return (core, '')

def colon_in_inline_or_chain(body: str) -> bool:
    """True when ``:`` separates inline OR members, not mark-chain ``*v2:3`` tails."""
    for segment in body.split('+'):
        for star_part in segment.split('*'):
            chain = star_part
            mark_match = _TRAILING_MARK_RE.search(chain)
            if mark_match:
                chain = chain[:mark_match.start()]
            if ':' in chain:
                return True
    return False

def context_body(anchor_name: str, raw_context: Optional[str]) -> str:
    """Return the context string after ``baseAR.``."""
    return raw_context if raw_context else anchor_name.split('.', 1)[-1]

def context_has_inline_or_colon(anchor_name: str, raw_context: Optional[str]) -> bool:
    return colon_in_inline_or_chain(context_body(anchor_name, raw_context))

def atoms_for_slot_element(elem: str) -> FrozenSet[str]:
    """Split one ``+`` chain slot into atomic context tokens (``:`` OR members).

    Contract: ``elem`` is a single slot — callers must ``.split("+")`` first.
    Passing a full anchor body flattens the chain into a cross-product OR
    (see §11.3.6 / §11.3.8).
    """
    elem = elem.strip()
    assert '+' not in elem, f'atoms_for_slot_element expects a single slot, got {elem!r}'
    if not elem:
        return frozenset()
    if ':' in elem and colon_in_inline_or_chain(elem):
        return frozenset(elem.split(':'))
    return frozenset({elem})

def follow_code_from_hyphen(hyphen_token: str, decoder: Any) -> Optional[str]:
    """Return ``Y`` when a hyphen token names the yeh follower family (§11.3 / R3)."""
    if hyphen_token == 'Y':
        return 'Y'
    stem, _ = decoder._extract_position_marker(hyphen_token)
    if stem == 'Y' and stem in decoder.code_to_letter:
        return 'Y'
    return None

def _inline_member_texts(text):
    return tuple((part.strip() for part in text.split(':') if part.strip()))

def atom_lead(atom):
    """Return the leading code used by follower plausibility comparisons."""
    lead = atom.split('-', 1)[0].lstrip('~^')
    while lead and lead[-1].isdigit():
        lead = lead[:-1]
    return lead

def _has_position_star(anchor_name):
    return '*' in anchor_name.partition('.')[2]
MARK_SET_SLOTS = frozenset({'v', '^', 'v-', '^-'})

def _implies_final_token(penultimate, last):
    _, separator, suffix = penultimate.partition('-')
    return bool(separator) and suffix == last

def join_chain_tokens(tokens):
    if not tokens:
        return ''
    out = [tokens[0]]
    for previous, current in zip(tokens, tokens[1:]):
        separator = '' if previous in MARK_SET_SLOTS or current in MARK_SET_SLOTS else '+'
        out.append(separator + current)
    return ''.join(out)

def _rebuild_context_token(code, position, variant, trailing):
    suffix = f'-{variant}' if variant is not None else ''
    return f"{code}{position or ''}{suffix}{trailing}"

def _build_legacy_context_string(codes):
    if not codes:
        return ''
    if all((code.isdigit() for code in codes)):
        return ':'.join(codes)
    result, ends_with_mark = ([], [])
    index = 0
    while index < len(codes):
        code = codes[index]
        if code in ('^', 'v'):
            end = index + 1
            while end < len(codes) and codes[end].isdigit():
                end += 1
            token = code + ':'.join(codes[index + 1:end])
            if result:
                result[-1] += token
                ends_with_mark[-1] = True
            else:
                result.append(token)
                ends_with_mark.append(True)
            index = end
        else:
            result.append(code)
            ends_with_mark.append(False)
            index += 1
    return ''.join((('' if index == 0 or ends_with_mark[index - 1] else '+') + code for index, code in enumerate(result)))

def has_retired_lookupflag_prefix(anchor_name):
    """Detect invalid lookupflag prefixes before splitting whole-chain OR."""
    return anchor_name.partition('.')[2].startswith(('v|', '^|'))

def _signature_slot_parts(text):
    assert '+' not in text, f'_slot_text_fragment expects a single slot, got {text!r}'
    parts = (part.strip() for part in text.split(':')) if ':' in text else (text,)
    return tuple(((core, tail or None) for part in parts if part for core, tail in (split_element_mark(part),)))

def _signature_letter_parts(text):
    return (text, '') if text.startswith('~') else (None, text.replace('-', ''))

def _signature_mark_parts(token):
    if token in ('v', '^'):
        return ('bare', token, ())
    if token in ('v-', '^-'):
        return ('narrowed', token[0], ())
    if token and token[0] in 'v^' and (len(token) > 1):
        return ('codes', token[0], tuple(token[1:].split(':')))
    return ('none', None, ())

def body_segments(anchor_name):
    """Return one branch's before and after segments, preserving the host boundary."""
    context = anchor_name.partition('.')[2]
    return tuple(context.split('*', 1)) if '*' in context else ('', context)

def _split_chain_slots(segment):
    return tuple((part.strip() for part in segment.split('+') if part.strip()))

def slot_texts(base, segment):
    """Return parsed slot texts, with the legacy split fallback on parse errors."""
    if not segment:
        return []
    parsed = parse_anchor_body(f'{base}.{segment}')
    if parsed.parse_error:
        return segment.split('+')
    return [element.original_text for element in (*parsed.before_star, *parsed.after_star)]

def _audit_token_parts(token):
    passthrough = not token or token[0] in '^v' or token.startswith('~') or is_mark_literal_token(token)
    if passthrough:
        return (True, '', None)
    parsed = parse_anchor_body(f'bottomAR.{token}')
    if parsed.parse_error or not parsed.before_star:
        return (False, '', None)
    mark = parsed.before_star[0].mark
    trailing = mark.indicator or ''
    if mark.codes:
        trailing += ':'.join(mark.codes)
    elif mark.literals:
        trailing += mark.literals[0]
    core = token[:-len(trailing)] if trailing else token
    return (False, trailing, core.partition('-')[2] if '-' in core else None)

def _retained_anchor_name(anchor_name, parsed, before, after):
    left, right = ('+'.join(before), '+'.join(after))
    if not left and (not right):
        return None
    body = f'{left}*{right}' if _has_position_star(anchor_name) else left + right
    return f'{parsed.base}.{body}'

def resolve_audit_element(self, element, *, host_glyph, base, leading_filter):
    """Resolve one audit slot through the caller's decoder, walker and cache."""
    cache_key = f'{host_glyph}|{base}|{leading_filter}|{element}'
    self.cache_lookups += 1
    if cache_key in self._element_cache:
        self.cache_hits += 1
        return self._element_cache[cache_key]
    slot = []
    if element.startswith('~'):
        members = self.expand_class(element)
        slot = tuple(sorted(((glyph, 'class_member') for glyph in members))) or (('undefined_class', element),)
    else:
        result = self.decoder.decode(f'{base}.{element}')
        if result.is_contextual:
            for ref in result.refs:
                if ref.role == 'named_class':
                    members = self.expand_class(ref.name)
                    slot.extend(((glyph, 'class_member') for glyph in sorted(members)))
                    if not members:
                        slot.append(('undefined_class', ref.name))
                elif ref.role == 'mark':
                    slot.append((ref.name, 'mark'))
                elif ref.role == 'following':
                    follow_code = self._follow_code_from_hyphen(ref.name.rsplit('-', 1)[-1] if '-' in ref.name else '', self.decoder)
                    if follow_code == self._FOLLOW_Y and host_glyph:
                        code, position, _, _ = self.decoder._extract_components(ref.element)
                        out = self._follower_effective_outputs(self.walker, host_glyph=host_glyph, follow_letter_code=follow_code, host_position=position, host_letter_code=code)
                        if out and out.outputs:
                            slot.extend(((glyph, 'following') for glyph in out.outputs))
                            continue
                    slot.append((ref.name, 'following'))
                else:
                    resolution = self._resolve_absent(ref.name, self.present, self.removed_to_canon, self.walker)
                    target = resolution.target if resolution.resolved else ref.name
                    if self._status_fn(target) in (self._DEAD_CODE, self._ABSENT):
                        slot.append(('unresolved', element))
                    else:
                        slot.append((target, ref.role))
        slot = tuple(sorted(set(slot))) or (('unresolved', element),)
    self._element_cache[cache_key] = slot
    return slot
inline_member_texts = _inline_member_texts
has_position_star = _has_position_star
implies_final_token = _implies_final_token
signature_letter_parts = _signature_letter_parts
signature_mark_parts = _signature_mark_parts
signature_slot_parts = _signature_slot_parts
split_chain_slots = _split_chain_slots
audit_token_parts = _audit_token_parts
rebuild_context_token = _rebuild_context_token
retained_anchor_name = _retained_anchor_name
mark_token = _mark_token
element_seed_glyphs = _element_seed_glyphs
shape_full_chain = _shape_full_chain

@dataclass(frozen=True)
class SidePartition:
    """Anchor body split into before-star and after-star text."""
    before: str
    after: str

def context_order_key(token):
    """Sort key ordering a context token by ``CONTEXT_ORDER`` then spelling."""
    global _CODE_RANK
    if _CODE_RANK is None:
        from .letter_codes import CONTEXT_ORDER
        _CODE_RANK = {code: index for index, code in enumerate(CONTEXT_ORDER)}
    letter = token.split('-', 1)[0] if '-' in token else token
    match = re.match('^([A-Za-z]+[0-9]?)', letter)
    code = match.group(1) if match else letter
    return (_CODE_RANK.get(code, 10000), token)

def sort_or_chain(chain):
    assert '+' not in chain, f'_sort_or_chain expects a single slot, got {chain!r}'
    if ':' not in chain:
        return chain
    return ':'.join(sorted(chain.split(':'), key=context_order_key))

def normalize_segment(segment):
    if not segment:
        return ''
    result = []
    for element in segment.split('+'):
        element = element.strip()
        if not element:
            continue
        core, tail = split_element_mark(element)
        if '*' in core:
            chain, mark_chain = core.split('*', 1)
            result.append(normalize_plus_chain(chain) + '*' + mark_chain + tail)
        else:
            result.append(normalize_plus_chain(core) + tail)
    return '+'.join(result)

def normalize_plus_chain(chain):
    return sort_or_chain(chain) if ':' in chain and colon_in_inline_or_chain(chain) else chain

def strip_leading_filter(context):
    return ('none', context)

def aggregate_trailing_mark(context):
    marks = []
    for segment in context.split('*'):
        for element in segment.split('+'):
            element = element.strip()
            if element:
                _, tail = split_element_mark(element)
                if tail:
                    marks.append(tail)
    return '|'.join(sorted(set(marks), key=lambda mark: (mark[0], mark)))

def sorted_context_body(context):
    before, after = context.split('*', 1) if '*' in context else ('', context)
    left, right = (normalize_segment(before), normalize_segment(after))
    body = left
    if after:
        body = left + '*' + right if left else right
    return (SidePartition(left, right), body)

def member_token_from_body(body):
    if not body or '+' in body or ':' in body:
        return ''
    if '*' in body:
        return body.split('*', 1)[-1].split('+')[0].strip()
    return body.strip()

def or_member_tokens(context):
    segments = context.split('+')
    if len(segments) > 1:
        return None
    tokens = []
    for segment in segments:
        for star_part in segment.split('*'):
            core, mark = split_element_mark(star_part)
            if ':' in core:
                tokens.extend((token + mark for token in core.split(':')))
            elif core:
                tokens.append(core + mark)
    return tokens

def body_tokens(anchor_name):
    if '.' not in anchor_name:
        return set()
    body = anchor_name.split('.', 1)[1]
    tokens = set()
    for segment in body.split('+'):
        for star_part in segment.split('*'):
            core, mark = split_element_mark(star_part)
            if mark and any((character not in '0123456789:' for character in mark[1:])):
                core = star_part
            tokens.update((token.strip() for token in core.split(':') if token.strip()))
    return tokens

@dataclass(frozen=True)
class WriterMarkPolicy:
    """The filter, mismatch and host-input restriction for one parsed branch."""
    filter_class: str
    mismatch: Optional[str]
    narrowed_host_input: Optional[str]
    host_literal: bool
    host_literal_glyphs: Tuple[str, ...]
    host_mark_consumed: bool = False

@lru_cache(maxsize=4096)
def writer_mark_policy(parsed: AnchorBodyParse) -> WriterMarkPolicy:
    """Resolve writer mark policy without shaping or searching for anchor names."""
    family = anchor_stem(parsed.base)
    family_class = f'@MC_{family}'
    expected = STEM_DIRECTION.get('_' + family)
    elements = (*parsed.before_star, *parsed.after_star)
    _, after = semantic_chains(parsed.anchor_name, parsed)
    head = after[0] if after else None
    below = above = False
    directions = set()
    for elem in elements:
        mark = elem.mark
        if mark.indicator == 'v':
            directions.add('below')
        elif mark.indicator == '^':
            directions.add('above')
        if elem is head and mark.scope == 'mark_element' and (mark.codes or mark.literals):
            continue
        if mark.indicator == 'v':
            below = True
        elif mark.indicator == '^':
            above = True
    filter_class = family_class
    if below and (not above):
        filter_class = '@MarksBelow'
    elif above and (not below):
        filter_class = '@MarksAbove'
    mismatch = None
    if expected is not None:
        opposite = 'above' if expected == 'below' else 'below'
        if opposite in directions:
            opposite_class = '@MarksAbove' if opposite == 'above' else '@MarksBelow'
            mismatch = f'{parsed.base} anchor (expected {expected}) has a {opposite}-direction signal ({opposite_class})'
    narrowed_host_input = None
    host_literal = False
    host_literal_glyphs = ()
    host_mark_consumed = bool(head is not None and head.mark.scope == 'mark_element' and (expected is not None or head.mark.codes or head.mark.literals))
    if host_mark_consumed:
        host_literal = bool(head.mark.codes or head.mark.literals)
        if host_literal:
            single = AnchorBodyParse(anchor_name=parsed.anchor_name, base=parsed.base, before_star=(head,), after_star=())
            host_literal_glyphs = tuple((ref.name for ref in refs_from_body_parse(single) if ref.role == 'mark'))
        elif head.mark.narrowed:
            if expected == 'below':
                narrowed_host_input = '@TashkilBelow'
            elif expected == 'above':
                narrowed_host_input = '@TashkilAbove'
    return WriterMarkPolicy(filter_class, mismatch, narrowed_host_input, host_literal, host_literal_glyphs, host_mark_consumed)
