"""Emit contextual cmark-pre.fea from decoded UFO anchors (Track C).

Shared by ``cmarkFeatureWriter.py`` and ``emit_cmark_poc.py``.
"""
from __future__ import annotations
import heapq
import math
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from itertools import groupby, product
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union
from ..gsub.compact_anchor_resolver import AR_BASES, AnchorBodyParse, AnchorContextDecoder, AnchorRef, DecodeResult, HE_BASES, canonicalize_anchor_name, parse_anchor_body, refs_from_body_parse, semantic_chains, split_whole_chain_or, writer_mark_policy
from .anchor_trigger_oracle import DISPOSITION_LABELS, DISPOSITION_SEED_UNRESOLVED, DISPOSITION_UNREACHABLE_PROVEN, TriggerOracle
from ..io.fea_parse import REGEN_CMD_PREFIX, fea_header, parse_fea, regen_command
from ..gsub.follower_effective_outputs import follower_effective_outputs
from ..io.goadb_parser import find_goadb_path, load_active_goadb_production_names, merge_shadow_shaping_equivalent, parse_goadb_shadow_map, resolve_goadb_merge_shadow
from ..gsub.gsub_resolution_walker import GsubResolutionWalker, make_exit_anchor_checker_from_ufo
from ..gsub.fea_preview_controls import cold_start_profile, discover_from_fea_path
from ..gsub.letter_codes import DECOMPOSE_BASE_BY_CODE, get_letter_code_for_glyph_name
from .lookup_sig import lookup_emit_from_anchor, lookup_hash_comment, undefined_class_tokens, unmapped_tilde_tokens
from .mark_anchor_stem import COMPONENT_INDEX_PATTERN, STEM_DIRECTION, anchor_stem, split_component_index

from .stack_cap import MarkStackCap, compile_source_features, substitution_facts
from ..io.named_class_map import fea_class_for_token
from ..io.ufo_reader import GlyphAnchor, UFOReader
from ..gsub.letter_codes import joining_type_for_letter_code, load_default_joining_type_map
from ..gsub.script_profiles import target_feature_for_anchor
from .mark_anchor_stem import ctx_base_re, mark_anchor_family
_DECOMPOSE_CODE_BY_FOLLOWER_BASE = {v: k for k, v in DECOMPOSE_BASE_BY_CODE.items()}
_MERGE_NEAR_EPSILONS = (5, 10, 20)
_AR_CONTEXTUAL_STEMS = tuple(sorted((b[:-2] for b in AR_BASES)))
_HE_CONTEXTUAL_STEMS = tuple(sorted((b[:-2] for b in HE_BASES)))
_NON_AR_CONTEXTUAL_STEMS = ('aboveLC', 'below', 'corner', 'sarkash', 'inside', 'base')
_CONTEXTUAL_ANCHOR_RE = re.compile('^(' + '|'.join(_AR_CONTEXTUAL_STEMS + _HE_CONTEXTUAL_STEMS + _NON_AR_CONTEXTUAL_STEMS) + ')(AR|HE|DV|UR)?(?:' + COMPONENT_INDEX_PATTERN + ')?\\.', re.IGNORECASE)

def _emit_ligature_contexts(adapter) -> Tuple[str, int]:
    """Emit indexed CXT anchors as top-level helpers, using the Adobe house convention."""
    glyphs = adapter.anchor_glyphs()
    families = {anchor_stem(anchor.name)[1:] for glyph in glyphs.values() for anchor in glyph.anchors if anchor.name.startswith('_')}
    blocks: Dict[Tuple[str, str], List[str]] = {}
    for name in sorted(glyphs):
        defaults = {}
        contexts = {}
        for anchor in glyphs[name].anchors:
            head, separator, context = anchor.name.partition('CXT-')
            stem, component, body = split_component_index(head)
            if separator:
                if not context or component is None or component < 1 or body:
                    raise ValueError(f'{name}: invalid indexed contextual anchor {anchor.name}')
                if not re.fullmatch('[A-Za-z_][A-Za-z_0-9.]*', context):
                    raise ValueError(f'{name}: invalid contextual lookup name {context}')
                key = (stem, context)
                anchors = contexts.setdefault(key, {})
            elif component is not None and (not body) and (not stem.startswith('_')):
                key = stem
                anchors = defaults.setdefault(key, {})
            else:
                continue
            if component in anchors and anchors[component] != anchor.position:
                raise ValueError(f'{name}: competing coordinates for {anchor.name}')
            anchors[component] = anchor.position
        for (stem, context), overrides in sorted(contexts.items()):
            if stem not in families:
                raise ValueError(f'{name}: no attaching mark family for {stem}CXT-{context}')
            anchors = dict(defaults.get(stem, {}))
            if not anchors or set(anchors) != set(range(1, max(anchors) + 1)):
                raise ValueError(f'{name}: incomplete default ligature anchors for {stem}')
            if not overrides.keys() <= anchors.keys():
                raise ValueError(f'{name}: contextual {stem} component has no default anchor')
            anchors.update(overrides)
            components = [f'<anchor {adapter.anchor_position_string(position)}> mark @MC_{stem}' for component, position in sorted(anchors.items())]
            blocks.setdefault((stem, context), []).append(f'    pos ligature {name} ' + ' ligComponent '.join(components) + ';')
    text = []
    for (stem, context), lines in sorted(blocks.items()):
        lookup = f'MARK_LIGATURE_{stem}_{context}'
        text.extend([f'lookup {lookup} useExtension {{', *lines, f'}} {lookup};', ''])
    return ('\n'.join(text), len(blocks))

@dataclass
class EmitStats:
    live: int = 0
    defect: int = 0
    suppressed: int = 0
    skipped_unparsed: int = 0
    anchor_names: int = 0
    host_instances: int = 0
    mark_base_helpers_before: int = 0
    mark_base_helpers_after: int = 0
    chain_pos_rules: int = 0
    stackable_flagged: int = 0
    unreachable_proven: int = 0
    seed_unresolved: int = 0
    trigger_reasons: Counter = field(default_factory=Counter)
    body_slots_compared: int = 0
    body_slots_not_compared: int = 0
    trigger_oracle_unavailable: str = ''
    features_fea_sha256_prefix: str = ''

@dataclass
class AnchorGroup:
    anchor_name: str
    hosts: List[GlyphAnchor] = field(default_factory=list)
_MARK_CODE_RE = re.compile('^[BA]\\d+$')

@dataclass
class BlockPlan:
    anchor_name: str
    group: AnchorGroup
    decoded: DecodeResult
    parsed: AnchorBodyParse
    lookup: str
    bases: str
    sig: str
    hashed: bool
    back: List[str]
    ahead: List[str]
    mark_filter: Optional[str]
    use_mark_filter: bool
    is_clean: bool
    defect_status: str = ''
    defect_note: str = ''
    missing_glyphs: List[str] = field(default_factory=list)
    decomp_rewrite: str = ''
    shadow_redirect_note: str = ''
    shadow_redirect_pairs: List[Tuple[str, str]] = field(default_factory=list)
    suppressed_reason: str = ''
    stack_variants: List[List[str]] = field(default_factory=list)
    stack_flag: str = ''
    back_stack_variants: List[List[str]] = field(default_factory=list)
    input_override: Optional[str] = None
    filter_run: Optional[int] = None
    filter_run_prepared: bool = False
    trigger: List[Tuple[str, Any]] = field(default_factory=list)
    resolved_branch: Any = None
    stack_partition_counts: Dict[str, int] = field(default_factory=dict)

def _mc_class(base: str) -> str:
    return f'@MC_{anchor_stem(base)}'

def _fea_coord(value: float) -> int:
    """FEA anchor positions must be integer NUM tokens (no decimal point)."""
    return round(value)

def _fea_glyph_list(names: Sequence[str]) -> str:
    seen: List[str] = []
    for n in names:
        if n and n not in seen:
            seen.append(n)
    if not seen:
        return ''
    if len(seen) == 1:
        return seen[0]
    return '[' + ' '.join(seen) + ']'

def _has_star(anchor_name: str) -> bool:
    if '.' not in anchor_name:
        return False
    return '*' in anchor_name.split('.', 1)[1]

def target_feature_for_plan(plan: BlockPlan) -> str:
    """Return the OpenType feature tag (``mark``, ``abvm``, ``blwm``, ...) for ``plan``."""
    return target_feature_for_anchor(plan.anchor_name)

def _is_contextual_anchor_name(name: str) -> bool:
    if '.' not in name:
        return False
    base = name.split('.', 1)[0]
    return bool(_CONTEXTUAL_ANCHOR_RE.match(name) or ctx_base_re().match(base))

def _scan_filter_signal(parsed: AnchorBodyParse) -> str:
    """Return the ``UseMarkFilteringSet`` class for a parsed anchor body.

    Every contextual rule emits a mark filter. The filter must be a superset of
    ``@MC_<family>`` and every explicit chain-slot mark, because OpenType hides
    marks outside the filter from the entire lookup (including its input).

    Default is ``@MC_<family>``. Bare ``v``/``^`` slots, narrowed ``v-``/``^-``
    slots, abutted mark codes, and non-head standalone literals widen the filter
    to the direction aggregate (``@MarksBelow`` or ``@MarksAbove``). Narrowed
    slot tokens (``@Tashkil*``) still widen the filter to the full aggregate.
    """
    return writer_mark_policy(parsed).filter_class

def _mark_filter_class(parsed: AnchorBodyParse) -> str:
    return _scan_filter_signal(parsed)

def _base_family(base: str) -> Optional[str]:
    """``topAR2`` -> ``above``; ``bottomAR`` -> ``below``; ``centerAR`` (its own
    zone, MARK_FEATURE_WRITER_SPEC.md §7.2.3) and everything else -> ``None``.

    Direction is read from the single ``STEM_DIRECTION`` rollup in
    ``discover_marks`` (keyed by the mark ``_anchor`` name) rather than a local
    copy of the C8 aggregate bucketing. Only ``{_topAR, _strokeAR, _bottomAR,
    _commaAR}`` map to a non-``None`` direction there, so this is byte-identical
    to the former hardcoded sets while dropping the duplicate: ``_centerAR`` is
    ``None`` (own zone, MARK_FEATURE_WRITER_SPEC.md §7.2.3) and ``_ringAR`` is deliberately absent
    (→ ``None``).

    The index strip is the shared ``anchor_stem`` rule, so the ordinal spelling
    (``aboveAR1ST``) reduces too — it previously yielded the unmapped key
    ``_aboveAR1ST``, dropping such an anchor out of the filtering aggregates
    silently."""
    return STEM_DIRECTION.get('_' + anchor_stem(base))

def mark_filter_mismatch(parsed: AnchorBodyParse) -> Optional[str]:
    """C10: ``topAR`` + below tokens (or vice versa) is a defect, not a silent pick.

    Returns a human-readable mismatch description, or ``None`` when the
    anchor's base family agrees with every signaled direction (including
    when no direction is signaled at all -- that's the "no filtering
    needed" case, not a mismatch).
    """
    return writer_mark_policy(parsed).mismatch

def mark_glyph_outside_filter(mark_glyphs: Sequence[str], mark_filter: Optional[str], family_members: Optional[Set[str]], aggregate_members: Optional[Set[str]]) -> List[str]:
    """Which of ``mark_glyphs`` the resolved ``mark_filter`` would hide (MARK_FEATURE_WRITER_SPEC.md §7.2.1).

    The explicit membership test that ``filter_excludes_input_mark``'s
    family-level check cannot do. Needed because "same direction" does **not**
    imply "in ``@MC_<family>``": ``B6`` carries a ``bottomAR`` *base* anchor but
    its **mark** anchor is ``_commaAR``, so it is markClass'd into
    ``@MC_commaAR`` — a ``bottomAR`` rule filtered on ``@MC_bottomAR`` cannot see
    it. That mismatch silently killed the heh-goal chain (see
    ``_scan_filter_signal``); this closes the same hole for a host literal,
    whose literals become the apostrophe **input** (MARK_FEATURE_WRITER_SPEC.md §7.2.2b).

    ``family_members`` / ``aggregate_members`` come from the caller's already-
    computed ``discover_marks`` buckets — **derived, never transcribed**. Either
    may be ``None`` (membership unknown), in which case this returns ``[]``: an
    unknown-membership caller must not manufacture defects.
    """
    if mark_filter is None or not mark_glyphs:
        return []
    if mark_filter.startswith('@MC_'):
        members = family_members
    elif mark_filter in ('@MarksBelow', '@MarksAbove'):
        members = aggregate_members
    else:
        return []
    if members is None:
        return []
    return sorted({g for g in mark_glyphs if g not in members})

def filter_excludes_input_mark(parsed: AnchorBodyParse, mark_filter: Optional[str]) -> Optional[str]:
    """Return an error string if ``mark_filter`` excludes any input mark, else ``None``.

    Valid filters are ``@MC_<family>`` or the matching direction aggregate
    (``@MarksBelow`` / ``@MarksAbove``). Even when the host input is narrowed
    to ``@Tashkil*``, this guard still checks against ``@MC_<family>`` so
    tashkil subsets are never accepted as filters.

    Host literal inputs (such as ``B6``) are also checked explicitly against
    ``mark_filter`` via ``mark_glyph_outside_filter``, because a same-direction
    mark glyph may belong to a different ``@MC_*`` family.
    """
    if mark_filter is None:
        return f'{parsed.base}: contextual rule emitted with no mark filter (always-filter policy)'
    family_class = _mc_class(parsed.base)
    if mark_filter == family_class:
        return None
    direction = _base_family(parsed.base)
    allowed_aggregate = {'below': '@MarksBelow', 'above': '@MarksAbove'}.get(direction)
    if allowed_aggregate is not None and mark_filter == allowed_aggregate:
        return None
    return f'{parsed.base}: filter {mark_filter} is not a superset of the input class {family_class} (allowed: {family_class}' + (f' or {allowed_aggregate}' if allowed_aggregate else '') + ') — rule would silently never fire'
_SLOT_REQUIRED_FILTER = {'@MarksBelow': '@MarksBelow', '@TashkilBelow': '@MarksBelow', '@MarksAbove': '@MarksAbove', '@TashkilAbove': '@MarksAbove'}

def filter_excludes_chain_slot(chain_tokens: Sequence[str], mark_filter: Optional[str]) -> Optional[str]:
    """Superset invariant for **chain slots**, not just the input (spec MARK_FEATURE_WRITER_SPEC.md §7.2.1).

    ``UseMarkFilteringSet @X`` hides every mark not in ``@X`` from the whole
    lookup — a matched **context** mark just as much as the apostrophe input. So
    every aggregate / tashkil slot token the chain matches
    (``@MarksBelow`` / ``@MarksAbove`` / ``@TashkilBelow`` / ``@TashkilAbove``)
    must itself be contained in ``@X``, or the rule compiles clean and silently
    never fires. The only filter that contains a direction's cross-family slot
    is that direction's aggregate (``_SLOT_REQUIRED_FILTER``).

    In normal operation ``_scan_filter_signal`` already widens the filter to the
    matching aggregate whenever a ``v`` / ``^`` slot is present, so this never
    fires — **except** for a mixed-direction chain, where the filter falls back
    to ``@MC_<family>``. A mixed *family* anchor (``bottomAR`` + above signal) is
    already caught upstream by ``mark_filter_mismatch``; but **centerAR is its
    own zone** (``_base_family`` → ``None``), so ``mark_filter_mismatch`` waves
    it through and its filter stays ``@MC_centerAR`` while the chain carries an
    ``@Marks*`` slot. This guard closes exactly that hole: a centerAR chain with
    a bare ``v`` / ``^`` follower slot never fires under ``@MC_centerAR``.
    Returns a human-readable description on violation, else ``None``.
    """
    if mark_filter is None:
        return None
    for tok in chain_tokens:
        required = _SLOT_REQUIRED_FILTER.get(tok)
        if required is not None and mark_filter != required:
            return f'chain slot {tok} is not contained in filter {mark_filter} (needs {required}, superset invariant) — the lookup hides the very mark this slot matches, so the rule would compile clean and silently never fire'
    return None

def lexical_following_mismatch(parsed: AnchorBodyParse, walker: object) -> Optional[Tuple[str, List[str], List[str]]]:
    """MARK_FEATURE_WRITER_SPEC.md §7.6 R3 yeh-decompose check: lexical hyphen-follower guess vs shaped reality.

    ``follower_effective_outputs`` only resolves the Y/Yh (yeh/yehhamza)
    decompose family (``letter_codes.DECOMPOSE_BASE_BY_CODE``), and only an actual split
    into 2+ glyphs (the R3 pattern, ``arYeh.m`` -> ``arBeh0.m B2``) counts as lossy here.
    A single-glyph shaped result that merely differs by GSUB alternate selection
    (``arYeh.f`` -> ``arYeh.f-1``) is not a decompose and is not flagged.

    **That narrowness is now the boundary, not a gap.** Every other element and every
    alternate-form difference *is* checked — by ``anchor_trigger_oracle``'s ANCHOR_AUDIT_CLEANUP_PLAN.md §1.1 seed
    against HarfBuzz (``ANCHOR_AUDIT_CLEANUP_PLAN.md`` §4.1, widening this check past one
    family; the seed is the shaping profile this function had none of) — and reported in
    the advisory TRIGGER DISPOSITIONS block, not defected. The split is deliberate: this
    function's finding is a body naming glyphs the run does not contain at all, which the
    writer cannot encode; a slot naming the wrong *form* of a glyph the run does contain
    is a name to correct while the rule still fires, and commenting that rule out over a
    shaping result is what ``MARK_FEATURE_WRITER_SPEC.md`` §7.6.5 forbids.

    Returns ``(element_text, lexical_following, shaped_outputs)`` for the
    first mismatch, or ``None`` when every checked element agrees (including
    when no element in the chain is decompose-eligible, the common case).
    """
    if walker is None:
        return None
    for elem in (*parsed.before_star, *parsed.after_star):
        if not elem.following_glyphs:
            continue
        follower_base = elem.following_glyphs[0].split('.', 1)[0]
        code = _DECOMPOSE_CODE_BY_FOLLOWER_BASE.get(follower_base)
        if not code:
            continue
        result = follower_effective_outputs(walker, host_glyph=elem.host_glyph, follow_letter_code=code, host_position=elem.host_position.marker or None, host_letter_code=elem.host_letter_code)
        if result is None or len(result.outputs) <= 1:
            continue
        if list(result.outputs) != list(elem.following_glyphs):
            return (elem.original_text, list(elem.following_glyphs), list(result.outputs))
    return None
_STACK_DEPTH_FLOOR = 2
_STACK_DEPTH_MAX = 4
_STACK_DEPTH_SAFE_FLOOR = 3
_STACK_REVERSE_MAX_VISITED = 256
_COMBINED_VARIANT_BOUND = 32

def _stack_depth_for_intrinsic_riders(rider_count: int) -> int:
    """Keep the normal one-external-mark allowance and add intrinsic riders.

    ``depth=2`` already enumerates zero or one external same-family mark.
    A shaped decomposition such as ``arBeh0.m-A B2`` needs one further slot
    before the regular harakat allowance, so one compatible rider yields 3.
    """
    return _STACK_DEPTH_FLOOR + max(0, rider_count)

def _expand_fea_atom(atom: str, classes: Dict[str, List[str]]) -> List[str]:
    """Expand one walker FEA atom without depending on walker-private helpers."""
    atom = atom.rstrip("'").strip()
    if atom.startswith('@'):
        return list(classes.get(atom[1:], []))
    if atom.startswith('[') and atom.endswith(']'):
        out: List[str] = []
        for member in atom[1:-1].split():
            out.extend(_expand_fea_atom(member, classes))
        return out
    return [atom] if atom else []

def _reverse_rule_sources(rule: Any, target: str, classes: Dict[str, List[str]]) -> List[str]:
    """Return the marked input members that can rewrite to ``target``.

    Contextual class substitutions are positional. A rule such as
    ``@PRE_ALL' ... by @TO_ALEF_F_POST`` maps corresponding class members,
    not every member of ``@PRE_ALL`` to every RHS output. Expanding the full
    input class here manufactures impossible seeds and over-generates GPOS
    stack variants.
    """
    if rule.marked_idx is None:
        if len(rule.left_atoms) != 1:
            return []
        source_atom = rule.left_atoms[0]
    else:
        source_atom = rule.left_atoms[rule.marked_idx]
    sources = _expand_fea_atom(source_atom, classes)
    output_indices = [index for index, output in enumerate(rule.rhs_outputs) if output == target]
    if not sources or not output_indices:
        return []
    if len(sources) == 1:
        return sources
    if len(sources) != len(rule.rhs_outputs):
        return []
    return sorted({sources[index] for index in output_indices})

def _reverse_seed_candidates(walker: Any, target: str) -> List[str]:
    """Bounded reverse closure for seeds that can shape into ``target``.

    ``rules_producing[target]`` alone is insufficient when a 1-to-many
    decomposition is followed by a later contextual rewrite. It is used here
    only to generate candidate input glyphs; the forward ``shape_sequence``
    check below remains the proof that a candidate reaches the target in the
    actual chain context.
    """
    index = getattr(walker, 'index', None)
    if index is None:
        return [target]
    classes = getattr(getattr(index, 'fea', None), 'classes_expanded', {})
    pending = [target]
    visited = {target}
    candidates = {target}
    while pending:
        current = pending.pop()
        for rule in index.rules_producing.get(current, []):
            for source in _reverse_rule_sources(rule, current, classes):
                if not source:
                    continue
                candidates.add(source)
                if source in visited:
                    continue
                if len(visited) >= _STACK_REVERSE_MAX_VISITED:
                    raise ValueError(f'reverse seed closure for {target} exceeded {_STACK_REVERSE_MAX_VISITED} glyphs')
                visited.add(source)
                pending.append(source)
    return sorted(candidates)

def _seed_joining_types(seed: Sequence[str]) -> Optional[Tuple[str, ...]]:
    """Unicode joining types parallel to a glyph-name seed, or ``None``.

    The structural joiner slot is answered from its declaration rather than the
    letter-code table below, which has no entry for it and would return ``None``
    for the whole seed.
    """
    from .anchor_trigger_oracle import ZWJ_GLYPH, ZWJ_JOINING_TYPE
    joining_map = load_default_joining_type_map()
    result: List[str] = []
    for glyph in seed:
        if glyph == ZWJ_GLYPH:
            result.append(ZWJ_JOINING_TYPE)
            continue
        code = get_letter_code_for_glyph_name(glyph)
        if not code:
            return None
        joining_type = joining_type_for_letter_code(code, joining_map)
        if not joining_type:
            return None
        result.append(joining_type)
    return tuple(result)

def _compatible_intrinsic_rider_count(output: Sequence[str], provenance: Sequence[frozenset], *, target_glyph: str, seed_index: int, direction_marks: Set[str]) -> int:
    """Count contiguous compatible rider marks after one realized target.

    The boundary owns one seed index. Combined provenance includes foreign input.
    Contiguity limits the count to this boundary, not a later output position.
    """
    largest = 0
    owned_provenance = frozenset({seed_index})
    for index, glyph in enumerate(output):
        if glyph != target_glyph or provenance[index] != owned_provenance:
            continue
        source_provenance = provenance[index]
        count = 0
        follower = index + 1
        while follower < len(output) and provenance[follower] == source_provenance and (output[follower] in direction_marks):
            count += 1
            follower += 1
        largest = max(largest, count)
    return largest

def _letter_options(tokens: Sequence[str], *, mark_glyphs: Optional[Set[str]]=None, class_lookup: Optional[Dict[str, Set[str]]]=None) -> List[Tuple[int, List[str]]]:
    """Return each letter slot and its non-mark glyph members."""
    slots: List[Tuple[int, List[str]]] = []
    for index, token in enumerate(tokens):
        if not _is_letter_token(token, mark_glyphs, class_lookup):
            continue
        if token.startswith('@') and class_lookup is not None:
            members = sorted(class_lookup[token])
            glyphs = [glyph for glyph in members if (glyph not in mark_glyphs if mark_glyphs is not None else not _MARK_CODE_RE.match(glyph))]
        else:
            glyphs = [glyph for glyph in _glyph_names_in_chain_tokens([token]) if not _MARK_CODE_RE.match(glyph)]
        if glyphs:
            slots.append((index, glyphs))
    return slots

def _boundary_seed_profiles(plan: BlockPlan, position: Tuple[int, str], *, mark_glyphs: Optional[Set[str]]=None, class_lookup: Optional[Dict[str, Set[str]]]=None) -> List[Tuple[List[str], int]]:
    """Concrete host/follower letter contexts for one enumerable boundary."""
    insert_index, kind = position
    back_slots = _letter_options(plan.back, mark_glyphs=mark_glyphs, class_lookup=class_lookup)
    ahead_slots = _letter_options(plan.ahead, mark_glyphs=mark_glyphs, class_lookup=class_lookup)
    ahead_slot_index = next((i for i, (index, _glyphs) in enumerate(ahead_slots) if index == insert_index), None)
    if ahead_slot_index is None:
        return []
    target_slot = None if kind == 'host' else ahead_slot_index - 1
    if target_slot is not None and target_slot < 0:
        return []
    profiles: List[Tuple[List[str], int]] = []
    for host in plan.group.hosts:
        option_sets = [glyphs for _index, glyphs in back_slots] + [[host.glyph_name]] + [glyphs for _index, glyphs in ahead_slots]
        if not option_sets:
            continue
        host_index = len(back_slots)
        seed_index = host_index if target_slot is None else host_index + 1 + target_slot
        for choice in product(*option_sets):
            profiles.append((list(choice), seed_index))
    return profiles

def _contextual_boundary_depth(plan: BlockPlan, position: Tuple[int, str], *, walker: Any, direction_marks: Set[str], aggregate: str, cache: Dict[Tuple[Tuple[str, ...], int, str], int], mark_glyphs: Optional[Set[str]]=None, class_lookup: Optional[Dict[str, Set[str]]]=None) -> int:
    """Derived stack depth for one host/follower boundary in its real context."""
    depth = _STACK_DEPTH_FLOOR
    for seed, seed_index in _boundary_seed_profiles(plan, position, mark_glyphs=mark_glyphs, class_lookup=class_lookup):
        target = seed[seed_index]
        for source in _reverse_seed_candidates(walker, target):
            shaped_seed = list(seed)
            shaped_seed[seed_index] = source
            cache_key = (tuple(shaped_seed), seed_index, aggregate)
            rider_count = cache.get(cache_key)
            if rider_count is None:
                joining_types = _seed_joining_types(shaped_seed)
                if joining_types is None:
                    continue
                shaped = walker.shape_sequence(shaped_seed, joining_types=joining_types)
                rider_count = _compatible_intrinsic_rider_count(shaped.output_sequence, shaped.output_provenance, target_glyph=target, seed_index=seed_index, direction_marks=direction_marks)
                cache[cache_key] = rider_count
            depth = max(depth, _stack_depth_for_intrinsic_riders(rider_count))
    return depth

def _contextual_stack_depths(plan: BlockPlan, positions: Sequence[Tuple[int, str]], *, walker: Any=None, stack_mark_sets: Optional[Dict[str, Set[str]]]=None, cache: Optional[Dict[Tuple[Tuple[str, ...], int, str], int]]=None, class_lookup: Optional[Dict[str, Set[str]]]=None, mark_glyphs: Optional[Set[str]]=None) -> List[int]:
    """Per-boundary capacities, derived from forward-shaped chain contexts.

    Every returned depth is clamped to at least ``_STACK_DEPTH_SAFE_FLOOR`` —
    the walker's rider count can never see an independently-typed tashkil
    riding alongside a proven rider (see that constant's comment), so a bare
    ``_STACK_DEPTH_FLOOR`` result (0 riders proven, whether because there are
    none or because the proof failed to find one) is not safe to return as-is.
    """
    base = plan.decoded.base if plan.decoded is not None else None
    aggregate = _base_family(base) if base else None
    if walker is None or aggregate is None or (not stack_mark_sets):
        return [_STACK_DEPTH_SAFE_FLOOR] * len(positions)
    direction_marks = stack_mark_sets.get(aggregate)
    if not direction_marks:
        return [_STACK_DEPTH_SAFE_FLOOR] * len(positions)
    if mark_glyphs is None:
        mark_glyphs = set().union(*stack_mark_sets.values())
    cache = cache if cache is not None else {}
    return [max(_STACK_DEPTH_SAFE_FLOOR, _contextual_boundary_depth(plan, position, walker=walker, direction_marks=direction_marks, aggregate=aggregate, cache=cache, mark_glyphs=mark_glyphs, class_lookup=class_lookup)) for position in positions]

def narrowed_host_input_class(parsed: AnchorBodyParse) -> Optional[str]:
    """The narrowed apostrophe **input** class for a host ``v-`` / ``^-``, or ``None``.

    Spec MARK_FEATURE_WRITER_SPEC.md §7.2.2a (added 2026-07-29). A standalone narrowed mark element that
    **heads the after-chain** describes the host's *own* mark — the glyph this
    rule positions — so it narrows the rule's **input** from ``@MC_<family>`` to
    ``@TashkilBelow`` / ``@TashkilAbove``. It does **not** narrow the
    ``UseMarkFilteringSet`` filter, which stays at the direction aggregate
    (MARK_FEATURE_WRITER_SPEC.md §7.2.1); narrowing the *input* under a wider filter is the safe direction,
    and the nested ``MARK_BASE_*`` MarkCoverage still reads ``@MC_<family>``,
    which is why the rule fires.

    Position is decided by ``semantic_chains`` (NAMING_IMPLEMENTATION.md §11.3.7), **not** by the
    element's side of ``*`` and **not** by a substring search for ``v-``:

    * ``bottomAR.v-`` / ``bottomAR.Cm-Ef*v-`` — heads the after-chain -> host input.
    * ``bottomAR.v-*Cm-Ef`` — before-chain: a mark on the *preceding* glyph, a
      chain slot, input stays ``@MC_<family>``.
    * ``bottomAR.Cm-Efv-Ef`` / ``bottomAR.B0m-Av-`` — follower boundary
      (``abutted_mark_slot``, or not first in the after-chain) -> chain slot.

    Returns ``None`` for a non-narrowed head (``v``, ``v2:3``) so the existing
    family-uniform ``@MC_<family>'`` input applies unchanged (MARK_FEATURE_WRITER_SPEC.md §7.2.2).
    """
    return writer_mark_policy(parsed).narrowed_host_input

def host_literal_body(parsed: AnchorBodyParse) -> bool:
    """True when a **standalone literal-code element heads the after-chain**.

    Spec MARK_FEATURE_WRITER_SPEC.md §7.2.2b (added 2026-07-29; **generalized 2026-08-02**). The element
    must be a standalone mark element (``scope == "mark_element"``) carrying
    digit codes or alpha literals: ``bottomAR.v1:3``, ``bottomAR.*^3``,
    ``bottomAR.B0i-Yf*v2:3``. A bare ``*`` contributes no context and is not
    disqualifying.

    **Why the before-chain is not consulted.** Until 2026-08-02 this function
    also required an empty before-chain — the "literal-*only*" reading — on
    MARK_FEATURE_WRITER_SPEC.md §7.2.2's premise that a literal beside other context is documentation of
    which marks motivated a coordinate rather than a restriction on it. That
    premise was a claim about designer intent, and it was wrong: mark codes name
    the marks the rule is for, wherever they appear. Confirmed with the designer
    2026-08-02, so MARK_FEATURE_WRITER_SPEC.md §7.2.2's documentation-only path is deleted, not narrowed —
    it now has zero instances.

    ``scope``, not the before-chain, is what keeps an **abutted** code
    (``bottomAR.Afv5``, ``abutted_mark_slot``) out of here. An abutted literal
    describes a mark on an *adjacent* glyph — genuine surrounding context, and a
    real matched chain token per MARK_FEATURE_WRITER_SPEC.md §7.2.1 — not the mark being positioned. That
    distinction is unaffected by this change and must stay: narrowing the input
    on an abutted code would restrict the rule to a mark that is not even the
    one it positions.
    """
    return writer_mark_policy(parsed).host_literal

def host_literal_mark_glyphs(parsed: AnchorBodyParse) -> List[str]:
    """The production mark glyphs a host literal element names, in body order.

    Empty for any body without a host literal (``host_literal_body``), and
    empty for an alpha literal absent from ``MARK_LITERAL_CODES`` (that registry
    is currently unpopulated, so ``vHG``-style literals decode to no refs at
    all) — callers MUST treat empty as "no narrowing available".
    """
    return list(writer_mark_policy(parsed).host_literal_glyphs)

def host_literal_input_class(parsed: AnchorBodyParse) -> Optional[str]:
    """Return the FEA input token for a host literal mark body, or ``None``.

    When an anchor carries a standalone literal mark at the host position,
    those glyphs replace ``@MC_<family>'`` as the apostrophe input. The
    ``UseMarkFilteringSet`` filter and nested ``MARK_BASE_*`` coverage stay
    unchanged so non-named marks keep their flat attachment.

    Returns a bare glyph name, a bracketed list for multiple glyphs, or
    ``None`` when no host literal glyphs are present.
    """
    glyphs = host_literal_mark_glyphs(parsed)
    if not glyphs:
        return None
    return _fea_glyph_list(glyphs)

def _input_class_for_plan(plan: 'BlockPlan') -> Optional[str]:
    """The narrowed apostrophe input for ``plan``, or ``None`` for the default.

    Two independent narrowings, mutually exclusive by construction (MARK_FEATURE_WRITER_SPEC.md §7.2.2a
    needs a payload-free ``v-``; MARK_FEATURE_WRITER_SPEC.md §7.2.2b needs a payload):

    * MARK_FEATURE_WRITER_SPEC.md §7.2.2a — host ``v-`` / ``^-`` -> ``@Tashkil<dir>``
    * MARK_FEATURE_WRITER_SPEC.md §7.2.2b — host literal codes -> the named mark glyphs

    Both read the head of the after-chain, and both are decided by the element's
    ``scope``, so neither consults the before-chain (see ``host_literal_body``).

    ``plan.parsed`` is ``None`` only for synthetic plans (grouping tests), which
    fall through to the family-uniform ``@MC_<family>'`` default (MARK_FEATURE_WRITER_SPEC.md §7.2.2).
    """
    if plan.input_override is not None:
        return plan.input_override
    if plan.parsed is None:
        return None
    return narrowed_host_input_class(plan.parsed) or host_literal_input_class(plan.parsed)

def resolve_mark_filter(parsed: AnchorBodyParse) -> str:
    """Filtering policy (spec MARK_FEATURE_WRITER_SPEC.md §7.2.1, revised 2026-07-27): always filter, on
    ``@MC_<family>`` by default, widened to the ``@MarksBelow`` / ``@MarksAbove``
    aggregate only when the chain has a bare ``v`` / ``^`` slot.

    Mark-glyph codes (``v2:3``, ``^3``) no longer narrow to a smallest-class
    pick — they describe host-direction marks already contained in
    ``@MC_<family>``, so they leave the filter at the family default. A centerAR
    host stays on ``@MC_centerAR`` (its own zone, MARK_FEATURE_WRITER_SPEC.md §7.2.3 Option 1): there is no
    bare-center grammar slot, so nothing ever widens it.
    """
    return _scan_filter_signal(parsed)

def _element_refs(elem, parsed: AnchorBodyParse) -> List['AnchorRef']:
    """Refs decoded from a **single** element occurrence (spec MARK_FEATURE_WRITER_SPEC.md §7.2
    positional-fidelity invariant).

    The flat ``decoded.refs`` list is keyed only by the raw element *text*
    (``AnchorRef.element``). When one signature repeats an element text (e.g.
    ``bottomAR.B0m-Jv+Cm-Bv+B0m-Jv`` — ``B0m-Jv`` twice), filtering that flat
    list by ``element == original_text`` pulls in **both** occurrences' glyphs,
    doubling the token at each repeated position and killing the rule. The same
    collision applies to abutted-mark refs (keyed by the ``v6`` mark token, not
    the element text), where two elements ending in the same mark token would
    cross-contaminate.

    Re-deriving refs for just this one element makes attribution positional by
    construction. The chain-relevant roles (primary / inline_member / mark /
    named_class) are walker-independent — only preview-only ``following`` refs
    consult the walker, and those never become chain tokens — so re-deriving
    with the default engine reproduces the decoder's chain-relevant refs
    exactly.
    """
    single = AnchorBodyParse(anchor_name=parsed.anchor_name, base=parsed.base, before_star=(elem,), after_star=())
    return refs_from_body_parse(single)

def _mark_slot_tokens(elem, refs: Sequence['AnchorRef']) -> List[str]:
    """Chain tokens for ``elem``'s abutted mark tail — `[]` if it has none.

    Shared by the plain-element and inline-OR paths in ``_tokens_for_element``:
    the tail means the same thing either way (a mark slot following the element,
    NAMING_IMPLEMENTATION.md §11.3.5), so it must emit the same tokens. Keeping one implementation is
    what stops the two paths from drifting again.

    Direction comes from the element's own indicator, not the caller's ``below``
    — a ``^`` tail is an above-slot even inside a ``bottomAR`` anchor.
    """
    if elem.mark.scope != 'abutted_mark_slot' or elem.mark.indicator not in ('v', '^'):
        return []
    _below = elem.mark.indicator == 'v'
    if elem.mark.codes or elem.mark.literals:
        if elem.mark.literals:
            key = elem.mark.indicator + elem.mark.literals[0]
        else:
            key = elem.mark.indicator + ':'.join(elem.mark.codes)
        marks = [r.name for r in refs if r.role == 'mark' and r.element == key]
        return [_fea_glyph_list(marks)] if marks else []
    if elem.mark.narrowed:
        return ['@TashkilBelow' if _below else '@TashkilAbove']
    return ['@MarksBelow' if _below else '@MarksAbove']

def _tokens_for_element(elem, refs: Sequence['AnchorRef'], *, fea_classes: Optional[Set[str]]=None) -> List[str]:
    """Emit chain tokens for one element occurrence.

    ``refs`` MUST be the refs of **this occurrence only** (see
    ``_element_refs``); passing the whole ``decoded.refs`` list reintroduces the
    ``positional_ref_collision`` bug (MARK_FEATURE_WRITER_SPEC.md §7.2).

    Mark-slot direction is taken from each element's **own** indicator (bare
    ``v`` / ``^`` here, abutted tails in ``_mark_slot_tokens``), never from the
    whole-chain filter class — so a mixed-direction chain emits the right
    aggregate per slot.
    """
    ot = elem.original_text
    if elem.named_class:
        cls = fea_class_for_token(elem.named_class, fea_classes=fea_classes)
        return [cls, *_mark_slot_tokens(elem, refs)] if cls else []
    if elem.mark.scope == 'mark_element':
        if elem.mark.codes or elem.mark.literals:
            marks = [ref.name for ref in refs if ref.role == 'mark']
            if not marks:
                raise ValueError(f'Unresolved contextual mark slot: {ot}')
            return [_fea_glyph_list(marks)]
        _below = elem.mark.indicator == 'v'
        if elem.mark.narrowed:
            return ['@TashkilBelow' if _below else '@TashkilAbove']
        return ['@MarksBelow' if _below else '@MarksAbove']
    if elem.inline_members:
        inline = [r.name for r in refs if r.role == 'inline_member' and r.element == ot]
        if not inline:
            return []
        return [_fea_glyph_list(inline), *_mark_slot_tokens(elem, refs)]
    tokens: List[str] = []
    primaries = [r.name for r in refs if r.role == 'primary' and r.element == ot]
    named = [fea_class_for_token(r.name, fea_classes=fea_classes) or r.name for r in refs if r.role == 'named_class' and r.element == ot]
    tokens.extend(primaries)
    tokens.extend(_mark_slot_tokens(elem, refs))
    tokens.extend((n for n in named if n))
    return tokens

def chain_segments(parsed: AnchorBodyParse, decoded: DecodeResult, *, fea_classes: Optional[Set[str]]=None) -> Tuple[List[str], List[str]]:
    """Return (backtrack tokens, lookahead tokens) in slot order.

    Each element occurrence contributes only its own decoded refs (spec MARK_FEATURE_WRITER_SPEC.md §7.2
    positional-fidelity invariant) — refs are derived per element via
    ``_element_refs`` rather than filtered out of the flat ``decoded.refs`` list
    by text-equality. ``decoded`` is retained for signature compatibility with
    call sites; the per-element derivation is authoritative for chain tokens.
    """

    def emit(elem) -> List[str]:
        return _tokens_for_element(elem, _element_refs(elem, parsed), fea_classes=fea_classes)
    host_input = writer_mark_policy(parsed).host_mark_consumed
    if _has_star(parsed.anchor_name):
        back: List[str] = []
        for elem in parsed.before_star:
            back.extend(emit(elem))
        ahead: List[str] = []
        for i, elem in enumerate(parsed.after_star):
            if i == 0 and host_input:
                continue
            ahead.extend(emit(elem))
        return (back, ahead)
    ahead: List[str] = []
    for i, elem in enumerate(parsed.before_star):
        if i == 0 and host_input:
            continue
        ahead.extend(emit(elem))
    return ([], ahead)

def positional_ref_collision(parsed: AnchorBodyParse, decoded: DecodeResult) -> Optional[str]:
    """Detect a positional-fidelity violation (spec MARK_FEATURE_WRITER_SPEC.md §7.2 / MARK_FEATURE_WRITER_SPEC.md §7.6.4).

    A signature that repeats an element text (``bottomAR.B0m-Jv+Cm-Bv+B0m-Jv``
    — ``B0m-Jv`` twice) has a distinct chain slot per occurrence. Refs must be
    attributed **per occurrence** (``_element_refs``), never collected out of the
    flat ``decoded.refs`` by ``element == original_text``, which pulls in every
    occurrence's glyphs and doubles the token at each repeated slot.

    This is a **regression fence on the emit path**, not a data check: it
    verifies that what ``chain_segments`` actually emits carries no doubling, so
    a future refactor reverting to text-keying is caught as a defect instead of
    silently shipping a duplicated/lossy chain.

    **Inverted-guard fix (2026-08-01).** This used to compare the positional
    derivation against the text-keyed one and defect when they *differed*. For a
    repeated element text they differ **by construction** — that difference is
    precisely the bug the positional derivation exists to fix, so the guard
    fired on every correct chain it was meant to protect and could never fire on
    an incorrect one. It defected the only anchor in the font with a repeated
    element (``arHah.m-B``, a valid 3-slot chain) for as long as it existed.
    Emitting the text-keyed shape was never a reachable outcome — ``decoded`` is
    retained only for signature compatibility.

    The check now fences the invariant directly: no chain slot may repeat a
    glyph that its own element contributes only once.
    """
    elems = (*parsed.before_star, *parsed.after_star)
    text_counts = Counter((e.original_text for e in elems))
    repeated = {t for t, n in text_counts.items() if n > 1}
    if not repeated:
        return None
    for elem in elems:
        if elem.original_text not in repeated:
            continue
        per_elem = _glyph_names_in_chain_tokens(_tokens_for_element(elem, _element_refs(elem, parsed)))
        dupes = [g for g, n in Counter(per_elem).items() if n > 1]
        if dupes:
            return f'element text {elem.original_text!r} repeats {text_counts[elem.original_text]}x in {parsed.anchor_name}; its slot emits {per_elem} — glyph(s) {dupes} duplicated within a single slot (text-keyed ref collection regression)'
    return None

def duplicate_host_coord_conflict(hosts: Sequence[GlyphAnchor]) -> Optional[str]:
    """Detect one host glyph entered twice in a group with incompatible coords.

    Two source anchors that resolve to the same lookup signature can both land
    in one ``AnchorGroup.hosts`` list for the *same* glyph — most commonly when
    a `|` whole-chain-OR anchor (``split_whole_chain_or``) expands a branch
    that canonicalizes to the same name as an already-separate plain anchor on
    that glyph. MARK_FEATURE_WRITER_SPEC.md §7.6.4 assumed this was unreachable ("hosts sharing an anchor
    name" was read as "distinct glyphs each contributing one line"); it isn't
    once a split branch reintroduces a glyph that already has its own entry.
    Two ``pos base <glyph> <anchor> mark @Class;`` lines for the same glyph in
    one lookup is a ``makeotf`` FATAL ("Another statement has already defined
    the anchors and marks on glyph ..."), not a compile-safe redundancy.

    Identical coordinates (the two source anchors agreeing) are not a
    conflict — only genuinely different coordinates are, compared post-rounding
    since that is what actually reaches the emitted FEA.
    """
    by_glyph: Dict[str, List[GlyphAnchor]] = {}
    for host in hosts:
        by_glyph.setdefault(host.glyph_name, []).append(host)
    for glyph_name, entries in by_glyph.items():
        if len(entries) < 2:
            continue
        coords = {(_fea_coord(h.x), _fea_coord(h.y)) for h in entries}
        if len(coords) < 2:
            continue
        detail = ', '.join((f'{h.anchor_name!r} <{_fea_coord(h.x)} {_fea_coord(h.y)}>' for h in entries))
        return f'{glyph_name}: conflicting coords across {detail}'
    return None

def _glyph_names_in_chain_tokens(tokens: Sequence[str]) -> List[str]:
    names: List[str] = []
    for tok in tokens:
        if not tok or tok.startswith('@'):
            continue
        if tok.startswith('[') and tok.endswith(']'):
            inner = tok[1:-1].strip()
            if inner:
                names.extend(inner.split())
            continue
        names.append(tok)
    return names

def _is_letter_token(tok: str, mark_glyphs: Optional[Set[str]]=None, class_lookup: Optional[Dict[str, Set[str]]]=None) -> bool:
    """A chain token that matches a base/letter glyph (not a mark class/code).

    Named classes use membership when class data is available.
    Literal tokens retain their existing span-boundary classification.
    """
    if not tok:
        return False
    if tok.startswith('@'):
        if class_lookup is None:
            return False
        members = class_lookup.get(tok)
        if members is None:
            raise ValueError(f'Unresolved chain class: {tok}')
        return any((member not in mark_glyphs if mark_glyphs is not None else not _MARK_CODE_RE.match(member) for member in members))
    return any((not _MARK_CODE_RE.match(member) for member in _glyph_names_in_chain_tokens([tok])))

def _enumerable_stack_positions(ahead: Sequence[str], *, mark_glyphs: Optional[Set[str]]=None, class_lookup: Optional[Dict[str, Set[str]]]=None) -> List[Tuple[int, str]]:
    """Forward-span positions that can be blocked by a stray same-aggregate mark
    (spec MARK_FEATURE_WRITER_SPEC.md §7.2.3 span-boundary rule).

    A stray mark follows its base and lands in the gap **before the next matched
    glyph**, so a position is enumerable iff a matched glyph follows it in the
    span. The matched forward sequence is ``HOST, A1, A2, … Ak`` where the
    ``Aj`` are the lookahead **letter** tokens; a boundary sits *before every*
    ``Aj`` (index = that token's ahead-index). The terminal follower ``Ak`` gets
    a boundary before it but none after → it is never itself enumerated.

    Returns ``[(insert_index_into_ahead, kind), …]`` sorted ascending, where
    ``kind`` is ``"host"`` for the boundary before the first lookahead letter
    (the stray mark stacks on the positioned host) and ``"follower"`` otherwise
    (it stacks on the preceding follower). An empty ``ahead`` yields ``[]`` (the
    host is terminal — nothing to enumerate).
    """
    letter_indices = [i for i, token in enumerate(ahead) if _is_letter_token(token, mark_glyphs, class_lookup)]
    if not letter_indices:
        return []
    positions: List[Tuple[int, str]] = []
    for n, idx in enumerate(letter_indices):
        positions.append((idx, 'host' if n == 0 else 'follower'))
    return positions

def _enumerate_positions_stacks(tokens: Sequence[str], positions: Sequence[Tuple[int, str]], stack_cls: str, depths: Union[int, Sequence[int]]) -> List[List[str]]:
    """Full Cartesian product of trailing same-aggregate slots over a given
    set of enumerable positions (spec MARK_FEATURE_WRITER_SPEC.md §7.2.3). Returns the list of token-list
    variants; the base (no-stack) variant is always first.

    Each position in ``positions`` contributes ``0 .. depth-1`` **additional**
    ``stack_cls`` tokens inserted *before* the matched glyph at that boundary
    (index semantics: insert before ``tokens[idx]``, or at the end if
    ``idx == len(tokens)``). ``depths`` may be one legacy scalar depth or one
    depth per boundary. At depth 2 a boundary doubles the count; ``[2, 3]``
    therefore emits exactly ``2 * 3`` variants rather than raising both
    boundaries to 3.

    Shared by both the forward (``_enumerate_ahead_stacks``) and backtrack
    (``_enumerate_back_stacks``) directions — the insertion mechanics are
    identical, only how ``positions`` is computed differs between the two.
    """
    tokens = list(tokens)
    if isinstance(depths, int):
        per_position = [depths] * len(positions)
    else:
        per_position = list(depths)
        if len(per_position) != len(positions):
            raise ValueError(f'stack depth vector must match enumerable boundary count ({len(per_position)} != {len(positions)})')
    if not positions or all((depth <= 1 for depth in per_position)):
        return [tokens]
    variants: List[List[str]] = []
    counts_ranges = [range(depth) for depth in per_position]
    for combo in product(*counts_ranges):
        variant = list(tokens)
        for (idx, _kind), extra in sorted(zip(positions, combo), reverse=True):
            if extra:
                variant[idx:idx] = [stack_cls] * extra
        variants.append(variant)
    return variants

def _enumerate_ahead_stacks(ahead: Sequence[str], stack_cls: str, depths: Union[int, Sequence[int]], *, mark_glyphs: Optional[Set[str]]=None, class_lookup: Optional[Dict[str, Set[str]]]=None) -> List[List[str]]:
    """Full Cartesian product of trailing same-aggregate slots over the chain's
    enumerable forward positions (spec MARK_FEATURE_WRITER_SPEC.md §7.2.3). Returns the list of lookahead
    variants; the base (no-stack) variant is always first. Thin wrapper over
    the shared ``_enumerate_positions_stacks`` core — see that function's
    docstring for the insertion mechanics."""
    ahead = list(ahead)
    positions = _enumerable_stack_positions(ahead, mark_glyphs=mark_glyphs, class_lookup=class_lookup)
    return _enumerate_positions_stacks(ahead, positions, stack_cls, depths)

def _is_mark_only_token(tok: str, mark_glyphs: Set[str], class_lookup: Dict[str, Set[str]]) -> bool:
    """True iff every glyph named/expanded by ``tok`` is in ``mark_glyphs`` —
    the anchor's own aggregate. A bracketed literal or bare glyph is checked
    via ``_glyph_names_in_chain_tokens``. A named ``@Class`` token is resolved
    through ``class_lookup`` (real ``family_marks``/``aggregate_marks``
    membership, not the legacy ``A<n>``/``B<n>`` syntax fallback) and
    only counts as mark-only if its expansion is a subset of ``mark_glyphs``;
    an unresolvable class name (e.g. ``@GPOS_DESCENDERS``, a letter class
    unrelated to any mark aggregate) defaults to "letter" — under-classifying
    a mark costs one harmless extra rule, over-classifying a letter silently
    kills a rule."""
    if not tok:
        return False
    if tok.startswith('@'):
        members = class_lookup.get(tok)
        return bool(members) and members.issubset(mark_glyphs)
    names = _glyph_names_in_chain_tokens([tok])
    return bool(names) and all((name in mark_glyphs for name in names))

def _enumerable_stack_positions_back(back: Sequence[str], mark_glyphs: Set[str], class_lookup: Dict[str, Set[str]]) -> List[Tuple[int, str]]:
    """One enumerable position per backtrack letter-run boundary (a letter
    plus its trailing own-mark tokens, per the completeness invariant — see
    ``_is_mark_only_token``). The boundary after the LAST run is always
    enumerable (kind ``"host_adjacent"``): ``HOST`` unconditionally follows
    the last backtrack token, unlike the forward span's excluded terminal
    follower, where nothing mandatory follows.

    Without real mark-glyph data (``mark_glyphs`` empty), correct
    classification is impossible — refuse to enumerate rather than guess.
    This is a deliberate no-op matching pre-fix behavior; the caller must
    never treat a missing/empty ``mark_glyphs`` as license to over-count.
    """
    if not mark_glyphs:
        return []
    positions: List[Tuple[int, str]] = []
    n = len(back)
    i = 0
    while i < n:
        if _is_mark_only_token(back[i], mark_glyphs, class_lookup):
            i += 1
            continue
        j = i + 1
        while j < n and _is_mark_only_token(back[j], mark_glyphs, class_lookup):
            j += 1
        positions.append((j, 'host_adjacent' if j == n else 'preceding'))
        i = j
    return positions

def _enumerate_back_stacks(back: Sequence[str], stack_cls: str, depths: Union[int, Sequence[int]], mark_glyphs: Set[str], class_lookup: Dict[str, Set[str]]) -> List[List[str]]:
    """Backtrack mirror of ``_enumerate_ahead_stacks`` — see
    ``_enumerable_stack_positions_back`` for how positions are found."""
    back = list(back)
    positions = _enumerable_stack_positions_back(back, mark_glyphs, class_lookup)
    return _enumerate_positions_stacks(back, positions, stack_cls, depths)

def _redirect_chain_glyph(glyph: str, shipping_glyphs: Set[str], shadows: Dict[str, Tuple[str, str]]) -> Tuple[str, Optional[str], Optional[Tuple[str, str]]]:
    """Return ``(glyph_or_survivor, redirect_note_or_none, shadow_survivor_pair)``."""
    survivor = resolve_goadb_merge_shadow(glyph, shipping_glyphs, shadows)
    if survivor and survivor != glyph:
        return (survivor, f'{glyph}→{survivor}', (glyph, survivor))
    return (glyph, None, None)

def _apply_shadow_chain_redirects(plan: BlockPlan, shipping_glyphs: Set[str], shadows: Dict[str, Tuple[str, str]]) -> bool:
    """Rewrite dead GOADB merge shadows in chain tokens to live survivors.

    Returns ``True`` when at least one redirect was applied.
    """
    notes: List[str] = []
    pairs: List[Tuple[str, str]] = []

    def rewrite_token(tok: str) -> str:
        if not tok or tok.startswith('@') or tok.startswith('['):
            return tok
        new_glyph, note, pair = _redirect_chain_glyph(tok, shipping_glyphs, shadows)
        if note:
            notes.append(note)
        if pair:
            pairs.append(pair)
        return new_glyph

    def rewrite_list(tokens: List[str]) -> List[str]:
        out: List[str] = []
        for tok in tokens:
            if tok.startswith('[') and tok.endswith(']'):
                inner = tok[1:-1].strip()
                if not inner:
                    out.append(tok)
                    continue
                glyphs = inner.split()
                new_glyphs: List[str] = []
                for g in glyphs:
                    ng, note, pair = _redirect_chain_glyph(g, shipping_glyphs, shadows)
                    if note:
                        notes.append(note)
                    if pair:
                        pairs.append(pair)
                    new_glyphs.append(ng)
                out.append(_fea_glyph_list(new_glyphs))
            else:
                out.append(rewrite_token(tok))
        return out
    plan.back = rewrite_list(plan.back)
    plan.ahead = rewrite_list(plan.ahead)
    if notes:
        plan.shadow_redirect_note = ', '.join(dict.fromkeys(notes))
        plan.shadow_redirect_pairs = list(dict.fromkeys(pairs))
        return True
    return False

def _coord_within_epsilon(ax: float, ay: float, bx: float, by: float, epsilon: int) -> bool:
    return abs(ax - bx) <= epsilon and abs(ay - by) <= epsilon

def _best_near_epsilon(ax: float, ay: float, bx: float, by: float, epsilons: Sequence[int]=_MERGE_NEAR_EPSILONS) -> Optional[int]:
    for eps in epsilons:
        if _coord_within_epsilon(ax, ay, bx, by, eps):
            return eps
    return None

def _chain_input_class(plan: BlockPlan) -> str:
    """The apostrophe **input** class a chain rule fires on (the marked input).

    Part of the trigger identity, not just backtrack+lookahead+filter. Two rules
    with an identical chain and filter but different inputs — ``@MC_bottomAR'``
    vs ``@MC_commaAR'`` under a shared ``@MarksBelow`` filter, or a MARK_FEATURE_WRITER_SPEC.md §7.2.2a /
    MARK_FEATURE_WRITER_SPEC.md §7.2.2b narrowed input vs the family default — fire on **different** marks and
    are therefore distinct triggers. Mirrors ``_chain_prefix``'s input choice.
    """
    base_family = (plan.decoded.base if plan.decoded is not None else None) or 'bottomAR'
    return _input_class_for_plan(plan) or _mc_class(base_family)

def _chain_key(plan: BlockPlan) -> Tuple[str, ...]:
    return (_chain_input_class(plan), *plan.back, *plan.ahead)

def _chain_filter_key(plan: BlockPlan) -> Tuple[Tuple[str, ...], Optional[str]]:
    filt = plan.mark_filter if plan.use_mark_filter else None
    return (_chain_key(plan), filt)

def _collapse_near_siblings_after_shadow_redirect(plans: List[BlockPlan]) -> None:
    """Drop shadow-redirected hosts already covered by a near sibling on the same chain."""
    live = [p for p in plans if p.is_clean and (not p.suppressed_reason)]
    by_chain: Dict[Tuple[Tuple[str, ...], Optional[str]], List[BlockPlan]] = {}
    for plan in live:
        by_chain.setdefault(_chain_filter_key(plan), []).append(plan)
    for chain_plans in by_chain.values():
        if len(chain_plans) < 2:
            continue
        chain_plans.sort(key=lambda p: (bool(p.shadow_redirect_note), p.anchor_name))
        for candidate in chain_plans[1:]:
            if not candidate.shadow_redirect_note:
                continue
            kept_hosts: List[GlyphAnchor] = []
            for host in candidate.group.hosts:
                absorbed = False
                for sibling in chain_plans:
                    if sibling is candidate:
                        continue
                    for other in sibling.group.hosts:
                        if other.glyph_name != host.glyph_name:
                            continue
                        if _best_near_epsilon(host.x, host.y, other.x, other.y) is not None:
                            absorbed = True
                        break
                    if absorbed:
                        break
                if not absorbed:
                    kept_hosts.append(host)
            if kept_hosts:
                candidate.group.hosts = kept_hosts
            else:
                canonical = chain_plans[0].anchor_name
                candidate.suppressed_reason = f'merged_into:{canonical}'

def _defect_ambiguous_shadow_merge_triggers(plans: List[BlockPlan]) -> None:
    """Fail closed when a GOADB shadow redirect shares a host+chain with a sibling.

    Redirecting a merge shadow onto a live survivor glyph can produce the exact
    same GPOS trigger as an existing rule while keeping different anchor coords
    (e.g. ``Om-M`` vs ``Om-Mf`` both firing on ``arAin.m-M``). When coords on
    any overlapping host exceed ``_MERGE_NEAR_EPSILONS``, defect the
    shadow-redirected plan until ``+``-chain disambiguation exists.
    """
    live = [p for p in plans if p.is_clean and (not p.suppressed_reason)]
    buckets: Dict[Tuple[Tuple[str, ...], Optional[str]], List[Tuple[BlockPlan, GlyphAnchor]]] = {}
    for plan in live:
        key = _chain_filter_key(plan)
        bucket = buckets.setdefault(key, [])
        for host in plan.group.hosts:
            bucket.append((plan, host))
    for (_chain, _filt), entries in buckets.items():
        by_host: Dict[str, List[Tuple[BlockPlan, GlyphAnchor]]] = {}
        for plan, host in entries:
            by_host.setdefault(host.glyph_name, []).append((plan, host))
        for host_name, host_entries in by_host.items():
            if len(host_entries) < 2:
                continue
            for i, (plan_a, host_a) in enumerate(host_entries):
                for plan_b, host_b in host_entries[i + 1:]:
                    if _best_near_epsilon(host_a.x, host_a.y, host_b.x, host_b.y) is not None:
                        continue
                    for offender, other in ((plan_a, plan_b), (plan_b, plan_a)):
                        if not offender.shadow_redirect_note or not offender.is_clean:
                            continue
                        offender.is_clean = False
                        offender.defect_status = 'merged_host_coord_conflict'
                        offender.defect_note = f'shadow redirect shares host+chain trigger with {other.anchor_name} on {host_name} but coords Δ=({abs(host_a.x - host_b.x):.0f}, {abs(host_a.y - host_b.y):.0f}) exceed ε={_MERGE_NEAR_EPSILONS[-1]} — needs +chain disambiguation or UFO near-merge'

def _defect_shaping_inequivalent_shadow_merge(plans: List[BlockPlan], *, walker: object=None) -> None:
    """Fail closed when a GOADB merge redirect swaps incompatible host forms."""
    for plan in plans:
        if not plan.shadow_redirect_pairs or not plan.is_clean:
            continue
        for shadow, survivor in plan.shadow_redirect_pairs:
            ok, reason = merge_shadow_shaping_equivalent(shadow, survivor, walker=walker)
            if ok:
                continue
            plan.is_clean = False
            plan.defect_status = 'merged_host_shaping_mismatch'
            plan.defect_note = f'{shadow}→{survivor}: {reason}'
            break

def _live_chain_keys(plan: BlockPlan, class_lookup=None) -> Set[Tuple[str, ...]]:
    """Keep the backtrack boundary in every emitted trigger identity."""

    def token_key(token: str) -> str:
        glyphs = (class_lookup or {}).get(token) if token.startswith('@') else _chain_slot_glyph_set(token)
        return _fea_glyph_list(sorted(glyphs)) if glyphs else token
    return {(token_key(_chain_input_class(plan)), *(token_key(token) for token in back), 'HOST', *(token_key(token) for token in ahead)) for back, ahead in product(plan.back_stack_variants or [plan.back], plan.stack_variants or [plan.ahead])}

def live_chain_trigger_collisions(plans: Sequence[BlockPlan], *, shadow_redirect_only: bool=False, class_lookup=None) -> List[Tuple[str, Tuple[str, ...], str, str, str]]:
    """Return exact emitted trigger overlaps in incoming plan order.

    Trigger identity includes the input, backtrack boundary and lookahead.
    Every enumerated stack variant participates. Coordinates do not change identity.
    Filters remain diagnostic here; the defect pass checks the lookup boundary.
    Separate lookups can both apply, so an earlier rule does not always win there.

    Each tuple contains the host, chain, filter label, earlier anchor and later anchor.
    ``shadow_redirect_only`` requires a redirect note on at least one contender.
    """
    live = [p for p in plans if p.is_clean and (not p.suppressed_reason)]
    index: Dict[Tuple[str, Tuple[str, ...]], List[BlockPlan]] = {}
    for plan in live:
        for chain in sorted(_live_chain_keys(plan, class_lookup)):
            for host in plan.group.hosts:
                contenders = index.setdefault((host.glyph_name, chain), [])
                if not any((other is plan for other in contenders)):
                    contenders.append(plan)

    def fmt_filt(p: BlockPlan) -> str:
        return (p.mark_filter if p.use_mark_filter else None) or 'unfiltered'
    collisions: List[Tuple[str, Tuple[str, ...], str, str, str]] = []
    for (host, chain), contenders in index.items():
        if len(contenders) < 2:
            continue
        if shadow_redirect_only and (not any((p.shadow_redirect_note for p in contenders))):
            continue
        for i, earlier in enumerate(contenders):
            for later in contenders[i + 1:]:
                if shadow_redirect_only and (not (earlier.shadow_redirect_note or later.shadow_redirect_note)):
                    continue
                sfilt, ofilt = (fmt_filt(earlier), fmt_filt(later))
                filt_label = sfilt if sfilt == ofilt else f'{sfilt} vs {ofilt}'
                collisions.append((host, chain, filt_label, earlier.anchor_name, later.anchor_name))
    return collisions

def _defect_live_chain_trigger_collisions(plans: List[BlockPlan], class_lookup=None) -> None:
    """Comment only the host and stack coverage shadowed inside one lookup."""
    collisions = {(host, chain) for host, chain, _filter, _earlier, _later in live_chain_trigger_collisions(plans, class_lookup=class_lookup)}
    if not collisions:
        return
    seen = {}
    output = []
    for plan in plans:
        if not plan.is_clean or plan.suppressed_reason:
            output.append(plan)
            continue
        retained, shadowed, notes = ({}, {}, {})
        for back, ahead in product(plan.back_stack_variants or [plan.back], plan.stack_variants or [plan.ahead]):
            cell = (tuple(back), tuple(ahead))
            chain = next(iter(_live_chain_keys(replace(plan, back_stack_variants=[list(back)], stack_variants=[list(ahead)]), class_lookup)))
            for host in plan.group.hosts:
                key = (_filter_run_key(plan), host.glyph_name, chain)
                earlier = seen.get(key)
                if (host.glyph_name, chain) in collisions and earlier is not None and (earlier is not plan):
                    shadowed.setdefault(cell, []).append(host)
                    notes[cell, host.glyph_name] = f'earlier rule {earlier.anchor_name} always wins the exact live trigger on {host.glyph_name}'
                else:
                    retained.setdefault(cell, []).append(host)
                    seen[key] = plan
        if not shadowed:
            output.append(plan)
            continue
        note = '; '.join(dict.fromkeys(notes.values()))
        if not retained:
            plan.is_clean = False
            plan.defect_status = 'collision_trigger'
            plan.defect_note = note
            output.append(plan)
            continue
        index = 0
        for clean, cells in ((True, retained), (False, shadowed)):
            rectangles = [([cell[0]], [cell[1]], hosts) for cell, hosts in cells.items()]
            changed = True
            while changed:
                changed = False
                for i, (backs, aheads, hosts) in enumerate(rectangles):
                    for j in range(i + 1, len(rectangles)):
                        other_backs, other_aheads, other_hosts = rectangles[j]
                        if hosts != other_hosts:
                            continue
                        if backs == other_backs:
                            aheads = list(dict.fromkeys(aheads + other_aheads))
                        elif aheads == other_aheads:
                            backs = list(dict.fromkeys(backs + other_backs))
                        else:
                            continue
                        rectangles[i] = (backs, aheads, hosts)
                        rectangles.pop(j)
                        changed = True
                        break
                    if changed:
                        break
            for backs, aheads, hosts in rectangles:
                index += 1
                shard_note = '; '.join(dict.fromkeys((notes[(back, ahead), host.glyph_name] for back, ahead in product(backs, aheads) for host in hosts))) if not clean else ''
                shard = replace(plan, group=AnchorGroup(plan.anchor_name, hosts), lookup=f'{plan.lookup}_C{index}', bases=f'{plan.bases}_C{index}', back=list(backs[0]), ahead=list(aheads[0]), back_stack_variants=[list(back) for back in backs], stack_variants=[list(ahead) for ahead in aheads], is_clean=clean, defect_status='' if clean else 'collision_trigger', defect_note=shard_note, stack_partition_counts={suffix: len(backs) * len(aheads) for suffix in plan.stack_partition_counts})
                output.append(shard)
    plans[:] = output

def _shaped_decomposition_split(shaped: Sequence[str]) -> Optional[Tuple[str, List[str]]]:
    """MARK_FEATURE_WRITER_SPEC.md §7.6.5 clean-decomposition classifier.

    Split the walker's `shaped_outputs` into ``(base_glyph, [mark_codes])``
    when the shape is exactly one letter glyph followed by one or more
    mark-glyph literals (``B<n>`` / ``A<n>``). Returns ``None`` for any
    other shape — those still defect via the normal `lexical_following_mismatch`
    path.
    """
    if not shaped:
        return None
    bases = [g for g in shaped if not _MARK_CODE_RE.match(g)]
    marks = [g for g in shaped if _MARK_CODE_RE.match(g)]
    if len(bases) != 1 or not marks:
        return None
    if bases[0] != shaped[0]:
        return None
    return (bases[0], marks)

def _apply_shaped_decomposition(plan: BlockPlan) -> None:
    """MARK_FEATURE_WRITER_SPEC.md §7.6.5 walker-driven decomposition emit (spec revised 2026-07-27).

    The walker confirming that the lexical follower decomposes cleanly into
    ``[<one base>, <mark(s)>]`` is a **liveness** signal only: it lets the
    anchor stay live instead of defecting as ``lexical_following_mismatch``.
    It does **not** license writing the shaped glyphs into the chain.

    **Prohibition (MARK_FEATURE_WRITER_SPEC.md §7.6.5).** The shaped base and mark literals must **never**
    be spliced into ``plan.ahead`` / ``plan.back`` — those glyphs do not sit
    between host and follower in the runtime buffer, so a chain containing them
    matches nothing and silently dies (the observed dead-rule bug). The
    follower is already represented in the chain by its single **lexical**
    letter token (produced by ``chain_segments`` from the element's primary),
    which is all that stays.

    This function therefore only:
    * drops the follower's bare ``@MarksBelow`` / ``@MarksAbove`` aggregate slot
      (if the element carried one) — that slot *was* the follower's decomposed
      mark, which is now kept transparent by the family filter rather than
      matched as a literal chain glyph; and
    * pins the filter to ``@MC_<family>`` (spec MARK_FEATURE_WRITER_SPEC.md §7.2.1 default). The shaped mark
      (``B<n>`` / ``A<n>``) is a member of ``@MC_<family>`` by construction —
      its direction follows the anchor *family* (``_base_family``), not a
      ``v`` / ``^`` indicator in the body — so the superset invariant holds.

    The shaped base/marks the walker produced are **not** consumed here — they
    are never spliced into the chain (that is the whole prohibition) — so this
    takes only ``plan``. Because both operations always succeed, it returns
    nothing; the caller sets ``plan.decomp_rewrite`` from the split it already
    holds.
    """
    direction = _base_family(plan.parsed.base)
    aggregate = '@MarksAbove' if direction == 'above' else '@MarksBelow'
    plan.ahead = [tok for tok in plan.ahead if tok != aggregate]
    plan.back = [tok for tok in plan.back if tok != aggregate]
    plan.mark_filter = _mc_class(plan.parsed.base)
    plan.use_mark_filter = True

def collect_anchor_groups(ufo: UFOReader) -> Dict[str, AnchorGroup]:
    """Group hosts by anchor name, canonicalized (NAMING_IMPLEMENTATION.md §11.3.1) before grouping.

    Two hosts spelled as alias variants of the same chain (explicit `v+X` vs
    abutted `vX`) must land in one group — they generate the same lookup
    signature, and grouping on the raw string would put them in separate
    groups that both try to emit a lookup with that same name (`makeotf`
    duplicate-lookup FATAL). See ``canonicalize_anchor_name``.

    A `|` whole-chain-OR anchor (NAMING_IMPLEMENTATION.md §11.3.6b) is expanded into its independent
    branches *before* canonicalizing/grouping, so each branch becomes its own
    group — sharing the same host + coordinate, since they come from one UFO
    anchor point. This is authoring sugar only: two piled anchors at the same
    coord already produce two independent groups today, and `|` must emit the
    same compiled structure (`split_whole_chain_or`, `docs/anchors/SPEC_WHOLE_CHAIN_OR_PIPE.md`).
    """
    groups: Dict[str, AnchorGroup] = {}
    for anchor in ufo.read_all_anchors():
        if not _is_contextual_anchor_name(anchor.anchor_name):
            continue
        for branch in split_whole_chain_or(anchor.anchor_name):
            key = canonicalize_anchor_name(branch)
            group = groups.get(key)
            if group is None:
                group = AnchorGroup(anchor_name=key)
                groups[key] = group
            group.hosts.append(anchor)
    for group in groups.values():
        group.hosts.sort(key=lambda a: a.glyph_name)
    return groups

def _defect_unmapped_tilde(plan: BlockPlan, fea_classes: Optional[Set[str]]=None) -> bool:
    missing = unmapped_tilde_tokens(plan.anchor_name, fea_classes=fea_classes)
    if not missing:
        return False
    plan.is_clean = False
    plan.defect_status = 'undefined_tilde_token'
    plan.defect_note = f"unmapped ~ tokens: {', '.join(missing)}"
    plan.missing_glyphs = list(missing)
    return True

def _defect_undefined_class_tokens(plan: BlockPlan, fea_classes: Set[str]) -> bool:
    missing_classes = undefined_class_tokens(plan.anchor_name, fea_classes)
    if not missing_classes:
        return False
    plan.is_clean = False
    plan.defect_status = 'undefined_class'
    plan.defect_note = f"~ token maps to class not in features.fea: {', '.join(missing_classes)}"
    plan.missing_glyphs = list(missing_classes)
    return True

def _defect_undefined_input_family(plan: BlockPlan, family_marks: Optional[Dict[str, Set[str]]]) -> bool:
    """MARK_FEATURE_WRITER_SPEC.md §7.2.2 input class. ``@MC_<family>`` is the mark class the rule positions;
    it is defined in markclasses.fea for exactly the families with ``_anchor``
    marks — the ``family_marks`` keys. A base whose stripped stem has no such
    class (a typo, or a new family nobody markClass'd) would emit an undefined
    ``@MC_*`` that makeotf rejects FATAL, so defect it here instead. ``_mc_class``
    strips a component digit, so ``topAR2`` resolves to the defined ``@MC_topAR``
    and does not trip this. Skipped when ``family_marks`` is unset (synthetic
    test plans)."""
    if family_marks is None:
        return False
    input_class = _mc_class(plan.parsed.base)
    if input_class in family_marks:
        return False
    plan.is_clean = False
    plan.defect_status = 'undefined_class'
    plan.defect_note = f'input class {input_class} has no markclasses.fea definition (base {plan.parsed.base!r} is not a known mark family)'
    plan.missing_glyphs = [input_class]
    return True

def _defect_mark_filter_mismatch(plan: BlockPlan) -> bool:
    mismatch = mark_filter_mismatch(plan.parsed)
    if not mismatch:
        return False
    plan.is_clean = False
    plan.defect_status = 'mark_filter_mismatch'
    plan.defect_note = mismatch
    return True

def _defect_positional_ref_collision(plan: BlockPlan) -> bool:
    if plan.resolved_branch is not None:
        return False
    collision = positional_ref_collision(plan.parsed, plan.decoded)
    if not collision:
        return False
    plan.is_clean = False
    plan.defect_status = 'positional_ref_collision'
    plan.defect_note = collision
    return True

def _defect_duplicate_host_coord(plan: BlockPlan) -> bool:
    coord_conflict = duplicate_host_coord_conflict(plan.group.hosts)
    if not coord_conflict:
        return False
    plan.is_clean = False
    plan.defect_status = 'coord_conflict'
    plan.defect_note = coord_conflict
    return True

def _repair_or_defect_shaped_decomposition(plan: BlockPlan, walker: object) -> bool:
    """MARK_FEATURE_WRITER_SPEC.md §7.6.5: if the lexical/shaped follower mismatch is a clean base+mark
    decomposition, rewrite the chain live instead of defecting (mutates
    ``plan`` via ``_apply_shaped_decomposition``). Returns ``True`` only when
    the mismatch survives as a genuine defect."""
    if plan.resolved_branch is not None:
        return False
    lossy = lexical_following_mismatch(plan.parsed, walker)
    if not lossy:
        return False
    element, lexical, shaped = lossy
    decomp = _shaped_decomposition_split(shaped)
    if decomp is not None:
        base_glyph, mark_codes = decomp
        _apply_shaped_decomposition(plan)
        plan.decomp_rewrite = f"{element}→{base_glyph}+{'+'.join(mark_codes)}"
        return False
    plan.is_clean = False
    plan.defect_status = 'lexical_following_mismatch'
    plan.defect_note = f"{element}: lexical_following={' '.join(lexical)} shaped_stream={' '.join(shaped)} walker=on"
    return True

def _repair_or_defect_shadow_chain(plan: BlockPlan, shipping_glyphs: Set[str], shadows: Optional[Dict[str, Tuple[str, str]]]) -> bool:
    """Redirect a chain-glyph reference to a GOADB shadow/alias when the
    literal name isn't shipping (mutates ``plan`` via
    ``_apply_shadow_chain_redirects``). Returns ``True`` only when a glyph is
    still absent after the redirect attempt."""
    chain_glyphs = _glyph_names_in_chain_tokens(plan.back + plan.ahead)
    absent = sorted({g for g in chain_glyphs if g not in shipping_glyphs})
    if absent and shadows:
        if _apply_shadow_chain_redirects(plan, shipping_glyphs, shadows):
            chain_glyphs = _glyph_names_in_chain_tokens(plan.back + plan.ahead)
            absent = sorted({g for g in chain_glyphs if g not in shipping_glyphs})
    if not absent:
        return False
    plan.is_clean = False
    plan.defect_status = 'not_in_goadb'
    plan.missing_glyphs = absent
    plan.defect_note = f"not in active GOADB: {', '.join(absent)}"
    return True

def _defect_host_literal_liveness(plan: BlockPlan, shipping_glyphs: Set[str]) -> bool:
    """MARK_FEATURE_WRITER_SPEC.md §7.2.2b: a host literal promotes its mark literals to the apostrophe
    input, so those glyphs enter the FEA as real tokens and must ship. The
    chain-glyph sweep above cannot see them — literals contribute no chain
    token (``_tokens_for_element``), only an input class. Codes are
    unvalidated digits, so ``bottomAR.v99`` decodes to a nonexistent ``B99``;
    under MARK_FEATURE_WRITER_SPEC.md §7.2.2 that was silently inert, as an input it would be an
    undefined glyph. Since 2026-08-02 this also covers literals beside other
    context, which is why ``bottomAR.B0i-Yf*v2:3`` is now GOADB-checked where
    it previously wasn't."""
    literal_input = host_literal_mark_glyphs(plan.parsed)
    literal_absent = sorted({g for g in literal_input if g not in shipping_glyphs})
    if not literal_absent:
        return False
    plan.is_clean = False
    plan.defect_status = 'not_in_goadb'
    plan.missing_glyphs = literal_absent
    plan.defect_note = f"host literal input mark not in active GOADB: {', '.join(literal_absent)}"
    return True

def _defect_host_literal_outside_filter(plan: BlockPlan, family_marks: Optional[Dict[str, Set[str]]], aggregate_marks: Optional[Dict[str, Set[str]]]) -> bool:
    """MARK_FEATURE_WRITER_SPEC.md §7.2.1 + MARK_FEATURE_WRITER_SPEC.md §7.2.2b: those same promoted literals are the apostrophe
    INPUT, so the resolved filter must actually contain them. "Same
    direction" is not enough — ``B6`` is markClass'd into ``@MC_commaAR``, so
    ``bottomAR.v6`` under a ``@MC_bottomAR`` filter would emit a rule that
    compiles clean and can never fire (the heh-goal failure mode,
    ``_scan_filter_signal``). Membership is derived from ``discover_marks``;
    when the caller supplies none, this is inert."""
    literal_input = host_literal_mark_glyphs(plan.parsed)
    if not literal_input:
        return False
    family = _mc_class(plan.parsed.base)
    hidden = mark_glyph_outside_filter(literal_input, plan.mark_filter, (family_marks or {}).get(family), (aggregate_marks or {}).get(plan.mark_filter))
    if not hidden:
        return False
    plan.is_clean = False
    plan.defect_status = 'filter_excludes_input_mark'
    plan.missing_glyphs = hidden
    plan.defect_note = f"host literal input {', '.join(hidden)} not in filter {plan.mark_filter} (superset invariant) — rule would compile clean and silently never fire"
    return True

def _defect_filter_excludes_input(plan: BlockPlan) -> bool:
    """Superset invariant (MARK_FEATURE_WRITER_SPEC.md §7.2.1): the final filter must contain the input
    class. Runs last, after any MARK_FEATURE_WRITER_SPEC.md §7.6.5 decomposition rewrite has settled the
    filter. A structural regression fence — never fires in normal
    operation."""
    violation = filter_excludes_input_mark(plan.parsed, plan.mark_filter)
    if not violation:
        return False
    plan.is_clean = False
    plan.defect_status = 'filter_excludes_input_mark'
    plan.defect_note = violation
    return True

def _defect_filter_excludes_chain_slot(plan: BlockPlan) -> bool:
    """Same invariant, applied to matched context slots (MARK_FEATURE_WRITER_SPEC.md §7.2.1). Catches the
    centerAR-own-zone hole ``mark_filter_mismatch`` can't see: a
    mixed-direction centerAR chain keeps an ``@MC_centerAR`` filter while
    carrying an ``@Marks*`` slot the filter hides. Runs on the settled
    ``plan.ahead`` / ``plan.back``."""
    slot_violation = filter_excludes_chain_slot(plan.back + plan.ahead, plan.mark_filter)
    if not slot_violation:
        return False
    plan.is_clean = False
    plan.defect_status = 'filter_excludes_chain_slot'
    plan.defect_note = slot_violation
    return True

def _repair_or_defect_intrinsic_rider_filter(plan: BlockPlan, family_marks: Optional[Dict[str, Set[str]]], aggregate_marks: Optional[Dict[str, Set[str]]]) -> bool:
    """Widen safely for resolved riders, or defect and return True.

    A successful repair keeps the positioned input unchanged and returns False.
    """
    if plan.resolved_branch is None:
        return False
    riders = {rider for slot in plan.resolved_branch.writer_slots if slot.kind == 'letter' for rider in slot.intrinsic_riders}
    family = _mc_class(plan.parsed.base)
    family_members = (family_marks or {}).get(family)
    hidden = mark_glyph_outside_filter(sorted(riders), plan.mark_filter, family_members, (aggregate_marks or {}).get(plan.mark_filter))
    if not hidden:
        return False
    aggregate = {'below': '@MarksBelow', 'above': '@MarksAbove'}.get(_base_family(plan.parsed.base))
    members = (aggregate_marks or {}).get(aggregate) if aggregate else None
    if members is not None and riders | (family_members or set()) <= members:
        plan.mark_filter = aggregate
        return False
    plan.is_clean = False
    plan.defect_status = 'filter_excludes_chain_slot'
    plan.missing_glyphs = hidden
    plan.defect_note = f"intrinsic riders {', '.join(hidden)} not in filter {plan.mark_filter} (superset invariant)"
    return True

def _assess_plan(plan: BlockPlan, shipping_glyphs: Set[str], fea_classes: Set[str], walker: object=None, shadows: Optional[Dict[str, Tuple[str, str]]]=None, family_marks: Optional[Dict[str, Set[str]]]=None, aggregate_marks: Optional[Dict[str, Set[str]]]=None) -> None:
    if _defect_empty_resolved_slot(plan):
        return
    if _defect_unmapped_tilde(plan, fea_classes):
        return
    if _defect_undefined_class_tokens(plan, fea_classes):
        return
    if _defect_undefined_input_family(plan, family_marks):
        return
    if _defect_mark_filter_mismatch(plan):
        return
    if _defect_positional_ref_collision(plan):
        return
    if _defect_duplicate_host_coord(plan):
        return
    if _repair_or_defect_shaped_decomposition(plan, walker):
        return
    if _repair_or_defect_shadow_chain(plan, shipping_glyphs, shadows):
        return
    if _defect_host_literal_liveness(plan, shipping_glyphs):
        return
    if _defect_host_literal_outside_filter(plan, family_marks, aggregate_marks):
        return
    if _repair_or_defect_intrinsic_rider_filter(plan, family_marks, aggregate_marks):
        return
    if _defect_filter_excludes_input(plan):
        return
    if _defect_filter_excludes_chain_slot(plan):
        return

def _filter_hosts_to_shipping(plan: BlockPlan, shipping_glyphs: Set[str]) -> None:
    """Drop hosts absent from active GOADB; defect when none remain."""
    live_hosts = [h for h in plan.group.hosts if h.glyph_name in shipping_glyphs]
    dropped = sorted({h.glyph_name for h in plan.group.hosts if h.glyph_name not in shipping_glyphs})
    plan.group.hosts = live_hosts
    if live_hosts:
        return
    plan.is_clean = False
    plan.defect_status = 'not_in_goadb'
    plan.missing_glyphs = dropped
    plan.defect_note = f"no hosts in active GOADB (dropped: {', '.join(dropped)})"

class _MarkCapBoundaryMissing(ValueError):
    """A stack boundary has no preceding letter."""

def _mark_cap_depths(plan, positions, side, cap_model, class_lookup):
    """Subtract positioned and explicit marks from each boundary's capacity."""
    visible = class_lookup.get(plan.mark_filter)
    if visible is None:
        raise ValueError(f'Unresolved mark-cap filter: {plan.mark_filter}')
    input_class = _input_class_for_plan(plan) or _mc_class(plan.decoded.base)
    tokens = [*plan.back, '', input_class, *plan.ahead]
    host_index = len(plan.back)
    boundaries = [index if side == 'back' else host_index + 2 + index for index, _kind in positions]
    result = []
    for boundary in boundaries:
        letter, counted = (None, 0)
        for index, token in enumerate(tokens[:boundary]):
            if index == host_index:
                members = {host.glyph_name for host in plan.group.hosts}
            elif token.startswith('@'):
                members = class_lookup.get(token)
                if members is None:
                    raise ValueError(f'Unresolved mark-cap slot: {token}')
            else:
                members = set(_glyph_names_in_chain_tokens([token]))
            if members and members <= cap_model.marks:
                counted += int(bool(members & visible))
            elif members:
                letter, counted = (members, 0)
        if letter is None:
            raise _MarkCapBoundaryMissing(f'No preceding letter for mark-cap boundary: {plan.anchor_name}')
        result.append(1 + max(0, cap_model.cap(letter, visible) - counted))
    return result

def _finalize_stacks(plan: BlockPlan, *, enumerate_stacks: bool, walker: Any=None, stack_mark_sets: Optional[Dict[str, Set[str]]]=None, class_lookup: Optional[Dict[str, Set[str]]]=None, stack_capacity_cache: Optional[Dict[Tuple[Tuple[str, ...], int, str], int]]=None, cap_model: Optional[MarkStackCap]=None) -> None:
    """Populate forward-span stacks per MARK_FEATURE_WRITER_SPEC.md §7.2.3
    and additional backtrack-side stacks on a clean plan.

    Runs **after** ``_assess_plan`` so it sees the final ``plan.ahead``/
    ``plan.back`` (any MARK_FEATURE_WRITER_SPEC.md §7.6.5 decomposition rewrite / shadow redirect has
    already settled). The trailing/leading stack slot uses the same class the
    position it extends already carries — which is exactly ``plan.mark_filter``
    (``@MC_<family>`` under a tight filter, or the direction aggregate under a
    widened one, MARK_FEATURE_WRITER_SPEC.md §7.2.1) — so enumerated rules never change the filter class
    and the superset invariant is preserved by construction.

    The two axes are computed **independently** — neither's absence short-
    circuits the other, since a backtrack-only anchor (``plan.ahead == []``,
    e.g. a trailing-``*`` anchor) must still reach the backtrack computation.
    The single degenerate shortcut only fires when **both** axes have no
    enumerable position.
    """
    base = plan.decoded.base if plan.decoded is not None else None
    aggregate = _base_family(base) if base else None
    class_lookup = dict(class_lookup or {})
    for direction, members in (stack_mark_sets or {}).items():
        class_lookup.setdefault(f'@Marks{direction.title()}', members)
    all_marks = set().union(*(stack_mark_sets or {}).values(), *(members for name, members in class_lookup.items() if name.startswith('@MC_')))
    if cap_model is not None:
        all_marks.update(cap_model.marks)
    ahead_positions = _enumerable_stack_positions(plan.ahead, mark_glyphs=all_marks or None, class_lookup=class_lookup)
    mark_glyphs = (stack_mark_sets or {}).get(aggregate) or set()
    back_positions = _enumerable_stack_positions_back(plan.back, mark_glyphs, class_lookup)
    if not ahead_positions and (not back_positions):
        plan.stack_variants = [list(plan.ahead)]
        plan.back_stack_variants = [list(plan.back)]
        return
    ahead_depths: List[int] = []
    if ahead_positions and cap_model is None:
        ahead_depths = _contextual_stack_depths(plan, ahead_positions, walker=walker, stack_mark_sets=stack_mark_sets, cache=stack_capacity_cache, class_lookup=class_lookup, mark_glyphs=all_marks or None)
    back_depths = [_STACK_DEPTH_SAFE_FLOOR] * len(back_positions)
    if cap_model is not None:
        try:
            ahead_depths = _mark_cap_depths(plan, ahead_positions, 'ahead', cap_model, class_lookup)
            back_depths = _mark_cap_depths(plan, back_positions, 'back', cap_model, class_lookup)
        except _MarkCapBoundaryMissing as exc:
            plan.is_clean = False
            plan.defect_status = 'stack_boundary_without_letter'
            plan.defect_note = str(exc)
            plan.stack_variants = [list(plan.ahead)]
            plan.back_stack_variants = [list(plan.back)]
            return
    excessive = [depth for depth in ahead_depths + back_depths if depth > _STACK_DEPTH_MAX]
    if excessive:
        plan.is_clean = False
        plan.defect_status = 'stack_capacity_exceeded'
        plan.defect_note = f'derived stack depths ahead={ahead_depths}, back={back_depths} exceed ceiling {_STACK_DEPTH_MAX}; inspect same-source decomposition riders before emitting a larger Cartesian GPOS family'
        plan.stack_variants = [list(plan.ahead)]
        plan.back_stack_variants = [list(plan.back)]
        return
    stack_cls = plan.mark_filter or _mc_class(base or 'bottomAR')
    if not enumerate_stacks:
        plan.stack_variants = [list(plan.ahead)]
        plan.back_stack_variants = [list(plan.back)]
        notes = []
        if ahead_positions:
            kinds = [kind for _idx, kind in ahead_positions]
            notes.append(f"{len(ahead_positions)} forward position(s) ({', '.join(kinds)}) up to depths {ahead_depths}")
        if back_positions:
            kinds = [kind for _idx, kind in back_positions]
            notes.append(f"{len(back_positions)} backtrack position(s) ({', '.join(kinds)}) up to depths {back_depths}")
        plan.stack_flag = f"stackable_same_family_mark: {'; '.join(notes)} can receive a same-aggregate {stack_cls} mark; not enumerated (--no-stack-enum)"
        return
    plan.stack_variants = _enumerate_positions_stacks(plan.ahead, ahead_positions, stack_cls, ahead_depths) if ahead_positions else [list(plan.ahead)]
    if back_positions:
        projected = len(plan.stack_variants) * math.prod(back_depths)
        if projected > _COMBINED_VARIANT_BOUND:
            plan.back_stack_variants = [list(plan.back)]
            plan.stack_flag = f'stack_capacity_deferred_backtrack: {len(back_positions)} backtrack position(s) skipped, combined product would exceed {_COMBINED_VARIANT_BOUND}; ahead-side enumeration unaffected'
            return
    plan.back_stack_variants = _enumerate_back_stacks(plan.back, stack_cls, back_depths, mark_glyphs, class_lookup) if back_positions else [list(plan.back)]

def _make_plan(anchor_name: str, group: AnchorGroup, decoded: DecodeResult, glyph_names: Optional[Set[str]]=None, resolved_branch=None, class_lookup=None, fea_classes: Optional[Set[str]]=None) -> Tuple[Optional[BlockPlan], Optional[str]]:
    """Shared ``BlockPlan`` construction for ``plan_block`` / ``emit_contextual_slice``.

    Returns ``(plan, None)`` on success or ``(None, error)`` when
    ``lookup_emit_from_anchor`` rejects the anchor name (unparseable body).

    ``glyph_names`` is the **drawn** UFO glyph set, forwarded to
    ``parse_anchor_body`` so chain slots naming a ``.f`` form the font never
    drew resolve to the bare base instead. ``None`` keeps the name-only decode.
    """
    lookup, bases, sig, hashed, err = lookup_emit_from_anchor(anchor_name)
    if err:
        return (None, err)
    parsed = parse_anchor_body(anchor_name, glyph_names=glyph_names)
    if resolved_branch is not None:
        back, ahead = _resolved_chain_segments(resolved_branch, parsed, class_lookup=class_lookup)
    else:
        effective_classes = set(class_lookup) | set(fea_classes or ()) if class_lookup is not None else fea_classes
        back, ahead = chain_segments(parsed, decoded, fea_classes=effective_classes)
    mark_filter = resolve_mark_filter(parsed)
    plan = BlockPlan(anchor_name=anchor_name, group=group, decoded=decoded, parsed=parsed, lookup=lookup, bases=bases, sig=sig, hashed=hashed, back=back, ahead=ahead, mark_filter=mark_filter, use_mark_filter=mark_filter is not None, is_clean=True, resolved_branch=resolved_branch)
    return (plan, None)

def _empty_resolved_slots(branch) -> List[str]:
    """Source texts of resolved chain slots that must carry glyphs but carry none.

    ``_resolved_chain_segments`` cannot emit such a slot; dropping it would
    shorten the chain and widen the rule.
    """
    empty: List[str] = []
    for slot in branch.writer_slots:
        if slot.kind == 'letter':
            needs_glyphs = True
        elif slot.kind == 'mark_set':
            mark = slot.mark_filter
            needs_glyphs = bool(mark.codes or mark.literals)
        else:
            needs_glyphs = False
        if needs_glyphs and (not slot.glyphs):
            empty.append(slot.source_text)
    return empty

def _defect_empty_resolved_slot(plan: BlockPlan) -> bool:
    if plan.resolved_branch is None:
        return False
    empty = _empty_resolved_slots(plan.resolved_branch)
    if not empty:
        return False
    plan.is_clean = False
    plan.defect_status = 'missing_glyph'
    plan.defect_note = f"resolved chain slot has no glyph: {', '.join(empty)}"
    plan.missing_glyphs = list(empty)
    return True

def _resolved_chain_segments(branch, parsed, *, class_lookup=None) -> Tuple[List[str], List[str]]:
    back: List[str] = []
    ahead: List[str] = []
    host_input = writer_mark_policy(parsed).host_mark_consumed
    for index, slot in enumerate(branch.writer_slots):
        target = back if slot.side == 'before' else ahead
        if slot.kind == 'named_class':
            token = fea_class_for_token(slot.named_class, fea_classes=class_lookup)
            if token:
                target.append(token)
        elif slot.kind == 'letter':
            if slot.glyphs:
                target.append(_fea_glyph_list(slot.glyphs))
                target.extend(slot.intrinsic_riders)
        elif slot.kind == 'mark_set':
            mark = slot.mark_filter
            if mark.scope == 'mark_element':
                if host_input and slot.side == 'after' and (not ahead):
                    host_input = False
                    continue
            token = _fea_glyph_list(slot.glyphs) if mark.codes or mark.literals else f"@{('Tashkil' if mark.narrowed else 'Marks')}{('Below' if mark.indicator == 'v' else 'Above')}"
            if mark.scope == 'abutted_mark_slot' and index:
                previous = branch.writer_slots[index - 1]
                members = set(slot.glyphs) if mark.codes or mark.literals else (class_lookup or {}).get(token, set())
                if previous.kind == 'letter' and previous.side == slot.side and (previous.source_text == slot.source_text) and any((rider in members for rider in previous.intrinsic_riders)):
                    continue
            if mark.codes or mark.literals:
                if slot.glyphs:
                    target.append(token)
            else:
                target.append(token)
    return (back, ahead)

def plan_block(group: AnchorGroup, decoder: AnchorContextDecoder, shipping_glyphs: Set[str], fea_classes: Optional[Set[str]]=None, shadows: Optional[Dict[str, Tuple[str, str]]]=None, *, enumerate_stacks: bool=True, stack_mark_sets: Optional[Dict[str, Set[str]]]=None, stack_capacity_cache: Optional[Dict[Tuple[Tuple[str, ...], int, str], int]]=None, family_marks: Optional[Dict[str, Set[str]]]=None, aggregate_marks: Optional[Dict[str, Set[str]]]=None, skipped: Optional[List[Tuple[str, str]]]=None, cap_model: Optional[MarkStackCap]=None, _resolved_branch=None, class_lookup=None) -> Optional[BlockPlan]:
    decoded = decoder.decode(group.anchor_name)
    if not decoded.is_contextual:
        if skipped is not None:
            skipped.append((group.anchor_name, 'decoder classified name as non-contextual'))
        return None
    if class_lookup is None:
        walker_index = getattr(getattr(decoder, 'walker', None), 'index', None)
        parsed_classes = getattr(getattr(walker_index, 'fea', None), 'classes_expanded', {})
        class_lookup = {**{f'@{name}': set(members) for name, members in parsed_classes.items()}, **(aggregate_marks or {}), **(family_marks or {})}
        if cap_model is not None:
            class_lookup = {name: set(members) & shipping_glyphs for name, members in class_lookup.items()}
    plan, err = _make_plan(group.anchor_name, group, decoded, glyph_names=getattr(decoder, 'glyph_names', None), resolved_branch=_resolved_branch, class_lookup=class_lookup, fea_classes=fea_classes)
    if err:
        if skipped is not None:
            skipped.append((group.anchor_name, err))
        return None
    _assess_plan(plan, shipping_glyphs, fea_classes or set(), getattr(decoder, 'walker', None), shadows, family_marks, aggregate_marks)
    if plan.is_clean:
        _filter_hosts_to_shipping(plan, shipping_glyphs)
    if plan.is_clean:
        _finalize_stacks(plan, enumerate_stacks=enumerate_stacks, walker=getattr(decoder, 'walker', None), stack_mark_sets=stack_mark_sets, class_lookup=class_lookup, stack_capacity_cache=stack_capacity_cache, cap_model=cap_model)
    return plan

def _host_anchor_pos(host: HostAnchor, anchor_positions: Optional[Dict[Tuple[str, str], str]]=None) -> str:
    if anchor_positions:
        pos = anchor_positions.get((host.glyph_name, host.anchor_name))
        if pos is not None:
            return pos
    return f'{_fea_coord(host.x)} {_fea_coord(host.y)}'

def _lookup_body_lines(plan: BlockPlan, *, anchor_positions: Optional[Dict[Tuple[str, str], str]]=None) -> List[str]:
    base = plan.decoded.base or 'bottomAR'
    mc = _mc_class(base)
    host_names = [h.glyph_name for h in plan.group.hosts]
    bases_rhs = host_names[0] if len(host_names) == 1 else ' '.join(host_names)
    lines = [f'lookup {plan.lookup} useExtension {{']
    if plan.hashed:
        lines.append(f'    {lookup_hash_comment(plan.anchor_name, plan.sig)}')
    for host in plan.group.hosts:
        pos_str = _host_anchor_pos(host, anchor_positions)
        lines.append(f'    pos base {host.glyph_name} <anchor {pos_str}> mark {mc};')
    lines.append(f'    {plan.bases} = [{bases_rhs}];')
    lines.append(f'}} {plan.lookup};')
    return lines

def _chain_prefix(plan: BlockPlan, base_token: str, back_variant: Sequence[str]) -> List[str]:
    """The shared chain-rule prefix, up to (not including) the lookahead.

    Emits, in slot order: the backtrack slots (``back_variant`` — one stack
    variant of ``plan.back``, one token per slot), the ``base_token``, the
    apostrophe **input** class, and the ``lookup`` reference. ``base_token`` is
    the **only** thing that differs between the two emit paths — ``plan.bases``
    (the ``@BASES_*`` class) for the grouped production rule (``_chain_pos_lines``)
    and the literal ``host_glyph`` for a single-host POC slice
    (``emit_contextual_slice``).

    Input class: family-uniform ``@MC_<family>'`` (MARK_FEATURE_WRITER_SPEC.md §7.2.2), narrowed to the
    tashkil subset for a host ``v-`` / ``^-`` (MARK_FEATURE_WRITER_SPEC.md §7.2.2a) or to the named mark
    glyphs for a host literal (MARK_FEATURE_WRITER_SPEC.md §7.2.2b). The filter and the nested
    ``MARK_BASE_*`` MarkCoverage are unaffected in both cases.
    """
    base_family = (plan.decoded.base if plan.decoded is not None else None) or 'bottomAR'
    prefix: List[str] = list(back_variant)
    prefix.append(base_token)
    input_cls = _input_class_for_plan(plan) or _mc_class(base_family)
    prefix.append(f"{input_cls}'")
    prefix.append(f'lookup {plan.lookup}')
    return prefix

def _chain_pos_lines_for(plan: BlockPlan, base_token: str) -> List[str]:
    """One ``pos …;`` line per (back-variant × ahead-variant) pair, from the
    shared prefix — forward variants follow MARK_FEATURE_WRITER_SPEC.md §7.2.3;
    backtrack variants are an additional implementation path.

    Both ``stack_variants`` and ``back_stack_variants`` always contain at
    least the base variant, so at least one line is emitted. For every
    anchor with no enumerable backtrack position (the default, and every
    anchor this fix doesn't touch), ``back_stack_variants`` is the
    single-element ``[list(plan.back)]``, so the outer loop runs exactly
    once and this is byte-identical to the pre-fix single-loop shape — the
    structural guarantee that unaffected anchors don't regress. Shared by
    the production and POC paths so their chain emission cannot drift; they
    pass different ``base_token``s (see ``_chain_prefix``)."""
    lines: List[str] = []
    for back_variant in plan.back_stack_variants or [list(plan.back)]:
        prefix = _chain_prefix(plan, base_token, back_variant)
        for ahead in plan.stack_variants or [list(plan.ahead)]:
            chain_parts = list(prefix)
            if ahead:
                chain_parts.extend(ahead)
            lines.append(f"    pos {' '.join(chain_parts)};")
    return lines

def _chain_pos_lines(plan: BlockPlan) -> List[str]:
    """Spec MARK_FEATURE_WRITER_SPEC.md §7.2.2 (revised 2026-07-21): apostrophe on the mark class, base in
    backtrack. The nested `MARK_BASE_*` is a `MarkBasePos` (GPOS type 4)
    which only fires when the buffer's current position is a glyph in its
    own `MarkCoverage` — a mark, never a base. Putting the apostrophe on
    the base means HB would invoke it at a base position where it can
    never fire; putting it on `@MC_<family>` fires it at the mark's
    position, and `MarkBasePos` then finds the preceding base via its own
    `BaseCoverage` lookup.

    Emits **one `pos` line per MARK_FEATURE_WRITER_SPEC.md §7.2.3 stack variant** (the base variant plus,
    when enumeration is on, each same-aggregate-stack sibling). ``stack_variants``
    always contains at least the base variant.

    **Backtrack is emitted slot-per-slot (fixed 2026-07-29, NAMING_IMPLEMENTATION.md §11.3.6).**
    ``plan.back`` is a *list of chain slots*, exactly like ``plan.ahead``, and each
    element must become its own coverage position. Passing the whole list through
    ``_fea_glyph_list`` collapsed every backtrack slot into a single bracketed
    ``[a b]``, which in FEA is **one** position with alternatives (NAMING_IMPLEMENTATION.md §11.3.6) — so
    ``bottomAR.Ci-Av*`` compiled to "one glyph before the host, either the hah *or*
    a below-mark" instead of the spec'd "hah, then a below-mark" (NAMING_IMPLEMENTATION.md §11.3.5: a
    ``v``/``^`` mark-set element is *one chain position*, its own slot). Individual
    slots that are *themselves* inline-OR sets arrive pre-bracketed from
    ``_tokens_for_element`` (``bottomAR.Dt:Dh*`` → ``['[arDdal arThal]']``) and are
    emitted verbatim, so genuine one-slot OR sets keep their brackets."""
    return _chain_pos_lines_for(plan, plan.bases)

def _filter_run_key(plan: BlockPlan) -> Tuple[Optional[str], Optional[int]]:
    return (plan.mark_filter if plan.use_mark_filter else None, plan.filter_run)

def _coalesce_mark_slot_runs(plans: List[BlockPlan]) -> None:
    """Join aggregate-filter runs with identical input classes across disjoint hosts."""
    indices = [i for i, p in enumerate(plans) if p.is_clean and (not p.suppressed_reason)]
    runs: List[Tuple[Optional[str], Set[str], List[BlockPlan], Tuple[str, ...]]] = []
    for (key, _), members in groupby((plans[i] for i in indices), key=_filter_run_key):
        run = list(members)
        inputs = tuple(sorted({_chain_input_class(plan) for plan in run}))
        aggregate = key in _SLOT_REQUIRED_FILTER.values()
        batches = [[plan] for plan in run] if aggregate else [run]
        for batch in batches:
            hosts = {h.glyph_name for p in batch for h in p.group.hosts}
            target = None
            if aggregate:
                for candidate in reversed(runs):
                    if candidate[0] == key and candidate[3] == inputs:
                        target = candidate
                        if hosts & candidate[1]:
                            break
                        continue
                    if not hosts or not candidate[1] or hosts & candidate[1]:
                        break
            if target is None:
                runs.append((key, hosts, batch, inputs))
            else:
                target[1].update(hosts)
                target[2].extend(batch)
    ordered = []
    for index, (_, _, run, _) in enumerate(runs):
        for plan in run:
            plan.filter_run = index
            ordered.append(plan)
    for index, plan in zip(indices, ordered):
        plans[index] = plan

def _plan_order_key(plan: BlockPlan):
    hosts = tuple(sorted(((h.glyph_name, h.x, h.y) for h in plan.group.hosts)))
    return (-(len(plan.back) + len(plan.ahead)), _chain_key(plan), hosts)

def _lookup_order_key(plan: BlockPlan):
    """Least specific first, so a later, more specific lookup overrides it.

    Separate lookups all apply and the last attachment wins; first match wins
    only inside one lookup, where ``_plan_order_key`` puts specific rules first.
    """
    specificity, chain, hosts = _plan_order_key(plan)
    return (-specificity, chain, hosts)

def _order_by_specificity_within_filter_runs(plans: List[BlockPlan]) -> None:
    """Stable-sort each same-filter run so longer (more specific) chains are
    declared -- and therefore tried -- before shorter ones that are a
    prefix of them.

    OpenType chain-context subtables are tried in declared order and the
    first match wins. When one rule's ``back``/``ahead`` sequence is a
    strict prefix of a sibling's (e.g. ``bottomAR.Km-M:Lm-M`` -- lookahead
    ``[[arKaf.m-M arLam.m-M]]`` -- vs. ``bottomAR.Km-M:Lm-M+Mm-Ef`` --
    lookahead ``[[arKaf.m-M arLam.m-M], arMeem.m-Ef]``), any context that
    satisfies the longer rule also satisfies the shorter one. If the
    shorter rule is declared first it permanently shadows the longer,
    more specific rule -- the longer rule can never be reached. Sorting by
    total chain-slot count (``len(back) + len(ahead)``), most slots first,
    resolves exactly this shape.

    Aggregate-filter runs with identical input-class sets can cross disjoint hosts.
    Other lookup boundaries remain fixed, including family input partitions.
    Ordering and emission share ``_filter_run_key`` and skip ineligible plans.
    Headers and chaining rules consume the same resulting plan order.

    A tie (equal slot count) is ordered by rule content: the chain key, then
    the hosts and their coordinates. The anchor name is notation, so a
    rename that keeps the rule does not move it
    (docs/anchors/MARK_FEATURE_WRITER_SPEC.md section 7.1).

    Slot count alone doesn't fully order two same-length rules: if one's
    per-slot glyph coverage is a strict superset of a same-length sibling's
    (same backtrack count, same lookahead count, every slot a superset),
    anything the narrower rule matches also matches the broader one, so the
    same shadowing hazard applies even though neither sorts before the
    other by count. ``_resolve_equal_specificity_supersets`` handles that
    band-local case; see its docstring for why total order isn't needed."""
    _coalesce_mark_slot_runs(plans)
    run_indices: List[int] = []
    run_key: object = object()

    def flush() -> None:
        if len(run_indices) >= 2:
            ordered = sorted((plans[i] for i in run_indices), key=_plan_order_key)
            _resolve_equal_specificity_supersets(ordered)
            for idx, plan in zip(run_indices, ordered):
                plans[idx] = plan
        run_indices.clear()
    for i, plan in enumerate(plans):
        if not plan.is_clean or plan.suppressed_reason:
            continue
        key = _filter_run_key(plan)
        if run_indices and key != run_key:
            flush()
        run_indices.append(i)
        run_key = key
    flush()

def _chain_slot_glyph_set(token: str) -> Optional[Set[str]]:
    """Best-effort glyph set for one chain-slot token, for coverage-superset
    comparison. A bracketed alternation (``"[arKaf.m-M arLam.m-M]"``) becomes
    its member set; a bare token becomes a singleton. Returns ``None`` for a
    class reference (``@Name``) or anything else not confidently a literal
    glyph list, so callers treat it as incomparable rather than guessing."""
    token = token.strip()
    if not token or token.startswith('@'):
        return None
    if token.startswith('[') and token.endswith(']'):
        inner = token[1:-1].split()
        return set(inner) if inner else None
    return {token}

def _chain_slots_cover(a_tokens: Sequence[str], b_tokens: Sequence[str]) -> bool:
    """True iff ``a``'s per-slot coverage is a superset-or-equal of ``b``'s at
    every slot -- same slot count required. Anything ``b``'s sequence
    matches, ``a``'s also matches. False (incomparable) on a slot-count
    mismatch or an unparseable slot on either side."""
    if len(a_tokens) != len(b_tokens):
        return False
    for a_tok, b_tok in zip(a_tokens, b_tokens):
        a_set = _chain_slot_glyph_set(a_tok)
        b_set = _chain_slot_glyph_set(b_tok)
        if a_set is None or b_set is None:
            return False
        if not a_set >= b_set:
            return False
    return True

def _plan_shadows(a: BlockPlan, b: BlockPlan) -> bool:
    """True iff ``a`` -- same total specificity as ``b`` -- would shadow
    ``b`` if declared first: same backtrack slot count and same lookahead
    slot count, with ``a``'s coverage a superset-or-equal of ``b``'s at every
    backtrack and every lookahead slot."""
    return _chain_slots_cover(a.back, b.back) and _chain_slots_cover(a.ahead, b.ahead)

def _resolve_equal_specificity_supersets(ordered: List[BlockPlan]) -> None:
    """Within each contiguous equal-specificity band of an already
    count-sorted list, move a plan whose coverage is a strict superset of
    a same-specificity sibling's to after that sibling.

    Total chain-slot count can tie while coverage still nests -- e.g. two
    2-slot lookahead rules ``[arKaf.m-M arLam.m-M], arMeem.m-Ef`` and
    ``[arKaf.m-M], arMeem.m-Ef`` -- and the primary sort in ``flush()`` has
    no way to see that from the count alone. This is a partial order, not a
    total one (two same-length rules over disjoint glyphs are genuinely
    incomparable and must keep their existing relative order, not be forced
    into an arbitrary one), so each band gets a stable topological sort
    instead of a single sort key: a plan is placed only after every plan it
    strictly shadows, and otherwise the earliest plan goes first. Swapping
    only adjacent pairs is not enough: an incomparable rule between a
    superset and its subset blocks every swap and leaves the subset shadowed.
    A pair where both directions hold (coverage sets identical at every
    slot) is a same-signature duplicate for
    ``duplicate_host_coord_conflict``/``lookup_sig`` to catch elsewhere, not
    an ordering question -- it puts no constraint on the order."""

    def specificity(plan: BlockPlan) -> int:
        return len(plan.back) + len(plan.ahead)
    start = 0
    n = len(ordered)
    while start < n:
        end = start + 1
        while end < n and specificity(ordered[end]) == specificity(ordered[start]):
            end += 1
        band = ordered[start:end]
        waiting = [0] * len(band)
        after: List[List[int]] = [[] for _ in band]
        for i, a in enumerate(band):
            for j, b in enumerate(band):
                if i != j and _plan_shadows(a, b) and (not _plan_shadows(b, a)):
                    waiting[i] += 1
                    after[j].append(i)
        ready = [i for i, count in enumerate(waiting) if count == 0]
        heapq.heapify(ready)
        result: List[BlockPlan] = []
        while ready:
            j = heapq.heappop(ready)
            result.append(band[j])
            for i in after[j]:
                waiting[i] -= 1
                if waiting[i] == 0:
                    heapq.heappush(ready, i)
        if len(result) != len(band):
            raise RuntimeError('superset ordering has a cycle; strict nesting should not')
        ordered[start:end] = result
        start = end

def _ordered_chain_pos_lines(plans: Sequence[BlockPlan]) -> List[str]:
    """Preserve settled plan specificity; order each plan's stack prefixes."""
    rows = []
    for plan in plans:
        variants = product(plan.back_stack_variants or [plan.back], plan.stack_variants or [plan.ahead])
        variants_with_lines = [(len(back) + len(ahead), line) for (back, ahead), line in zip(variants, _chain_pos_lines(plan))]
        rows.extend((line for _length, line in sorted(variants_with_lines, key=lambda row: -row[0])))
    return rows

def _prepare_mark_filter_runs(plans, *, cap_model, class_lookup, filter_definitions):
    """Fix actual lookup partitions before testing first-match collisions.

    Prepare each run once. Emission must not repartition the surviving coverage.
    """
    output, inactive, run = ([], [], [])
    run_key = None
    index = 0

    def flush():
        nonlocal index
        if not run:
            return
        split = _split_mark_filter_run(run, cap_model, class_lookup, filter_definitions) if cap_model is not None and (not any((plan.stack_flag for plan in run))) else []
        groups = split or [(None, run)]
        for suffix, members in groups:
            index += 1
            for plan in members:
                if suffix:
                    plan = replace(plan, lookup=f'{plan.lookup}_{suffix}', bases=f'{plan.bases}_{suffix}', stack_partition_counts={suffix: len(_chain_pos_lines(plan))})
                plan.filter_run = index
                plan.filter_run_prepared = True
                output.append(plan)
    for plan in plans:
        if not plan.is_clean or plan.suppressed_reason:
            inactive.append(plan)
            continue
        key = _filter_run_key(plan)
        if run and key != run_key:
            flush()
            run = []
        run.append(plan)
        run_key = key
    flush()
    return output + inactive

def _group_feature_mark_blocks(plans: Sequence[BlockPlan], *, cap_model=None, class_lookup=None, filter_definitions=None, partition_counts=None, lookup_prefix: str='MARK_CHAIN') -> List[Tuple[str, str]]:
    """Group consecutive live plans with the same filter and retained run identity.

    Preserve the incoming most-specific-first order.
    Each lookup has one filter; separate runs can retain the same filter.

    Each run becomes its own top-level ``lookup NAME { lookupflag ...;
    pos ...; } NAME;`` block rather than its own ``feature mark { }``
    wrapper: makeotf treats mixed ``lookupflag`` values inside one block as
    a FATAL error, so the flag switch can't happen inline inside a single
    shared feature block, and reopening the ``feature mark`` tag itself once
    per run is what caused makeotf's "feature already defined: mark"
    warning on every build. Named lookups give every run its own
    independent flag scope while letting the caller reference all of them
    from a single ``feature mark { lookup NAME; ... } mark;`` wrapper,
    opened exactly once.

    Returns a list of ``(lookup_name, lookup_block_text)`` pairs in the
    order they should be declared and referenced.
    ``partition_counts`` collects counts by original base-class name.
    Plans remain unchanged."""
    blocks: List[Tuple[str, str]] = []
    run: List[BlockPlan] = []
    run_key: object = object()
    index = 0

    def flush() -> None:
        nonlocal index
        if not run:
            return
        index += 1
        name = f'{lookup_prefix}_{index}'
        first = run[0]
        if first.filter_run_prepared and first.stack_partition_counts:
            name += '_' + next(iter(first.stack_partition_counts))
        if cap_model is not None and (not any((plan.stack_flag or plan.filter_run_prepared for plan in run))):
            split = _split_mark_filter_run(run, cap_model, class_lookup, filter_definitions)
            if split:
                for suffix, members in split:
                    split_name = f'{name}_{suffix}'
                    lines = [f'lookup {split_name} useExtension {{', f'    lookupflag UseMarkFilteringSet {members[0].mark_filter};']
                    lines.extend(_ordered_chain_pos_lines(members))
                    for plan in members:
                        original = next((p for p in run if p.bases == plan.bases))
                        if partition_counts is not None:
                            partition_counts.setdefault(original.bases, {})[suffix] = len(_chain_pos_lines(plan))
                    lines.append(f'}} {split_name};')
                    blocks.append((split_name, '\n'.join(lines)))
                return
        lines = [f'lookup {name} useExtension {{']
        if first.use_mark_filter and first.mark_filter:
            lines.append(f'    lookupflag UseMarkFilteringSet {first.mark_filter};')
        lines.extend(_ordered_chain_pos_lines(run))
        lines.append(f'}} {name};')
        blocks.append((name, '\n'.join(lines)))
    for plan in plans:
        if partition_counts is not None and plan.filter_run_prepared:
            partition_counts[plan.bases] = {suffix: len(_chain_pos_lines(plan)) for suffix in plan.stack_partition_counts}
        if not plan.is_clean or plan.suppressed_reason:
            continue
        key = (_filter_run_key(plan), target_feature_for_plan(plan))
        if run and key != run_key:
            flush()
            run = []
        run.append(plan)
        run_key = key
    flush()
    return blocks

def group_chain_lookups_by_feature(plans: Sequence[BlockPlan], *, cap_model=None, class_lookup=None, filter_definitions=None, partition_counts=None) -> Dict[str, List[Tuple[str, str]]]:
    """Partition live plans by target OpenType feature (``mark``, ``abvm``, ``blwm``, ...)."""
    by_feature: Dict[str, List[BlockPlan]] = {}
    for plan in plans:
        if not plan.is_clean or plan.suppressed_reason:
            continue
        by_feature.setdefault(target_feature_for_plan(plan), []).append(plan)
    grouped: Dict[str, List[Tuple[str, str]]] = {}
    for feature, feature_plans in by_feature.items():
        prefix = f'{feature.upper()}_CHAIN'
        grouped[feature] = _group_feature_mark_blocks(feature_plans, cap_model=cap_model, class_lookup=class_lookup, filter_definitions=filter_definitions, partition_counts=partition_counts, lookup_prefix=prefix)
    return grouped

def _split_mark_filter_run(run, cap_model, class_lookup, filter_definitions):
    """Split disjoint input/filter subsets only when they reduce chain rules."""
    visible = class_lookup.get(run[0].mark_filter)
    if visible is None or not visible & cap_model.riders or (not visible & cap_model.typed):
        return []
    if any((_is_mark_only_token(token, cap_model.marks, class_lookup) for plan in run for token in [*plan.back, *plan.ahead])):
        return []
    original = sum((len(_chain_pos_lines(plan)) for plan in run))
    groups, definitions = ([], {})
    for suffix, part in (('Riders', cap_model.riders), ('Typed', cap_model.typed)):
        name = f'{run[0].mark_filter}_{suffix}'
        subset = visible & part
        if name in filter_definitions and filter_definitions[name] != subset:
            raise ValueError(f'Mark filter class name collision: {name}')
        lookup = {**class_lookup, name: subset}
        plans = []
        for plan in run:
            input_class = _input_class_for_plan(plan) or _mc_class(plan.decoded.base)
            inputs = (class_lookup.get(input_class, set()) if input_class.startswith('@') else set(_glyph_names_in_chain_tokens([input_class]))) & part
            if not inputs:
                continue
            narrowed = replace(plan, mark_filter=name, input_override='[ ' + ' '.join(sorted(inputs)) + ' ]', stack_variants=[], back_stack_variants=[])
            stack_sets = {'above': set(cap_model.marks), 'below': set(cap_model.marks)}
            _finalize_stacks(narrowed, enumerate_stacks=True, stack_mark_sets=stack_sets, class_lookup=lookup, cap_model=cap_model)
            if not narrowed.is_clean or narrowed.stack_flag:
                return []
            plans.append(narrowed)
        if plans:
            groups.append((suffix, plans))
            definitions[name] = subset
    if sum((len(_chain_pos_lines(plan)) for _suffix, plans in groups for plan in plans)) >= original:
        return []
    filter_definitions.update(definitions)
    return groups

def _feature_mark_lines(plan: BlockPlan) -> List[str]:
    lines: List[str] = []
    if plan.use_mark_filter and plan.mark_filter:
        lines.append(f'    lookupflag UseMarkFilteringSet {plan.mark_filter};')
    lines.extend(_chain_pos_lines(plan))
    return lines

def _live_header(plan: BlockPlan) -> str:
    chain_preview = ' '.join(plan.back + ['HOST'] + plan.ahead)
    decomp_suffix = f' | decomp={plan.decomp_rewrite} | filter={plan.mark_filter}' if plan.decomp_rewrite else ''
    redirect_suffix = f' | shadow_redirect={plan.shadow_redirect_note}' if plan.shadow_redirect_note else ''
    stack_suffix = ''
    total_variants = len(plan.stack_variants or [plan.ahead]) * len(plan.back_stack_variants or [plan.back])
    if plan.stack_flag:
        stack_suffix = f' | {plan.stack_flag}'
    elif plan.stack_partition_counts:
        stack_suffix = ''.join((f' | {suffix}: stack_enum={count}x' for suffix, count in plan.stack_partition_counts.items()))
    elif total_variants > 1:
        stack_suffix = f' | stack_enum={total_variants}x'
    return f'# MARK_WRITER: LIVE | anchor={plan.anchor_name} | hosts={len(plan.group.hosts)} | chain=[{chain_preview}]{decomp_suffix}{redirect_suffix}{stack_suffix}'

def _defect_header(plan: BlockPlan) -> List[str]:
    host = plan.group.hosts[0].glyph_name if plan.group.hosts else '?'
    coord = plan.group.hosts[0] if plan.group.hosts else None
    lines = ['# --- MARK_WRITER: DEFECT (not compiled) ---', f"# status: {plan.defect_status or 'unknown'}", f'# anchor: {plan.anchor_name}', f'# hosts: {len(plan.group.hosts)}', f'# example_host: {host}']
    if coord:
        lines.append(f'# coords: {coord.x:.1f} {coord.y:.1f}')
    if plan.missing_glyphs:
        lines.append(f"# missing: {', '.join(plan.missing_glyphs)}")
    if plan.defect_note:
        lines.append(f'# note: {plan.defect_note}')
    return lines

def emit_lookup_block(plan: BlockPlan, *, anchor_positions: Optional[Dict[Tuple[str, str], str]]=None) -> str:
    return '\n'.join([_live_header(plan), ''] + _lookup_body_lines(plan, anchor_positions=anchor_positions) + [''])

@dataclass
class _MarkBaseGroup:
    mark_class: str
    coords: Dict[str, str] = field(default_factory=dict)
    members: List[BlockPlan] = field(default_factory=list)

def _consolidate_mark_base_helpers(plans: Sequence[BlockPlan], *, anchor_positions: Optional[Dict[Tuple[str, str], str]]=None) -> Tuple[List[_MarkBaseGroup], Dict[str, str]]:
    """First-fit grouping in caller order, with exact emitted-coordinate equality.

    Every helper is an unfiltered MarkBasePos extension lookup. Group only
    identical mark classes, so mark coverage and attaching anchors stay fixed.
    Shared bases must have identical anchors; disjoint bases retain their own
    coordinates. Callers keep their original base classes and rule order.
    """
    groups: List[_MarkBaseGroup] = []
    mapping: Dict[str, str] = {}
    for plan in plans:
        if not plan.is_clean or plan.suppressed_reason:
            continue
        mark_class = _mc_class(plan.decoded.base or 'bottomAR')
        coords = {h.glyph_name: _host_anchor_pos(h, anchor_positions) for h in plan.group.hosts}
        for index, group in enumerate(groups):
            if group.mark_class == mark_class and all((glyph not in group.coords or group.coords[glyph] == pos_str for glyph, pos_str in coords.items())):
                break
        else:
            index = len(groups)
            group = _MarkBaseGroup(mark_class)
            groups.append(group)
        group.coords.update(coords)
        group.members.append(plan)
        mapping[plan.lookup] = f'MARK_BASE_MERGED_{index + 1}'
    return (groups, mapping)

def _emit_merged_mark_base(group: _MarkBaseGroup, name: str, partition_counts=None) -> str:
    lines: List[str] = []
    for plan in group.members:
        lines.append(_live_header(replace(plan, stack_partition_counts=partition_counts.get(plan.bases, {}) if partition_counts is not None else plan.stack_partition_counts)))
        lines.append(f'# source_lookup={plan.lookup} | merged_lookup={name}')
        if plan.hashed:
            lines.append(lookup_hash_comment(plan.anchor_name, plan.sig))
        hosts = ' '.join((h.glyph_name for h in plan.group.hosts))
        lines.append(f'{plan.bases} = [{hosts}];')
    lines.append(f'lookup {name} useExtension {{')
    for glyph, pos_str in sorted(group.coords.items()):
        lines.append(f'    pos base {glyph} <anchor {pos_str}> mark {group.mark_class};')
    lines.append(f'}} {name};')
    return '\n'.join(lines)

def emit_defect_block(plan: BlockPlan, *, anchor_positions: Optional[Dict[Tuple[str, str], str]]=None) -> str:
    feature = target_feature_for_plan(plan)
    lookup_lines = _lookup_body_lines(plan, anchor_positions=anchor_positions)
    feature_lines = _feature_mark_lines(plan)
    commented: List[str] = _defect_header(plan)
    for line in lookup_lines:
        commented.append(f'# {line}')
    commented.append(f'# feature {feature} {{')
    for line in feature_lines:
        commented.append(f'# {line}')
    commented.append(f'# }} {feature};')
    commented.append('# --- end DEFECT ---')
    commented.append('')
    return '\n'.join(commented)

def resolve_slice_branch(ufo_path: Path, anchor: GlyphAnchor, walker: Any):
    """Resolve one host's anchor to its single writer chain, as production does."""
    from ..gsub.compact_anchor_resolver import resolve_compact_anchor
    resolved = resolve_compact_anchor(anchor.anchor_name, anchor.glyph_name, walker, enforce_r7=True, check_outside_context=True, glyph_set=_drawn_glyph_set(ufo_path))
    if resolved.resolution_error or not resolved.alternatives:
        raise ValueError(f"{anchor.anchor_name}: {resolved.resolution_error or 'no resolved contexts'}")
    group = AnchorGroup(anchor.anchor_name, [anchor])
    variants = _coalesce_writer_variants(((group, branch) for branch in resolved.alternatives))
    if len(variants) != 1:
        raise ValueError(f'{anchor.anchor_name}: expected one chain, got {len(variants)}')
    return variants[0][1]

def emit_contextual_slice(host_glyph: str, anchor: GlyphAnchor, decoded: DecodeResult, *, label: str='', enumerate_stacks: bool=True, glyph_names: Optional[Set[str]]=None, stack_mark_sets: Optional[Dict[str, Set[str]]]=None, class_lookup: Optional[Dict[str, Set[str]]]=None, resolved_branch=None) -> str:
    """Single-host emit (POC slices). Uses grouped shape with one host.

    ``resolved_branch`` comes from ``resolve_slice_branch``; omit it to emit
    the lexical spelling unresolved.

    ``stack_mark_sets``/``class_lookup`` are optional so existing callers
    stay byte-compatible; omitting them makes backtrack-side enumeration a
    safe no-op (see ``_enumerable_stack_positions_back``'s
    no-data guard) rather than a wrong guess. A caller that wants the POC to
    actually exercise backtrack enumeration should pass the results of
    ``_build_mark_class_lookup(ufo)`` through (as ``emit_cmark_poc.py``'s
    ``build_poc_fea`` now does)."""
    group = AnchorGroup(anchor_name=anchor.anchor_name, hosts=[anchor])
    plan, err = _make_plan(anchor.anchor_name, group, decoded, glyph_names=glyph_names, resolved_branch=resolved_branch, class_lookup=class_lookup)
    if err:
        raise ValueError(f'{anchor.anchor_name}: {err}')
    _finalize_stacks(plan, enumerate_stacks=enumerate_stacks, stack_mark_sets=stack_mark_sets, class_lookup=class_lookup)
    header = ''
    if label:
        header = f'# --- {label}: {anchor.anchor_name} on {host_glyph} ---\n'
    lookup_lines = _lookup_body_lines(plan)
    feature = target_feature_for_plan(plan)
    block = [_live_header(plan), ''] + lookup_lines + ['', f'feature {feature} {{']
    if plan.use_mark_filter and plan.mark_filter:
        block.append(f'    lookupflag UseMarkFilteringSet {plan.mark_filter};')
    block.extend(_chain_pos_lines_for(plan, host_glyph))
    block.append(f'}} {feature};')
    block.append('')
    return header + '\n'.join(block)

@dataclass(frozen=True)
class _MarkDirections:
    """``discover_marks(ufo)``'s result, computed once and shared between
    ``_filtering_header`` and ``_build_mark_class_lookup`` (both independently
    called it against the same UFO from ``build_mark_pre_fea``)."""
    above: Tuple[str, ...]
    below: Tuple[str, ...]

def _filtering_header(ufo: UFOReader, shipping_glyphs: Set[str], mark_dirs: Optional['_MarkDirections']=None, *, include_tashkil: bool=True) -> str:
    """Emit the ``@MarksBelow`` / ``@MarksAbove`` aggregate filtering classes.

    Emits ``@TashkilBelow`` and ``@TashkilAbove`` only when ``include_tashkil``
    is true (at least one emitted rule references a narrowed tashkil class).
    Header comments for ``@MarksBelow`` and ``@MarksAbove`` stay script-neutral.
    """
    if mark_dirs is None:
        above, below = discover_marks(ufo)
    else:
        above, below = (mark_dirs.above, mark_dirs.below)
    above = [g for g in above if g in shipping_glyphs]
    below = [g for g in below if g in shipping_glyphs]
    lines = ['# --- mark filtering classes ---', '']
    lines.append('# Direction aggregates rolled up from below- and above-attaching mark families.')
    lines.append('# Explicit mark slots may widen the filter to an aggregate.')
    lines.append("# Otherwise the filter stays at the positioned mark's @MC_<family>.")
    lines.append('# Center-attaching mark families stay in their own zone (@MC_<family>, never widened).')
    lines.append(f"@MarksBelow = [ {' '.join(below)} ];")
    lines.append(f"@MarksAbove = [ {' '.join(above)} ];")
    lines.append('')
    if include_tashkil:
        components = ufo.read_all_components()
        tashkil_above, tashkil_below = tashkil_subsets(above, below, components)
        lines.append('# Vocalic (tashkil) subsets narrow an input or chain slot, never a filter.')
        lines.append('# NOT usable as a UseMarkFilteringSet: they omit ijam marks in @MC_<family>,')
        lines.append("# which could hide those marks from the rule's own input coverage.")
        lines.append('# Derived: aggregate minus ijam planes minus the ar(Hamza|Madda) component')
        lines.append('# closure. Regenerate rather than hand-edit.')
        lines.append(f"@TashkilBelow = [ {' '.join(tashkil_below)} ];")
        lines.append(f"@TashkilAbove = [ {' '.join(tashkil_above)} ];")
        lines.append('')
    return '\n'.join(lines)

def _build_mark_class_lookup(ufo: UFOReader, mark_dirs: Optional['_MarkDirections']=None) -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]], Dict[str, Set[str]]]:
    """Discover this UFO's mark-glyph class data once: ``(stack_mark_sets,
    family_marks, aggregate_marks)``.

    ``stack_mark_sets`` is ``{"above": ..., "below": ...}`` (MARK_FEATURE_WRITER_SPEC.md §7.2.1
    direction), ``family_marks`` is ``@MC_<family>`` -> member glyphs (from
    each glyph's own ``_<family>`` anchor), and ``aggregate_marks`` is
    direction aggregates and derived tashkil subsets -> member glyphs. A caller that needs a
    single membership table for resolving bare ``@ClassName`` chain tokens
    (e.g. ``_is_mark_only_token``) merges the latter two:
    ``{**aggregate_marks, **family_marks}``.

    Extracted from ``build_mark_pre_fea``'s setup so both it and the POC path
    (``emit_contextual_slice`` via ``emit_cmark_poc.py``) compute this from
    the same UFO the same way — a caller with no UFO handle (or one that
    doesn't call this) simply gets no mark-class data, which the backtrack
    stack-enumeration functions treat as a safe no-op rather than a wrong
    guess (see ``_enumerable_stack_positions_back``)."""
    if mark_dirs is None:
        above_marks, below_marks = discover_marks(ufo)
    else:
        above_marks, below_marks = (mark_dirs.above, mark_dirs.below)
    stack_mark_sets: Dict[str, Set[str]] = {'above': set(above_marks), 'below': set(below_marks)}
    family_marks: Dict[str, Set[str]] = {}
    for row in ufo.read_all_anchors():
        if row.anchor_name.startswith('_'):
            stem = anchor_stem(row.anchor_name).lstrip('_')
            family_marks.setdefault(f'@MC_{stem}', set()).add(row.glyph_name)
    aggregate_marks: Dict[str, Set[str]] = {'@MarksAbove': set(above_marks), '@MarksBelow': set(below_marks)}
    tashkil_above, tashkil_below = tashkil_subsets(above_marks, below_marks, ufo.read_all_components())
    aggregate_marks['@TashkilAbove'] = set(tashkil_above)
    aggregate_marks['@TashkilBelow'] = set(tashkil_below)
    return (stack_mark_sets, family_marks, aggregate_marks)

def build_mark_pre_fea(ufo_path: Path, *, decoder: Optional[AnchorContextDecoder]=None, goadb_path: Optional[Path]=None, repo_root: Optional[Path]=None, enumerate_stacks: bool=True, otf_path: Optional[Path]=None, consolidate_mark_helpers: bool=True, fea_path: Optional[Path]=None, adapter: object=None, base_substitutions=(), oracle_factory=None) -> Tuple[str, str, EmitStats]:
    """Emit the Track C contextual mark feature as **two** files:

    * ``cmark-pre.fea`` (returned first) — mark-filtering classes header + all
      top-level ``lookup MARK_BASE_*`` contextual anchor tables (plus any
      commented defect blocks). Meant for a **top-level** ``include`` in the
      UFO's ``features.fea``, *before* ``feature mark { }``.
    * ``cmark.fea`` (returned second) — the ``lookup MARK_CHAIN_N { pos … }``
      chain lookups. Meant for inclusion **inside** ``feature mark { }`` and
      **after** the flat ``mark.fea`` include, so the chain lookups are
      assigned LookupList indices *after* the flat defaults and therefore
      execute later — overriding the default mark positions when the chain
      matches. Mirrors the Adobe convention used by MyriadArabic
      (``pre.mark`` + ``post.mark``), MyriadBengali/AdobeBengali/etc.
      (``cmark-pre.fea`` + ``abvmcxt.fea``).

    Compatible helpers share a lookup by default. Set
    ``consolidate_mark_helpers=False`` to generate the separate-helper baseline.

    ``otf_path`` is the ANCHOR_AUDIT_CLEANUP_PLAN.md §4.3 candidate oracle's binary, defaulting to
    ``target/OTF/``'s build. It is consulted only when it is newer than every
    ``.fea`` it was built from, which during a build it never is — this function has
    just rewritten ``cmark-pre.fea``. That is the intended behaviour: the trigger
    disposition is advisory, and no answer is the honest one when the only shaper
    available would be shaping yesterday's rules.
    """
    ctx = setup_emit(ufo_path, decoder=decoder, goadb_path=goadb_path, repo_root=repo_root, otf_path=otf_path, fea_path=fea_path, adapter=adapter, base_substitutions=base_substitutions, oracle_factory=oracle_factory)
    plans, skipped_records = plan_all_anchors(ctx, enumerate_stacks=enumerate_stacks)
    _assess_triggers(ctx, plans)
    _accumulate_stats(ctx, plans)
    pre_text, ctx_text = _render_pre_and_ctx(ctx, plans, skipped_records, consolidate_mark_helpers=consolidate_mark_helpers)
    return (pre_text, ctx_text, ctx.stats)

@dataclass
class _EmitContext:
    """Per-run state threaded through ``build_mark_pre_fea``'s four stages."""
    ufo_path: Path
    ufo: UFOReader
    goadb_path: Path
    shipping_glyphs: Set[str]
    shadows: Dict[str, Tuple[str, str]]
    fea_classes: Set[str]
    decoder: AnchorContextDecoder
    groups: Dict[str, AnchorGroup]
    mark_dirs: _MarkDirections
    stack_mark_sets: Dict[str, Set[str]]
    family_marks: Dict[str, Set[str]]
    aggregate_marks: Dict[str, Set[str]]
    stack_capacity_cache: Dict[Tuple[Tuple[str, ...], int, str], int]
    stats: EmitStats
    oracle: TriggerOracle
    cap_model: MarkStackCap
    filter_definitions: Dict[str, Set[str]] = field(default_factory=dict)
    source_ufo_path: Optional[Path] = None
    anchor_positions: Dict[Tuple[str, str], str] = field(default_factory=dict)

def _resolve_fea_path(ufo_path: Path, source_ufo_path: Path, goadb_path: Optional[Path], fea_path: Optional[Path]) -> Path:
    if fea_path is not None:
        return fea_path
    if ufo_path.is_dir():
        return ufo_path / 'features.fea'
    candidates = [ufo_path.parent / 'featuresVF.fea', ufo_path.parent.parent / 'featuresVF.fea']
    if goadb_path is not None:
        candidates.append(goadb_path.parent / 'featuresVF.fea')
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return source_ufo_path / 'features.fea'

def _extract_adapter_anchor_positions(adapter: object) -> Dict[Tuple[str, str], str]:
    if adapter is None:
        return {}
    positions: Dict[Tuple[str, str], str] = {}
    for glyph_name, glyph in adapter.anchor_glyphs().items():
        for anchor in glyph.anchors:
            if '.' in anchor.name and (not anchor.name.startswith('_')):
                positions[glyph_name, anchor.name] = adapter.anchor_position_string(anchor.position)
    return positions

def _source_cap_substitutions(fea_path, shipping_glyphs, family_marks):
    """Compile source GSUB with fresh mark classes and without generated GPOS includes."""
    source = compile_source_features(fea_path, shipping_glyphs, family_marks)
    return substitution_facts(source['GSUB'].table.LookupList.Lookup) if 'GSUB' in source else ([], [])

def setup_emit(ufo_path: Path, *, decoder: Optional[AnchorContextDecoder], goadb_path: Optional[Path], repo_root: Optional[Path], otf_path: Optional[Path]=None, fea_path: Optional[Path]=None, adapter: object=None, base_substitutions=(), oracle_factory=None) -> _EmitContext:
    if ufo_path.is_file():
        if adapter is None:
            from fontTools.designspaceLib import DesignSpaceDocument
            from markFeatureWriter import DesignspaceMarkAdapter
            adapter = DesignspaceMarkAdapter(DesignSpaceDocument.fromfile(ufo_path))
        ds_doc = getattr(adapter, 'dsDoc', None)
        if ds_doc is None:
            from fontTools.designspaceLib import DesignSpaceDocument
            ds_doc = DesignSpaceDocument.fromfile(ufo_path)
        default_source = ds_doc.findDefault()
        if default_source is None or not default_source.path:
            raise ValueError(f'Designspace {ufo_path} has no default master')
        source_ufo_path = Path(default_source.path)
        anchor_positions = _extract_adapter_anchor_positions(adapter)
    else:
        source_ufo_path = ufo_path
        anchor_positions = _extract_adapter_anchor_positions(adapter)
    ufo = UFOReader(str(source_ufo_path))
    if goadb_path is None:
        goadb_path = find_goadb_path(ufo_path, repo_root=repo_root)
    resolved_fea = _resolve_fea_path(ufo_path, source_ufo_path, goadb_path, fea_path)
    shipping_glyphs = load_active_goadb_production_names(goadb_path)
    shadows = parse_goadb_shadow_map(goadb_path)
    fea_classes: Set[str] = {f'@{name}' for name in parse_fea(resolved_fea).classes} if resolved_fea.exists() else set()
    above, below = discover_marks(ufo)
    mark_dirs = _MarkDirections(tuple(above), tuple(below))
    stack_mark_sets, family_marks, aggregate_marks = _build_mark_class_lookup(ufo, mark_dirs)
    stack_capacity_cache: Dict[Tuple[Tuple[str, ...], int, str], int] = {}
    if decoder is None:
        walker = GsubResolutionWalker.from_fea_path(resolved_fea, has_exit_anchor=make_exit_anchor_checker_from_ufo(source_ufo_path), is_glyph_in_font=lambda g: g in shipping_glyphs, shaping_profile=cold_start_profile(discover_from_fea_path(resolved_fea)))
        decoder = AnchorContextDecoder(walker, glyph_names=set(ufo.get_glyph_names()))
    walker_fea = getattr(getattr(getattr(decoder, 'walker', None), 'index', None), 'fea', None)
    if walker_fea is not None:
        fea_classes.update((f'@{name}' for name in walker_fea.classes))
    from ..io.goadb_parser import build_production_to_unicode
    encoded = ufo.get_encoded_glyph_names()
    encoded.update(build_production_to_unicode(goadb_path))
    substitutions, ligatures = _source_cap_substitutions(resolved_fea, shipping_glyphs, family_marks)
    substitutions.extend(((before, (after,)) for before, after in base_substitutions))
    cap_model = MarkStackCap(set().union(*family_marks.values()) & shipping_glyphs, encoded, substitutions, ligatures)
    groups = collect_anchor_groups(ufo)
    if anchor_positions:
        default_pairs = {(host.glyph_name, host.anchor_name) for group in groups.values() for host in group.hosts}
        non_default_only = sorted(((glyph_name, anchor_name) for glyph_name, anchor_name in anchor_positions if _is_contextual_anchor_name(anchor_name) and (glyph_name, anchor_name) not in default_pairs))
        if non_default_only:
            sample = ', '.join((f'{g}:{a}' for g, a in non_default_only[:5]))
            raise ValueError(f'Contextual anchor(s) missing from default master: {sample}')
    oracle = (oracle_factory or TriggerOracle.build)(otf_path=otf_path, fea_path=resolved_fea, goadb_path=goadb_path, walker=getattr(decoder, 'walker', None), glyph_names=frozenset(ufo.get_glyph_names()), shipping_glyphs=frozenset(shipping_glyphs), mark_glyphs=frozenset(mark_dirs.above) | frozenset(mark_dirs.below))
    stats = EmitStats(anchor_names=len(groups), host_instances=sum((len(g.hosts) for g in groups.values())), trigger_oracle_unavailable=oracle.status.reason, features_fea_sha256_prefix=oracle.status.features_fea_sha256_prefix)
    return _EmitContext(ufo_path=ufo_path, ufo=ufo, goadb_path=goadb_path, shipping_glyphs=shipping_glyphs, shadows=shadows, fea_classes=fea_classes, decoder=decoder, groups=groups, mark_dirs=mark_dirs, stack_mark_sets=stack_mark_sets, family_marks=family_marks, aggregate_marks=aggregate_marks, stack_capacity_cache=stack_capacity_cache, stats=stats, oracle=oracle, cap_model=cap_model, source_ufo_path=source_ufo_path, anchor_positions=anchor_positions)

def _coalesce_writer_variants(variants, *, anchor_positions=None):
    from dataclasses import replace
    variants = list(variants)
    merged = True
    while merged:
        merged = False
        for i, (group, branch) in enumerate(variants):
            owners = [(host.glyph_name, _host_anchor_pos(host, anchor_positions)) for host in group.hosts]
            for j in range(i + 1, len(variants)):
                other_group, other = variants[j]
                if owners != [(host.glyph_name, _host_anchor_pos(host, anchor_positions)) for host in other_group.hosts]:
                    continue
                if len(branch.writer_slots) != len(other.writer_slots):
                    continue
                differences = []
                compatible = True
                for index, (left, right) in enumerate(zip(branch.writer_slots, other.writer_slots)):
                    if (left.kind, left.side, left.named_class, left.mark_filter, left.intrinsic_riders) != (right.kind, right.side, right.named_class, right.mark_filter, right.intrinsic_riders):
                        compatible = False
                        break
                    if left.glyphs != right.glyphs:
                        if left.kind != 'letter':
                            compatible = False
                            break
                        differences.append(index)
                if not compatible or len(differences) != 1:
                    continue
                index = differences[0]
                slots = list(branch.writer_slots)
                slots[index] = replace(slots[index], glyphs=tuple(dict.fromkeys(slots[index].glyphs + other.writer_slots[index].glyphs)))
                variants[i] = (group, replace(branch, writer_slots=tuple(slots)))
                variants.pop(j)
                merged = True
                break
            if merged:
                break
    return variants

def _drawn_glyph_set(ufo_path: Path):
    """Return the UFO's default-layer glyph set, or None if it cannot be read."""
    from fontTools.ufoLib import UFOLibError, UFOReader as _GlyphSetReader
    try:
        return _GlyphSetReader(str(ufo_path), validate=False).getGlyphSet()
    except (OSError, UFOLibError):
        return None

def _mark_class_lookup(ctx) -> Dict[str, Set[str]]:
    walker_index = getattr(getattr(ctx.decoder, 'walker', None), 'index', None)
    parsed_classes = getattr(getattr(walker_index, 'fea', None), 'classes_expanded', {})
    classes = {**{f'@{name}': set(members) for name, members in parsed_classes.items()}, **ctx.aggregate_marks, **ctx.family_marks, **ctx.filter_definitions}
    return {name: set(members) & ctx.shipping_glyphs for name, members in classes.items()}

def plan_all_anchors(ctx: _EmitContext, *, enumerate_stacks: bool) -> Tuple[List[BlockPlan], List[Tuple[str, str]]]:
    from ..gsub.compact_anchor_resolver import resolve_compact_anchor
    plans: List[BlockPlan] = []
    skipped_records: List[Tuple[str, str]] = []
    glyph_set = _drawn_glyph_set(getattr(ctx, 'source_ufo_path', None) or ctx.ufo_path)
    class_lookup = None
    for anchor_name in sorted(ctx.groups.keys()):
        group = ctx.groups[anchor_name]
        parsed = parse_anchor_body(anchor_name, glyph_names=ctx.decoder.glyph_names)
        variants = {}
        failures: Dict[str, List[str]] = {}
        for host in group.hosts:
            resolved = resolve_compact_anchor(anchor_name, host.glyph_name, ctx.decoder.walker, enforce_r7=True, check_outside_context=True, glyph_set=glyph_set)
            if resolved.resolution_error or not resolved.alternatives:
                reason = resolved.resolution_error or 'unresolved'
                failures.setdefault(reason, []).append(host.glyph_name)
                continue
            for branch in resolved.alternatives:
                if class_lookup is None:
                    class_lookup = _mark_class_lookup(ctx)
                back, ahead = _resolved_chain_segments(branch, parsed, class_lookup=class_lookup)
                key = (tuple(back), tuple(ahead))
                if key not in variants:
                    variants[key] = (AnchorGroup(anchor_name), branch)
                if host not in variants[key][0].hosts:
                    variants[key][0].hosts.append(host)
        for reason, hosts in failures.items():
            skipped_records.append((anchor_name, f"{reason} (hosts: {', '.join(sorted(set(hosts)))})"))
        variants = _coalesce_writer_variants(variants.values(), anchor_positions=getattr(ctx, 'anchor_positions', None))
        planned = False
        for index, (resolved_group, branch) in enumerate(variants):
            plan = plan_block(resolved_group, ctx.decoder, ctx.shipping_glyphs, fea_classes=ctx.fea_classes, shadows=ctx.shadows, enumerate_stacks=enumerate_stacks, stack_mark_sets=ctx.stack_mark_sets, stack_capacity_cache=ctx.stack_capacity_cache, family_marks=ctx.family_marks, aggregate_marks=ctx.aggregate_marks, skipped=skipped_records, cap_model=ctx.cap_model, _resolved_branch=branch, class_lookup=class_lookup)
            if plan is None:
                continue
            planned = True
            if len(variants) > 1:
                plan.lookup += f'_R{index + 1}'
                plan.bases += f'_R{index + 1}'
            plans.append(plan)
        if not planned:
            ctx.stats.skipped_unparsed += 1
    skipped_records[:] = list(dict.fromkeys(skipped_records))
    if not plans:
        return (plans, skipped_records)
    _collapse_near_siblings_after_shadow_redirect(plans)
    _defect_ambiguous_shadow_merge_triggers(plans)
    _defect_shaping_inequivalent_shadow_merge(plans, walker=getattr(ctx.decoder, 'walker', None))
    plans.sort(key=_lookup_order_key)
    _order_by_specificity_within_filter_runs(plans)
    plans = _prepare_mark_filter_runs(plans, cap_model=ctx.cap_model, class_lookup=class_lookup, filter_definitions=ctx.filter_definitions)
    _defect_live_chain_trigger_collisions(plans, class_lookup={**class_lookup, **ctx.filter_definitions})
    return (plans, skipped_records)

def _assess_triggers(ctx: _EmitContext, plans: List[BlockPlan]) -> None:
    """ANCHOR_AUDIT_CLEANUP_PLAN.md §4.2's advisory disposition, per host, from the ANCHOR_AUDIT_CLEANUP_PLAN.md §4.3 candidate oracle.

    Nothing here can change what is emitted. The plans are already built and their
    ``is_clean`` already decided; this pass only annotates them, because
    ``MARK_FEATURE_WRITER_SPEC.md`` §7.6.5 (walker-driven decomposition emit) settled
    that a shaping result is a report and never a rewrite.

    A non-contextual body is skipped rather than refused: it has no trigger to reach,
    which is a property of the anchor and not a gap in the seed builder.
    """
    if not ctx.oracle.status.available:
        return
    counted_hosts: Set[Tuple[str, str]] = set()
    for plan in plans:
        if not plan.decoded.is_contextual:
            continue
        for host in plan.group.hosts:
            verdict = ctx.oracle.verdict(plan.anchor_name, host.glyph_name)
            if verdict.disposition or verdict.body_slot_mismatches or verdict.regen_refusal:
                plan.trigger.append((host.glyph_name, verdict))
            identity = (plan.anchor_name, host.glyph_name)
            if not verdict.disposition and verdict.shaped_hosts and (identity not in counted_hosts):
                counted_hosts.add(identity)
                if verdict.regen_refusal:
                    ctx.stats.body_slots_not_compared += 1
                else:
                    ctx.stats.body_slots_compared += 1

def _accumulate_stats(ctx: _EmitContext, plans: List[BlockPlan]) -> None:
    stats = ctx.stats
    by_anchor: Dict[str, List[BlockPlan]] = {}
    for plan in plans:
        by_anchor.setdefault(plan.anchor_name, []).append(plan)
    for anchor_plans in by_anchor.values():
        verdicts: Dict[str, Any] = {}
        for plan in anchor_plans:
            for host, verdict in plan.trigger:
                verdicts.setdefault(host, verdict)
        for verdict in verdicts.values():
            if verdict.disposition == DISPOSITION_UNREACHABLE_PROVEN:
                stats.trigger_reasons[verdict.reason_code] += 1
        dispositions = {v.disposition for v in verdicts.values()}
        if DISPOSITION_UNREACHABLE_PROVEN in dispositions:
            stats.unreachable_proven += 1
        elif DISPOSITION_SEED_UNRESOLVED in dispositions:
            stats.seed_unresolved += 1
        active = [plan for plan in anchor_plans if not plan.suppressed_reason]
        if not active:
            stats.suppressed += 1
            continue
        if any((not plan.is_clean for plan in active)):
            stats.defect += 1
        else:
            stats.live += 1
        for plan in active:
            if not plan.is_clean:
                continue
            stats.chain_pos_rules += len(plan.stack_variants or [plan.ahead]) * len(plan.back_stack_variants or [plan.back])
            if plan.stack_flag:
                stats.stackable_flagged += 1

def _trigger_report(ctx: _EmitContext, plans: List[BlockPlan]) -> str:
    """ANCHOR_AUDIT_CLEANUP_PLAN.md §4.2's report: **grouped by reason code**, never one row at a time.

    Advisory throughout — every anchor named here is still emitted exactly as
    planned. Negative results cover only the tested domain.
    ``seed_unresolved`` keeps its own name because it is a to-do list against the
    seed builder rather than a finding against the font.
    """
    status = ctx.oracle.status
    lines = ['# --- MARK_WRITER: TRIGGER DISPOSITIONS (advisory) ---', f"# features.fea: {status.features_fea_sha256_prefix or 'unread'}"]
    if not status.available:
        lines.append(f'# oracle not consulted: {status.reason}')
        lines.append('# --- end TRIGGER DISPOSITIONS ---')
        return '\n'.join(lines)
    by_code: Dict[Tuple[str, str], List[str]] = {}
    slot_rows: List[str] = []
    refusal_rows: List[str] = []
    seen = set()
    for plan in plans:
        for host, verdict in plan.trigger:
            identity = (plan.anchor_name, host)
            if identity in seen:
                continue
            seen.add(identity)
            if verdict.regen_refusal and (not verdict.disposition):
                refusal_rows.append(f'{plan.anchor_name} on {host}: {verdict.regen_refusal}')
            if verdict.body_slot_mismatches:
                moved = ', '.join((f'{claimed} shaped {shaped}' for claimed, shaped in verdict.body_slot_mismatches))
                slot_rows.append(f'{plan.anchor_name} on {host}: {moved}')
            if not verdict.disposition:
                continue
            key = (verdict.disposition, verdict.reason_code)
            by_code.setdefault(key, []).append(f'{plan.anchor_name} on {host}: {verdict.detail} [{verdict.domain}]')
    lines.append(f'# oracle: HarfBuzz on {ctx.oracle.otf_path.name} | no host witness in tested domain: {ctx.stats.unreachable_proven} anchor names | seed_unresolved: {ctx.stats.seed_unresolved} anchor names')
    if not by_code:
        lines.append("# every anchor's claimed host is what the shaper produced")
    for disposition, code in sorted(by_code):
        rows = by_code[disposition, code]
        if disposition == DISPOSITION_UNREACHABLE_PROVEN:
            head = f"{DISPOSITION_LABELS[disposition]} | reason={code or 'uncoded — no named reason code'}"
        else:
            head = disposition
        lines.append(f'# {head} | {len(rows)} host instances')
        lines.extend((f'#   {row}' for row in sorted(rows)))
    if slot_rows:
        lines.append(f'# body slot named a form the shaper did not produce (advisory) | {len(slot_rows)} host instances')
        lines.extend((f'#   {row}' for row in sorted(slot_rows)))
    lines.append(f'# body-slot coverage | compared: {ctx.stats.body_slots_compared} host instances | not compared: {ctx.stats.body_slots_not_compared}')
    if refusal_rows:
        lines.append('# not compared — regeneration refused, so no body to compare against:')
        lines.extend((f'#   {row}' for row in sorted(refusal_rows)))
    lines.append('# --- end TRIGGER DISPOSITIONS ---')
    return '\n'.join(lines)

def _render_pre_and_ctx(ctx: _EmitContext, plans: List[BlockPlan], skipped_records: List[Tuple[str, str]], *, consolidate_mark_helpers: bool=True) -> Tuple[str, str]:
    stats = ctx.stats
    stats.mark_base_helpers_before = sum((p.is_clean and (not p.suppressed_reason) for p in plans))
    anchor_positions = getattr(ctx, 'anchor_positions', None)
    groups, mapping = _consolidate_mark_base_helpers(plans, anchor_positions=anchor_positions) if consolidate_mark_helpers else ([], {})
    stats.mark_base_helpers_after = len(groups) if consolidate_mark_helpers else stats.mark_base_helpers_before
    chain_plans = [replace(p, lookup=mapping.get(p.lookup, p.lookup)) for p in plans] if mapping else plans
    non_mark_features = sorted({
        target_feature_for_plan(p)
        for p in chain_plans
        if p.is_clean and not p.suppressed_reason and target_feature_for_plan(p) != 'mark'
    })
    if non_mark_features:
        raise NotImplementedError(
            f"_render_pre_and_ctx only writes single-feature 'mark' output; "
            f"found plans targeting {non_mark_features}. "
            f"Use group_chain_lookups_by_feature for multi-feature emission."
        )
    filter_definitions = dict(ctx.filter_definitions)
    class_lookup = _mark_class_lookup(ctx)
    partition_counts = {}
    chain_lookups = _group_feature_mark_blocks(chain_plans, cap_model=ctx.cap_model, class_lookup=class_lookup, filter_definitions=filter_definitions, partition_counts=partition_counts)
    regen_cmd = regen_command(REGEN_CMD_PREFIX, ctx.ufo_path.name, '-t', '-c', '-m', *([] if consolidate_mark_helpers else ['--no-consolidate-mark-helpers']))
    stats_line = f'# live: {stats.live} | defect: {stats.defect} | skipped unparsed: {stats.skipped_unparsed}'
    goadb_line = f'# GOADB: {ctx.goadb_path.name} ({len(ctx.shipping_glyphs)} active production names)'
    pre_header = fea_header('cmark-pre.fea', ufo_name=ctx.ufo_path.name, regen_cmd=regen_cmd, extra_lines=['Role: top-level `include` (BEFORE `feature mark { }`). Contains the', 'mark-filtering classes and every `lookup MARK_BASE_*` contextual', "anchor table. These lookups are invoked from cmark.fea's chain", 'rules — never fire directly. Companion file: cmark.fea.', f'contextual anchor names: {stats.anchor_names}', f'host instances: {stats.host_instances}', stats_line.lstrip('# '), goadb_line.lstrip('# '), f'mark-base helpers: {stats.mark_base_helpers_before} -> {stats.mark_base_helpers_after}', f'trigger dispositions (advisory): no host witness in tested domain {stats.unreachable_proven}, seed_unresolved {stats.seed_unresolved}' + (f' — {stats.trigger_oracle_unavailable}' if stats.trigger_oracle_unavailable else ''), 'consolidation / v|-only cleanup: tracked separately — not a emit gate']) + '\n'
    lookup_sections: List[str] = []
    for plan in plans:
        if plan.suppressed_reason:
            lookup_sections.append('\n'.join([f'# MARK_WRITER: SUPPRESSED | anchor={plan.anchor_name} | reason={plan.suppressed_reason}', '']))
            continue
        if plan.is_clean and consolidate_mark_helpers:
            continue
        if plan.is_clean:
            lookup_sections.append(emit_lookup_block(replace(plan, stack_partition_counts=partition_counts.get(plan.bases, {})), anchor_positions=anchor_positions).rstrip())
        else:
            lookup_sections.append(emit_defect_block(plan, anchor_positions=anchor_positions).rstrip())
    for group in groups:
        lookup_sections.append(_emit_merged_mark_base(group, mapping[group.members[0].lookup], partition_counts))
    for skipped_name, skipped_reason in skipped_records:
        lookup_sections.append('\n'.join(['# --- MARK_WRITER: SKIPPED_UNPARSED (not compiled) ---', f'# anchor: {skipped_name}', f'# reason: {skipped_reason}', '# --- end SKIPPED ---']))
    include_tashkil = any((re.search('@Tashkil(?:Below|Above)\\b', block) for _name, block in chain_lookups))
    pre_parts = [pre_header, _filtering_header(ctx.ufo, ctx.shipping_glyphs, ctx.mark_dirs, include_tashkil=include_tashkil), _trigger_report(ctx, plans), '\n\n'.join((s for s in lookup_sections if s))]
    pre_text = '\n'.join(pre_parts)
    if filter_definitions:
        pre_text += '\n' + '\n'.join((f"{name} = [ {' '.join(sorted(members))} ];" for name, members in sorted(filter_definitions.items()))) + '\n'
    stats.chain_pos_rules = sum((line.lstrip().startswith('pos ') for _name, block in chain_lookups for line in block.splitlines()))
    ctx_header = fea_header('cmark.fea', ufo_name=ctx.ufo_path.name, regen_cmd=regen_cmd, extra_lines=['Role: `include` INSIDE `feature mark { }`, AFTER the flat `mark.fea`', 'include. Contains only the `lookup MARK_CHAIN_N { pos … lookup … }`', 'chain lookups. Being defined inside feature mark after the flat', 'defaults gives them higher LookupList indices, so HarfBuzz applies', 'them second — overriding the flat mark position when the chain', 'matches. Companion file: cmark-pre.fea.', f'chain lookups: {len(chain_lookups)}', stats_line.lstrip('# ')]) + '\n'
    if chain_lookups:
        ctx_text = '\n'.join([ctx_header, '\n\n'.join((block for _name, block in chain_lookups)), ''])
    else:
        ctx_text = ctx_header
    return (pre_text, ctx_text)

def discover_marks_from_anchors(anchors: Sequence[GlyphAnchor]) -> Tuple[List[str], List[str]]:
    """Return ``(above_marks, below_marks)`` sorted by glyph name.

    A glyph belongs to an aggregate if it carries any mark-anchor (``_`` stem)
    whose :data:`STEM_DIRECTION` is that aggregate; a glyph with stems in both
    directions is a member of both. Stems mapping to ``None`` (centerAR, Latin)
    and stems absent from the map contribute to neither.

    The stem is ``mark_anchor_stem.mark_anchor_family``, shared with the
    RelationsAdjust preview, so every canonical component-index spelling reduces
    alike (``_topAR2``, ``_topAR_2``, ``_belowAR2ND``). The local
    ``rstrip("0123456789")`` this replaced silently missed the ordinal form, so
    such a mark dropped out of both aggregates with no error.
    """
    above: set[str] = set()
    below: set[str] = set()
    for row in anchors:
        if not row.anchor_name.startswith('_'):
            continue
        direction = STEM_DIRECTION.get(mark_anchor_family(row.anchor_name))
        if direction == 'above':
            above.add(row.glyph_name)
        elif direction == 'below':
            below.add(row.glyph_name)
    return (sorted(above), sorted(below))

def discover_marks(ufo: UFOReader) -> Tuple[List[str], List[str]]:
    """Discover mark glyphs from a UFO."""
    return discover_marks_from_anchors(ufo.read_all_anchors())
_IJAM_PLANE_RE = re.compile('^[ABC]\\d')
_IJAM_LEGACY_ALPHA_RE = re.compile('^(?:AW|GR|SA|VA|WA)(?:\\.|$)')
_ORTHOGRAPHIC_SEED_RE = re.compile('^ar(Hamza|Madda)')

def is_tashkil(glyph: str, components: Optional[Dict[str, Sequence[str]]]=None, _seen: Optional[set]=None) -> bool:
    """Is ``glyph`` a **vocalic** (tashkil) mark? — spec §11.3.5 derivation.

    Excludes ijam-plane names, then the ``ar(Hamza|Madda)`` seed family over the
    **component closure**. ``components`` is ``{glyph: [base, ...]}`` from
    :meth:`UFOReader.read_all_components`; omitting it degrades to a name-only
    test, which cannot see that ``arHamzaFatha`` is hamza-derived -- pass it.
    """
    if _IJAM_PLANE_RE.match(glyph) or _IJAM_LEGACY_ALPHA_RE.match(glyph):
        return False
    if _ORTHOGRAPHIC_SEED_RE.match(glyph):
        return False
    if not components:
        return True
    seen = _seen if _seen is not None else set()
    if glyph in seen:
        return True
    seen.add(glyph)
    return all((is_tashkil(base, components, seen) for base in components.get(glyph, ())))

def tashkil_subsets(above: Sequence[str], below: Sequence[str], components: Optional[Dict[str, Sequence[str]]]=None) -> Tuple[List[str], List[str]]:
    """Narrow the direction aggregates to their tashkil subsets.

    Returns ``(tashkil_above, tashkil_below)`` preserving input order. These
    back the ``@TashkilAbove`` / ``@TashkilBelow`` chain-slot classes emitted for
    a narrowed ``^-`` / ``v-`` grammar slot.

    **Derived, never transcribed** (§11.3.5): adding a mark glyph to the font
    must not require editing a class body, so callers recompute rather than
    carry a literal member list.

    Note ``@TashkilBelow`` is legitimately small -- kasra and kasratan are the
    only below-direction harakat; every other vocalic mark attaches above.
    """
    return ([g for g in above if is_tashkil(g, components)], [g for g in below if is_tashkil(g, components)])
