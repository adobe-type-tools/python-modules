"""Shared classifier for overlapping ``com.adobe.type.cKern`` pair paths.

Two independently-authored ``(first, second)`` pair-path keys can both match one
concrete glyph pair in the same chain-contextual lookup named ``RTL_ckern``
in the contextual kern feature. Whether that is
a defect depends on the *shape* of the overlap, not just its existence — this
module is the one place that shape is decided, so a validator message, the
authoring-time collision UI, and the compiled rule order can never independently
disagree about it.

Policy (normative; see the plan this module implements for the full worked
counter-example):

- Rule priority is ``(first_is_group, second_is_group)``, ascending — glyph/glyph
  is most specific, group/group least.
- A nested overlap is valid **only** when the contained path's rank sorts
  strictly earlier than the containing path's. Containment alone is not
  sufficient — a singleton first-side group nested by *coverage* inside a
  second-side group can still have the *broader* path's rank sort first, and
  rank is what the compiled rule order actually obeys, not coverage. Unequal
  ranks alone are not sufficient either, unless the earlier rank belongs to the
  contained span.
- Anything else that can still co-occur — a true crossing, a tied-rank nesting,
  or a nesting whose rank points the wrong way — is unresolved and prohibited.
- Two pair paths with identical coverage (two key spellings for the same glyph
  set) are a tolerated, informational legacy ambiguity: the rank-then-key-
  spelling tie-break compiles deterministically, it just is not more specific.
  This shape is not handled by the collision UI.

The order *within* one pair path's candidate array lives here too
(``_candidate_order_key`` / ``_insert_index_by_specificity``): the RA store
writer (``font_ckern_data.append_candidate``) places a candidate
through the one definition of that position, so there is no second copy to
drift. The deduplication Stage 4 writer was the second caller until it was
retired.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/pair_path_overlap.py
This module is intentionally vendored between the repo tree and the RelationsAdjust.roboFontExt bundle so the extension installs standalone in RoboFont while the CLI/tests still exercise the same logic. Keep both sides in sync.
This is the editable copy. Re-run tools/sync_bundle_mirrors.py in relations-adjust-rf-ext after changing it.
"""
from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, FrozenSet, List, Optional, Protocol, Set, Tuple
try:
    from .ckern_mark_kind import KIND_CLASS_NAMES
except ImportError:
    from .ckern_mark_kind import KIND_CLASS_NAMES
KERN1_PREFIX = 'public.kern1.'
KERN2_PREFIX = 'public.kern2.'
EKERN_RESERVED_PREFIX = 'EKERN_'
VALUE_FIELD_ORDER: Tuple[str, ...] = ('xPlacement', 'yPlacement', 'xAdvance', 'yAdvance')
LENGTH_FIRST_PRIORITY_ENABLED = True
PAIR_PATH_PRIORITY_ENABLED = True

def uses_length_first_priority(requested: Optional[bool]=None) -> bool:
    return LENGTH_FIRST_PRIORITY_ENABLED if requested is None else requested

def uses_pair_path_priority(requested: Optional[bool]=None) -> bool:
    return PAIR_PATH_PRIORITY_ENABLED if requested is None else requested

class RegionMatchLimitError(ValueError):
    """The bounded proof did not reach its fixed point."""

def region_match_masks(specifications, glyphs, is_mark, region, owner=None, *, runs=None, witnesses=None, max_states=None):
    """Reachable context predicates with exact filters and bounded visible-mark padding."""
    alphabet = {}
    for glyph in sorted(glyphs):
        mark = is_mark(glyph)
        if region == 'interior' and (not mark):
            continue
        key = (mark, tuple((tuple((glyph in members for members in tokens)) for tokens, _ in specifications)), tuple((glyph in visible for _, visible in specifications)), (glyph if mark and glyph in runs.components else runs.owner_key(glyph) if not mark else None) if runs is not None else None)
        alphabet.setdefault(key, (glyph, mark))
    transitions = {}

    def advance(specification, state, glyph, mark):
        key = (specification, state, glyph)
        if key in transitions:
            return transitions[key]
        tokens, visible = specification
        if mark and glyph not in visible:
            return state
        following = set()
        for index, padding in state:
            if index == len(tokens):
                following.add((index, 0))
                continue
            if glyph in tokens[index]:
                following.add((index + 1, 0))
            if mark and padding < len(visible):
                following.add((index, padding + 1))
        result = frozenset(following)
        transitions[key] = result
        return result
    initial = (tuple((frozenset({(0, 0)}) for _ in specifications)), runs.start(owner) if runs is not None else None)
    pending, seen = ([initial], {initial})
    paths = {initial: ()} if witnesses is not None else None
    masks = set()
    while pending:
        state, run = pending.pop()
        finished = tuple((advance(spec, s, None, False) for spec, s in zip(specifications, state))) if region == 'interior' else state
        mask = sum((1 << i for i, (spec, s) in enumerate(zip(specifications, finished)) if (len(spec[0]), 0) in s))
        if runs is None or region == 'before' or runs.accepting(run):
            masks.add(mask)
            if witnesses is not None:
                witnesses.setdefault(mask, paths[state, run])
        for glyph, mark in alphabet.values():
            next_run = runs.advance(run, glyph, mark, reverse=region == 'before') if runs else None
            if runs is not None and next_run is None:
                continue
            following = (tuple((advance(spec, s, glyph, mark) for spec, s in zip(specifications, state))), next_run)
            if following not in seen:
                if max_states is not None and len(seen) >= max_states:
                    raise RegionMatchLimitError('Context predicate proof exceeded its state budget')
                seen.add(following)
                pending.append(following)
                if paths is not None:
                    paths[following] = (*paths[state, run], glyph)
    return masks

class NativeSlotView(Protocol):

    @property
    def first(self) -> str:
        ...

    @property
    def second(self) -> str:
        ...

    @property
    def context_tokens(self) -> Tuple[str, ...]:
        ...

def context_priority_key(tokens: Tuple[str, ...]) -> Tuple[int, int]:
    """Authored length and band terms in CONTEXTUAL_KERNING_SPEC.md §2.3."""
    return (-len(tokens), 0 if all((t.startswith(EKERN_RESERVED_PREFIX) for t in tokens)) else 1)

def pair_path_rank(first: str, second: str) -> Tuple[int, int]:
    return (int(first.startswith(KERN1_PREFIX)), int(second.startswith(KERN2_PREFIX)))

def native_slot_priority_key(view: NativeSlotView, canonical_ordinal: Any, *, pair_path_first: Optional[bool]=None) -> Tuple[Any, ...]:
    """The four-term native-slot key; values and emitted padding are absent.

    ``canonical_ordinal`` need only compare like the stored sequence position,
    so a caller may pass a relative position tuple instead of an absolute index.
    """
    if uses_pair_path_priority(pair_path_first):
        length, band = context_priority_key(view.context_tokens)
        return (pair_path_rank(view.first, view.second), length, band, canonical_ordinal)
    return (*context_priority_key(view.context_tokens), pair_path_rank(view.first, view.second), canonical_ordinal)

def active_priority_key(view: NativeSlotView, canonical_ordinal: Any, length_first: Optional[bool]=None, *, pair_path_first: Optional[bool]=None) -> Tuple[Any, ...]:
    """Within-bucket application order under the selected precedence.

    The current order is the ``pair_fallback_keys`` ladder (pair-path rank),
    then stored sequence position, which is what preview's first-match scan does.
    """
    if uses_pair_path_priority(pair_path_first) or uses_length_first_priority(length_first):
        return native_slot_priority_key(view, canonical_ordinal, pair_path_first=pair_path_first)
    return (pair_path_rank(view.first, view.second), canonical_ordinal)

def aligned_context_signature(before: Tuple[str, ...], between: Tuple[str, ...], after: Tuple[str, ...]) -> Tuple[Tuple[str, ...], ...]:
    """Native regions aligned at the pair roles for :func:`_contexts_can_co_occur`.

    Native backtrack slots are stored outermost first; the comparison zips index
    0 against index 0, so the backtrack region is reversed to start at kern1.
    """
    return (tuple(reversed(before)), tuple(between), tuple(after))

class OverlapShape(str, Enum):
    """The classified relationships between overlapping pair paths."""
    EXACT_DUPLICATE = 'exact_duplicate'
    NESTED = 'nested'
    PRIORITY_ORDERED = 'priority_ordered'
    UNRESOLVED = 'unresolved'

@dataclass(frozen=True)
class PairPathSpan:
    """One candidate's overlap-relevant facts: its pair path, coverage, and context.

    A span is deliberately **one candidate**, not one pair path's whole leaf —
    the candidate-level overlap query (``FontContextualKernData.
    check_unresolved_overlap_for_candidate``) and the writer's per-rule pass
    both need to say *which* candidate collided, not just that the leaf did.
    ``first_members``/``second_members`` are resolved glyph sets (a literal key
    resolves to a singleton, a group key to its live membership); they are
    identical across every candidate at one pair path, so a caller that only
    needs the path-level shape (e.g. a pair-path validator) may
    build one representative span per path and hold all context regions empty —
    :func:`classify_pair_path_overlap` never reads them, only the caller that
    computed ``contexts_can_co_occur`` does.
    """
    first_key: str
    second_key: str
    first_members: FrozenSet[str]
    second_members: FrozenSet[str]
    candidate_index: int
    before_context: Tuple[str, ...]
    after_context: Tuple[str, ...]
    between_context: Tuple[str, ...] = ()

    @property
    def context_signature(self) -> Tuple[Tuple[str, ...], ...]:
        """Context regions in authored order around the pair keys."""
        return (self.before_context, self.between_context, self.after_context)

    @property
    def aligned_context_signature(self) -> Tuple[Tuple[str, ...], ...]:
        """Context regions aligned at the pair roles (backtrack nearest-first)."""
        return aligned_context_signature(self.before_context, self.between_context, self.after_context)

    @property
    def pair_path(self) -> str:
        return f'{self.first_key}.{self.second_key}'

def specificity_rank(span: PairPathSpan) -> Tuple[int, int]:
    """``(first_is_group, second_is_group)``, ascending — glyph/glyph first.

    The single implementation every consumer imports rather than re-derives:
    ``emit_ckern.py``'s sort key, ``validator.py``'s messages, and the
    authoring-time collision UI all call this, so they cannot independently
    disagree about which of two overlapping paths the compiled font treats as
    more specific.
    """
    return pair_path_rank(span.first_key, span.second_key)

def span_priority_key(span: PairPathSpan, canonical_ordinal: Any, *, pair_path_first: Optional[bool]=None) -> Tuple[Any, ...]:
    context = context_priority_key(span.before_context + span.between_context + span.after_context)
    if uses_pair_path_priority(pair_path_first):
        return (specificity_rank(span), *context, canonical_ordinal)
    return (*context, specificity_rank(span), canonical_ordinal)

@dataclass(frozen=True)
class PairPathOverlap:
    """The classified relationship between two spans that do overlap.

    ``winner``/``loser`` are set for :attr:`OverlapShape.NESTED` and
    :attr:`OverlapShape.PRIORITY_ORDERED`. Other shapes carry neither.
    """
    shape: OverlapShape
    a: PairPathSpan
    b: PairPathSpan
    witness: Tuple[str, str]
    winner: Optional[PairPathSpan] = None
    loser: Optional[PairPathSpan] = None

def classify_pair_path_overlap(a: PairPathSpan, b: PairPathSpan, contexts_can_co_occur: bool, *, length_first: Optional[bool]=None, pair_path_first: Optional[bool]=None) -> Optional[PairPathOverlap]:
    """Classify the overlap between two candidate spans, or ``None`` for none.

    ``contexts_can_co_occur`` is a plain ``bool``, computed by the caller —
    this function only reasons about pair-path coverage and rank, never about
    context-token membership, because that resolution differs by caller
    (a UFO on disk for ``validator.py``, GOADB-filtered live groups for the
    writer, the live font for the authoring-time UI). Pass the result of
    :func:`_contexts_can_co_occur` (or an equivalent) computed against
    whichever universe the caller owns.

    Returns ``None`` when the two spans' pair-path keys share no concrete
    glyph pair, or when they do but their contexts can never co-occur at one
    stream position — in both cases the paths never actually meet, which is
    not an overlap to report at all.
    """
    shared_first = a.first_members & b.first_members
    if not shared_first:
        return None
    shared_second = a.second_members & b.second_members
    if not shared_second:
        return None
    if not contexts_can_co_occur:
        return None
    witness = (min(shared_first), min(shared_second))
    if uses_pair_path_priority(pair_path_first) and specificity_rank(a) != specificity_rank(b):
        winner, loser = (a, b) if specificity_rank(a) < specificity_rank(b) else (b, a)
        return PairPathOverlap(OverlapShape.PRIORITY_ORDERED, a, b, witness, winner=winner, loser=loser)
    if uses_length_first_priority(length_first):
        a_context = context_priority_key(a.before_context + a.between_context + a.after_context)
        b_context = context_priority_key(b.before_context + b.between_context + b.after_context)
        if a_context != b_context:
            winner, loser = (a, b) if a_context < b_context else (b, a)
            return PairPathOverlap(OverlapShape.PRIORITY_ORDERED, a, b, witness, winner=winner, loser=loser)
    if a.first_members == b.first_members and a.second_members == b.second_members:
        return PairPathOverlap(OverlapShape.EXACT_DUPLICATE, a, b, witness)
    a_nests = a.first_members <= b.first_members and a.second_members <= b.second_members
    b_nests = b.first_members <= a.first_members and b.second_members <= a.second_members
    if a_nests or b_nests:
        contained, containing = (a, b) if a_nests else (b, a)
        if specificity_rank(contained) < specificity_rank(containing):
            return PairPathOverlap(OverlapShape.NESTED, a, b, witness, winner=contained, loser=containing)
        return PairPathOverlap(OverlapShape.UNRESOLVED, a, b, witness)
    return PairPathOverlap(OverlapShape.UNRESOLVED, a, b, witness)

def _token_members(token: str, glyphs: Set[str], kern1: Dict[str, Set[str]], kern2: Dict[str, Set[str]], other: Dict[str, Set[str]]) -> Optional[Set[str]]:
    """The glyphs a context token stands for, or ``None`` if unknown here.

    ``CONTEXTUAL_KERNING_SPEC.md`` §2.6's order, restricted to the sources
    whose *membership* the caller loads. A supplemental ``classes`` name or a
    plain ``features.fea`` class
    resolves for a plain "is this token legal" check, but neither is read as a
    glyph list here, so this returns ``None`` for them. ``None`` means "cannot
    say", and every caller must treat it as "may match anything": the only
    decision built on this is whether two contexts are provably disjoint, and
    guessing there would silence a real collision.

    ``EKERN_*`` bands land in ``other`` for a caller that stores band
    membership alongside plain ``font.groups`` keys (``groups.plist`` is the
    sole authority for band membership, ``EKERN_SPEC.md`` §5.1), and only the
    reserved prefix is read out of that bucket: a plain ``font.groups`` key is
    not a context token, so it resolves nowhere here either.
    """
    if token in glyphs:
        return {token}
    if token.startswith(KERN1_PREFIX) and token in kern1:
        return kern1[token]
    if token.startswith(KERN2_PREFIX) and token in kern2:
        return kern2[token]
    if token.startswith(EKERN_RESERVED_PREFIX) and token in other:
        return other[token]
    if token in KIND_CLASS_NAMES and token in other:
        return other[token]
    return None

def _contexts_can_co_occur(sig_a: Tuple[Tuple[str, ...], ...], sig_b: Tuple[Tuple[str, ...], ...], glyphs: Set[str], kern1: Dict[str, Set[str]], kern2: Dict[str, Set[str]], other: Dict[str, Set[str]]) -> bool:
    """Could one glyph stream satisfy both candidates' context demands at once?

    Compared position by position within each array, which needs no view on
    whether index 0 is the token adjacent to the pair or the outermost one —
    both signatures use the same convention, so like index meets like index. A
    position only one signature reaches is an extra demand on the stream, not a
    conflict; a position both reach with token sets that cannot share a glyph is
    a conflict, and one is enough.

    Conservative by construction: it returns True whenever either token's
    membership is unavailable (:func:`_token_members`), so an unresolvable
    context is never the reason a collision goes unreported.
    """
    for side_a, side_b in zip(sig_a, sig_b):
        for tok_a, tok_b in zip(side_a, side_b):
            if tok_a == tok_b:
                continue
            members_a = _token_members(tok_a, glyphs, kern1, kern2, other)
            members_b = _token_members(tok_b, glyphs, kern1, kern2, other)
            if members_a is None or members_b is None:
                continue
            if not members_a & members_b:
                return False
    return True

def _candidate_order_key(candidate: Dict[str, Any]) -> Tuple[Any, ...]:
    """``CONTEXTUAL_KERNING_SPEC.md`` §2.3 priority order for one slot-native candidate: more specific context first.

    Leaf array order **is** application priority, so a narrow rule stored after a
    broad one can never fire. The key reads ``slots``, ``kern1Index`` and
    ``kern2Index`` and splits the context at the two pair roles: *before* is the
    backtrack ``slots[:kern1Index]`` followed by the interior
    ``slots[kern1Index + 1:kern2Index]``, *after* is ``slots[kern2Index + 1:]``.
    The interior counts with *before* because the rank is how many slots a rule
    constrains, so a mark-interior rule (``CONTEXTUAL_KERNING_SLOTS.md`` §1.3)
    ranks ahead of the adjacent one beside it. This split is a sort key only and
    is never written back.

    The key sorts by **effective context length** descending
    (``len(before) + len(after)``), then by the band term — a context that is
    **all** ``EKERN_*`` band tokens sorts before one carrying any other token —
    then by the normative tie-break for equal length: *before*
    element-by-element in Unicode code point order (a prefix sorts before the
    longer array, which is tuple comparison), then *after* the same way, then
    normalized ``value`` field by field in ``VALUE_FIELD_ORDER``.

    The first two terms are the priority statement; everything after them is the
    equal-length tie-break, which exists to make the stored order deterministic
    rather than to rank one rule above another. A consumer asking "is this leaf
    stored in priority order" therefore compares the first two terms only — the
    check in ``validator.py`` does.

    The band term is stated, not inherited from ASCII: ``EKERN_42`` would beat
    ``arDal.f`` on the string compare alone only because ``E`` sorts before
    ``a``, and 57 of this font's glyph names sort *before* ``E`` — the Latin
    subset's ``A``, ``A1``, ``.notdef`` — so on the string compare alone they
    outrank every band. Between two all-band contexts the term is inert by
    construction, both ranking 0, and the string compare still decides them:
    This is required because two bands can constrain different stream
    positions and co-match at one pair even though bands partition their members.

    A candidate whose ``value`` is not yet a normalized dict (``valueInvalid``
    authoring, a hand-written shorthand) reads as all-zero for the last term
    only — the context terms decide priority and they are always present.
    """
    slots = [str(token) for token in candidate['slots']]
    kern1 = int(candidate['kern1Index'])
    kern2 = int(candidate['kern2Index'])
    bc = (*slots[:kern1], *slots[kern1 + 1:kern2])
    ac = tuple(slots[kern2 + 1:])
    all_band = all((t.startswith(EKERN_RESERVED_PREFIX) for t in bc + ac))
    val = candidate.get('value')
    if not isinstance(val, dict):
        val = {}
    fields = tuple((int(val.get(f) or 0) if isinstance(val.get(f), int) else 0 for f in VALUE_FIELD_ORDER))
    return (-(len(bc) + len(ac)), 0 if all_band else 1, bc, ac, fields)

def _insert_index_by_specificity(arr: List[Any], candidate: Dict[str, Any]) -> int:
    """Where ``candidate`` goes in leaf array ``arr`` under ``CONTEXTUAL_KERNING_SPEC.md`` §2.3 (priority order).

    Both sides are slot-native candidates, ranked by :func:`_candidate_order_key`.
    The first position whose occupant this candidate outranks. Equal keys keep the
    array as it stands and the new candidate lands after them, preserving round-trip
    order. A linear scan rather than :mod:`bisect`: a legally duplicated or
    pre-rule document is not sorted, and on an unsorted array bisect
    answers from a midpoint that was never ordered, while the scan still puts the
    candidate ahead of the first rule it is more specific than.
    """
    key = _candidate_order_key(candidate)
    for i, existing in enumerate(arr):
        if isinstance(existing, dict) and _candidate_order_key(existing) > key:
            return i
    return len(arr)
