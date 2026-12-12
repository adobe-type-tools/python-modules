"""
gsub_resolution_walker — FEA-driven resolution path enumeration.

Reads a font's `features.fea` and answers, for any glyph G:
  * Which rules produce G (`incoming_contexts`)?
  * Which input transformations apply to G itself before contextual selection
    (`input_rewrites`)?
  * Which sequences of glyphs can appear in the post-shaping stream starting
    from G (`paths`)?

This is **Phase 1**. It handles:
  * Single-marked-input class-to-class substitutions (`sub A' @C by B`).
  * Inline-list followers and outputs (`sub A' [g1 g2] by B`).
  * Single-input rewrites (`sub A by B` in init/medi/fina/basics).
  * 2-input ligatures (`sub A B by C` in rlig).
  * OT execution order across features (ccmp → isol → fina → medi → init → rlig → rclt → calt).
  * Source order within features and lookups.

**``shape_sequence`` (Passes A–E):** applies substitutions to a full glyph-name
sequence in an OT-ish multi-pass driver: **single-glyph rewrites** (same chain
semantics as ``_resolve_input_rewrites``) → **multi-marked** (skeleton, Pass D) →
**single-marked contextual** (lookback + multi-lookahead, Passes C–B) →
**unmarked ligatures** (2+ inputs, Pass A). Repeats until a full round makes no
change. ``enumerate_paths`` is unchanged.

Phase 2 territory (returned with `requires_phase_2` marker):
  * Chain-context rules with 2+ glyph lookahead/lookback.
  * 3+ input ligatures (e.g. arAllah).
  * Mutual-replacement patterns where rules consume each other's outputs.

Termination signal: a glyph terminates a forward walk iff it has no `exit`
anchor in the UFO. The walker is given a callable that answers
`has_exit_anchor(glyph_name) -> bool`.

Output contract: see `WalkerResult` and `walker_test_corpus.md`.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/gsub_resolution_walker.py
This module is intentionally vendored between the repo tree and the RelationsAdjust.roboFontExt bundle so the extension installs standalone in RoboFont while the CLI/tests still exercise the same logic. Keep both sides in sync.
"""
from __future__ import annotations
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple, Union
import unicodedata as _ud
from ..io.fea_parse import parse_fea, FeaParsedData, RuleRecord
from .fea_preview_controls import feature_rank
from .letter_codes import would_join_cursive
PRESENTATION_FEATURES: FrozenSet[str] = frozenset({'isol', 'fina', 'fin2', 'fin3', 'medi', 'med2', 'init'})

def _slot_from_join_flags(joins_from_left: bool, joins_to_right: bool) -> str:
    """Map join flags to Arabic presentation slot (isol/init/medi/fina)."""
    if not joins_from_left and (not joins_to_right):
        return 'isol'
    if not joins_from_left and joins_to_right:
        return 'init'
    if joins_from_left and (not joins_to_right):
        return 'fina'
    return 'medi'

def _presentation_feature_matches_slot(feature: str, slot: str) -> bool:
    if slot == 'isol':
        return feature == 'isol'
    if slot == 'init':
        return feature == 'init'
    if slot == 'medi':
        return feature in ('medi', 'med2')
    if slot == 'fina':
        return feature in ('fina', 'fin2', 'fin3')
    return False

def _neighbor_base_index(seq: Sequence[str], start: int, direction: int, is_mark: Callable[[str], bool]) -> Optional[int]:
    """First non-mark index from ``start``, stepping by ``direction`` (+1 / -1)."""
    i = start
    while 0 <= i < len(seq):
        if not is_mark(seq[i]):
            return i
        i += direction
    return None
JoiningType = Optional[Union[str, Tuple[Optional[str], Optional[str]]]]

def is_valid_joining_type(value: object) -> bool:
    """Validate scalar types and independently known source endpoints."""
    allowed = (None, 'U', 'R', 'L', 'D', 'C', 'T')
    if value is None or isinstance(value, str):
        return value in allowed
    return isinstance(value, tuple) and len(value) == 2 and all((part in allowed for part in value))

def _joining_source_indices(input_count: int, prov: Sequence[FrozenSet[int]], pos: int, span: int) -> Optional[FrozenSet[int]]:
    if span < 1 or pos < 0 or pos + span > len(prov):
        return None
    indices: Set[int] = set()
    for row in prov[pos:pos + span]:
        if not row:
            return None
        indices.update(row)
    if not indices or min(indices) < 0 or max(indices) >= input_count:
        return None
    return frozenset(indices)

def joining_type_for_sequence(joining_types: Sequence[JoiningType]) -> JoiningType:
    """Combine known capabilities; retain endpoint types when only one is known."""
    if not all((is_valid_joining_type(jt) for jt in joining_types)):
        raise ValueError('Invalid Unicode joining type')
    bases = [jt for jt in joining_types if jt != 'T']
    if not bases:
        return 'T' if joining_types else None
    first, last = (bases[0], bases[-1])
    first = first[0] if isinstance(first, tuple) else first
    last = last[1] if isinstance(last, tuple) else last
    if first is None or last is None:
        return None if first is None and last is None else (first, last)
    backward = would_join_cursive('D', first)
    forward = would_join_cursive(last, 'D')
    if backward:
        return 'D' if forward else 'R'
    return 'L' if forward else 'U'

def joining_types_for_shaped_sequence(joining_types: Sequence[JoiningType], output_provenance: Sequence[FrozenSet[int]]) -> Tuple[JoiningType, ...]:
    """Project input joining capabilities onto each shaped output occurrence."""
    result: List[JoiningType] = []
    for pos in range(len(output_provenance)):
        indices = _joining_source_indices(len(joining_types), output_provenance, pos, 1)
        if indices is None:
            raise ValueError(f'Invalid joining provenance at shaped index {pos}')
        result.append(joining_type_for_sequence([joining_types[i] for i in sorted(indices)]))
    return tuple(result)

def _joining_slot_for_cluster(jt: Sequence[str], prov: Sequence[FrozenSet[int]], pos: int, span: int, *, seq: Optional[Sequence[str]]=None, is_mark: Optional[Callable[[str], bool]]=None) -> Optional[str]:
    """Joining presentation slot for a cluster covering ``seq[pos:pos+span]``.

    Uses Unicode per-character joining types (``jt``) parallel to the *input*
    string indices stored in ``output_provenance``.

    When ``seq`` and ``is_mark`` are supplied, left/right join neighbors skip
    combining marks (same transparency as ``lookupflag IgnoreMarks`` for
    contextual matching). This keeps presentation slots correct after ``ccmp``
    decomposition emits a base glyph followed by mark glyphs that share the
    same provenance index as the base.
    """
    cluster_idx = _joining_source_indices(len(jt), prov, pos, span)
    if cluster_idx is None:
        return None
    mn, mx = (min(cluster_idx), max(cluster_idx))
    joins_from_left = False
    if seq is not None and is_mark is not None:
        left_base = _neighbor_base_index(seq, pos - 1, -1, is_mark)
        if left_base is not None and prov[left_base]:
            pl = max(prov[left_base])
            if pl >= len(jt):
                return None
            joins_from_left = would_join_cursive(jt[pl], jt[mn])
    elif pos > 0 and prov[pos - 1]:
        pl = max(prov[pos - 1])
        if pl >= len(jt):
            return None
        joins_from_left = would_join_cursive(jt[pl], jt[mn])
    joins_to_right = False
    right_pos = pos + span
    if seq is not None and is_mark is not None:
        right_base = _neighbor_base_index(seq, right_pos, 1, is_mark)
        if right_base is not None and prov[right_base]:
            pr = min(prov[right_base])
            if pr >= len(jt) or mx >= len(jt):
                return None
            joins_to_right = would_join_cursive(jt[mx], jt[pr])
    elif right_pos < len(prov) and prov[right_pos]:
        pr = min(prov[right_pos])
        if pr >= len(jt) or mx >= len(jt):
            return None
        joins_to_right = would_join_cursive(jt[mx], jt[pr])
    return _slot_from_join_flags(joins_from_left, joins_to_right)

@dataclass
class InputRewrite:
    """Rule that rewrites the input glyph itself, applied before forward walk."""
    feature: str
    lookup: Optional[str]
    rule_line: int
    raw_text: str
    output: str

@dataclass
class IncomingContext:
    """Rule that produces a particular glyph from some other glyph."""
    rule_line: int
    feature: str
    lookup: Optional[str]
    raw_text: str
    input_glyph: Optional[str]
    follower_class: Optional[str]
    follower_members: List[str]
    phase: str

@dataclass
class AppliedRule:
    """Record of a rule application during forward walk."""
    step_index: int
    rule_line: int
    feature: str
    phase: str
    provenance: Optional[FrozenSet[int]] = None

@dataclass
class ResolutionPath:
    """One forward-walking resolution path from effective_start."""
    sequence: List[str]
    applied_rules: List[AppliedRule]
    via_incoming_context: Optional[int]
    continuation: str

@dataclass
class WalkerResult:
    """Top-level walker output for a single starting glyph.

    ``surprising_glyphs_seen``: glyph names that contain the project's
    ``-U`` unreachable suffix (``_SURPRISING_SUFFIX``), recorded when those
    names appear in walker output — see ``GsubResolutionWalker._note_surprising``.
    """
    input: str
    input_rewrites: List[InputRewrite]
    effective_start: str
    incoming_contexts: List[IncomingContext]
    paths: List[ResolutionPath]
    warnings: List[str] = field(default_factory=list)
    surprising_glyphs_seen: Set[str] = field(default_factory=set)

@dataclass
class ShapedSequence:
    """Output of ``shape_sequence`` — glyph stream after in-font substitutions.

    Applies per-round rewrites then OT-ordered non-rewrite substitutions
    (unmarked ligatures, multi-mark skeleton, single-mark contextual with
    lookback and lookahead) until fixed; see ``shape_sequence`` docstring.
    ``ignore sub``, ``rsub``, and other GSUB forms not modeled here are ignored.

    ``surprising_glyphs_seen``: same meaning as on ``WalkerResult`` — glyphs
    whose names contain the ``-U`` unreachable suffix when they appear in the
    shaped output stream.

    ``output_provenance``: parallel to ``output_sequence``; each entry is the
    set of **0-based indices into ``input_sequence``** that contributed to that
    output glyph (forward simulation through rewrites and OT substitutions).

    ``rule_fire_snapshots``: for each rule line that fired at least once, the
    full glyph sequence immediately after *that* application — not the fully
    settled ``output_sequence``. Callers checking whether a rule's own
    surviving (un-consumed) context atoms were present **when it fired** must
    use this, not ``output_sequence``: a later rule in the same pass can
    legitimately keep transforming that same context afterward (e.g. two
    paired rules that rescan the same span), which would otherwise look like
    the context "disappeared".
    """
    input_sequence: List[str]
    output_sequence: List[str]
    output_provenance: List[FrozenSet[int]] = field(default_factory=list)
    applied_rules: List[AppliedRule] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    surprising_glyphs_seen: Set[str] = field(default_factory=set)
    rule_fire_snapshots: Dict[int, List[str]] = field(default_factory=dict)
    components: List[Optional[int]] = field(default_factory=list)

def _component_union(components: Sequence[Optional[int]]) -> Optional[int]:
    """Keep a component value only when all known values agree."""
    result = None
    for component in components:
        if component is None:
            continue
        if result is not None and result != component:
            return None
        result = component
    return result
_SURPRISING_SUFFIX = '-U'

def _provenance_union(chunks: Sequence[FrozenSet[int]]) -> FrozenSet[int]:
    """Union of input-index sets (for ligatures / multi-input splices)."""
    acc: Set[int] = set()
    for c in chunks:
        acc |= set(c)
    return frozenset(acc)

def _is_inline_list(atom: str) -> bool:
    return atom.startswith('[') and atom.endswith(']')

def _inline_list_members(atom: str) -> List[str]:
    return [t for t in atom[1:-1].replace(',', ' ').split() if t]

def _resolve_atom_to_glyphs(atom: str, classes_expanded: Dict[str, List[str]]) -> List[str]:
    """Resolve a **single** FEA RHS/LHS atom to a flat list of glyph names.

    Handles bare glyph names, @CLASS references, and inline [a b c] lists.
    Unknown @CLASS names resolve to an empty list (with a warning at the
    caller's discretion).

    For whitespace-separated multi-glyph RHS such as ``by arReh A1``, use
    :func:`_resolve_rhs_to_glyphs` instead — this function treats ``atom`` as
    one token (one name, one class ref, or one bracket group).
    """
    atom = atom.strip()
    if atom.startswith('@'):
        return list(classes_expanded.get(atom[1:], []))
    if _is_inline_list(atom):
        out: List[str] = []
        for tok in _inline_list_members(atom):
            if tok.startswith('@'):
                out.extend(classes_expanded.get(tok[1:], []))
            else:
                out.append(tok)
        return out
    return [atom]

def _split_rhs_atoms(right: str) -> List[str]:
    """Split the RIGHT side of a ``sub`` rule into atoms (preserving ``[...]``).

    Same tokenization as the LEFT splitter, except RHS has no ``'`` marker
    attached to bracket groups.
    """
    atoms: List[str] = []
    i = 0
    left = right.strip()
    while i < len(left):
        while i < len(left) and left[i].isspace():
            i += 1
        if i >= len(left):
            break
        if left[i] == '[':
            depth = 0
            j = i
            while j < len(left):
                if left[j] == '[':
                    depth += 1
                elif left[j] == ']':
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
            atoms.append(left[i:j])
            i = j
        else:
            j = i
            while j < len(left) and (not left[j].isspace()):
                j += 1
            atoms.append(left[i:j])
            i = j
    return atoms

def _resolve_rhs_to_glyphs(raw_rhs: str, classes_expanded: Dict[str, List[str]]) -> List[str]:
    """Expand a full ``sub ... by <RHS>;`` right-hand side to output glyphs.

    Tokenizes on whitespace while keeping ``[ inline lists ]`` as single
    atoms, then resolves each atom with :func:`_resolve_atom_to_glyphs` and
    concatenates (FEA ``by arReh A1`` → ``["arReh", "A1"]``).
    """
    out: List[str] = []
    for atom in _split_rhs_atoms(raw_rhs):
        out.extend(_resolve_atom_to_glyphs(atom, classes_expanded))
    return out

def _atom_class_name(atom: str) -> Optional[str]:
    """Return the @CLASS name (without @) if atom is a class reference."""
    return atom[1:] if atom.startswith('@') and (not _is_inline_list(atom)) else None

def _classify_rule_phase(rule: RuleRecord) -> str:
    """Phase 1 = simple class-to-class single-marked-input, OR 2-input ligature.
    Phase 2 = anything more complex.

    A rule is Phase 1 iff one of:
      * Exactly one marked atom, all followers are class refs or inline-lists,
        AND no preceding non-marked atoms before the marked atom (no lookback),
        AND at most ONE follower atom after the marked atom (no chain-context lookahead).
      * No marked atoms, exactly two non-marked input atoms on LEFT, single
        output atom on RIGHT (2-input ligature).
      * No marked atoms, exactly one non-marked input atom on LEFT (simple
        rewrite like `sub arLam by arLam.i`).

    Everything else is Phase 2.
    """
    atoms = _split_left_atoms(rule.raw_left)
    if not atoms:
        return 'phase_2'
    marked_count = sum((1 for a in atoms if a.endswith("'")))
    if marked_count == 0:
        if len(atoms) == 1:
            return 'phase_1'
        if len(atoms) == 2:
            return 'phase_1'
        return 'phase_2'
    if marked_count > 1:
        return 'phase_2'
    marked_idx = next((i for i, a in enumerate(atoms) if a.endswith("'")))
    has_lookback = marked_idx > 0
    n_followers = len(atoms) - marked_idx - 1
    if has_lookback:
        return 'phase_2'
    if n_followers > 1:
        return 'phase_2'
    return 'phase_1'

def _split_left_atoms(left: str) -> List[str]:
    """Split the LEFT side of a sub rule into atoms, preserving [bracket groups]."""
    atoms: List[str] = []
    i = 0
    while i < len(left):
        while i < len(left) and left[i].isspace():
            i += 1
        if i >= len(left):
            break
        if left[i] == '[':
            depth = 0
            j = i
            while j < len(left):
                if left[j] == '[':
                    depth += 1
                elif left[j] == ']':
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
            if j < len(left) and left[j] == "'":
                j += 1
            atoms.append(left[i:j])
            i = j
        else:
            j = i
            while j < len(left) and (not left[j].isspace()):
                j += 1
            atoms.append(left[i:j])
            i = j
    return atoms

def _strip_mark(atom: str) -> str:
    return atom[:-1] if atom.endswith("'") else atom

def _default_feature_rank(feature: Optional[str]) -> int:
    """Return a sort key for OT execution order. Unknown features sort last."""
    return feature_rank(feature)

def _expand_shaping_profile(profile: Any, *, skip_features: Optional[AbstractSet[str]], feature_rank_fn: Optional[Callable[[Optional[str]], int]], arab_langsys: Optional[str]) -> Tuple[Optional[AbstractSet[str]], Optional[Callable[[Optional[str]], int]], Optional[str]]:
    """Fill the three coupled shaping arguments from a ``PreviewShapingProfile``.

    Enablement, application order and the ``locl`` langsys have to agree, and as
    separate arguments they did not have to: a caller passing ``skip_features``
    alone shaped in ``_default_feature_rank``'s order with ``locl`` filtering off
    and said nothing about it. A non-``None`` argument still wins, so an oracle can
    perturb one axis of a profile-derived baseline — forcing ``clig`` back into
    ``skip_features`` to prove a detector fires — without restating the other two.
    ``None`` reads as absent and is filled from the profile, so leaving an axis off
    entirely (``locl`` langsys filtering, say) means building from the raw
    arguments with no profile at all.

    Enforcing "profile or nothing" is not this constructor's job; it is the
    cache/UI boundary's (``walker_cache``). Ruled 2026-09-13.
    """
    if skip_features is None:
        skip_features = profile.skip_features
    if arab_langsys is None:
        arab_langsys = profile.arab_langsys
    if feature_rank_fn is None:
        try:
            from .fea_preview_controls import make_feature_rank_fn
            feature_rank_fn = make_feature_rank_fn(profile.pipeline_order)
        except ImportError:
            pass
    return (skip_features, feature_rank_fn, arab_langsys)

@dataclass
class IndexedRule:
    """Rule augmented with derived data for fast walking."""
    record: RuleRecord
    phase: str
    marked_idx: Optional[int]
    left_atoms: List[str]
    rhs_atom: str
    rhs_class_name: Optional[str]
    rhs_outputs: List[str]

class FeaIndex:
    """Indexed view of parsed FEA, providing fast lookups for the walker."""

    def __init__(self, fea: FeaParsedData, *, skip_features: Optional[AbstractSet[str]]=None, feature_rank_fn: Optional[Callable[[Optional[str]], int]]=None, arab_langsys: Optional[str]=None, include_dflt_langs: Optional[FrozenSet[str]]=None) -> None:
        self.fea = fea
        self.skip_features: FrozenSet[str] = frozenset(skip_features) if skip_features else frozenset()
        self._feature_rank_fn = feature_rank_fn or _default_feature_rank
        self.rules: List[IndexedRule] = []
        self.all_rules: List[IndexedRule] = []
        self.callee_rules: Dict[str, List[IndexedRule]] = defaultdict(list)
        self.rules_producing: Dict[str, List[IndexedRule]] = defaultdict(list)
        self.rules_consuming_as_marked: Dict[str, List[IndexedRule]] = defaultdict(list)
        self.rules_mentioning: Dict[str, List[IndexedRule]] = defaultdict(list)
        try:
            from .fea_preview_controls import locl_rule_applies
        except ImportError:
            from .fea_preview_controls import locl_rule_applies
        sorted_rules = sorted(fea.rules, key=lambda r: (self._feature_rank_fn(r.feature), fea.rule_sort_line(r), r.source_sort_line))
        for rec in sorted_rules:
            if rec.feature in self.skip_features:
                continue
            if rec.feature == 'locl' and arab_langsys is not None:
                if not any((locl_rule_applies(script, language, arab_langsys, include_dflt_langs=include_dflt_langs) for script, language in fea.rule_langsys_pairs(rec))):
                    continue
            self._index_rule(rec)

    def _rule_is_active(self, rec: RuleRecord) -> bool:
        """Whether a rule participates in the walker's OT-ordered pass.

        Skips body rules in lookups that are not registered in any ``feature``
        block (e.g. orphan ``COMPOSE``). Contextual ``lookup NAME`` invocations
        are always indexed even when the callee lookup is orphan-only.
        """
        if rec.invoked_lookup:
            return True
        if rec.feature is None:
            return False
        if rec.lookup is None:
            return True
        return rec.lookup in self.fea.feature_lookups

    def _index_rule(self, rec: RuleRecord) -> None:
        atoms = _split_left_atoms(rec.raw_left)
        if not atoms:
            return
        marked_idx = None
        for i, a in enumerate(atoms):
            if a.endswith("'"):
                marked_idx = i
                break
        rhs = rec.raw_right.strip()
        rhs_class_name = _atom_class_name(rhs)
        rhs_outputs = list(rec.outputs) if rec.outputs or rec.invoked_lookup else _resolve_rhs_to_glyphs(rhs, self.fea.classes_expanded)
        phase = _classify_rule_phase(rec)
        indexed = IndexedRule(record=rec, phase=phase, marked_idx=marked_idx, left_atoms=atoms, rhs_atom=rhs, rhs_class_name=rhs_class_name, rhs_outputs=rhs_outputs)
        if rec.lookup:
            self.callee_rules[rec.lookup].append(indexed)
        self.all_rules.append(indexed)
        if not self._rule_is_active(rec):
            return
        self.rules.append(indexed)
        for g in rhs_outputs:
            self.rules_producing[g].append(indexed)
        if marked_idx is not None:
            marked_atom = _strip_mark(atoms[marked_idx])
            for g in _resolve_atom_to_glyphs(marked_atom, self.fea.classes_expanded):
                self.rules_consuming_as_marked[g].append(indexed)
        else:
            for g in _resolve_atom_to_glyphs(atoms[0], self.fea.classes_expanded):
                self.rules_consuming_as_marked[g].append(indexed)
        for atom in atoms:
            bare = _strip_mark(atom)
            for g in _resolve_atom_to_glyphs(bare, self.fea.classes_expanded):
                self.rules_mentioning[g].append(indexed)

    def literal_ligature_seed_candidates(self, glyph: str) -> List[List[str]]:
        """Literal LEFT-atom sequences of ligature rules keyed on ``glyph``.

        ``enumerate_paths`` (via ``_resolve_input_rewrites``) unconditionally
        applies any matching presentation-feature (``isol``/``init``/``medi``/
        ``fina``/…) single-atom rewrite to a bare seed *before* it ever checks
        for ligature continuations. When ``glyph``'s bare name is *also* the
        literal (non-class) first LEFT atom of a real ligature rule — e.g.
        word-initial ``arAlef`` feeding
        ``sub arAlef arLam.i arLam.m arHeh.f by arAllah;`` in Adobe Urdu — that
        eager rewrite makes the ligature unreachable from ``enumerate_paths``
        even though it is genuinely reachable in real shaping (Alef takes its
        bare/unrewritten form exactly when nothing precedes it, which is the
        "word start" condition this ligature requires). See
        docs/CHANGELOG.md, "Correction (2026-07-03)" (WALKER_PHASE2_PLAN.md retired 2026-09-05).

        This is a deliberate, narrow escape hatch for callers who have
        independent means to confirm the bare form is genuine (e.g. via
        ``GsubResolutionWalker.shape_sequence`` with real joining types) — it
        does **not** change ``enumerate_paths``/``_resolve_input_rewrites``
        behavior at all. Only rules whose entire LEFT side is literal glyph
        names (no ``@class`` or ``[inline list]`` atoms) are returned;
        expanding classes combinatorially is left to the caller.
        """
        out: List[List[str]] = []
        for rule in self.rules_consuming_as_marked.get(glyph, []):
            if rule.marked_idx is not None or len(rule.left_atoms) < 2:
                continue
            if rule.left_atoms[0] != glyph:
                continue
            if any((a.startswith('[') or a.startswith('@') for a in rule.left_atoms)):
                continue
            out.append(list(rule.left_atoms))
        return out

class GsubResolutionWalker:
    """Forward-walks the GSUB rules to enumerate resolution paths.

    Usage:
        walker = GsubResolutionWalker.from_fea_path(fea_path, has_exit_anchor=callback)
        result = walker.enumerate_paths("arSad.i-A")
    """

    def __init__(self, index: FeaIndex, *, has_exit_anchor: Callable[[str], bool], max_depth: int=8, max_paths: int=200, is_glyph_in_font: Optional[Callable[[str], bool]]=None, is_combining_mark: Optional[Callable[[str], bool]]=None, feature_rank_fn: Optional[Callable[[Optional[str]], int]]=None, glyph_to_codepoint: Optional[Dict[str, int]]=None) -> None:
        self.index = index
        self.has_exit_anchor = has_exit_anchor
        self.max_depth = max_depth
        self.max_paths = max_paths
        self.is_glyph_in_font = is_glyph_in_font
        self.is_combining_mark = is_combining_mark
        self._feature_rank_fn = feature_rank_fn or index._feature_rank_fn
        self.glyph_to_codepoint: Optional[Dict[str, int]] = glyph_to_codepoint
        self._joining_types: Optional[tuple[str, ...]] = None
        self._ot_order_cache: Optional[List['IndexedRule']] = None
        self._lookup_group_cache: Optional[List[Tuple[Optional[str], Optional[str], List[Tuple['IndexedRule', Optional[FrozenSet[str]]]], Optional[Dict[str, List[Tuple['IndexedRule', FrozenSet[str]]]]]]]] = None
        self._retired_by_lookup: Set[Tuple[str, FrozenSet[int]]] = set()
        self._lookup_watermark: int = 0
        self._rewrite_rule_cache: Dict[int, bool] = {}
        self._atom_glyphs_cache: Dict[str, List[str]] = {}
        self._rule_first_atom_glyphs: Dict[int, Optional[FrozenSet[str]]] = {}
        self._mark_detection_warning: Optional[str] = None
        inert = sum((1 for r in index.rules if r.record.ignore_marks))
        if not index.fea.mark_class_glyphs and is_combining_mark is None and inert:
            self._mark_detection_warning = f'mark detection unavailable: the parsed FEA declares no markClass and no is_combining_mark callback was given, so every glyph reports non-mark and lookupflag IgnoreMarks is inert on {inert} rule(s). Parse with resolve_includes=True (markClass lives in the included mark*.fea), or pass is_combining_mark.'
        self._escalate_phase2_cycles()

    def _initial_warnings(self) -> List[str]:
        """Warnings that are properties of this walker, not of one input."""
        return [self._mark_detection_warning] if self._mark_detection_warning else []

    @classmethod
    def from_fea_path(cls, fea_path: Path, *, has_exit_anchor: Callable[[str], bool], max_depth: int=8, max_paths: int=200, is_glyph_in_font: Optional[Callable[[str], bool]]=None, is_combining_mark: Optional[Callable[[str], bool]]=None, resolve_includes: bool=True, shaping_profile: Any=None, skip_features: Optional[AbstractSet[str]]=None, feature_rank_fn: Optional[Callable[[Optional[str]], int]]=None, arab_langsys: Optional[str]=None, include_dflt_langs: Optional[FrozenSet[str]]=None, glyph_to_codepoint: Optional[Dict[str, int]]=None) -> 'GsubResolutionWalker':
        if shaping_profile is not None:
            skip_features, feature_rank_fn, arab_langsys = _expand_shaping_profile(shaping_profile, skip_features=skip_features, feature_rank_fn=feature_rank_fn, arab_langsys=arab_langsys)
        fea = parse_fea(fea_path, resolve_includes=resolve_includes)
        if arab_langsys is not None and include_dflt_langs is None:
            try:
                from .fea_preview_controls import parse_arab_include_dflt_langs
            except ImportError:
                from .fea_preview_controls import parse_arab_include_dflt_langs
            include_dflt_langs = parse_arab_include_dflt_langs(fea_path)
        index = FeaIndex(fea, skip_features=skip_features, feature_rank_fn=feature_rank_fn, arab_langsys=arab_langsys, include_dflt_langs=include_dflt_langs)
        return cls(index, has_exit_anchor=has_exit_anchor, max_depth=max_depth, max_paths=max_paths, is_glyph_in_font=is_glyph_in_font, is_combining_mark=is_combining_mark, feature_rank_fn=feature_rank_fn, glyph_to_codepoint=glyph_to_codepoint)

    def _context_signature(self, rule: 'IndexedRule') -> Tuple[Tuple[FrozenSet[str], ...], Tuple[FrozenSet[str], ...]]:
        """(lookback, lookahead) glyph-set tuples around the marked span.

        Lookback is returned in **source order** (nearest-to-marked last),
        lookahead in source order (nearest-to-marked first). Each atom becomes
        the frozenset of glyphs it can match. Used to decide whether two rules'
        surrounding contexts can coincide at the same position.
        """
        ce = self.index.fea.classes_expanded
        first, last = self._marked_span(rule)
        if first < 0:
            return ((), ())
        lookback = tuple((frozenset(_resolve_atom_to_glyphs(_strip_mark(a), ce)) for a in rule.left_atoms[:first]))
        lookahead = tuple((frozenset(_resolve_atom_to_glyphs(_strip_mark(a), ce)) for a in rule.left_atoms[last + 1:]))
        return (lookback, lookahead)

    @staticmethod
    def _context_windows_can_coincide(ctx_a: Tuple[Tuple[FrozenSet[str], ...], Tuple[FrozenSet[str], ...]], ctx_b: Tuple[Tuple[FrozenSet[str], ...], Tuple[FrozenSet[str], ...]]) -> bool:
        """True if two rules' lookback+lookahead windows can hold simultaneously.

        Two contextual rules can fire at the same position only if, for every
        relative slot both constrain, their allowed glyph sets intersect. Every
        slot in these tuples corresponds to a real LEFT atom (an atom always
        resolves to at least one glyph unless it names an unresolvable/typo'd
        class, in which case it can never be satisfied by anything, so it must
        be treated as a hard mismatch rather than skipped) — a slot present in
        one window but absent from the other (window ran out) is the only
        "don't care" case, handled by ``depth = min(len(win_a), len(win_b))``.
        If any co-constrained slot is disjoint, the two contexts are mutually
        exclusive and the rules cannot oscillate on each other's output at
        that position.

        Callers must only invoke this when both rules' windows are anchored at
        the same marked-span width — see ``_escalate_phase2_cycles``, which
        falls back to the pre-refinement conservative "always compatible"
        result for differing widths, since a same-index slot comparison is not
        sound when the two marked spans consume a different number of glyphs.
        """
        for win_a, win_b in ((ctx_a[0], ctx_b[0]), (ctx_a[1], ctx_b[1])):
            is_lookahead = win_a is ctx_a[1]
            depth = min(len(win_a), len(win_b))
            for d in range(depth):
                slot_a = win_a[d] if is_lookahead else win_a[-1 - d]
                slot_b = win_b[d] if is_lookahead else win_b[-1 - d]
                if not slot_a & slot_b:
                    return False
        return True

    def _escalate_phase2_cycles(self) -> None:
        """Escalate rules that form a **genuine** mutual-replacement loop.

        A pair (R1, R2) is a cycle *candidate* when R1's output overlaps R2's
        marked-input set and R2's output overlaps R1's marked-input set. But a
        candidate is only a real unbounded-oscillation risk if R2 can actually
        fire on R1's output **in the same surrounding context** and vice versa —
        i.e. their lookback/lookahead windows can coincide at one position (see
        ``_context_windows_can_coincide``).

        The earlier implementation escalated every candidate unconditionally,
        which over-marked pairs like Adobe Urdu's round-Kaf ``PRE``↔``POST``
        rules: those share cross-feeding glyph sets but require **disjoint**
        followers (``[arKaf.i-A arKaf.i-L]`` vs ``[arKaf.m-K]``), so neither can
        fire on the other's output at the same position — no loop. Refined to
        escalate only when the contexts can genuinely coincide, so shape-neutral
        cross-feeds are left as their structural phase (``phase_1`` when they
        qualify) and only true loops are held back from naive application.

        Note: ``shape_sequence`` execution is phase-agnostic (it dispatches on
        rule structure, not ``.phase``) and already guards against runaway
        rewrites via its fixed-point round cap; ``.phase`` primarily drives
        ``enumerate_paths`` gating and downstream reachability reporting.
        """
        rule_marked: Dict[int, Set[str]] = {}
        rule_output: Dict[int, Set[str]] = {}
        rule_ctx: Dict[int, Tuple[Tuple[FrozenSet[str], ...], Tuple[FrozenSet[str], ...]]] = {}
        rule_width: Dict[int, int] = {}
        for i, rule in enumerate(self.index.rules):
            if rule.marked_idx is None:
                continue
            marked_glyphs: Set[str] = set()
            for a in rule.left_atoms:
                if a.endswith("'"):
                    marked_glyphs.update(_resolve_atom_to_glyphs(_strip_mark(a), self.index.fea.classes_expanded))
            rule_marked[i] = marked_glyphs
            rule_output[i] = set(rule.rhs_outputs)
            rule_ctx[i] = self._context_signature(rule)
            first, last = self._marked_span(rule)
            rule_width[i] = last - first + 1 if first >= 0 else 1
        for i, oi in rule_output.items():
            for j, oj in rule_output.items():
                if i >= j:
                    continue
                if not (oi & rule_marked.get(j, set()) and oj & rule_marked.get(i, set())):
                    continue
                if rule_width.get(i) == rule_width.get(j):
                    if not self._context_windows_can_coincide(rule_ctx.get(i, ((), ())), rule_ctx.get(j, ((), ()))):
                        continue
                self.index.rules[i].phase = 'phase_2'
                self.index.rules[j].phase = 'phase_2'

    def _presentation_context_ok(self, rule: 'IndexedRule', prov: Sequence[FrozenSet[int]], pos: int, span: int, seq: Optional[Sequence[str]]=None) -> bool:
        """If ``joining_types`` is active, allow presentation rules only when slot matches."""
        feat = rule.record.feature
        if feat is None or feat not in PRESENTATION_FEATURES:
            return True
        if self._joining_types is None:
            return True
        is_mark = self._is_mark_glyph if seq is not None else None
        slot = _joining_slot_for_cluster(self._joining_types, prov, pos, span, seq=seq, is_mark=is_mark)
        if slot is None:
            return False
        return _presentation_feature_matches_slot(feat, slot)

    def _resolve_input_rewrites(self, glyph: str, *, seq: Optional[Sequence[str]]=None, prov: Optional[Sequence[FrozenSet[int]]]=None, pos: Optional[int]=None) -> Tuple[str, List[InputRewrite]]:
        """Apply input-rewrite rules (single-glyph rewrites in init/medi/fina/basics).

        Returns ``(effective_glyph, list_of_rewrites)`` in OT order.

        When ``seq``, ``prov``, and ``pos`` are supplied (``shape_sequence`` rewrite
        sweep), presentation-feature rules are gated by ``joining_types`` on the
        walker. Single-glyph ``enumerate_paths`` calls pass only ``glyph``.
        """
        rewrites: List[InputRewrite] = []
        current = glyph
        seen: Set[str] = {current}
        while True:
            candidates: List[IndexedRule] = []
            for rule in self.index.rules_consuming_as_marked.get(current, []):
                if rule.phase != 'phase_1':
                    continue
                if rule.marked_idx is not None:
                    continue
                if len(rule.left_atoms) != 1:
                    continue
                left_glyphs = _resolve_atom_to_glyphs(rule.left_atoms[0], self.index.fea.classes_expanded)
                if current not in left_glyphs:
                    continue
                if len(left_glyphs) == 1 and len(rule.rhs_outputs) > 1:
                    continue
                output = self._rewrite_output_for(rule, current)
                if output is None:
                    continue
                if output == current:
                    continue
                if pos is not None and prov is not None:
                    if not self._presentation_context_ok(rule, prov, pos, 1, seq=seq):
                        continue
                candidates.append((rule, output))
            if not candidates:
                break
            candidates.sort(key=lambda rc: (self._feature_rank_fn(rc[0].record.feature), self.index.fea.rule_sort_line(rc[0].record), rc[0].record.source_sort_line))
            rule, output = candidates[0]
            rewrites.append(InputRewrite(feature=rule.record.feature or '<no_feature>', lookup=rule.record.lookup, rule_line=rule.record.source_line, raw_text=f'{rule.record.raw_left} by {rule.record.raw_right};', output=output))
            if output in seen:
                break
            seen.add(output)
            current = output
        return (current, rewrites)

    def _discover_incoming(self, glyph: str) -> List[IncomingContext]:
        """List GSUB rules that produce `glyph` from some other glyph.

        Distinguishes input rewrites (already handled separately) from
        contextual production rules (`sub X' @CLASS by Y` etc.).
        """
        contexts: List[IncomingContext] = []
        for rule in self.index.rules_producing.get(glyph, []):
            rec = rule.record
            input_glyph: Optional[str] = None
            follower_class: Optional[str] = None
            follower_members: List[str] = []
            if rule.marked_idx is not None:
                marked = _strip_mark(rule.left_atoms[rule.marked_idx])
                marked_inputs = _resolve_atom_to_glyphs(marked, self.index.fea.classes_expanded)
                if rule.rhs_outputs and marked_inputs:
                    try:
                        out_idx = rule.rhs_outputs.index(glyph)
                        if out_idx < len(marked_inputs):
                            input_glyph = marked_inputs[out_idx]
                    except ValueError:
                        pass
                follower_atoms = rule.left_atoms[rule.marked_idx + 1:]
                if len(follower_atoms) == 1:
                    fa = follower_atoms[0]
                    follower_class = _atom_class_name(fa)
                    follower_members = _resolve_atom_to_glyphs(fa, self.index.fea.classes_expanded)
                elif len(follower_atoms) > 1:
                    follower_class = '<chain_context>'
                    follower_members = []
            elif len(rule.left_atoms) >= 2:
                follower_class = '<ligature_inputs>'
                follower_members = []
                for atom in rule.left_atoms:
                    follower_members.extend(_resolve_atom_to_glyphs(atom, self.index.fea.classes_expanded))
            else:
                continue
            contexts.append(IncomingContext(rule_line=rec.source_line, feature=rec.feature or '<no_feature>', lookup=rec.lookup, raw_text=f'{rec.raw_left} by {rec.raw_right};', input_glyph=input_glyph, follower_class=follower_class, follower_members=follower_members, phase=rule.phase))
        contexts.sort(key=lambda c: (self._feature_rank_fn(c.feature), c.rule_line))
        return contexts

    def _enumerate_paths_from(self, start: str, via_context: Optional[int], depth_remaining: int, warnings: List[str], surprising: Set[str], constrained_followers: Optional[List[str]]=None, path_budget: int=200) -> List[ResolutionPath]:
        """Forward-enumerate paths starting at `start`.

        Termination: glyph has no exit anchor, depth runs out, chain-context
        rule would fire (Phase 2), or path_budget exhausted.

        If `constrained_followers` is given, only those glyphs can come after
        `start` (used when start was produced by a rule that specified its
        follower context).
        """
        if self._note_surprising(start, surprising):
            pass
        if not self.has_exit_anchor(start):
            return [ResolutionPath(sequence=[start], applied_rules=[], via_incoming_context=via_context, continuation='complete')]
        if depth_remaining <= 0:
            return [ResolutionPath(sequence=[start], applied_rules=[], via_incoming_context=via_context, continuation='max_depth')]
        paths: List[ResolutionPath] = []
        if constrained_followers:
            for follower in constrained_followers:
                if len(paths) >= path_budget:
                    break
                self._note_surprising(follower, surprising)
                tail_paths = self._enumerate_paths_from(follower, via_context, depth_remaining - 1, warnings, surprising, path_budget=path_budget - len(paths))
                for tp in tail_paths:
                    if len(paths) >= path_budget:
                        break
                    paths.append(ResolutionPath(sequence=[start] + tp.sequence, applied_rules=[AppliedRule(step_index=ar.step_index + 1, rule_line=ar.rule_line, feature=ar.feature, phase=ar.phase) for ar in tp.applied_rules], via_incoming_context=via_context, continuation=tp.continuation))
            return paths
        applicable = self._applicable_phase1_calt_or_rlig(start)
        if applicable:
            for rule, kind in applicable:
                if len(paths) >= path_budget:
                    break
                paths.extend(self._expand_rule_at(start, rule, kind, via_context, depth_remaining, warnings, surprising, path_budget=path_budget - len(paths)))
        phase2_rules = [r for r in self.index.rules_consuming_as_marked.get(start, []) if r.phase == 'phase_2']
        if phase2_rules and (not paths):
            paths.append(ResolutionPath(sequence=[start], applied_rules=[], via_incoming_context=via_context, continuation='requires_phase_2'))
        if not paths:
            paths.append(ResolutionPath(sequence=[start], applied_rules=[], via_incoming_context=via_context, continuation='complete'))
        return paths

    def _applicable_phase1_calt_or_rlig(self, start: str) -> List[Tuple[IndexedRule, str]]:
        """Return Phase 1 rules that consume `start` at the marked position,
        grouped by kind."""
        out: List[Tuple[IndexedRule, str]] = []
        for rule in self.index.rules_consuming_as_marked.get(start, []):
            if rule.phase != 'phase_1':
                continue
            if rule.marked_idx is None:
                if len(rule.left_atoms) >= 2:
                    first_inputs = _resolve_atom_to_glyphs(rule.left_atoms[0], self.index.fea.classes_expanded)
                    if start in first_inputs:
                        out.append((rule, 'ligature'))
                continue
            out.append((rule, 'contextual'))
        return out

    def _expand_rule_at(self, start: str, rule: IndexedRule, kind: str, via_context: Optional[int], depth_remaining: int, warnings: List[str], surprising: Set[str], path_budget: int=200) -> List[ResolutionPath]:
        """Apply `rule` at the current stream position (with `start` at marked
        position) and enumerate paths for each follower option."""
        rec = rule.record
        applied = AppliedRule(step_index=0, rule_line=rec.source_line, feature=rec.feature or '<no_feature>', phase=rule.phase)
        if kind == 'ligature':
            second_atom = rule.left_atoms[1]
            second_glyphs = _resolve_atom_to_glyphs(second_atom, self.index.fea.classes_expanded)
            if not rule.rhs_outputs:
                return []
            paths: List[ResolutionPath] = []
            for second_g in second_glyphs:
                if len(paths) >= path_budget:
                    break
                if len(rule.rhs_outputs) == 1:
                    folded = rule.rhs_outputs[0]
                else:
                    try:
                        idx = _resolve_atom_to_glyphs(rule.left_atoms[0], self.index.fea.classes_expanded).index(start)
                        folded = rule.rhs_outputs[idx] if idx < len(rule.rhs_outputs) else rule.rhs_outputs[0]
                    except (ValueError, IndexError):
                        folded = rule.rhs_outputs[0]
                self._note_surprising(folded, surprising)
                sub_paths = self._enumerate_paths_from(folded, via_context, depth_remaining - 1, warnings, surprising, path_budget=path_budget - len(paths))
                for sp in sub_paths:
                    paths.append(ResolutionPath(sequence=[folded] + sp.sequence[1:] if sp.sequence and sp.sequence[0] == folded else [folded] + sp.sequence, applied_rules=[applied] + [AppliedRule(step_index=ar.step_index + 1, rule_line=ar.rule_line, feature=ar.feature, phase=ar.phase) for ar in sp.applied_rules], via_incoming_context=via_context, continuation=sp.continuation))
            return paths
        if rule.marked_idx is None or len(rule.left_atoms) != rule.marked_idx + 2:
            return []
        follower_atom = rule.left_atoms[rule.marked_idx + 1]
        follower_glyphs = _resolve_atom_to_glyphs(follower_atom, self.index.fea.classes_expanded)
        marked_inputs = _resolve_atom_to_glyphs(_strip_mark(rule.left_atoms[rule.marked_idx]), self.index.fea.classes_expanded)
        try:
            start_pos = marked_inputs.index(start)
        except ValueError:
            return []
        if not rule.rhs_outputs:
            return []
        if len(rule.rhs_outputs) == len(marked_inputs):
            new_start = rule.rhs_outputs[start_pos]
        elif len(rule.rhs_outputs) == 1:
            new_start = rule.rhs_outputs[0]
        else:
            return []
        self._note_surprising(new_start, surprising)
        paths: List[ResolutionPath] = []
        for follower in follower_glyphs:
            if len(paths) >= path_budget:
                break
            self._note_surprising(follower, surprising)
            tail_paths = self._enumerate_paths_from(follower, via_context, depth_remaining - 1, warnings, surprising, path_budget=path_budget - len(paths))
            for tp in tail_paths:
                paths.append(ResolutionPath(sequence=[new_start] + tp.sequence, applied_rules=[applied] + [AppliedRule(step_index=ar.step_index + 1, rule_line=ar.rule_line, feature=ar.feature, phase=ar.phase) for ar in tp.applied_rules], via_incoming_context=via_context, continuation=tp.continuation))
        return paths

    def _note_surprising(self, glyph: str, surprising: Set[str]) -> bool:
        """Record glyphs whose names contain ``_SURPRISING_SUFFIX`` (``-U``).

        Used for diagnostics when the font names a glyph that claims to be
        unreachable / presentation-form flagged in the project's naming policy.
        """
        if _SURPRISING_SUFFIX in glyph:
            surprising.add(glyph)
            return True
        return False

    def enumerate_paths(self, glyph: str) -> WalkerResult:
        """Top-level walker entry: enumerate resolution paths for `glyph`."""
        warnings: List[str] = self._initial_warnings()
        surprising: Set[str] = set()
        if self.is_glyph_in_font is not None and (not self.is_glyph_in_font(glyph)):
            warnings.append(f"glyph '{glyph}' not in font")
            return WalkerResult(input=glyph, input_rewrites=[], effective_start=glyph, incoming_contexts=[], paths=[], warnings=warnings, surprising_glyphs_seen=surprising)
        effective_start, rewrites = self._resolve_input_rewrites(glyph)
        incoming = self._discover_incoming(effective_start)
        produced_by = self.index.rules_producing.get(effective_start, [])
        consumed_by = self.index.rules_consuming_as_marked.get(effective_start, [])
        if not produced_by and (not consumed_by) and (not rewrites):
            warnings.append(f"glyph '{effective_start}' appears in no active GSUB rules — may be dead code")
            paths = [ResolutionPath(sequence=[effective_start], applied_rules=[], via_incoming_context=None, continuation='complete')]
            return WalkerResult(input=glyph, input_rewrites=rewrites, effective_start=effective_start, incoming_contexts=incoming, paths=paths, warnings=warnings, surprising_glyphs_seen=surprising)
        paths: List[ResolutionPath] = []
        phase1_contexts = [ic for ic in incoming if ic.phase == 'phase_1']
        if phase1_contexts:
            for ctx in phase1_contexts:
                if len(paths) >= self.max_paths:
                    break
                followers = list(ctx.follower_members) if ctx.follower_members else None
                if ctx.follower_class in ('<chain_context>',):
                    continue
                if ctx.follower_class == '<ligature_inputs>':
                    followers = None
                remaining = self.max_paths - len(paths)
                ctx_paths = self._enumerate_paths_from(effective_start, ctx.rule_line, self.max_depth, warnings, surprising, constrained_followers=followers, path_budget=remaining)
                paths.extend(ctx_paths)
        else:
            paths.extend(self._enumerate_paths_from(effective_start, None, self.max_depth, warnings, surprising, path_budget=self.max_paths))
        if len(paths) >= self.max_paths:
            warnings.append(f'path cap of {self.max_paths} reached; results truncated')
        return WalkerResult(input=glyph, input_rewrites=rewrites, effective_start=effective_start, incoming_contexts=incoming, paths=paths, warnings=warnings, surprising_glyphs_seen=surprising)

    def _rules_in_ot_order(self) -> List['IndexedRule']:
        if self._ot_order_cache is None:
            fea = self.index.fea
            self._ot_order_cache = sorted(self.index.rules, key=lambda r: (self._feature_rank_fn(r.record.feature), fea.rule_sort_line(r.record), r.record.source_sort_line))
        return self._ot_order_cache

    @staticmethod
    def _is_unmarked_ligature(rule: 'IndexedRule') -> bool:
        """``sub a b ... by z;`` with no marked input atoms (2+ inputs)."""
        return rule.marked_idx is None and len(rule.left_atoms) >= 2

    def _glyph_matches_atom(self, glyph: str, atom: str) -> bool:
        bare = _strip_mark(atom.strip())
        opts = _resolve_atom_to_glyphs(bare, self.index.fea.classes_expanded)
        return bool(opts) and glyph in opts

    def _is_mark_glyph(self, glyph: str) -> bool:
        """Is ``glyph`` a mark for ``lookupflag IgnoreMarks`` purposes?

        Prefers the FEA's own ``markClass`` membership, which is what makeotf
        compiles into GDEF ``GlyphClassDef`` class 3 and therefore what a
        shaper actually consults. Falls back to the injected
        ``is_combining_mark`` callback only when the parsed FEA declares no
        mark classes at all.

        The callback (``walker_cache._build_is_combining_mark``) tests for a
        ``_``-prefixed attaching anchor — a UFO *drawing* convention that is
        broader than GDEF: for AdobeUrdu-Regular it reports 98 marks against
        GDEF's 78, over-classifying 20 glyphs (``A1.U``, ``A2V``,
        ``arMadda.U``, ``arTahA.U``, …). Any rule whose match window crosses
        one of those would skip a glyph the shaper does not skip.

        Figures re-measured 2026-08-02 (were 84 / 61 / 23). The two definitions
        drift independently: both totals grew while the over-classified set
        *shrank*, because glyphs gained ``markClass`` membership faster than
        they gained ``_``-anchors — so ``AW`` and ``B0``, cited here as
        examples until 2026-08-02, are now in ``markClass`` and no longer
        over-classified. These are dated observations, not contracts; only the
        ``markClass`` == GDEF class 3 equality is asserted (see
        ``fea_parse.mark_class_glyphs``).

        With neither source available this returns ``False`` for every glyph,
        which makes ``IgnoreMarks`` inert rather than raising. ``__init__``
        detects that configuration once and files a warning; see
        ``_mark_detection_warning``.
        """
        mark_classes = self.index.fea.mark_class_glyphs
        if mark_classes:
            return glyph in mark_classes
        if self.is_combining_mark is None:
            return False
        return self.is_combining_mark(glyph)

    def _match_lookback_window(self, rule: 'IndexedRule', seq: Sequence[str], pos: int) -> bool:
        """``pos`` = sequence index of the marked input glyph."""
        mi = rule.marked_idx
        if mi is None or mi == 0:
            return True
        ignore = rule.record.ignore_marks
        si = pos - 1
        for j in range(mi - 1, -1, -1):
            if ignore:
                while si >= 0 and self._is_mark_glyph(seq[si]):
                    si -= 1
            if si < 0:
                return False
            if not self._glyph_matches_atom(seq[si], rule.left_atoms[j]):
                return False
            si -= 1
        return True

    def _match_lookahead_window(self, rule: 'IndexedRule', seq: Sequence[str], pos: int) -> bool:
        """Followers are atoms strictly after the marked atom."""
        mi = rule.marked_idx
        if mi is None:
            return False
        n_follow = len(rule.left_atoms) - mi - 1
        ignore = rule.record.ignore_marks
        si = pos + 1
        for k in range(n_follow):
            if ignore:
                while si < len(seq) and self._is_mark_glyph(seq[si]):
                    si += 1
            if si >= len(seq):
                return False
            if not self._glyph_matches_atom(seq[si], rule.left_atoms[mi + 1 + k]):
                return False
            si += 1
        return True

    @staticmethod
    def _marked_span(rule: 'IndexedRule') -> Tuple[int, int]:
        """(first, last) LEFT-atom indices of the contiguous marked input span.

        OpenType chaining-context input glyphs (the marked atoms) are always a
        single contiguous run; anything before is backtrack (lookback), anything
        after is lookahead. Returns ``(mi, mi)`` for a single-marked rule and
        ``(-1, -1)`` when the rule has no marked atoms.
        """
        marks = [i for i, a in enumerate(rule.left_atoms) if a.endswith("'")]
        if not marks:
            return (-1, -1)
        return (marks[0], marks[-1])

    @staticmethod
    def _marked_atoms_contiguous(rule: 'IndexedRule') -> bool:
        """True when the marked LEFT atoms form one uninterrupted run."""
        marks = [i for i, a in enumerate(rule.left_atoms) if a.endswith("'")]
        if not marks:
            return False
        return marks == list(range(marks[0], marks[-1] + 1))

    def _match_marked_span(self, rule: 'IndexedRule', seq: Sequence[str], pos: int) -> Optional[List[int]]:
        """Match every marked input atom against ``seq``, in order.

        ``pos`` = sequence index where matching starts for the **first**
        marked atom. Honors ``lookupflag IgnoreMarks`` by skipping mark glyphs
        between marked-span atoms, the same as ``_match_lookback_window`` /
        ``_match_lookahead_window`` — IgnoreMarks applies uniformly across a
        lookup's backtrack, input, *and* lookahead matching in real OpenType,
        not only backtrack/lookahead. Marks skipped this way are not part of
        the rule's input coverage: they stay untouched by substitution, unlike
        the actual matched (returned) positions.

        Returns the list of ``span`` **physical** sequence indices matched to
        the marked atoms (skipped marks are not included), or ``None`` if the
        span does not match.
        """
        first, last = self._marked_span(rule)
        if first < 0:
            return None
        span = last - first + 1
        ignore = rule.record.ignore_marks
        si = pos
        matched: List[int] = []
        for k in range(span):
            if ignore:
                while si < len(seq) and self._is_mark_glyph(seq[si]):
                    si += 1
            if si >= len(seq):
                return None
            if not self._glyph_matches_atom(seq[si], rule.left_atoms[first + k]):
                return None
            matched.append(si)
            si += 1
        return matched

    def _match_lookahead_after_span(self, rule: 'IndexedRule', seq: Sequence[str], end_pos: int) -> bool:
        """Match lookahead atoms after the last marked atom (multi-mark aware).

        ``end_pos`` = physical sequence index of the **last matched** marked
        atom (i.e. the last entry ``_match_marked_span`` returned), so this
        correctly resumes just past the marked span even when marks were
        skipped inside it. Lookahead atoms are the LEFT atoms strictly after
        the last marked atom; they are matched forward from there. Honors
        ``lookupflag IgnoreMarks`` by skipping mark glyphs between followers,
        the same as ``_match_lookahead_window``.
        """
        first, last = self._marked_span(rule)
        if first < 0:
            return True
        n_follow = len(rule.left_atoms) - last - 1
        if n_follow <= 0:
            return True
        ignore = rule.record.ignore_marks
        si = end_pos + 1
        for k in range(n_follow):
            if ignore:
                while si < len(seq) and self._is_mark_glyph(seq[si]):
                    si += 1
            if si >= len(seq):
                return False
            if not self._glyph_matches_atom(seq[si], rule.left_atoms[last + 1 + k]):
                return False
            si += 1
        return True

    def _rhs_glyph_for_marked(self, rule: 'IndexedRule', seq: Sequence[str], pos: int, warnings: Optional[List[str]]=None) -> Optional[str]:
        mi = rule.marked_idx
        if mi is None:
            return None
        marked_atom = _strip_mark(rule.left_atoms[mi])
        marked_inputs = _resolve_atom_to_glyphs(marked_atom, self.index.fea.classes_expanded)
        outs = rule.rhs_outputs
        if not outs or not marked_inputs:
            return None
        g = seq[pos]
        try:
            inp_idx = marked_inputs.index(g)
        except ValueError:
            return None
        if len(outs) == len(marked_inputs):
            return outs[inp_idx]
        if len(outs) == 1:
            return outs[0]
        if warnings is not None:
            warnings.append(f'shape_sequence: rule line {rule.record.source_line} has marked class size {len(marked_inputs)} but {len(outs)} RHS glyphs (expected 1 or {len(marked_inputs)}); skipping')
        return None

    def _is_single_atom_rewrite_rule(self, rule: 'IndexedRule') -> bool:
        """``sub a by b;`` — a single-glyph rewrite (1:1, no context).

        Also true for a same-cardinality positional class substitution
        (``sub [a b c] by [x y z];``, e.g. an Arabic→Persian digit ``locl``
        remap): ``_rewrite_output_for`` maps each LEFT member to
        its RHS counterpart 1:1 by class index. Only a genuine single-glyph
        LEFT atom expanding to multiple RHS glyphs (``sub arZain by arReh
        A1;``, a true decomposition) needs the OT pass so the buffer can
        grow; a positional class rewrite must not also be spliced there as
        "1 glyph -> all N RHS glyphs" (see ``_try_apply_rule_at``).
        """
        key = id(rule)
        hit = self._rewrite_rule_cache.get(key)
        if hit is not None:
            return hit
        if rule.marked_idx is not None or len(rule.left_atoms) != 1:
            out = False
        elif len(rule.rhs_outputs) == 1:
            out = True
        else:
            left_glyphs = self._atom_glyphs(rule.left_atoms[0])
            out = len(left_glyphs) > 1 and len(left_glyphs) == len(rule.rhs_outputs)
        self._rewrite_rule_cache[key] = out
        return out

    def _apply_callee_lookup_at(self, seq: List[str], pos: int, lookup_name: str, applied: List[AppliedRule], surprising: Set[str], prov: List[FrozenSet[int]], components: List[Optional[int]]) -> Optional[bool]:
        """Return True for mutation, False for identity, None for no applicable rule."""
        for crule in self.index.callee_rules.get(lookup_name, []):
            if crule.marked_idx is not None or len(crule.left_atoms) != 1:
                continue
            left_glyphs = _resolve_atom_to_glyphs(crule.left_atoms[0], self.index.fea.classes_expanded)
            if seq[pos] not in left_glyphs:
                continue
            if self._is_single_atom_rewrite_rule(crule):
                newg = self._rewrite_output_for(crule, seq[pos])
                if newg is None:
                    continue
                outs = [newg]
            else:
                outs = list(crule.rhs_outputs)
                if not outs:
                    continue
            if outs == [seq[pos]]:
                return False
            applied.append(AppliedRule(step_index=pos, rule_line=crule.record.source_line, feature=crule.record.feature or '<no_feature>', phase=crule.phase, provenance=prov[pos]))
            self._replace_single_slot(seq, prov, components, pos, outs)
            for newg in outs:
                self._note_surprising(newg, surprising)
            return True
        return None

    @staticmethod
    def _replace_single_slot(seq: List[str], prov: List[FrozenSet[int]], components: List[Optional[int]], pos: int, outs: Sequence[str]) -> None:
        """Splice a Single/MultipleSubst output into all three parallel streams."""
        consumed = prov[pos]
        component = components[pos]
        seq[pos:pos + 1] = outs
        prov[pos:pos + 1] = [consumed for _ in outs]
        components[pos:pos + 1] = [component for _ in outs]

    def _atom_glyphs(self, atom: str) -> List[str]:
        """Memoised ``_resolve_atom_to_glyphs`` (class expansion is static)."""
        hit = self._atom_glyphs_cache.get(atom)
        if hit is None:
            hit = _resolve_atom_to_glyphs(atom, self.index.fea.classes_expanded)
            self._atom_glyphs_cache[atom] = hit
        return hit

    def _first_atom_glyph_set(self, rule: 'IndexedRule') -> Optional[FrozenSet[str]]:
        """Glyphs the rule's anchor atom can match, for a cheap precheck.

        ``None`` when the anchor atom is not a plain glyph/class atom (so no
        precheck is possible and the full match must run). Used to skip
        ``_try_apply_rule_at`` for the overwhelming majority of (rule, pos)
        pairs, which cannot match on the anchor glyph alone.
        """
        key = id(rule)
        if key not in self._rule_first_atom_glyphs:
            atoms = rule.left_atoms
            idx = rule.marked_idx if rule.marked_idx is not None else 0
            val: Optional[FrozenSet[str]] = None
            if 0 <= idx < len(atoms):
                gl = self._atom_glyphs(_strip_mark(atoms[idx].strip()))
                if gl:
                    val = frozenset(gl)
            self._rule_first_atom_glyphs[key] = val
        return self._rule_first_atom_glyphs[key]

    def _rewrite_output_for(self, rule: 'IndexedRule', glyph: str) -> Optional[str]:
        """RHS glyph a single-glyph rewrite *rule* maps *glyph* to, or ``None``.

        Shared by the OT pass (``_try_apply_rule_at``) and the context-free
        resolver (``_resolve_input_rewrites``) so both agree on which RHS
        member a class rewrite selects. ``None`` means the rule does not apply
        to *glyph* at all.
        """
        left_glyphs = self._atom_glyphs(rule.left_atoms[0])
        if glyph not in left_glyphs:
            return None
        outs = rule.rhs_outputs
        if len(outs) == 1:
            return outs[0]
        idx = left_glyphs.index(glyph)
        if idx >= len(outs):
            return None
        return outs[idx]

    def _apply_single_atom_rewrite_at(self, seq: List[str], pos: int, rule: 'IndexedRule', applied: List[AppliedRule], surprising: Set[str], prov: List[FrozenSet[int]]) -> bool:
        rec = rule.record
        newg = self._rewrite_output_for(rule, seq[pos])
        if newg is None or newg == seq[pos]:
            return False
        if not self._presentation_context_ok(rule, prov, pos, 1, seq=seq):
            return False
        applied.append(AppliedRule(step_index=pos, rule_line=rec.source_line, feature=rec.feature or '<no_feature>', phase=rule.phase, provenance=prov[pos]))
        seq[pos] = newg
        self._note_surprising(newg, surprising)
        return True

    def _apply_multiple_subst_at(self, seq: List[str], pos: int, rule: 'IndexedRule', applied: List[AppliedRule], surprising: Set[str], prov: List[FrozenSet[int]], components: List[Optional[int]]) -> bool:
        rec = rule.record
        atom = rule.left_atoms[0].strip()
        opts = _resolve_atom_to_glyphs(atom, self.index.fea.classes_expanded)
        if not opts or seq[pos] not in opts:
            return False
        if len(opts) == len(rule.rhs_outputs):
            return False
        if not self._presentation_context_ok(rule, prov, pos, 1, seq=seq):
            return False
        outs = rule.rhs_outputs
        applied.append(AppliedRule(step_index=pos, rule_line=rec.source_line, feature=rec.feature or '<no_feature>', phase=rule.phase, provenance=prov[pos]))
        self._replace_single_slot(seq, prov, components, pos, outs)
        for g in outs:
            self._note_surprising(g, surprising)
        return True

    def _apply_unmarked_ligature_at(self, seq: List[str], pos: int, rule: 'IndexedRule', applied: List[AppliedRule], surprising: Set[str], prov: List[FrozenSet[int]], components: List[Optional[int]]) -> bool:
        rec = rule.record
        k = len(rule.left_atoms)
        if pos + k > len(seq):
            return False
        matched = self._ligature_match_positions(seq, pos, rule)
        if matched is None:
            return False
        if not self._presentation_context_ok(rule, prov, pos, k, seq=seq):
            return False
        splice = self._splice_ligature_result(seq, prov, components, pos, k, rule, matched)
        if splice is None:
            return False
        new_seq, new_prov, new_components, outs = splice
        applied.append(AppliedRule(step_index=pos, rule_line=rec.source_line, feature=rec.feature or '<no_feature>', phase=rule.phase, provenance=_provenance_union([prov[mp] for mp in matched])))
        seq[:] = new_seq
        prov[:] = new_prov
        components[:] = new_components
        for g in outs:
            self._note_surprising(g, surprising)
        return True

    def _apply_multi_mark_contextual_at(self, seq: List[str], pos: int, rule: 'IndexedRule', applied: List[AppliedRule], surprising: Set[str], warnings: List[str], prov: List[FrozenSet[int]], components: List[Optional[int]]) -> bool:
        rec = rule.record
        if not self._marked_atoms_contiguous(rule):
            return False
        first, last = self._marked_span(rule)
        span = last - first + 1
        if pos + span > len(seq):
            return False
        if not self._match_lookback_window(rule, seq, pos):
            return False
        matched_positions = self._match_marked_span(rule, seq, pos)
        if matched_positions is None:
            return False
        end_pos = matched_positions[-1]
        if not self._match_lookahead_after_span(rule, seq, end_pos):
            return False
        if not self._presentation_context_ok(rule, prov, pos, span, seq=seq):
            return False
        if rec.invoked_lookup:
            mutated = False
            matched_identity = False
            offset = 0
            for mp in matched_positions:
                before_len = len(seq)
                callee_result = self._apply_callee_lookup_at(seq, mp + offset, rec.invoked_lookup, applied, surprising, prov, components)
                offset += len(seq) - before_len
                if callee_result is True:
                    mutated = True
                elif callee_result is False:
                    matched_identity = True
            if not mutated:
                if matched_identity and rec.lookup is not None:
                    self._retired_by_lookup.add((rec.lookup, prov[pos]))
                return False
            applied.append(AppliedRule(step_index=pos, rule_line=rec.source_line, feature=rec.feature or '<no_feature>', phase=rule.phase, provenance=_provenance_union([prov[mp] for mp in matched_positions if mp < len(prov)])))
            return True
        outs = rule.rhs_outputs
        if not outs:
            return False
        if len(outs) == 1:
            new_piece = [outs[0]]
        elif len(outs) == span:
            new_piece = list(outs)
        else:
            if warnings is not None:
                warnings.append(f'shape_sequence: rule line {rec.source_line} multi-mark span {span} but {len(outs)} RHS glyphs (expected 1 or {span}); skipping')
            return False
        matched_glyphs = [seq[mp] for mp in matched_positions]
        if new_piece == matched_glyphs:
            return False
        applied.append(AppliedRule(step_index=pos, rule_line=rec.source_line, feature=rec.feature or '<no_feature>', phase=rule.phase, provenance=_provenance_union([prov[mp] for mp in matched_positions])))
        consumed = [prov[mp] for mp in matched_positions]
        consumed_components = [components[mp] for mp in matched_positions]
        matched_set = set(matched_positions)
        new_slice: List[str] = []
        new_prov_slice: List[FrozenSet[int]] = []
        new_components_slice: List[Optional[int]] = []
        if len(new_piece) == 1:
            new_mid = [_provenance_union(consumed)]
            component_mid = _component_union(consumed_components)
            inserted = False
            for idx in range(pos, end_pos + 1):
                if idx in matched_set:
                    if not inserted:
                        new_slice.append(new_piece[0])
                        new_prov_slice.append(new_mid[0])
                        new_components_slice.append(component_mid)
                        inserted = True
                else:
                    new_slice.append(seq[idx])
                    new_prov_slice.append(prov[idx])
                    new_components_slice.append(components[idx])
        else:
            new_mid = list(consumed)
            k = 0
            for idx in range(pos, end_pos + 1):
                if idx in matched_set:
                    new_slice.append(new_piece[k])
                    new_prov_slice.append(new_mid[k])
                    new_components_slice.append(consumed_components[k])
                    k += 1
                else:
                    new_slice.append(seq[idx])
                    new_prov_slice.append(prov[idx])
                    new_components_slice.append(components[idx])
        seq[:] = seq[:pos] + new_slice + seq[end_pos + 1:]
        prov[:] = prov[:pos] + new_prov_slice + prov[end_pos + 1:]
        components[:] = components[:pos] + new_components_slice + components[end_pos + 1:]
        for g in new_piece:
            self._note_surprising(g, surprising)
        return True

    def _apply_single_mark_contextual_at(self, seq: List[str], pos: int, rule: 'IndexedRule', applied: List[AppliedRule], surprising: Set[str], warnings: List[str], prov: List[FrozenSet[int]], components: List[Optional[int]]) -> bool:
        rec = rule.record
        if not self._match_lookback_window(rule, seq, pos):
            return False
        mi = rule.marked_idx
        marked_atom = _strip_mark(rule.left_atoms[mi])
        if seq[pos] not in set(_resolve_atom_to_glyphs(marked_atom, self.index.fea.classes_expanded)):
            return False
        if not self._match_lookahead_window(rule, seq, pos):
            return False
        if not self._presentation_context_ok(rule, prov, pos, 1, seq=seq):
            return False
        if rec.invoked_lookup:
            callee_result = self._apply_callee_lookup_at(seq, pos, rec.invoked_lookup, applied, surprising, prov, components)
            if callee_result is not True:
                if callee_result is False and rec.lookup is not None:
                    self._retired_by_lookup.add((rec.lookup, prov[pos]))
                return False
            applied.append(AppliedRule(step_index=pos, rule_line=rec.source_line, feature=rec.feature or '<no_feature>', phase=rule.phase, provenance=prov[pos]))
            return True
        newg = self._rhs_glyph_for_marked(rule, seq, pos, warnings)
        if newg is None:
            return False
        if newg == seq[pos]:
            if rec.lookup is not None:
                self._retired_by_lookup.add((rec.lookup, prov[pos]))
            return False
        applied.append(AppliedRule(step_index=pos, rule_line=rec.source_line, feature=rec.feature or '<no_feature>', phase=rule.phase, provenance=prov[pos]))
        seq[pos] = newg
        self._note_surprising(newg, surprising)
        return True

    def _try_apply_rule_at(self, seq: List[str], pos: int, rule: 'IndexedRule', applied: List[AppliedRule], surprising: Set[str], warnings: List[str], prov: List[FrozenSet[int]], components: List[Optional[int]]) -> bool:
        """Apply *rule* if it matches with its span anchored at *pos*. Return True if mutated.

        **W9 — anchor convention varies by rule type, intentionally.** Each
        branch interprets *pos* in the way that makes its match check natural:

        * **Unmarked ligature** (``sub a b ... by ab;``): *pos* = position of
          the **first input atom**. The match consumes the indices returned by
          ``_ligature_match_positions`` — normally ``seq[pos : pos + k]``, but
          under ``lookupflag IgnoreMarks`` the matched indices can be
          non-contiguous, and skipped marks are re-emitted rather than
          consumed.
        * **Multi-mark skeleton** (``sub a' b' ... by ab;``, all atoms marked):
          *pos* = position of the **first marked atom** (= first input atom in
          this skeleton subset). Same span as ligature.
        * **Single-mark contextual** (``sub a b' c by aBc;``): *pos* = position
          of the **marked atom**. Lookback is matched into ``seq[pos - mi : pos]``
          and lookahead into ``seq[pos + 1 :]``.

        Strict OpenType scans from the first-input position regardless of where
        the marked atom sits. For Adobe Urdu's rule shapes the two scans return
        the same set of fired substitutions in the same order, so the simpler
        anchor-at-marked-atom convention is used here. If a future font shows
        OT-divergence on contextual rules with variable-length lookback, the
        single-mark branch should be re-anchored at the first-lookback position
        and the outer scan re-thought accordingly.
        """
        if self._is_single_atom_rewrite_rule(rule):
            return self._apply_single_atom_rewrite_at(seq, pos, rule, applied, surprising, prov)
        if rule.marked_idx is None and len(rule.left_atoms) == 1 and (len(rule.rhs_outputs) > 1):
            return self._apply_multiple_subst_at(seq, pos, rule, applied, surprising, prov, components)
        if self._is_unmarked_ligature(rule):
            return self._apply_unmarked_ligature_at(seq, pos, rule, applied, surprising, prov, components)
        if len(rule.record.marked_atoms) >= 2:
            return self._apply_multi_mark_contextual_at(seq, pos, rule, applied, surprising, warnings, prov, components)
        if rule.marked_idx is not None and len(rule.record.marked_atoms) == 1:
            return self._apply_single_mark_contextual_at(seq, pos, rule, applied, surprising, warnings, prov, components)
        return False

    def _apply_one_ot_substitution(self, seq: List[str], applied: List[AppliedRule], surprising: Set[str], warnings: List[str], prov: List[FrozenSet[int]], rule_fire_snapshots: Dict[int, List[str]], components: List[Optional[int]]) -> bool:
        """Apply the first matching substitution in OpenType lookup order.

        Nesting is rule-major across lookups and position-major within each
        lookup. Every rule kind (rewrites, multiples, ligatures, and contextual
        substitutions) runs through this single ordered loop.

        At each buffer position, the lookup tries its rules in source order.
        The first match retires that position for the rest of the lookup.
        Retirement keys on ``(lookup, prov[pos])`` so it survives mid-shape
        buffer length changes from ``ccmp`` decompositions.

        Anchor semantics depend on rule kind (see ``_try_apply_rule_at``):
        ``pos`` is the first input atom for ligatures and the marked atom for
        contextual rules. On first firing, records ``seq`` in
        ``rule_fire_snapshots`` keyed by rule line.
        """
        for gi, (feat, lk, group, anchor_index) in enumerate(self._lookup_groups_in_ot_order()):
            if gi < self._lookup_watermark:
                continue
            for pos in range(len(seq)):
                if lk is not None and (lk, prov[pos]) in self._retired_by_lookup:
                    continue
                g_here = seq[pos]
                for rule, anchor_glyphs in group if anchor_index is None else anchor_index.get(g_here, ()):
                    if anchor_glyphs is not None and g_here not in anchor_glyphs:
                        continue
                    if lk is not None and (lk, prov[pos]) in self._retired_by_lookup:
                        break
                    before = len(applied)
                    if self._try_apply_rule_at(seq, pos, rule, applied, surprising, warnings, prov, components):
                        if lk is not None:
                            self._retired_by_lookup.add((lk, prov[pos]))
                        self._lookup_watermark = gi
                        snapshot = list(seq)
                        for ar in applied[before:]:
                            rule_fire_snapshots.setdefault(ar.rule_line, snapshot)
                        return True
        return False

    def _lookup_groups_in_ot_order(self) -> List[Tuple[Optional[str], Optional[str], List[Tuple['IndexedRule', Optional[FrozenSet[str]]]], Optional[Dict[str, List[Tuple['IndexedRule', FrozenSet[str]]]]]]]:
        """OT-ordered rules grouped into consecutive runs by lookup.

        Returns ``[(feature_tag, lookup_name, [(rule, anchor_glyph_set), ...],
        anchor_index), ...]`` in the same order ``_rules_in_ot_order`` yields, so grouping
        never reorders rules — it only marks where one lookup's subtables end
        and the next lookup's begin, which is the boundary
        ``_apply_one_ot_substitution`` needs to switch from position-major
        back to rule-major.

        ``feature_tag`` rides along because the W12 watermark is per-feature:
        group *index* order only tracks the shaper's lookup order within one
        feature (see ``_apply_one_ot_substitution``).

        Rules with ``lookup is None`` (feature-level rules outside any
        ``lookup`` block) group by feature and are never retired: without a
        lookup name there is no pass to retire the position *from*.

        Cached: the grouping and the per-rule anchor sets are both derived
        from the immutable rule list. Building the anchor sets here rather
        than per (rule, position) is what keeps the extra nesting level from
        costing anything — it is measurably faster than the flat loop it
        replaced.

        The fourth element is an **anchor index**: ``{glyph_name: [(rule,
        anchor_set), ...]}`` holding, per glyph, only the rules whose anchor
        atom can match it, in source order. The anchor set membership test in
        ``_apply_one_ot_substitution`` rejects ~97% of (rule, position) pairs,
        and paying it per pair was that loop's whole self-cost: 2.0s of a
        7.9s 10,005-row rebuild, profiled 2026-09-16. The index reaches the
        same 3% by lookup instead of by scan. ``None`` when any rule in the
        group has no anchor set (``_first_atom_glyph_set`` returned ``None``),
        because such a rule must be tried at every position and no
        by-glyph bucket can express that — those groups keep the flat scan.
        """
        if getattr(self, '_lookup_group_cache', None) is None:
            groups: List[Tuple[Tuple[Optional[str], Optional[str]], Optional[str], List['IndexedRule']]] = []
            for rule in self._rules_in_ot_order():
                lk = rule.record.lookup
                key = (rule.record.feature, lk)
                if groups and groups[-1][0] == key:
                    groups[-1][2].append(rule)
                else:
                    groups.append((key, lk, [rule]))
            cache = []
            for key, lk, rules in groups:
                pairs = [(r, self._first_atom_glyph_set(r)) for r in rules]
                index: Optional[Dict[str, List[Tuple['IndexedRule', FrozenSet[str]]]]]
                if any((anchor is None for _r, anchor in pairs)):
                    index = None
                else:
                    index = {}
                    for entry in pairs:
                        for g in entry[1]:
                            index.setdefault(g, []).append(entry)
                cache.append((key[0], lk, pairs, index))
            self._lookup_group_cache = cache
        return self._lookup_group_cache

    def _apply_ot_ordered_substitutions_until_fixed(self, seq: List[str], applied: List[AppliedRule], surprising: Set[str], warnings: List[str], prov: List[FrozenSet[int]], rule_fire_snapshots: Dict[int, List[str]], components: List[Optional[int]]) -> bool:
        """Repeat OT-ordered substitutions until a full scan applies nothing.

        All rules (including single-glyph positional rewrites) share one
        rank-ordered pass so ``ccmp`` decompositions and ``isol``/``init``/
        ``medi``/``fina`` rewrites interleave in OpenType feature order.

        Stops early with a warning if the whole buffer state repeats, catching
        oscillating cross-feature rule pairs that per-lookup retirement cannot
        block.
        """
        changed = False
        seen_states: Set[Tuple[str, ...]] = {tuple(seq)}
        while self._apply_one_ot_substitution(seq, applied, surprising, warnings, prov, rule_fire_snapshots, components):
            changed = True
            state = tuple(seq)
            if state in seen_states:
                warnings.append("shape_sequence: buffer state repeated during the OT pass (oscillating rule pair — e.g. two features rewriting each other's output, which this walker cannot gate by language system); stopping this pass early")
                break
            seen_states.add(state)
        return changed

    def _ligature_match_positions(self, seq: Sequence[str], pos: int, rule: 'IndexedRule') -> Optional[List[int]]:
        """Buffer indices matched by each ligature input atom, or ``None``.

        Under ``lookupflag IgnoreMarks`` the matched indices need not be
        contiguous: skipped marks sit in the gaps. Callers must splice using
        these indices rather than assuming ``seq[pos : pos + k]``, because a
        skipped mark is matched *over*, not consumed, and has to survive the
        substitution (see ``_splice_ligature_result``).
        """
        k = len(rule.left_atoms)
        ignore = rule.record.ignore_marks
        ce = self.index.fea.classes_expanded
        matched: List[int] = []
        si = pos
        for j in range(k):
            if ignore and j > 0:
                while si < len(seq) and self._is_mark_glyph(seq[si]):
                    si += 1
            if si >= len(seq):
                return None
            atom = rule.left_atoms[j].strip()
            opts = _resolve_atom_to_glyphs(atom, ce)
            if not opts:
                return None
            if seq[si] not in opts:
                return None
            matched.append(si)
            si += 1
        return matched

    def _ligature_output_glyphs(self, seq: Sequence[str], pos: int, k: int, rule: 'IndexedRule') -> Optional[List[str]]:
        """RHS glyphs this ligature rule emits, or ``None`` if unresolvable."""
        outs = rule.rhs_outputs
        if not outs:
            return None
        if len(outs) == 1 or len(outs) == k:
            return list(outs)
        ce = self.index.fea.classes_expanded
        first_opts = _resolve_atom_to_glyphs(rule.left_atoms[0].strip(), ce)
        try:
            idx = first_opts.index(seq[pos])
        except ValueError:
            return None
        if idx >= len(outs):
            return None
        return [outs[idx]]

    def _splice_ligature_result(self, seq: List[str], prov: List[FrozenSet[int]], components: List[Optional[int]], pos: int, k: int, rule: 'IndexedRule', matched: Optional[Sequence[int]]=None) -> Optional[Tuple[List[str], List[FrozenSet[int]], List[Optional[int]], List[str]]]:
        """Replace matched inputs and carry skipped marks' component indexes.

        ``matched`` is the index list from ``_ligature_match_positions``. Marks
        skipped inside the matched span (``lookupflag IgnoreMarks``) are *not*
        input: they are re-emitted after the output glyphs so they survive the
        ligature, and the tail resumes after the **last** matched index rather
        than at ``pos + k``. Passing ``matched=None`` falls back to the
        contiguous assumption, which is only correct when no marks were skipped.

        Component indexes are assigned only when the rule actually ligates.
        ``_ligature_output_glyphs`` emits either ``k`` outputs or exactly one,
        so ``len(outs) == k`` is a per-glyph rewrite that forms no ligature and
        every neighbouring mark keeps the component it already carried;
        numbering them would send a later anchor lookup hunting ``topAR2`` on a
        base that is not a ligature at all.

        Where the rule does ligate, assignment **overwrites** rather than
        composes: indexes are 1-based over ``matched``, a mark skipped inside
        the span takes the count of inputs before it, and a mark trailing the
        span takes ``len(matched)`` (the shaper's last-component default). A
        mark already carrying an index from an earlier ligature is renumbered,
        because the new ligature redraws the component boundaries its old index
        was measured against.
        """
        outs = self._ligature_output_glyphs(seq, pos, k, rule)
        if outs is None:
            return None
        if matched is None:
            matched = tuple(range(pos, pos + k))
        matched = tuple(matched)
        if not matched:
            return None
        matched_set = set(matched)
        first, last = (matched[0], matched[-1])
        skipped = [i for i in range(first, last + 1) if i not in matched_set]
        tail_components = list(components[last + 1:])
        if len(outs) == k:
            output_provenance = [prov[i] for i in matched]
            output_components = [components[i] for i in matched]
            skipped_components = [components[i] for i in skipped]
        else:
            output_provenance = [_provenance_union([prov[i] for i in matched])]
            output_components = [_component_union([components[i] for i in matched])]
            skipped_components = [sum((1 for matched_index in matched if matched_index < i)) for i in skipped]
            for offset, glyph in enumerate(seq[last + 1:]):
                if not self._is_mark_glyph(glyph):
                    break
                tail_components[offset] = len(matched)
        return (seq[:first] + outs + [seq[i] for i in skipped] + seq[last + 1:], prov[:first] + output_provenance + [prov[i] for i in skipped] + prov[last + 1:], components[:first] + output_components + skipped_components + tail_components, list(outs))

    def _reorder_marks_for_shaping(self, inp: Sequence[str], jt_arg: Optional[Tuple[str, ...]], warnings: List[str]) -> Tuple[List[str], Optional[Tuple[str, ...]], List[int]]:
        """HarfBuzz's pre-GSUB mark reordering (W13).

        No-op unless ``glyph_to_codepoint`` was injected — the walker is
        otherwise cmap-free and cannot know a glyph's combining class.

        Returns ``(buffer_to_shape, permuted_joining_types, order)``, where
        ``order[i]`` is the **input** index the shaped buffer's position ``i``
        came from. Everything positional must be rebased through ``order``, not
        just carried along:

        * ``joining_types`` is permuted here, because it is consumed during
          shaping.
        * ``output_provenance`` is seeded from ``order`` by the caller. This is
          the part that was wrong when W13 landed: ``shape_sequence`` reports
          ``input_sequence`` as *handed* (correct — that is HarfBuzz's own
          split between the client's text and the shaper's buffer), but seeded
          provenance from the *reordered* buffer, so a caller resolving
          provenance against ``input_sequence`` — the only sequence it is given
          — attributed each reordered mark to its neighbour's codepoint. See
          ``scripts/kern/arabic_corpus_to_pairlist.py``, which masks provenance
          against character-index ranges to place glyphs on either side of a
          kern split; NFC input does not avoid this, since NFC order is not
          HarfBuzz order (that is W13's whole premise).

        Reordering only ever permutes *within* one base's mark run, never across
        a base, so a positional side-table stays meaningful under it and length
        never changes.
        """
        g2c = self.glyph_to_codepoint
        if not g2c:
            return (list(inp), jt_arg, list(range(len(inp))))
        names = list(inp)
        tagged = [f'\x00{i}' for i in range(len(names))]
        tag_map = {tagged[i]: names[i] for i in range(len(names))}
        cp_map = {tagged[i]: g2c[names[i]] for i in range(len(names)) if names[i] in g2c}
        reordered_tags = reorder_glyph_names(tagged, cp_map)
        identity = list(range(len(names)))
        if reordered_tags == tagged:
            return (names, jt_arg, identity)
        order = [int(t[1:]) for t in reordered_tags]
        if sorted(order) != identity:
            warnings.append('shape_sequence: mark reordering did not return a permutation; shaping the buffer as handed')
            return (names, jt_arg, identity)
        out = [tag_map[t] for t in reordered_tags]
        new_jt = tuple((jt_arg[i] for i in order)) if jt_arg is not None else None
        return (out, new_jt, order)

    def shape_sequence(self, seed_glyphs: Sequence[str], *, joining_types: Optional[Sequence[str]]=None) -> ShapedSequence:
        """Apply GSUB substitutions to a glyph-name sequence in OpenType order.

        Runs one ``_apply_ot_ordered_substitutions_until_fixed`` pass over a
        single mutable buffer. Lookups execute rule-major across lookups and
        position-major within each lookup; the first matching rule (including an
        identity match) retires that provenance slot for the rest of the lookup.

        Args:
            seed_glyphs: Input glyph names in logical order.
            joining_types: Optional Unicode joining-type letters (one per seed
                glyph). When supplied, presentation features (``isol``, ``fina``,
                ``fin2``, ``fin3``, ``medi``, ``med2``, ``init``) fire only when
                the cluster matches that slot. When omitted, they apply to every
                matching glyph name.

        Tie-break is OpenType feature order, then source line. Validate against
        HarfBuzz when a compiled font is available.
        """
        inp = list(seed_glyphs)
        warnings: List[str] = self._initial_warnings()
        surprising: Set[str] = set()
        if self.is_glyph_in_font is not None:
            missing = [g for g in inp if not self.is_glyph_in_font(g)]
            if missing:
                warnings.append('glyphs not in font: ' + ', '.join((repr(n) for n in missing)))
                return ShapedSequence(input_sequence=list(inp), output_sequence=list(inp), output_provenance=[frozenset({i}) for i in range(len(inp))], applied_rules=[], warnings=warnings, surprising_glyphs_seen=surprising, components=[None] * len(inp))
        jt_arg: Optional[tuple[str, ...]] = None
        if joining_types is not None:
            jt_list = list(joining_types)
            if len(jt_list) != len(inp):
                warnings.append('shape_sequence: len(joining_types) != len(seed_glyphs); presentation gating disabled')
            else:
                jt_arg = tuple(jt_list)
        buf_in, jt_arg, buf_order = self._reorder_marks_for_shaping(inp, jt_arg, warnings)
        self._joining_types = jt_arg
        try:
            seq = list(buf_in)
            prov: List[FrozenSet[int]] = [frozenset({i}) for i in buf_order]
            components: List[Optional[int]] = [None] * len(seq)
            self._retired_by_lookup = set()
            self._lookup_watermark = 0
            applied: List[AppliedRule] = []
            rule_fire_snapshots: Dict[int, List[str]] = {}
            self._apply_ot_ordered_substitutions_until_fixed(seq, applied, surprising, warnings, prov, rule_fire_snapshots, components)
            return ShapedSequence(input_sequence=list(inp), output_sequence=seq, output_provenance=list(prov), applied_rules=applied, warnings=warnings, surprising_glyphs_seen=surprising, rule_fire_snapshots=rule_fire_snapshots, components=list(components))
        finally:
            self._joining_types = None

def make_exit_anchor_checker_from_ufo(ufo_path: Path) -> Callable[[str], bool]:
    """Build a `has_exit_anchor` callable by reading anchors from a UFO's
    default layer. Lazy-reads .glif files on first access; caches results."""
    name_to_file = _ufo_glyph_name_to_file(ufo_path)
    anchor_cache: Dict[str, List[str]] = {}

    def anchor_names(glyph_name: str) -> List[str]:
        if glyph_name in anchor_cache:
            return anchor_cache[glyph_name]
        anchor_cache[glyph_name] = _ufo_anchor_names_for_glyph(ufo_path, name_to_file, glyph_name)
        return anchor_cache[glyph_name]
    cache: Dict[str, bool] = {}

    def has_exit(glyph_name: str) -> bool:
        if glyph_name in cache:
            return cache[glyph_name]
        result = 'exit' in anchor_names(glyph_name)
        cache[glyph_name] = result
        return result
    return has_exit

def make_is_combining_mark_from_ufo(ufo_path: Path) -> Callable[[str], bool]:
    """Build ``is_combining_mark`` using the RA rule: any ``_``-prefixed anchor.

    Same convention as ``mark_picker.glyph_has_underscore_anchor`` /
    ``walker_cache._build_is_combining_mark`` (for ``lookupflag IgnoreMarks``).
    """
    name_to_file = _ufo_glyph_name_to_file(ufo_path)
    anchor_cache: Dict[str, List[str]] = {}

    def anchor_names(glyph_name: str) -> List[str]:
        if glyph_name in anchor_cache:
            return anchor_cache[glyph_name]
        anchor_cache[glyph_name] = _ufo_anchor_names_for_glyph(ufo_path, name_to_file, glyph_name)
        return anchor_cache[glyph_name]
    cache: Dict[str, bool] = {}

    def is_mark(glyph_name: str) -> bool:
        if glyph_name in cache:
            return cache[glyph_name]
        result = any((n.startswith('_') for n in anchor_names(glyph_name)))
        cache[glyph_name] = result
        return result
    return is_mark

def _ufo_glyph_name_to_file(ufo_path: Path) -> Dict[str, str]:
    glyphs_dir = ufo_path / 'glyphs'
    contents_plist = glyphs_dir / 'contents.plist'
    if not contents_plist.is_file():
        return {}
    import plistlib
    with contents_plist.open('rb') as f:
        return dict(plistlib.load(f))

def _ufo_anchor_names_for_glyph(ufo_path: Path, name_to_file: Dict[str, str], glyph_name: str) -> List[str]:
    import xml.etree.ElementTree as ET
    fname = name_to_file.get(glyph_name)
    if not fname:
        return []
    path = ufo_path / 'glyphs' / fname
    if not path.is_file():
        return []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return []
    return [str(a.get('name')) for a in root.findall('anchor') if a.get('name')]

_HB_MODIFIED_CCC: Dict[int, int] = {27: 28, 28: 29, 29: 30, 30: 31, 31: 32, 32: 33, 33: 27}
MODIFIER_COMBINING_MARKS: FrozenSet[int] = frozenset({1620, 1621, 1624, 1756, 1763, 1767, 1768, 2259, 2291})

def modified_combining_class(codepoint: int) -> int:
    """Combining class as **HarfBuzz** ranks it, not as Unicode declares it."""
    ccc = _ud.combining(chr(codepoint))
    return _HB_MODIFIED_CCC.get(ccc, ccc)

def is_combining(codepoint: int) -> bool:
    return _ud.combining(chr(codepoint)) != 0

def _shift_modifier_marks(cps: List[int], ccs: List[int]) -> None:
    """UTR#53 in place: hoist MCM runs ahead of the 220/230 classes.

    Follows ``reorder_marks_arabic``: for each of ccc 220 then 230, find the run
    of MCM marks at that class and move it to the front of the mark sequence,
    renumbering the moved run to 0 so the next iteration steps over it.
    """
    start, end = (1, len(cps))
    i = start
    for cc in (220, 230):
        while i < end and ccs[i] < cc:
            i += 1
        if i == end:
            break
        if ccs[i] > cc:
            continue
        j = i
        while j < end and ccs[j] == cc and (cps[j] in MODIFIER_COMBINING_MARKS):
            j += 1
        if i == j:
            continue
        run_cps, run_ccs = (cps[i:j], ccs[i:j])
        del cps[i:j]
        del ccs[i:j]
        cps[start:start] = run_cps
        ccs[start:start] = run_ccs
        for k in range(start, start + len(run_cps)):
            ccs[k] = 0
        start += len(run_cps)
        i = start

def reorder_cluster(cluster: Sequence[int]) -> List[int]:
    """``[base_cp, mark_cp, ...]`` -> the order HarfBuzz hands to GSUB.

    Length is always preserved; nothing is dropped or composed. The
    no-composition part is a **known gap**, not only a contract — see Known
    limits in the module docstring (W14).
    """
    if len(cluster) < 3:
        return list(cluster)
    base, marks = (cluster[0], list(cluster[1:]))
    marks.sort(key=modified_combining_class)
    cps = [base] + marks
    ccs = [0] + [modified_combining_class(m) for m in marks]
    _shift_modifier_marks(cps, ccs)
    return cps

def reorder_codepoints(cps: Sequence[int]) -> List[int]:
    """Split a buffer into base+marks clusters and reorder each.

    Leading marks with no base pass through untouched.

    Status: unfinished wiring — the codepoint-level entry point, unreached
    The walker works in glyph names and has no cmap, so the live path through
    this module is ``reorder_glyph_names`` (``gsub_resolution_walker.py:2566``),
    which does its own cluster splitting over a name buffer. This function is the
    same split expressed over codepoints, and nothing production calls it.

    It is not rot, for two reasons. ``docs/RA_TRACKER.md`` W17 (OPEN) reasons
    about this function by name to establish what the walker *cannot* currently
    detect — its finding is that W17's input leaves the mark run unmoved, so this
    returns the input unchanged while HarfBuzz still composes, because the
    unblocking is the invisible ccc renumbering inside ``_shift_modifier_marks``
    rather than the movement. Deleting it would orphan that argument. And the
    W17 fix shape named there ("compose using HarfBuzz's modified classes")
    operates on codepoints, not glyph names, which is the level this function
    already works at.

    Filed 2026-07-30 (dead-symbol triage). Wiring it means whatever W17's fix
    turns out to need; do not delete it ahead of that.
    """
    cps = list(cps)
    out: List[int] = []
    i = 0
    while i < len(cps) and is_combining(cps[i]):
        out.append(cps[i])
        i += 1
    while i < len(cps):
        j = i + 1
        while j < len(cps) and is_combining(cps[j]):
            j += 1
        out.extend(reorder_cluster(cps[i:j]))
        i = j
    return out

def reorder_glyph_names(glyphs: Sequence[str], glyph_to_codepoint: Dict[str, int]) -> List[str]:
    """Reorder a **glyph-name** buffer using a name -> codepoint map.

    The walker works in glyph names and has no cmap, so it injects the map (see
    ``goadb_parser.build_production_to_unicode``). Glyph names absent from the
    map are treated as non-combining bases: unmapped means unencoded, and an
    unencoded glyph has no combining class to sort by.
    """
    names = list(glyphs)
    cps: List[Optional[int]] = [glyph_to_codepoint.get(g) for g in names]

    def combining_at(k: int) -> bool:
        cp = cps[k]
        return cp is not None and is_combining(cp)
    out: List[str] = []
    i = 0
    while i < len(names) and combining_at(i):
        out.append(names[i])
        i += 1
    while i < len(names):
        j = i + 1
        while j < len(names) and combining_at(j):
            j += 1
        if j - i < 3:
            out.extend(names[i:j])
        else:
            cluster_names = names[i:j]
            cluster_cps = [cps[k] for k in range(i, j)]
            by_cp: Dict[int, List[str]] = {}
            for nm, cp in zip(cluster_names, cluster_cps):
                by_cp.setdefault(cp, []).append(nm)
            for cp in reorder_cluster([c for c in cluster_cps]):
                out.append(by_cp[cp].pop(0))
        i = j
    return out
