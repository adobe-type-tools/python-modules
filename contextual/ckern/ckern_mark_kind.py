"""Shared kind and side derivation for contextual-kern mark tokens.

``KERN_MARK_STEM_SIDES`` lists the mark anchor stems of every font that uses
the shared writers, such as Urdu ``topAR``, Source Arabic Sans ``aboveAR`` and
Hebrew ``aboveHE``. A project adds its own stems here. Kind groups are derived
on demand and are never persisted in font groups.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/ckern_mark_kind.py
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, Iterable, Mapping, Sequence, Set, Tuple
from contextual.gsub.script_profiles import KERN_MARK_STEM_SIDES, NASTALIQ_DIALECT
IJAM = 'ijam'
HARAKAT = 'harakat'
DECLARED_IJAM = NASTALIQ_DIALECT.declared_ijam
DECLARED_HARAKAT = NASTALIQ_DIALECT.declared_harakat
UNRULED_MARKS: FrozenSet[str] = frozenset()
CKERN_IJAM_ABOVE_ARAB = 'CKERN_IJAM_ABOVE_ARAB'
CKERN_IJAM_BELOW_ARAB = 'CKERN_IJAM_BELOW_ARAB'
CKERN_IJAM_CENTER_ARAB = 'CKERN_IJAM_CENTER_ARAB'
CKERN_HARAKAT_ABOVE_ARAB = 'CKERN_HARAKAT_ABOVE_ARAB'
CKERN_HARAKAT_BELOW_ARAB = 'CKERN_HARAKAT_BELOW_ARAB'
CKERN_HARAKAT_CENTER_ARAB = 'CKERN_HARAKAT_CENTER_ARAB'
KIND_CLASS_NAMES = (CKERN_IJAM_ABOVE_ARAB, CKERN_IJAM_BELOW_ARAB, CKERN_IJAM_CENTER_ARAB, CKERN_HARAKAT_ABOVE_ARAB, CKERN_HARAKAT_BELOW_ARAB, CKERN_HARAKAT_CENTER_ARAB)

def mark_filter_members(slot_members: Iterable[Iterable[str]], glyph_is_mark: Callable[[str], bool]) -> Tuple[str, ...]:
    """Return the sorted marks named by the expanded rule slots."""
    return tuple(sorted({str(name) for members in slot_members for name in members if glyph_is_mark(str(name))}))
_KIND_SIDE_CLASS = {(IJAM, 'above'): CKERN_IJAM_ABOVE_ARAB, (IJAM, 'below'): CKERN_IJAM_BELOW_ARAB, (IJAM, 'center'): CKERN_IJAM_CENTER_ARAB, (HARAKAT, 'above'): CKERN_HARAKAT_ABOVE_ARAB, (HARAKAT, 'below'): CKERN_HARAKAT_BELOW_ARAB, (HARAKAT, 'center'): CKERN_HARAKAT_CENTER_ARAB}

class KernMarkSideError(ValueError):
    """A named mark has no placeable contextual-kern side."""

@dataclass(frozen=True)
class MarkKindDerivation:
    """Derived, never-stored kind-class view of a mark inventory."""
    classes: Mapping[str, FrozenSet[str]]
    kinds: Mapping[str, str]
    sides: Mapping[str, FrozenSet[str]]
    stems: Mapping[str, FrozenSet[str]]
    harakat: FrozenSet[str]
    flagged: FrozenSet[str]
    unplaced: Mapping[str, FrozenSet[str]]

def substitution_roles(rule_shapes: Iterable[Tuple[int, Sequence[str]]]) -> Tuple[Set[str], Set[str]]:
    """Return (letter-decomposition outputs, mark-composition outputs).

    Each input pair carries the number of substituted input atoms and the
    parser-expanded output glyphs. Feature tags are deliberately not consulted.
    """
    decomposed: Set[str] = set()
    composed: Set[str] = set()
    for input_count, outputs in rule_shapes:
        if input_count == 1 and len(outputs) > 1:
            decomposed.update(outputs)
        elif input_count > 1 and len(outputs) == 1:
            composed.update(outputs)
    return (decomposed, composed)

def classify_mark_kind(name: str, decomposed: Set[str], composed: Set[str]) -> str:
    """Apply orthographic rulings, then substitution roles and the safe default."""
    if name in DECLARED_IJAM:
        return IJAM
    if name in DECLARED_HARAKAT:
        return HARAKAT
    if name in composed:
        return HARAKAT
    if name in decomposed:
        return IJAM
    return HARAKAT

def mark_side_for_stem(stem: str) -> str | None:
    """Return the side for a canonical stem from ``mark_anchor_family``."""
    normalized = stem[1:] if stem.startswith('_') else stem
    return KERN_MARK_STEM_SIDES.get(normalized)

def require_mark_sides(mark_name: str, stems: Iterable[str]) -> frozenset[str]:
    """Resolve canonical stems on a named mark, refusing any unplaceable one."""
    normalized = sorted(set(stems))
    if not normalized:
        raise KernMarkSideError(f'{mark_name}: no mark-anchor stem to place')
    sides = set()
    unplaced = []
    for stem in normalized:
        side = mark_side_for_stem(stem)
        if side is None:
            unplaced.append(stem)
        else:
            sides.add(side)
    if unplaced:
        names = ', '.join(unplaced)
        raise KernMarkSideError(f'{mark_name}: unplaceable contextual-kern side for stem(s): {names}')
    return frozenset(sides)

def derive_mark_kind_classes(mark_stems: Mapping[str, Iterable[str]], rule_shapes: Iterable[Tuple[int, Sequence[str]]]) -> MarkKindDerivation:
    """Derive the kind classes for the caller's eligible mark inventory.

    ``mark_stems`` maps each eligible mark to canonical stems from
    ``mark_anchor_family``; a leading ``_`` is accepted. Unplaceable stems are
    reported in ``unplaced`` and contribute to no class. A builder that names
    such a mark calls :func:`require_mark_sides` to refuse it.
    """
    decomposed, composed = substitution_roles(rule_shapes)
    classes: Dict[str, Set[str]] = {name: set() for name in KIND_CLASS_NAMES}
    kinds: Dict[str, str] = {}
    sides: Dict[str, FrozenSet[str]] = {}
    stems_by_mark: Dict[str, FrozenSet[str]] = {}
    unplaced: Dict[str, FrozenSet[str]] = {}
    for mark in sorted(mark_stems):
        stems = frozenset((stem[1:] if stem.startswith('_') else stem for stem in mark_stems[mark]))
        kind = classify_mark_kind(mark, decomposed, composed)
        mark_sides = frozenset((side for stem in stems if (side := mark_side_for_stem(stem)) is not None))
        missing = frozenset((stem for stem in stems if mark_side_for_stem(stem) is None))
        kinds[mark] = kind
        sides[mark] = mark_sides
        stems_by_mark[mark] = stems
        if missing or not stems:
            unplaced[mark] = missing
        for side in mark_sides:
            classes[_KIND_SIDE_CLASS[kind, side]].add(mark)
    return MarkKindDerivation(classes={name: frozenset(members) for name, members in classes.items()}, kinds=kinds, sides=sides, stems=stems_by_mark, harakat=frozenset((mark for mark, kind in kinds.items() if kind == HARAKAT)), flagged=frozenset((mark for mark in kinds if mark in UNRULED_MARKS)), unplaced=unplaced)
