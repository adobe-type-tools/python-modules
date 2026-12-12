"""Shared contextual and elevation-band emission for ``ckern.fea``.

Emits deterministic, timestamp-free FEA in three sections:
1. ``@EKERN_*`` classes projected from ``groups.plist`` through the GOADB
   liveness filter (all bands emitted, including unused bands).
2. ``@CKERN_*`` classes for ``public.kern1.*`` contextual pair-key sides,
   declared locally rather than depending on ``kern.fea`` private names.
3. Contextual lookups with exact mark filters, ranked/independent scans, and
   lossless redundancy reduction.

Semantics:
- The most specific matching pair path owns the gap across buckets, including
  explicit zero rules. Within that owner, each bucket takes one length-first
  winner and distinct buckets add. Unresolved same-rank overlaps fail the build.
- Effective values are computed before precedence. Rounding to 10 is controlled
  by ``--round`` (off by default); RelationsAdjust retains authored values.
- Candidates exceeding ``MAX_CONTEXT_TOKENS`` or ``MAX_CONTEXT_GLYPHS`` after
  liveness filtering are dropped and reported in ``CKernStats``.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/emit_ckern.py
"""
from __future__ import annotations
import hashlib
import itertools
import json
import logging
import math
import plistlib
import re
import shlex
from collections import defaultdict
from io import StringIO
from xml.etree import ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from .ckern_mark_kind import KIND_CLASS_NAMES, derive_mark_kind_classes, mark_filter_members, require_mark_sides
from ..cmark.mark_anchor_stem import mark_anchor_family
from .ckern_model import CONTEXTUAL_KERN_LIB_KEY, CONTEXTUAL_KERN_SCHEMA_VERSION, LibNamespaceError, ckern_lib_payload, is_ckern_schema_version
from ..io.fea_parse import fea_header, regen_command

from ..io.fea_parse import _split_fea_atoms, parse_fea
from .pair_path_overlap import OverlapShape, PairPathSpan, RegionMatchLimitError, VALUE_FIELD_ORDER, _contexts_can_co_occur, aligned_context_signature, classify_pair_path_overlap, region_match_masks, specificity_rank, span_priority_key, uses_length_first_priority, uses_pair_path_priority
logger = logging.getLogger(__name__)
KERN_VALUE_ROUNDING_STEP = 10
KERN_VALUES_ROUND = False

def kern_value_rounding_step() -> int:
    """Return the optional grid step; whole-unit rounding is always required."""
    if not KERN_VALUES_ROUND:
        return 0
    step = KERN_VALUE_ROUNDING_STEP
    if isinstance(step, bool) or not isinstance(step, int) or step < 0:
        raise ValueError('KERN_VALUE_ROUNDING_STEP must be a nonnegative integer')
    return step

def _integer_kern_value(value, *, warn=False) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'Kern value must be a finite number: {value!r}')
    if isinstance(value, float) and (not math.isfinite(value)):
        raise ValueError(f'Kern value must be a finite number: {value!r}')
    result = int(round(value))
    if warn and value != result:
        logger.warning('Decimal kern value %s rounded to %s', value, result)
    return result

def emitted_kern_value(value):
    """Round to whole units or the active grid, retaining explicit zero."""
    step = kern_value_rounding_step()
    if not step:
        return _integer_kern_value(value, warn=True)
    _integer_kern_value(value)
    if isinstance(value, int):
        rounded = (2 * abs(value) + step) // (2 * step) * step
    else:
        rounded = math.floor(abs(value) / step + 0.5) * step
    result = -rounded if value < 0 else rounded
    if isinstance(value, float) and (not value.is_integer()):
        logger.warning('Decimal kern value %s rounded to %s', value, result)
    return result

def emitted_kern_record(value):
    return {axis: emitted_kern_value(value.get(axis, 0)) for axis in ('xPlacement', 'yPlacement', 'xAdvance', 'yAdvance')}

def parse_pair_value_record(val) -> Tuple[Optional[Dict[str, int | float]], Optional[str]]:
    """Normalize scalar, shorthand or dictionary input to four positioning fields."""
    out: Dict[str, int | float] = dict.fromkeys(VALUE_FIELD_ORDER, 0)
    if val is None:
        return (out, None)
    if isinstance(val, bool):
        return (None, 'value must not be bool')
    if isinstance(val, (int, float)):
        if isinstance(val, float) and (not math.isfinite(val)):
            return (None, 'value must be a finite number')
        out['xPlacement'] = out['xAdvance'] = val
        return (out, None)
    if isinstance(val, str):
        s = val.strip()
        try:
            if ',' in s:
                a, b = s.split(',', 1)
                out['xPlacement'] = out['xAdvance'] = int(a.strip())
                out['yPlacement'] = int(b.strip()) if b.strip() else 0
                return (out, None)
            out['xPlacement'] = out['xAdvance'] = int(s)
            return (out, None)
        except ValueError:
            return (None, f'invalid value shorthand: {val!r}')
    if isinstance(val, dict):
        for key in VALUE_FIELD_ORDER:
            if key in val:
                if isinstance(val[key], bool) or not isinstance(val[key], (int, float)) or (isinstance(val[key], float) and (not math.isfinite(val[key]))):
                    return (None, f'value.{key} must be a finite number')
                out[key] = val[key]
        return (out, None)
    return (None, f'value must be a number, str, or dict, got {type(val).__name__}')

def _resolve_bare_pair(kerning: Mapping[Tuple[str, str], int | float], kern1_by_glyph: Mapping[str, str], kern2_by_glyph: Mapping[str, str], glyph1: str, glyph2: str) -> Optional[int | float]:
    g1_group = kern1_by_glyph.get(glyph1)
    g2_group = kern2_by_glyph.get(glyph2)
    for k1, k2 in ((glyph1, glyph2), (glyph1, g2_group), (g1_group, glyph2), (g1_group, g2_group)):
        if k1 is not None and k2 is not None and (k1, k2) in kerning:
            return kerning[(k1, k2)]
    return None
OUTPUT_NAME = 'ckern.fea'
PRELUDE_NAME = 'ckern-pre.fea'
LOOKUP_NAME = 'RTL_ckern'
MARK_LOOKUP_NAME = LOOKUP_NAME + '_marks'
MAX_CHAIN_RULES_PER_LOOKUP = 1000
FIRST_CLASS_PREFIX = 'CKERN_'
KERN1_PREFIX = 'public.kern1.'
KERN2_PREFIX = 'public.kern2.'
EKERN_PREFIX = 'EKERN_'
LIB_KEY = CONTEXTUAL_KERN_LIB_KEY
ValueRecord = Tuple[int, int, int, int] | Tuple[str, str, str, str]

class UnresolvedPairPathOverlapError(ValueError):
    """Two final emitted rules overlap in a shape the deterministic sort cannot
    meaningfully order — it still picks one by fallback, but that pick
    reflects no real specificity.

    Covers both true crossings and a nesting whose rank is tied or points at
    the broader path (``pair_path_overlap.OverlapShape.UNRESOLVED``) — not
    just crossings, hence the name. Raised only for rules that survive every
    other drop (dead-token, liveness/shipping, budget): a candidate that was
    never going to emit cannot be the reason a build fails. A zero-value rule
    does emit and does compete, so it is ordered and checked like any other.
    This is the build-time backstop; RelationsAdjust's authoring-time
    collision UI is the primary defense and should already have refused to
    create this state.
    """
MAX_CONTEXT_TOKENS = 10
MAX_CONTEXT_GLYPHS = 256
REGEN_CMD_PREFIX = 'ckernFeatureWriter'

@dataclass
class CKernStats:
    """What the emission kept and what it dropped."""
    rules: int = 0
    context_filter_kept: Dict[str, str] = field(default_factory=dict)
    context_filter_dropped: List[str] = field(default_factory=list)
    context_filter_padding_avoided: int = 0
    context_filter_source: dict = field(default_factory=dict)
    emission_diagnostics: dict = field(default_factory=dict)
    source_padding: dict = field(default_factory=dict)
    ekern_classes: int = 0
    first_classes: int = 0
    dropped_first: List[str] = field(default_factory=list)
    dropped_second: List[str] = field(default_factory=list)
    dropped_token: List[str] = field(default_factory=list)
    dropped_mark: List[str] = field(default_factory=list)
    over_budget: List[str] = field(default_factory=list)
    mark_visible_rules: Dict[str, int] = field(default_factory=dict)
    value_carriers: Dict[Tuple[str, str, int], Tuple[int, str]] = field(default_factory=dict)
    proof_lookups: Dict[Tuple[str, str, int], str] = field(default_factory=dict)
    yb_buckets: Dict[str, int] = field(default_factory=dict)
    yb_skipped: int = 0
    yb_disagreements: List[str] = field(default_factory=list)
    yb_fallbacks: List[str] = field(default_factory=list)
    alef_swaps: int = 0
    proof_uncovered: List[str] = field(default_factory=list)
    pair_path_chains: int = 0
    pair_path_ranked_pairs: int = 0
    redundant_rules: List[Tuple[str, str, int]] = field(default_factory=list)
    redundancy_proof_limits: List[Tuple[str, str, int]] = field(default_factory=list)
    compaction_merged: int = 0
    compaction_duplicates: int = 0
    compaction_counts: Dict[str, Tuple[int, int]] = field(default_factory=dict)
    generation_seconds: float = 0.0
    rounding_step: int = 0
    max_pair_path_chain_depth: int = 0
    pair_path_proof_limits: List[Tuple[str, str]] = field(default_factory=list)
    rounding_gap_differences: List[dict] = field(default_factory=list)
    rounding_proof_limits: List[Tuple[str, str]] = field(default_factory=list)
    proof_kplu_unavailable: List[str] = field(default_factory=list)

def load_contextual_document(ufo_path: Path) -> Dict[str, object]:
    """``com.adobe.type.cKern`` straight off ``lib.plist``.

    Read from the plist, not through RA's ``FontContextualKernData``: that class
    is part of the RoboFont extension bundle and normalizes/migrates on load,
    which a build input must not do silently. Values are already in
    ``CONTEXTUAL_KERNING_SPEC.md`` §2.5 dict
    form on disk; a shorthand value from a hand edit is rejected by
    ``_value_record`` rather than coerced.
    A stored document declaring any other ``schemaVersion`` is refused under
    ``CONTEXTUAL_KERNING_SPEC.md`` §2.8; this emitter does not migrate it.
    A lib still holding the retired ``com.contextualKerning`` key, alone or
    beside the new one, is refused before the absent-key default.
    """
    lib_path = ufo_path / 'lib.plist'
    if not lib_path.is_file():
        return _empty_contextual_document()
    lib = plistlib.loads(lib_path.read_bytes())
    try:
        doc = ckern_lib_payload(lib)
    except LibNamespaceError as error:
        raise ValueError(f'{lib_path}: {error}') from error
    if doc is None:
        return _empty_contextual_document()
    if not isinstance(doc, dict):
        raise ValueError(f'{lib_path}: {LIB_KEY} must be a dict, got {type(doc).__name__}')
    if 'classes' in doc:
        raise ValueError(f"{lib_path}: {LIB_KEY} contains 'classes' — local supplemental classes are not supported; remove the key by hand before this document can be built.")
    if not is_ckern_schema_version(doc.get('schemaVersion')):
        raise ValueError(f"{lib_path}: {LIB_KEY} declares schemaVersion {doc.get('schemaVersion')!r}; only {CONTEXTUAL_KERN_SCHEMA_VERSION} is supported. The emitter does not migrate stored documents.")
    _require_contextual_kern_doc(doc, 'load_contextual_document')
    return doc

def _empty_contextual_document() -> Dict[str, object]:
    return {'schemaVersion': CONTEXTUAL_KERN_SCHEMA_VERSION, 'candidates': []}

def pair_tree(doc: Dict[str, object]) -> Dict[str, Dict[str, List[dict]]]:
    """The derived pair-path view of a contextual slot document.

    Refuses any other ``schemaVersion``, a missing one included, rather than
    reading the retired schema-2 tree: no reader accepts both stored versions
    (Paul, 2026-09-21). The gate is here, not in the caller, because this
    function and :func:`emit_ckern_fea` are reached directly — a loader-only
    gate left an in-memory schema-2 document emitting real FEA.
    """
    _require_contextual_kern_doc(doc, 'pair_tree')
    candidates = doc.get('candidates')
    if not isinstance(candidates, list):
        raise ValueError("contextual-kern document 'candidates' is not a candidate list")
    tree: Dict[str, Dict[str, List[dict]]] = {}
    for ordinal, candidate in enumerate(candidates):
        if not isinstance(candidate, Mapping):
            raise ValueError(f'contextual-kern candidate {ordinal} is not a mapping')
        slots, kern1, kern2 = _contextual_slot_parts(candidate, ordinal)
        first, second = (str(slots[kern1]), str(slots[kern2]))
        grouped = dict(candidate)
        grouped['beforeContext'] = list(slots[:kern1])
        grouped['interiorContext'] = list(slots[kern1 + 1:kern2])
        grouped['afterContext'] = list(slots[kern2 + 1:])
        tree.setdefault(first, {}).setdefault(second, []).append(grouped)
    return tree

def _require_contextual_kern_doc(doc: object, where: str) -> None:
    """Refuse anything but a current-version contextual mapping.

    One refusal for both slot-document entry points, so a document with no version
    key at all is refused the same way a ``schemaVersion: 2`` one is.
    """
    if not isinstance(doc, Mapping):
        raise ValueError(f'{where}: document is not a mapping')
    if 'compensations' in doc:
        raise ValueError(f'{where}: stored automatic compensations are unsupported; the document must be reviewed without discarding its positioning data')
    version = doc.get('schemaVersion')
    if not is_ckern_schema_version(version):
        raise ValueError(f'{where}: document declares schemaVersion {version!r}; only {LIB_KEY} schemaVersion {CONTEXTUAL_KERN_SCHEMA_VERSION} is supported. Schema 2 is retired, with no migration path (Paul, 2026-09-21).')

def _contextual_slot_parts(candidate: Mapping[str, object], ordinal: int) -> Tuple[List[object], int, int]:
    slots = candidate.get('slots')
    kern1 = candidate.get('kern1Index')
    kern2 = candidate.get('kern2Index')
    if not isinstance(slots, list):
        raise ValueError(f'contextual-kern candidate {ordinal} slots are not a list')
    if not isinstance(kern1, int) or isinstance(kern1, bool) or (not isinstance(kern2, int)) or isinstance(kern2, bool) or (not 0 <= kern1 < kern2 < len(slots)):
        raise ValueError(f'contextual-kern candidate {ordinal} has invalid kern pair indices')
    return (slots, kern1, kern2)

def _contextual_ordinals(doc: Mapping[str, object]) -> Dict[Tuple[str, str, int], int]:
    counts: Dict[Tuple[str, str], int] = {}
    ordinals: Dict[Tuple[str, str, int], int] = {}
    for ordinal, candidate in enumerate(doc.get('candidates') or []):
        if not isinstance(candidate, Mapping):
            raise ValueError(f'contextual-kern candidate {ordinal} is not a mapping')
        slots, kern1, kern2 = _contextual_slot_parts(candidate, ordinal)
        first, second = (str(slots[kern1]), str(slots[kern2]))
        index = counts.get((first, second), 0)
        ordinals[first, second, index] = ordinal
        counts[first, second] = index + 1
    return ordinals

def _value_record(value: object, *, quantize=True) -> Tuple[int, int, int, int]:
    """(xPlacement, yPlacement, xAdvance, yAdvance) in FEA emission order."""
    if not isinstance(value, dict):
        raise ValueError(f'contextual value must be the normalized four-field dict (CONTEXTUAL_KERNING_SPEC.md §2.5), got {type(value).__name__}: {value!r}')
    value, error = parse_pair_value_record({**value, 'xPlacement': value.get('xPlacement', value.get('xAdvance', 0))})
    if error is not None:
        raise ValueError(error)
    if quantize:
        value = emitted_kern_record(value)
    return tuple((value.get(axis, 0) for axis in ('xPlacement', 'yPlacement', 'xAdvance', 'yAdvance')))

def emit_designspace_ckern_fea(adapter, shipping: Set[str], *, location: Mapping[str, float] | None=None, **kwargs) -> Tuple[str, CKernStats]:
    """Emit shared rule structure with each master's positioning values."""
    from .ckern_model import validate_ckern_document
    if not adapter.has_data():
        raise ValueError('The designspace has no usable default source')
    names = adapter.shortNames[1:]
    if len(set(names)) != len(names) or any((not isinstance(name, str) or re.fullmatch('[A-Za-z_][A-Za-z_0-9]*', name) is None for name in names)):
        raise ValueError('Designspace location names must be unique FEA identifiers')
    documents = []
    mark_glyphs = kwargs.get('mark_glyphs', frozenset())
    kind_classes = kwargs.get('mark_kind_classes') or {}
    for font in adapter.fonts:
        path = Path(font.path)
        document = load_contextual_document(path)
        validate_ckern_document(document, is_mark_token=lambda token: token in mark_glyphs or (bool(kind_classes.get(token)) and set(kind_classes[token]) <= mark_glyphs) or (bool(font.groups.get(token)) and set(font.groups[token]) <= mark_glyphs))
        if any((candidate.get('valueInvalid') for candidate in document['candidates'])):
            raise ValueError(f'{path}: contextual rules contain valueInvalid')
        documents.append(document)
    default = documents[0]
    structure = [{key: value for key, value in candidate.items() if key != 'value'} for candidate in default['candidates']]
    tokens = {token for candidate in default['candidates'] for token in candidate['slots']}
    tokens.add(FILTER_CLASS_NAME)
    first_font = adapter.fonts[0]
    for font, document in zip(adapter.fonts[1:], documents[1:]):
        current = [{key: value for key, value in candidate.items() if key != 'value'} for candidate in document['candidates']]
        if current != structure:
            raise ValueError(f'{font.path}: contextual rules or their order differ from {first_font.path}')
        for token in sorted(tokens):
            if set(font.groups.get(token, ())) != set(first_font.groups.get(token, ())):
                raise ValueError(f'{font.path}: contextual group {token!r} differs between masters')
        if set(font.keys()) & shipping != set(first_font.keys()) & shipping:
            raise ValueError(f'{font.path}: shipping glyph inventory differs between masters')
    master_records = [[_value_record(candidate['value']) for candidate in document['candidates']] for document in documents]
    records = {}
    for ordinal in range(len(structure)):
        values = [records[ordinal] for records in master_records]
        records[ordinal] = tuple((adapter.value_string([value[axis] for value in values]) for axis in range(4)))
    if location is not None:
        from fontTools.misc.roundTools import otRound
        from fontTools.varLib.models import VariationModel, normalizeLocation
        axes = {axis.name: tuple((axis.map_forward(value) for value in (axis.minimum, axis.default, axis.maximum))) for axis in adapter.dsDoc.axes}
        if set(location) - set(axes):
            raise ValueError(f'Unknown designspace axes: {sorted(set(location) - set(axes))}')
        model = VariationModel([normalizeLocation(adapter.dsDoc.sources[font.sourceIndex].designLocation, axes) for font in adapter.fonts], axisOrder=list(axes))
        target = normalizeLocation(location, axes)
        default = {**default, 'candidates': [{**candidate, 'value': {field: otRound(model.interpolateFromMasters(target, [master[ordinal][axis] for master in master_records])) for axis, field in enumerate(('xPlacement', 'yPlacement', 'xAdvance', 'yAdvance'))}} for ordinal, candidate in enumerate(default['candidates'])]}
    groups = {name: [glyph for glyph in members if glyph in shipping] for name, members in first_font.groups.items()}
    return emit_ckern_fea(default, groups, shipping, ufo_name=adapter.path().name, authoring_groups=first_font.groups, variable_records=records if location is None else None, **kwargs)

def _class_text(members: Sequence[str], pad: str=' ') -> str:
    """An inline glyph class; one member is written as the bare glyph name."""
    members = list(members)
    return members[0] if len(members) == 1 else f'[{pad}' + ' '.join(members) + f'{pad}]'

def _ekern_classes(groups: Dict[str, Sequence[str]], shipping: Set[str] | None=None) -> Dict[str, List[str]]:
    """Band classes; with ``shipping``, members outside it are dropped, like the kind classes."""
    classes = {name: [glyph for glyph in members if shipping is None or glyph in shipping] for name, members in sorted(groups.items(), key=lambda kv: _nominal_sort_key(kv[0])) if name.startswith(EKERN_PREFIX)}
    return {name: members for name, members in classes.items() if members}
FILTER_CLASS_NAME = 'CKERN_MARKS_ARAB'

def _mark_class_declarations(doc: Dict[str, object], groups: Dict[str, Sequence[str]], shipping: Set[str], mark_glyphs: Set[str], kind_classes: Mapping[str, Set[str]], mark_stems: Mapping[str, Set[str]]) -> List[str]:
    """Declare the admission vocabulary and derived shipping kind classes."""
    visible = set(groups.get(FILTER_CLASS_NAME, ())) & shipping
    named: Set[str] = set()
    for first, seconds in pair_tree(doc).items():
        for second, candidates in seconds.items():
            for candidate in candidates:
                tokens = (first, second, *candidate['beforeContext'], *candidate['interiorContext'], *candidate['afterContext'])
                for token in tokens:
                    if token in mark_glyphs and token in shipping:
                        named.add(token)
                    elif token in kind_classes:
                        members = set(kind_classes[token]) & shipping
                        named.update(members)
                    elif token in groups and (token.startswith(KERN1_PREFIX) or token.startswith(KERN2_PREFIX)):
                        named.update(set(groups[token]) & mark_glyphs & shipping)
    for mark in sorted(named):
        require_mark_sides(mark, mark_stems.get(mark, ()))
    members_by_class = {FILTER_CLASS_NAME: visible, **{name: set(kind_classes[name]) & shipping for name in KIND_CLASS_NAMES}}
    return [f"@{name} = [ {' '.join(sorted(members))} ];" for name, members in members_by_class.items() if members]

def _ufo_mark_kind_inventory(ufo_path: Path, mark_sets: Mapping[str, Set[str]], shipping: Set[str] | None=None) -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]:
    """Use the same Arabic mark inventory and substitution shapes as the audit."""
    arabic = {glyph for name, members in mark_sets.items() if name.endswith(('AR', 'HE')) for glyph in members if shipping is None or glyph in shipping}
    stems: Dict[str, Set[str]] = {name: set() for name in arabic}
    contents_path = ufo_path / 'glyphs' / 'contents.plist'
    if arabic:
        contents = plistlib.loads(contents_path.read_bytes())
        for name in sorted(arabic):
            filename = contents.get(name)
            if not filename:
                continue
            glyph = ET.parse(ufo_path / 'glyphs' / filename).getroot()
            for anchor in glyph.findall('anchor'):
                anchor_name = anchor.get('name', '')
                if anchor_name.startswith('_'):
                    stems[name].add(mark_anchor_family(anchor_name))
    fea_path = ufo_path / 'features.fea'
    shapes = []
    if fea_path.is_file():
        for rule in parse_fea(fea_path, resolve_includes=True).rules:
            count = len(rule.marked_atoms or _split_fea_atoms(rule.raw_left))
            if len(_split_fea_atoms(rule.raw_right)) == 1:
                shapes.extend(((count, [output]) for output in rule.outputs))
            else:
                shapes.append((count, rule.outputs))
    derived = derive_mark_kind_classes(stems, shapes)
    classes = {name: set(derived.classes[name]) for name in KIND_CLASS_NAMES}
    classes['_harakat_roster'] = set(derived.harakat)
    return (classes, stems)

def _first_class_name(group_key: str) -> str:
    return f'{FIRST_CLASS_PREFIX}{group_key[len(KERN1_PREFIX):]}'

def _token_fea(token: str, groups: Dict[str, Sequence[str]], shipping: Set[str], ekern: Dict[str, List[str]]) -> str | None:
    """One context token as FEA, or ``None`` when nothing live is left of it.

    Resolution order is ``CONTEXTUAL_KERNING_SPEC.md`` §2.6's: a literal glyph
    name wins outright over a group of the same name, then ``font.groups`` —
    local supplemental ``classes`` retired 2026-09-03. That *order* is also
    :func:`pair_path_overlap._token_members`' and ``validator._resolve_token``'s,
    so no two of the writer, the overlap backstop below and the validator sort one
    token into different namespaces. The *universe* each resolves it against is
    the caller's and is not shared: this function and
    :func:`_writer_token_universe` read the GOADB-filtered ``shipping``/``groups``
    below, while the authoring path resolves against the whole font
    (``font_ckern_data._context_token_universe``). ``EKERN_*`` groups
    become the class this file declares; a
    ``public.kern1.*``/``public.kern2.*`` group becomes an inline bracket list,
    because nothing else in the tree names it and a one-use class declaration is
    noise for the designer reading the file. A plain ``font.groups`` key is not a
    context token (``CONTEXTUAL_KERNING_SPEC.md`` §2.6), so it resolves nowhere
    here and its rule is dropped and named on the stats line. Every token the
    current store uses is one of the two, so nothing on disk depends on the
    dropped arm.

    The literal test is against ``shipping``, not the full glyph set, so a token
    naming a GOADB-retired glyph *and* a group still resolves as the group. No
    such collision exists — `groups.plist` shares no name with a glyph, guarded
    by ``tests/kern/test_group_keys_are_not_glyph_names.py``, which also pins the
    two resolutions a collision would stand between — and the full set is not
    plumbed here.

    Group *membership* narrows the same way: the bracket list drops members whose
    GOADB line is commented out, which the authoring path keeps. The direction is
    fixed — reasoning over the wider set can refuse an authoring write, and can
    never make this function emit a rule it should not
    (``CONTEXTUAL_KERNING_SPEC.md`` §2.6). Measured 2026-09-20, the cost on the
    committed store is zero: no context token the store uses has a retired member.
    The same asymmetry on *pair-path keys* is not zero — see the drop of a
    non-shipping literal first side below.
    """
    if token in shipping:
        return token
    if token in ekern:
        return f'@{token}'
    members = groups.get(token) if token.startswith(KERN1_PREFIX) or token.startswith(KERN2_PREFIX) else None
    if members is not None:
        live = [g for g in members if g in shipping]
        return _class_text(live, '') if live else None
    return None

def _token_fea_glyphs(token_fea: str, ekern: Dict[str, List[str]]) -> List[str]:
    """Glyphs one emitted context slot matches.

    Read off the emitted text rather than the source token so the answer is the
    one the compiler sees: `_token_fea` has already dropped retired members from
    a bracket list, and a band is only ever the class this file declares.
    """
    if token_fea.startswith('['):
        return token_fea[1:-1].split()
    if token_fea.startswith('@'):
        return list(ekern.get(token_fea[1:], ()))
    return [token_fea]

def _token_width(token_fea: str, ekern: Dict[str, List[str]]) -> int:
    """Glyphs one emitted context slot matches, for the expansion budget."""
    return len(_token_fea_glyphs(token_fea, ekern))

def _marks_in_rule(first_members: frozenset, second_members: frozenset, token_feas: Sequence[str], ekern: Dict[str, List[str]], marks: Set[str]) -> List[str]:
    """Marks a rule names, in any position it matches on.

    A mark-bearing rule needs a selected-mark lookup: ``IgnoreMarks`` hides
    every GDEF mark, including glyphs the rule requires.

    **All three positions are asked about, and the kern1 side is the one an
    author actually produces.** Promoting a mark hosted on kern1 makes the mark
    the rule's kern1 and moves the old kern1 into ``beforeContext``
    (``RA_SPEC.md`` §2.7), so the case Paul promoted has the mark as the pair's
    *first key*, not as a context token — a context-only test would pass it.
    Only a kern2-side promotion leaves a mark in the context. kern2 itself is not
    reachable by any gesture, and is asked about anyway because ``IgnoreMarks``
    makes no distinction between the positions a rule matches on.

    Membership is read off the *emitted* glyphs, not the token spellings: a
    ``font.groups`` key reaches the rule as an inline bracket list
    (:func:`_token_fea`), so a group with a mark member is exactly as
    unmatchable as the bare mark name.

    Returns the marks found, sorted; empty when the rule is clean. This is the
    predicate that routes a rule into its selected-mark lookup only, never
    duplicated in the mark-blind lookup.
    """
    if not marks:
        return []
    members = [first_members, second_members]
    members.extend((_token_fea_glyphs(token_fea, ekern) for token_fea in token_feas))
    return list(mark_filter_members(members, marks.__contains__))

def _authoring_mark_filter(slots: Sequence[object], groups: Dict[str, Sequence[str]], glyphs: Set[str], classes: Dict[str, List[str]], marks: Set[str]) -> Tuple[str, ...]:
    members = []
    for slot in slots:
        token = str(slot)
        fea = _token_fea(token, groups, glyphs, classes)
        if fea is None:
            raise ValueError(f'Authoring context token cannot be resolved: {token}')
        members.append(_token_fea_glyphs(fea, classes))
    return mark_filter_members(members, marks.__contains__)

def _mark_filtering_set(marks_named: Sequence[str], mark_class_members: Dict[str, Set[str]]) -> Tuple[str, ...] | None:
    """Check that all named marks occur in readable markClass data.

    Return the named members for lookup selection. A missing member returns
    ``None`` so that the writer reports and drops the unsupported rule.
    """
    known: Set[str] = set()
    for members in mark_class_members.values():
        known |= set(members)
    wanted = sorted(set(marks_named))
    return tuple(wanted) if set(wanted) <= known else None

def _value_carrier(slots: Sequence[Tuple[str, frozenset]], marks: Set[str], kern1: int) -> int | None:
    """Index of the slot the value record goes on: the nearest non-mark base at or
    before *kern1*, scanning backward, in the complete emitted sequence
    (``beforeContext…``, kern1, kern2, ``afterContext…``). Falls back to the first
    non-mark base anywhere in the sequence when everything up to kern1 is a mark,
    and is ``None`` when the sequence has no base at all.

    A mark cannot carry the value. HarfBuzz discards the advance of a ``GDEF``
    ``GlyphClassDef`` class 3 glyph after GPOS, and a ``markClass`` member is
    class 3 — the same membership that lets ``UseMarkFilteringSet`` name it — so a
    value record on the promoted mark moves the mark and never reaches the gap
    between the two bases. Measured on a compiled font at -40 of an expected -65
    (`tests/kern/test_mark_visible_ctx_lookup_shaped.py`).

    **The scan runs backward because the carrier must be the nearest slot ahead of
    the gap that still has an advance of its own.** The RTL ``<dx 0 dx 0>`` idiom
    moves the gap between the slot carrying it and the next, and a mark is
    transparent to that: its advance is discarded (above) and it attaches by anchor,
    so it translates with whatever carries it rather than holding a seam open. Every
    slot the backward scan steps over is therefore a mark by definition, which is
    what makes "nearest slot with its own advance" and "nearest non-mark base" the
    same index — the scan needs no separate adjacency test.

    The carrier is **not** required to be the last ``beforeContext`` token, which an
    earlier reading of this rule claimed: multi-mark promotion appends the gap's
    other marks after the displaced kern1, so the last entry can be a mark, and the
    shipped one-mark test already carries the value on slot 0 with a mark at slot 1
    and still measures the full -65. A forward scan from slot 0 is a different rule
    and a wrong one — it takes the first base *anywhere*, so with a two-token base
    context it lands two slots early and moves the seam behind the context
    (`tests/kern/test_ctx_kern_two_token_context_shaped.py`).

    A slot counts as a base only when *none* of its emitted glyphs is a mark: a
    bracket list with one mark member would have that member's advance discarded
    for exactly the same reason, which is the same reading of "names a mark"
    :func:`_marks_in_rule` uses to route the rule.

    Membership is passed in rather than read off the slot text because kern1 may
    be ``@CKERN_*``, a class this file declares and no map here expands.
    """
    for index in range(kern1, -1, -1):
        if not slots[index][1] & marks:
            return index
    for index, (_text, members) in enumerate(slots):
        if not members & marks:
            return index
    return None

def _rule_line(slots: Sequence[Tuple[str, frozenset]], pair: Tuple[int, int], carrier: int, value: str, padding: Sequence[int]=(), padding_class: str='', padding_alphabets: Sequence[Sequence[str]] | None=None) -> str:
    """One ``pos`` rule: value on *carrier*, marked run from *carrier* through the
    pair, everything outside it left as backtrack or lookahead.

    The marked run has to be contiguous and has to contain both the pair and the
    carrier, so it spans ``min(carrier, kern1)``–``max(carrier, kern2)``. Pulling
    a ``beforeContext`` token into the run does not change what the rule matches —
    backtrack and marked input are one sequence to the shaper — so this is the
    same match as the value-on-kern1 form with the value where it can be seen.
    """
    kern1, kern2 = pair
    start, end = (min(carrier, kern1), max(carrier, kern2))
    parts: List[str] = []
    padding_index = 0
    for index, (text, _members) in enumerate(slots):
        if index < start or index > end:
            parts.append(text)
        elif index == carrier:
            parts.append(f"{text}' {value}")
        else:
            parts.append(f"{text}'")
        if index < len(padding):
            for _ in range(padding[index]):
                alphabet = padding_class
                if padding_alphabets is not None:
                    alphabet = '[ ' + ' '.join(padding_alphabets[padding_index]) + ' ]'
                parts.append(f"{alphabet}'" if start <= index < end else alphabet)
                padding_index += 1
    return 'pos ' + ' '.join(parts) + ';'

def _padding_policy(slots, bucket, source_padding):
    """Return per-gap limits and shared ``(gaps, remaining)`` allowances."""
    limits = [len(bucket)] * max(0, len(slots) - 1)
    constraints = () if source_padding is None else tuple(source_padding.padding_constraints(slots, bucket))
    for gaps, remaining in constraints:
        for gap in gaps:
            limits[gap] = min(limits[gap], remaining)
    return (tuple(limits), constraints)

def _padding_variants(limits, constraints):
    """Yield the surviving Cartesian tuples in their original order."""
    padding = [0] * len(limits)

    def visit(index):
        if index == len(limits):
            yield tuple(padding)
            return
        upper = limits[index]
        for gaps, remaining in constraints:
            if index in gaps:
                upper = min(upper, remaining - sum((padding[gap] for gap in gaps if gap < index)))
        for count in range(upper + 1):
            padding[index] = count
            yield from visit(index + 1)
    yield from visit(0)

def _padding_candidate_count(slots, bucket, source_padding=None):
    """Count bounded candidates without querying stateful source alphabets."""
    if not bucket:
        return 1
    limits, constraints = _padding_policy(slots, bucket, source_padding)
    total, constrained = (1, set())
    for gaps, remaining in constraints:
        counts = [1] + [0] * remaining
        for gap in gaps:
            counts = [sum((counts[used - count] for count in range(min(limits[gap], used) + 1))) for used in range(remaining + 1)]
        total *= sum(counts)
        constrained.update(gaps)
    for gap, limit in enumerate(limits):
        if gap not in constrained:
            total *= limit + 1
    return total

def _contextual_match_identity(kind, prefix, inputs, suffix, actions):
    """Keep ordered coverage, application positions, and the complete consuming span."""
    return ((kind, len(prefix), len(inputs), len(suffix), tuple(actions)), tuple((frozenset(slot) for slot in (*prefix, *inputs, *suffix))))

def _padding_rule_identity(slots, pair, carrier, value, padding, bucket, alphabets):
    start, end = (min(carrier, pair[0]), max(carrier, pair[1]))
    coverages, first, last, application = ([], 0, 0, 0)
    pad_index = 0
    for index, (_text, members) in enumerate(slots):
        if index == start:
            first = len(coverages)
        if index == carrier:
            application = len(coverages)
        coverages.append(members)
        if index == end:
            last = len(coverages)
        if index < len(padding):
            for _ in range(padding[index]):
                coverages.append(bucket if alphabets is None else alphabets[pad_index])
                pad_index += 1
    actions = [None] * (last - first)
    actions[application - first] = value
    return _contextual_match_identity(None, coverages[:first], coverages[first:last], coverages[last:], actions)

def _padded_rule_lines(slots: Sequence[Tuple[str, frozenset]], pair: Tuple[int, int], carrier: int, value: str, filter_members: Tuple[str, ...] | None, source_padding=None) -> List[str]:
    """Emit-only padding under CONTEXTUAL_KERNING_SPEC.md section 2.10.6."""
    if not filter_members:
        return [_rule_line(slots, pair, carrier, value)]
    padding_class = '[ ' + ' '.join(filter_members) + ' ]'
    lines, seen = ([], set())
    for padding in _padding_variants(*_padding_policy(slots, filter_members, source_padding)):
        alphabets = None
        if source_padding is not None:
            alphabets = source_padding.padding_alphabets(slots, filter_members, padding)
            if alphabets is None:
                continue
        identity = _padding_rule_identity(slots, pair, carrier, value, padding, filter_members, alphabets)
        if identity in seen:
            continue
        seen.add(identity)
        lines.append(_rule_line(slots, pair, carrier, value, padding, padding_class, alphabets))
    return lines

def _over_budget(tokens: Sequence[str], ekern: Dict[str, List[str]]) -> str | None:
    """The budget line a rule breaks, or ``None`` when it fits."""
    if len(tokens) > MAX_CONTEXT_TOKENS:
        return f'{len(tokens)} context tokens > {MAX_CONTEXT_TOKENS}'
    glyphs = sum((_token_width(t, ekern) for t in tokens))
    if glyphs > MAX_CONTEXT_GLYPHS:
        return f'{glyphs} context glyphs > {MAX_CONTEXT_GLYPHS}'
    return None

def _writer_token_universe(groups: Dict[str, Sequence[str]], shipping: Set[str], kind_classes: Mapping[str, Set[str]] | None=None) -> Tuple[Set[str], Dict[str, Set[str]], Dict[str, Set[str]], Dict[str, Set[str]]]:
    """``(glyphs, kern1, kern2, other)`` for :func:`_contexts_can_co_occur`.

    Built from this writer's own GOADB-filtered ``groups``/``shipping`` — the
    same universe :func:`_token_fea` already resolves context tokens against —
    split into the flat kern1/kern2/other membership maps the shared,
    moved-intact classifier takes. ``other`` carries ``@EKERN_*`` bands and any
    plain group alike, matching how the moved-intact function's own docstring
    already describes that bucket.
    """
    kern1: Dict[str, Set[str]] = {}
    kern2: Dict[str, Set[str]] = {}
    other: Dict[str, Set[str]] = {}
    for name, members in groups.items():
        live = {g for g in members if g in shipping}
        if name.startswith(KERN1_PREFIX):
            kern1[name] = live
        elif name.startswith(KERN2_PREFIX):
            kern2[name] = live
        else:
            other[name] = live
    if kind_classes is not None:
        other.update({name: set(kind_classes[name]) & shipping for name in KIND_CLASS_NAMES})
    return (set(shipping), kern1, kern2, other)

def live_pair_path_key(key: str, side_prefix: str, groups: Dict[str, Sequence[str]], shipping: Set[str]) -> List[str] | None:
    """The glyphs a pair-path key contributes to a rule, or ``None`` to drop it.

    :func:`emit_ckern_fea` below is the only caller that emits; this is a
    function so the *authoring* side can ask the same question before it shows
    or writes a candidate, instead of restating the rule
    (``font_ckern_data.pair_paths_the_writer_would_drop``,
    ``RA_TRACKER.md`` LR34). *side_prefix* is the side's own group prefix —
    ``KERN1_PREFIX`` for the first key, ``KERN2_PREFIX`` for the second — since
    a key carrying the other side's prefix is a literal here and resolves as
    one, which is what the two branches below already did.
    """
    if key.startswith(side_prefix):
        live = [g for g in groups.get(key, ()) if g in shipping]
        return live or None
    return [key] if key in shipping else None

def retired_pair_path_side(first: str, second: str, groups: Dict[str, Sequence[str]], shipping: Set[str]) -> str | None:
    """Why this writer would drop a pair path, or ``None`` when both keys ship.

    Both sides, not only the first: the stats line reports
    ``dropped N retired first side(s)`` and ``…second side(s)`` off the same
    rule (:func:`live_pair_path_key`), and a candidate is as unemittable for
    one as for the other.
    """
    for side, key, prefix in (('first', first, KERN1_PREFIX), ('second', second, KERN2_PREFIX)):
        if live_pair_path_key(key, prefix, groups, shipping) is not None:
            continue
        what = 'has no member whose GOADB line is active' if key.startswith(prefix) else 'is not an active GOADB production name'
        return f'{side} side {key!r} {what}'
    return None

def _raise_on_unresolved_overlap(spans: List[PairPathSpan], groups: Dict[str, Sequence[str]], shipping: Set[str], kind_classes: Mapping[str, Set[str]] | None=None, *, length_first: bool | None=None, pair_path_first: bool | None=None) -> None:
    """Reject the build if any two final emitted rules unresolvably overlap.

    Runs over ``spans`` — one per rule that survived every other drop, built
    at the same point ``rules.append(...)`` happens — so this backstop never
    flags a candidate that was never going to emit. Only spans at *different*
    pair paths are ever compared; same-leaf precedence is
    ``CONTEXTUAL_KERNING_SPEC.md`` §2.3's existing
    ordered-candidate rule and is untouched here.
    """
    glyphs, kern1, kern2, other = _writer_token_universe(groups, shipping, kind_classes)
    paths = {}
    first_paths, second_paths = ({}, {})
    for index, span in enumerate(spans):
        key = (span.first_key, span.second_key)
        if key not in paths:
            paths[key] = []
            for glyph in span.first_members:
                first_paths.setdefault(glyph, set()).add(key)
            for glyph in span.second_members:
                second_paths.setdefault(glyph, set()).add(key)
        paths[key].append(index)
    neighbors = {}
    for key, indices in paths.items():
        span = spans[indices[0]]
        first = set().union(*(first_paths[g] for g in span.first_members))
        second = set().union(*(second_paths[g] for g in span.second_members))
        neighbors[key] = sorted((index for other_key in (first & second) - {key} for index in paths[other_key]))
    aligned = uses_length_first_priority(length_first)
    signatures = [span.aligned_context_signature if aligned else span.context_signature for span in spans]
    context_matches = {}
    unresolved: List[str] = []
    for index, a in enumerate(spans):
        for other_index in neighbors[a.first_key, a.second_key]:
            if other_index <= index:
                continue
            b = spans[other_index]
            key = (signatures[index], signatures[other_index])
            if key not in context_matches:
                context_matches[key] = _contexts_can_co_occur(*key, glyphs, kern1, kern2, other)
            overlap = classify_pair_path_overlap(a, b, context_matches[key], length_first=length_first, pair_path_first=pair_path_first)
            if overlap is not None and overlap.shape is OverlapShape.UNRESOLVED:
                unresolved.append(f'{a.pair_path}[{a.candidate_index}] × {b.pair_path}[{b.candidate_index}] at {overlap.witness}')
    if unresolved:
        raise UnresolvedPairPathOverlapError(f'{len(unresolved)} unresolved pair-path overlap(s) — a true crossing, a tied-rank nesting, or a nesting whose rank points at the broader path, so the fallback order picks one arbitrarily rather than by real specificity (CONTEXTUAL_KERNING_SPEC.md §2.5): ' + '; '.join(unresolved))

def _selected_mark_names(members: Tuple[str, ...]) -> Tuple[str, str]:
    payload = json.dumps(members, separators=(',', ':'), ensure_ascii=True)
    digest = hashlib.sha256(payload.encode('ascii')).hexdigest()[:16]
    return (f'{FILTER_CLASS_NAME}_{digest}', f'{MARK_LOOKUP_NAME}_{digest}')

def _value_helper_name(root: str, record: ValueRecord) -> str:
    payload = json.dumps((root, record), separators=(',', ':'), ensure_ascii=True)
    digest = hashlib.sha256(payload.encode('ascii')).hexdigest()[:16]
    return f'CKERN_VALUE_{digest}'

@dataclass(frozen=True)
class _PairPathRule:
    span: PairPathSpan
    slots: Tuple[Tuple[str, frozenset], ...]
    pair: Tuple[int, int]
    carrier: int
    action: str
    bucket: Tuple[str, ...] | None
    priority: Tuple[object, ...]
    record: ValueRecord
    authored_record: ValueRecord
    source_padding: object = field(default=None, compare=False, repr=False)

    def lines(self, first=None, second=None, action=None, *, consume_pair=True):
        slots = list(self.slots)
        for index, members in zip(self.pair, (first, second)):
            if members is not None:
                slots[index] = (_class_text(sorted(members)), frozenset(members))
        return _padded_rule_lines(slots, self.pair if consume_pair else (self.pair[0], self.pair[0]), self.carrier, self.action if action is None else action, self.bucket, self.source_padding)

    def base_context_signature(self, marks):
        """Drop mark conditions conservatively before comparing differently filtered rules."""
        regions = []
        first, second = self.pair
        for tokens, slots in ((self.span.before_context, self.slots[:first]), (self.span.between_context, self.slots[first + 1:second]), (self.span.after_context, self.slots[second + 1:])):
            projected = []
            for token, (_text, members) in zip(tokens, slots):
                if members & marks:
                    if not members <= marks:
                        return None
                else:
                    projected.append(token)
            regions.append(tuple(projected))
        return aligned_context_signature(*regions)

def _pair_path_winner_domains(candidates, mark_glyphs, universe, *, omissions=()):
    """Joint legacy and owner outcomes over every filtered stream around a pair."""
    regions = []
    for region in ('before', 'interior', 'after'):
        specifications = []
        for rule in candidates:
            first, second = rule.pair
            members = tuple((slot[1] for slot in rule.slots))
            tokens = {'before': tuple(reversed(members[:first])), 'interior': (*members[first + 1:second], frozenset({None})), 'after': members[second + 1:]}[region]
            specifications.append((tokens, frozenset(rule.bucket or ())))
        regions.append(region_match_masks(specifications, universe[0], mark_glyphs.__contains__, region, max_states=1024))
    masks = sorted({before & interior & after for before, interior, after in itertools.product(*regions)})
    ordered = [sorted(range(len(candidates)), key=lambda index: span_priority_key(candidates[index].span, candidates[index].priority[-1], pair_path_first=precedence)) for precedence in (False, True)]
    seen = set()
    for mask in masks:
        outcomes = []
        for omitted in (frozenset(), *omissions):
            for precedence, indices in zip((False, True), ordered):
                winners, owner = ({}, None)
                for index in indices:
                    if not mask & 1 << index:
                        continue
                    rule = candidates[index]
                    if rule in omitted:
                        continue
                    path = (rule.span.first_key, rule.span.second_key)
                    if precedence:
                        if owner is None:
                            owner = path
                        if owner != path:
                            continue
                    winners.setdefault(rule.bucket, index)
                outcomes.append(tuple(winners.values()))
        identity = tuple(outcomes)
        if identity not in seen:
            seen.add(identity)
            yield tuple((tuple((candidates[index] for index in outcome)) for outcome in outcomes))

def _parse_record_value(value):
    if isinstance(value, int):
        return {'': value}
    text = value.strip()
    if text.startswith('(') and text.endswith(')'):
        parts = text[1:-1].split()
        parsed = {'': int(parts[0])}
        for part in parts[1:]:
            loc, val = part.split(':', 1)
            parsed[loc] = int(val)
        return parsed
    return {'': int(text)}

def _winners_differ(legacy, owner):
    for axis in range(4):
        parsed_legacy = [_parse_record_value(rule.record[axis]) for rule in legacy]
        parsed_owner = [_parse_record_value(rule.record[axis]) for rule in owner]
        locs = {''}
        for item in parsed_legacy:
            locs.update(item)
        for item in parsed_owner:
            locs.update(item)
        for loc in locs:
            if sum((item.get(loc, item['']) for item in parsed_legacy)) != sum((item.get(loc, item['']) for item in parsed_owner)):
                return True
    return False

def _guarded_pair_paths(shared, mark_glyphs, universe, stats):
    guarded = {}
    for pair, candidates in shared.items():
        try:
            for legacy, owner in _pair_path_winner_domains(candidates, mark_glyphs, universe):
                if _winners_differ(legacy, owner):
                    guarded[pair] = candidates
                    break
        except RegionMatchLimitError:
            guarded[pair] = candidates
            stats.pair_path_proof_limits.append(pair)
    return guarded

def _drop_redundant_context_rules(records, mark_glyphs, universe, stats):
    by_pair, peers = ({}, {})
    for rule in records:
        key = (rule.span.first_key, rule.span.second_key, rule.bucket, rule.record)
        peers.setdefault(key, []).append(rule)
        for pair in itertools.product(rule.span.first_members, rule.span.second_members):
            by_pair.setdefault(pair, []).append(rule)
    removed = set()

    def regions(rule):
        first, second = rule.pair
        members = tuple((slot[1] for slot in rule.slots))
        return aligned_context_signature(members[:first], members[first + 1:second], members[second + 1:])

    def same_winners(before, after):

        def signature(winners):
            return {rule.bucket: (rule.span.first_key, rule.span.second_key, rule.record, rule.carrier - rule.pair[0]) for rule in winners}
        return signature(before) == signature(after)
    for rule in sorted(records, key=lambda item: item.priority):
        key = (rule.span.first_key, rule.span.second_key, rule.bucket, rule.record)
        longer = regions(rule)
        fallback = False
        for other in peers[key]:
            if other == rule or other in removed:
                continue
            shorter = regions(other)
            if sum(map(len, shorter)) >= sum(map(len, longer)):
                continue
            if rule.carrier - rule.pair[0] != other.carrier - other.pair[0]:
                continue
            if len(shorter[1]) != len(longer[1]):
                continue
            if all((len(a) <= len(b) and all((x <= y for x, y in zip(b, a))) for a, b in zip(shorter, longer))) and classify_pair_path_overlap(rule.span, other.span, True, length_first=True, pair_path_first=True) is not None:
                fallback = True
                break
        if not fallback:
            continue
        identity = (rule.span.first_key, rule.span.second_key, rule.span.candidate_index)
        try:
            lossless = True
            for pair in itertools.product(rule.span.first_members, rule.span.second_members):
                candidates = [candidate for candidate in by_pair[pair] if candidate not in removed]
                if any((not same_winners(before, after) for _, before, _, after in _pair_path_winner_domains(candidates, mark_glyphs, universe, omissions=(frozenset({rule}),)))):
                    lossless = False
                    break
        except RegionMatchLimitError:
            stats.redundancy_proof_limits.append(identity)
            continue
        if lossless:
            removed.add(rule)
            stats.redundant_rules.append(identity)
    return [rule for rule in records if rule not in removed]

def _context_rounding_differences(records, mark_glyphs, universe, stats, pair_path_first):
    by_pair = {}
    for rule in records:
        for pair in itertools.product(rule.span.first_members, rule.span.second_members):
            by_pair.setdefault(pair, []).append(rule)
    for pair, candidates in sorted(by_pair.items()):
        if all((rule.record == rule.authored_record for rule in candidates)):
            continue
        outcomes = []
        try:
            for arms in _pair_path_winner_domains(candidates, mark_glyphs, universe):
                winners = arms[int(pair_path_first)]
                authored = tuple((sum((rule.authored_record[axis] for rule in winners)) for axis in range(4)))
                effective = tuple((sum((rule.record[axis] for rule in winners)) for axis in range(4)))
                outcome = {'winners': [[rule.span.first_key, rule.span.second_key, rule.span.candidate_index] for rule in winners], 'contextual_difference': [b - a for a, b in zip(authored, effective)]}
                if outcome not in outcomes:
                    outcomes.append(outcome)
        except RegionMatchLimitError:
            stats.rounding_proof_limits.append(pair)
        stats.rounding_gap_differences.append({'pair': list(pair), 'outcomes': outcomes})

def _add_bare_rounding_differences(ufo_path, groups, shipping, stats):
    path = ufo_path / 'kerning.plist'
    stored = plistlib.loads(path.read_bytes()) if path.exists() else {}
    kerning = {(first, second): value for first, seconds in stored.items() for second, value in seconds.items()}
    kern1_by_glyph = {glyph: gname for gname, members in sorted(groups.items()) if gname.startswith(KERN1_PREFIX) for glyph in members}
    kern2_by_glyph = {glyph: gname for gname, members in sorted(groups.items()) if gname.startswith(KERN2_PREFIX) for glyph in members}
    pairs = {tuple(row['pair']) for row in stats.rounding_gap_differences}
    for (first, second), value in kerning.items():
        if emitted_kern_value(value) != value:
            firsts = live_pair_path_key(first, KERN1_PREFIX, groups, shipping) or ()
            seconds = live_pair_path_key(second, KERN2_PREFIX, groups, shipping) or ()
            pairs.update(itertools.product(firsts, seconds))
    contextual = {tuple(row['pair']): row['outcomes'] for row in stats.rounding_gap_differences}
    report = []
    for pair in sorted(pairs):
        value = _resolve_bare_pair(kerning, kern1_by_glyph, kern2_by_glyph, *pair)
        delta = emitted_kern_value(value) - value if value is not None else 0
        outcomes = contextual.get(pair, [{'winners': None, 'contextual_difference': [0, 0, 0, 0]}])
        for outcome in outcomes:
            difference = [*outcome['contextual_difference']]
            difference[0] += delta
            difference[2] += delta
            outcome = {**outcome, 'difference': difference}
            report.append({'pair': list(pair), 'bare_difference': delta, **outcome})
    stats.rounding_gap_differences = report

def _pair_path_chain_layout(records, flags, stats, mark_glyphs, universe, *, reference=False):
    """Partition shared concrete pairs out of ordinary buckets and dispatch their owners."""
    by_pair = {}
    for rule in records:
        for pair in itertools.product(rule.span.first_members, rule.span.second_members):
            by_pair.setdefault(pair, []).append(rule)
    multiple_paths = {pair: candidates for pair, candidates in by_pair.items() if len({(r.span.first_key, r.span.second_key) for r in candidates}) > 1}
    signatures = {rule: rule.base_context_signature(mark_glyphs) for rule in records}
    shared = {}
    for pair, candidates in multiple_paths.items():
        if pair[0] in mark_glyphs or pair[1] in mark_glyphs:
            raise ValueError(f'Pair-path chain carrier ownership is unproved for mark roles: {pair[0]}/{pair[1]}')
        for a, b in itertools.combinations(candidates, 2):
            if (a.span.first_key, a.span.second_key) == (b.span.first_key, b.span.second_key):
                continue
            sa, sb = (signatures[a], signatures[b])
            co_occur = sa is None or sb is None or _contexts_can_co_occur(sa, sb, *universe)
            if classify_pair_path_overlap(a.span, b.span, co_occur, length_first=True, pair_path_first=True) is not None:
                shared[pair] = candidates
                break
    if not reference:
        shared = _guarded_pair_paths(shared, mark_glyphs, universe, stats)
    ranked_pairs = {pair for pair, candidates in shared.items() if len({rule.bucket for rule in candidates}) == 1} if not reference else set()
    if not reference:
        records = _drop_redundant_context_rules(records, mark_glyphs, universe, stats)
    kept = set(records)
    shared = {pair: [rule for rule in candidates if rule in kept] for pair, candidates in shared.items()}
    ordinary, direct = ({}, {})
    for rule in records:
        remaining, disjoint = ({}, {})
        for first in sorted(rule.span.first_members):
            seconds = frozenset((second for second in rule.span.second_members if (first, second) not in multiple_paths))
            if seconds:
                remaining.setdefault(seconds, set()).add(first)
            seconds = frozenset((second for second in rule.span.second_members if (first, second) in multiple_paths and (first, second) not in shared))
            if seconds:
                disjoint.setdefault(seconds, set()).add(first)
        unchanged = not any((pair in multiple_paths for pair in itertools.product(rule.span.first_members, rule.span.second_members)))
        if unchanged:
            lines = _padded_rule_lines(rule.slots, rule.pair, rule.carrier, rule.action, rule.bucket, rule.source_padding)
        else:
            lines = [line for seconds, firsts in sorted(remaining.items(), key=lambda item: sorted(item[0])) for line in rule.lines(firsts, seconds)]
        ordinary.setdefault(rule.bucket, []).extend(((rule.priority, line) for line in lines))
        direct.setdefault(rule.bucket, []).extend((((0, span_priority_key(rule.span, rule.priority[-1], pair_path_first=False)), line) for seconds, firsts in sorted(disjoint.items(), key=lambda item: sorted(item[0])) for line in rule.lines(firsts, seconds, consume_pair=False)))
    ranked = {pair: candidates for pair, candidates in shared.items() if pair in ranked_pairs}
    for (first, second), candidates in sorted(ranked.items()):
        for rule in candidates:
            direct.setdefault(rule.bucket, []).extend((((1, rule.priority), line) for line in rule.lines({first}, {second}, consume_pair=False)))
    stats.pair_path_ranked_pairs = len(ranked)
    shared = {pair: candidates for pair, candidates in shared.items() if pair not in ranked}
    definitions, dispatch = ([], {})

    def define(name, bucket, lines):
        root = LOOKUP_NAME if bucket is None else _selected_mark_names(bucket)[1]
        definitions.extend([f'lookup {name} useExtension {{', f'lookupflag {flags[root]};', *lines, f'}} {name};', ''])
    paths, ladders = ({}, {})
    for pair, candidates in sorted(shared.items()):
        ladder = {}
        for rule in sorted(candidates, key=lambda rule: rule.priority):
            path = (rule.span.first_key, rule.span.second_key)
            ladder.setdefault(path, None)
            paths.setdefault(path, {}).setdefault(rule.bucket, set()).add(rule)
        ladders[pair] = tuple(ladder)
    prefixes = {path: f'{LOOKUP_NAME}_pair_path_' + hashlib.sha256(json.dumps(path).encode('ascii')).hexdigest()[:16] for path in paths}
    if len(set(prefixes.values())) != len(prefixes):
        raise ValueError('Contextual pair-path helper name collision')
    successors = {path: {} for path in paths}
    for pair, ladder in ladders.items():
        for index, path in enumerate(ladder):
            successors[path][pair] = ladder[index + 1] if index + 1 < len(ladder) else None
    ordered_buckets = {}
    routed = {}
    for path, buckets in paths.items():
        bucket_lines = {bucket: [line for rule in sorted(rules, key=lambda rule: rule.priority) for line in rule.lines()] for bucket, rules in buckets.items()}
        ordered_buckets[path] = sorted(buckets, key=lambda bucket: (-len(bucket_lines[bucket]), bucket or ()))
        for index, bucket in enumerate(ordered_buckets[path][1:], 1):
            define(f'{prefixes[path]}_bucket_{index}', bucket, bucket_lines[bucket])
        routed[path] = len(set(successors[path].values())) > 1
    pending = set(paths)
    while pending:
        ready = sorted((path for path in pending if not any((next_path in pending for next_path in successors[path].values() if next_path is not None))))
        if not ready:
            raise ValueError('Cyclic contextual pair-path fallbacks')
        for path in ready:
            prefix = prefixes[path]
            next_paths = successors[path]
            fallback = None
            if routed[path]:
                routes = {}
                for (first, second), next_path in sorted(next_paths.items()):
                    if next_path is not None:
                        routes.setdefault((first, next_path), []).append(second)
                define(f'{prefix}_fallback', None, [f"pos {first}' lookup {prefixes[next_path]}_detect_0 {_class_text(seconds)};" for (first, next_path), seconds in sorted(routes.items())])
                fallback = f'{prefix}_fallback'
            else:
                next_path = next(iter(next_paths.values()))
                if next_path is not None:
                    fallback = f'{prefixes[next_path]}_detect_0'
            ordered = ordered_buckets[path]
            for index in reversed(range(len(ordered))):
                bucket = ordered[index]
                remaining = [f'lookup {prefix}_bucket_{later}' for later in range(index + 1, len(ordered))]
                lines = [line for rule in sorted(paths[path][bucket], key=lambda rule: rule.priority) for line in rule.lines(action=' '.join([rule.action, *remaining]))]
                following = f'{prefix}_detect_{index + 1}' if index + 1 < len(ordered) else fallback
                if following is not None:
                    representative = min(paths[path][bucket], key=lambda rule: rule.priority)
                    head = representative.slots[representative.pair[0]][0]
                    lines.append(f"pos {head}' lookup {following};")
                define(f'{prefix}_detect_{index}', bucket, lines)
            pending.remove(path)
    for (first, second), ladder in ladders.items():
        prefix_depth, depth = (0, 0)
        for path in ladder:
            buckets = ordered_buckets[path]
            depth = max(depth, max((prefix_depth + index + 3 + (index + 1 < len(buckets)) for index in range(len(buckets)))))
            prefix_depth += len(buckets) + routed[path]
        if depth > 64:
            raise ValueError(f'Pair-path chain exceeds verified nesting capacity: {first}/{second}: {depth}')
        stats.max_pair_path_chain_depth = max(stats.max_pair_path_chain_depth, depth)
        stats.pair_path_chains += 1
        dispatch.setdefault((first, ladder[0]), []).append(second)
    roots = [f"pos {first}' lookup {prefixes[path]}_detect_0 {_class_text(seconds)};" for (first, path), seconds in sorted(dispatch.items())]
    return (ordinary, direct, definitions, roots)

@dataclass
class _CKernEmitSetup:
    tree: Dict[str, Dict[str, List[Dict[str, object]]]]
    groups: Dict[str, Sequence[str]]
    ekern: Dict[str, List[str]]
    context_classes: Dict[str, List[str]]
    token_classes: Dict[str, List[str]]
    declarations: List[str]
    mark_sets: Dict[str, Set[str]]
    ordinals: Mapping[Tuple[str, str, int], int]
    source_groups: Dict[str, Sequence[str]]
    source_classes: Dict[str, List[str]]
    source_glyphs: Set[str]
    length_first: bool
    pair_path_first: bool
    stats: CKernStats

@dataclass
class _CKernCompiled:
    rules: Dict[Tuple[str, ...] | None, List[Tuple[Tuple[object, ...], str]]]
    spans: Dict[Tuple[str, ...] | None, List[PairPathSpan]]
    chain_rules: List[_PairPathRule]
    first_classes: Dict[str, List[str]]
    value_helpers: Dict[Tuple[str, ValueRecord], Set[str]]
    filter_names: Dict[Tuple[str, ...], Tuple[str, str]]

def _prepare_ckern_setup(doc: Dict[str, object], groups: Dict[str, Sequence[str]], shipping: Set[str], *, mark_glyphs: Set[str], mark_class_members: Dict[str, Set[str]] | None, ordinals: Mapping[Tuple[str, str, int], int] | None, mark_kind_classes: Mapping[str, Set[str]] | None, mark_stems: Mapping[str, Set[str]] | None, context_class_members: Mapping[str, Sequence[str]] | None, authoring_groups: Dict[str, Sequence[str]] | None, length_first: bool | None, pair_path_first: bool | None, standalone: bool, prelude: List[str] | None, context_filter, variable_records: Mapping[int, Tuple[str, str, str, str]] | None) -> _CKernEmitSetup:
    _require_contextual_kern_doc(doc, 'emit_ckern_fea')
    if variable_records is not None:
        expected = set(range(len(doc.get('candidates', ()))))
        if set(variable_records) != expected:
            raise ValueError('Variable records must cover every contextual candidate')
        if kern_value_rounding_step():
            raise ValueError('Contextual variable-font rounding is not supported')
    if not standalone and prelude is None:
        raise ValueError('Contextual kern fragments require a top-level prelude sink')
    resolved_length_first = uses_length_first_priority(length_first)
    resolved_pair_path_first = uses_pair_path_priority(pair_path_first)
    if resolved_pair_path_first:
        resolved_length_first = True
    stats = CKernStats(rounding_step=kern_value_rounding_step())
    tree = pair_tree(doc)
    used = {KERN1_PREFIX: set(tree), KERN2_PREFIX: {second for seconds in tree.values() for second in seconds}}
    filtered_groups = dict(groups)
    for prefix, used_keys in used.items():
        claimed: Dict[str, str] = {}
        for name, members in groups.items():
            if not name.startswith(prefix):
                continue
            kept = []
            for glyph in members:
                if glyph not in shipping:
                    continue
                previous = claimed.setdefault(glyph, name)
                if previous == name:
                    kept.append(glyph)
                elif name in used_keys:
                    logging.getLogger(__name__).warning('Glyph %s dropped from %s: double-mapped on %s side; kept in %s', glyph, name, prefix, previous)
            if name in used_keys:
                filtered_groups[name] = kept
    if authoring_groups is None:
        authoring_groups = groups
    groups = filtered_groups
    if context_filter is not None:
        stats.context_filter_source = {k: v for k, v in context_filter.document.items() if k != 'sequences'}
    ekern = _ekern_classes(groups, shipping)
    stats.ekern_classes = len(ekern)
    context_classes: Dict[str, List[str]] = {}
    for name, members in sorted((context_class_members or {}).items()):
        if name.startswith(EKERN_PREFIX) or name in groups or name in shipping or (name in KIND_CLASS_NAMES):
            raise ValueError(f'Context class name collides with an existing token: {name}')
        deduped = sorted(set(members))
        if not deduped or not set(deduped) <= shipping:
            raise ValueError(f'Context class must contain shipping glyphs: {name}')
        context_classes[name] = deduped
    groups = {**groups, **context_classes}
    if ordinals is None:
        ordinals = _contextual_ordinals(doc)
    mark_sets: Dict[str, Set[str]] = dict(mark_class_members or {})
    declarations = _mark_class_declarations(doc, groups, shipping, mark_glyphs, mark_kind_classes, mark_stems or {}) if mark_kind_classes is not None else []
    token_classes = {**ekern, **context_classes}
    if mark_kind_classes is not None:
        emitted_kind_classes = {name: set(mark_kind_classes[name]) & shipping for name in KIND_CLASS_NAMES}
        token_classes.update({name: sorted(members) for name, members in emitted_kind_classes.items() if members})
    source_groups = authoring_groups
    source_classes = {**_ekern_classes(source_groups), **context_classes}
    source_glyphs = set(shipping) | mark_glyphs
    for members in source_groups.values():
        source_glyphs.update(members)
    if mark_kind_classes is not None:
        source_classes.update({name: sorted(mark_kind_classes[name]) for name in KIND_CLASS_NAMES})
        for members in source_classes.values():
            source_glyphs.update(members)
    return _CKernEmitSetup(tree=tree, groups=groups, ekern=ekern, context_classes=context_classes, token_classes=token_classes, declarations=declarations, mark_sets=mark_sets, ordinals=ordinals, source_groups=source_groups, source_classes=source_classes, source_glyphs=source_glyphs, length_first=resolved_length_first, pair_path_first=resolved_pair_path_first, stats=stats)

def _compile_ckern_candidates(setup: _CKernEmitSetup, shipping: Set[str], *, mark_glyphs: Set[str], mark_kind_classes: Mapping[str, Set[str]] | None, context_filter, source_padding, variable_records: Mapping[int, Tuple[str, str, str, str]] | None) -> _CKernCompiled:
    stats = setup.stats
    groups = setup.groups
    token_classes = setup.token_classes
    value_helpers: Dict[Tuple[str, ValueRecord], Set[str]] = {}
    chain_rules: List[_PairPathRule] = []
    source_filters: Dict[Tuple[str, ...] | None, Tuple[Tuple[str, ...], str]] = {}
    first_classes: Dict[str, List[str]] = {}
    rules: Dict[Tuple[str, ...] | None, List[Tuple[Tuple[object, ...], str]]] = {}
    spans: Dict[Tuple[str, ...] | None, List[PairPathSpan]] = {}
    for first in sorted(setup.tree):
        is_group = first.startswith(KERN1_PREFIX)
        live = live_pair_path_key(first, KERN1_PREFIX, groups, shipping)
        if live is None:
            stats.dropped_first.append(first)
            continue
        first_members = frozenset(live)
        first_is_mixed = bool(first_members & mark_glyphs) and bool(first_members - mark_glyphs)
        if is_group and (not first_is_mixed):
            first_fea = f'@{_first_class_name(first)}'
            first_classes[_first_class_name(first)] = live
        else:
            first_fea = first
        first_splits = [(_class_text(sorted(first_members - mark_glyphs), ''), frozenset(first_members - mark_glyphs)), (_class_text(sorted(first_members & mark_glyphs), ''), frozenset(first_members & mark_glyphs))] if first_is_mixed else [(first_fea, first_members)]
        for second in sorted(setup.tree[first]):
            is_group2 = second.startswith(KERN2_PREFIX)
            live2 = live_pair_path_key(second, KERN2_PREFIX, groups, shipping)
            if live2 is None:
                stats.dropped_second.append(second)
                continue
            second_fea = _class_text(live2, '') if is_group2 else second
            second_members = frozenset(live2)
            second_is_mixed = bool(second_members & mark_glyphs) and bool(second_members - mark_glyphs)
            second_splits = [(_class_text(sorted(second_members - mark_glyphs), ''), frozenset(second_members - mark_glyphs)), (_class_text(sorted(second_members & mark_glyphs), ''), frozenset(second_members & mark_glyphs))] if second_is_mixed else [(second_fea, second_members)]
            for index, candidate in enumerate(setup.tree[first][second]):
                ordinal = setup.ordinals[first, second, index]
                record = _value_record(candidate.get('value')) if variable_records is None else variable_records[ordinal]
                slots_raw, kern1, kern2 = _contextual_slot_parts(candidate, ordinal)
                before = [str(t) for t in slots_raw[:kern1]]
                between = [str(t) for t in slots_raw[kern1 + 1:kern2]]
                after = [str(t) for t in slots_raw[kern2 + 1:]]
                tokens = [_token_fea(t, groups, shipping, token_classes) for t in before + between + after]
                if any((t is None for t in tokens)):
                    stats.dropped_token.extend((t for t, fea in zip(before + between + after, tokens) if fea is None))
                    continue
                breach = _over_budget(tokens, token_classes)
                if breach is not None:
                    stats.over_budget.append(f'{first}/{second}[{index}]: {breach}')
                    continue
                is_split = first_is_mixed or second_is_mixed
                for cur_first_fea, cur_first_members in first_splits:
                    for cur_second_fea, cur_second_members in second_splits:
                        marks_named = _marks_in_rule(cur_first_members, cur_second_members, tokens, token_classes, mark_glyphs)
                        filtering_set: Tuple[str, ...] | None = None
                        if marks_named:
                            filtering_set = _mark_filtering_set(marks_named, setup.mark_sets)
                            if filtering_set is None:
                                stats.dropped_mark.append(f'{first}/{second}[{index}]: ' + ', '.join(marks_named))
                                continue
                        slots: List[Tuple[str, frozenset]] = [(t, frozenset(_token_fea_glyphs(t, token_classes))) for t in tokens[:len(before)]]
                        slots.append((cur_first_fea, cur_first_members))
                        slots.extend(((t, frozenset(_token_fea_glyphs(t, token_classes))) for t in tokens[len(before):len(before) + len(between)]))
                        slots.append((cur_second_fea, cur_second_members))
                        slots.extend(((t, frozenset(_token_fea_glyphs(t, token_classes))) for t in tokens[len(before) + len(between):]))
                        pair = (len(before), len(before) + len(between) + 1)
                        carrier = pair[0] if filtering_set is None else _value_carrier(slots, mark_glyphs, pair[0])
                        if carrier is None:
                            stats.dropped_mark.append(f'{first}/{second}[{index}]: every slot names a mark, so no base in the sequence can carry the value')
                            continue
                        source_filter = tuple(sorted(marks_named)) if is_split else _authoring_mark_filter(slots_raw, setup.source_groups, setup.source_glyphs, setup.source_classes, mark_glyphs)
                        rule_id = f'{first}/{second}[{index}]'
                        previous = source_filters.get(filtering_set)
                        if previous is not None and previous[0] != source_filter:
                            raise ValueError(f'Shipping projection merges distinct authoring mark filters: {previous[1]} {previous[0]!r} and {rule_id} {source_filter!r} both emit {filtering_set or ()!r}')
                        source_filters[filtering_set] = (source_filter, rule_id)
                        root = LOOKUP_NAME if filtering_set is None else _selected_mark_names(filtering_set)[1]
                        if context_filter is not None:
                            witness = context_filter.witness(slots, mark_glyphs)
                            if witness is None:
                                stats.context_filter_dropped.append(rule_id)
                                stats.context_filter_padding_avoided += _padding_candidate_count(slots, filtering_set, source_padding)
                                continue
                            stats.context_filter_kept[rule_id] = witness
                        helper_key = (root, record)
                        value_helpers.setdefault(helper_key, set()).update(slots[carrier][1])
                        action = f'lookup {_value_helper_name(*helper_key)}'
                        padded_rules = _padded_rule_lines(slots, pair, carrier, action, filtering_set, source_padding)
                        stats.value_carriers[first, second, index] = (carrier, slots[carrier][0])
                        span = PairPathSpan(first_key=first, second_key=second, first_members=cur_first_members, second_members=cur_second_members, candidate_index=index, before_context=tuple(before), after_context=tuple(after), between_context=tuple(between))
                        tie_break: Tuple[object, ...] = (setup.ordinals[first, second, index],)
                        priority = span_priority_key(span, setup.ordinals[first, second, index], pair_path_first=setup.pair_path_first) if setup.length_first else (specificity_rank(span), *tie_break)
                        rules.setdefault(filtering_set, []).extend(((priority, rule) for rule in padded_rules))
                        spans.setdefault(filtering_set, []).append(span)
                        chain_rules.append(_PairPathRule(span, tuple(slots), pair, carrier, action, filtering_set, priority, record, _value_record(candidate.get('value'), quantize=False) if variable_records is None else record, source_padding))
    stats.rules = sum((len(bucket) for bucket in spans.values()))
    _context_rounding_differences(chain_rules, mark_glyphs, _writer_token_universe(groups, shipping, mark_kind_classes), stats, setup.pair_path_first)
    stats.first_classes = len(first_classes)
    filter_names: Dict[Tuple[str, ...], Tuple[str, str]] = {}
    named_filters: Dict[str, Tuple[str, ...]] = {}
    for members in sorted((key for key in rules if key is not None)):
        payload = json.dumps(members, separators=(',', ':'), ensure_ascii=True)
        digest = hashlib.sha256(payload.encode('ascii')).hexdigest()[:16]
        previous = named_filters.get(digest)
        if previous is not None and previous != members:
            raise ValueError(f'Contextual mark-filter name collision: {previous!r} / {members!r}')
        named_filters[digest] = members
        filter_names[members] = _selected_mark_names(members)
    stats.mark_visible_rules = {filter_names[members][1]: len(spans[members]) for members in filter_names}
    for members, bucket in spans.items():
        name = 'RTL_ckern' if members is None else filter_names[members][1]
        for span in bucket:
            stats.proof_lookups[span.first_key, span.second_key, span.candidate_index] = name
    for bucket in spans.values():
        _raise_on_unresolved_overlap(bucket, groups, shipping, mark_kind_classes, length_first=setup.length_first, pair_path_first=setup.pair_path_first)
    return _CKernCompiled(rules=rules, spans=spans, chain_rules=chain_rules, first_classes=first_classes, value_helpers=value_helpers, filter_names=filter_names)

def _assemble_ckern_fea(setup: _CKernEmitSetup, compiled: _CKernCompiled, shipping: Set[str], *, ufo_name: str, mark_glyphs: Set[str], mark_kind_classes: Mapping[str, Set[str]] | None, standalone: bool, prelude: List[str] | None, context_filter, autokern: bool, autokern_optimizer: Callable[..., Tuple[str, dict]] | None, reference: bool, regeneration_flags: Sequence[str] | None, split_lookups: Sequence[str], variable_records: Mapping[int, Tuple[str, str, str, str]] | None) -> Tuple[str, CKernStats]:
    stats = setup.stats
    filter_names = compiled.filter_names
    rules = compiled.rules
    extra_lines = ['Emission: contextual positioning rules and elevation bands.', f'Sources: groups.plist (font.groups) + lib.plist {LIB_KEY}.', f'{stats.rules} contextual rules, {stats.ekern_classes} EKERN_* bands.', 'Rule order is two-sided specificity order (glyph before group,', 'each side), so a properly-nested rule is an exception to the', 'broader rule it shadows (first match in the lookup wins).', 'Unresolved overlaps (a crossing, or a nesting rank cannot order)', 'are rejected at build time, not emitted.']
    if setup.length_first:
        extra_lines[3:6] = ['Rule order is authored context length descending, all-band context', 'first, two-sided pair-path rank, then canonical sequence ordinal.', 'Values, class expansion and emitted padding do not affect priority.']
    if stats.mark_visible_rules:
        extra_lines.append(f'{sum(stats.mark_visible_rules.values())} rules name a mark and sit in {len(filter_names)} selected-mark lookups.')
    if setup.pair_path_first:
        extra_lines[3:6] = ['Pair-path rank precedes authored context length, band rank and canonical ordinal.', 'The first matching path owns every bucket; its bucket winners accumulate.', 'Each detector and bucket retains its exact selected-mark filter.']
    if regeneration_flags is None:
        regeneration_flags = []
        if context_filter is not None and context_filter.document.get('corpus'):
            evidence = context_filter.document
            regeneration_flags = ['-c', evidence['corpus'], '-g', evidence['shaping']['goadb']]
            regeneration_flags.extend(evidence.get('writer_options', []))
            if evidence.get('supplemental_words'):
                regeneration_flags.extend(['--context-words', *evidence['supplemental_words']])
        for name in dict.fromkeys(split_lookups):
            regeneration_flags.extend(['--split-lookup', name])
    if context_filter is not None and context_filter.document.get('corpus'):
        evidence = context_filter.document
        extra_lines.extend([f"Corpus filter: {evidence['corpus']} (all row_exemplars).", f'Corpus families retained: {len(stats.context_filter_kept)}; omitted: {len(stats.context_filter_dropped)}.'])
    regeneration = regen_command(REGEN_CMD_PREFIX, ufo_name, *(shlex.quote(str(flag)) for flag in regeneration_flags))
    header = fea_header(OUTPUT_NAME, ufo_name=ufo_name, note='standalone contextual kern feature' if standalone else "contextual roots inside the caller's kern wrapper; ckern-pre.fea owns top-level classes and value helpers", extra_lines=tuple(extra_lines), generator='ckernFeatureWriter.py', regen_cmd=regeneration)
    body: List[str] = [header, '']
    if setup.declarations:
        body.extend(setup.declarations)
        body.append('')
    for members, (filter_class, _lookup) in filter_names.items():
        body.append(f"@{filter_class} = [ {' '.join(members)} ];")
    if filter_names:
        body.append('')
    body.append('# Elevation bands (groups.plist / font.groups):')
    body.extend((format_band_line(name, members) for name, members in setup.ekern.items()))
    if setup.context_classes:
        body.append('')
        body.extend((f"@{name} = [ {' '.join(members)} ];" for name, members in setup.context_classes.items()))
    if compiled.first_classes:
        body.append('')
        body.append('# Contextual pair first sides (public.kern1.* from groups.plist):')
        body.extend((f"@{name} = [ {' '.join(members)} ]; # kern1" for name, members in sorted(compiled.first_classes.items())))
    body.append('')
    flags_by_root = {LOOKUP_NAME: 'IgnoreMarks'}
    flags_by_root.update({lookup: f'UseMarkFilteringSet @{filter_class}' for filter_class, lookup in filter_names.values()})
    named_helpers: Dict[str, Tuple[str, ValueRecord]] = {}
    for (root, record), members in sorted(compiled.value_helpers.items()):
        name = _value_helper_name(root, record)
        previous = named_helpers.setdefault(name, (root, record))
        if previous != (root, record):
            raise ValueError(f'Contextual value-helper name collision: {name}')
        body.extend([f'lookup {name} useExtension {{', f'lookupflag {flags_by_root[root]};', f"pos {_class_text(sorted(members))} <{' '.join(map(str, record))}>;", f'}} {name};', ''])
    chain_roots, direct_rules = ([], {})
    if setup.pair_path_first:
        rules, direct_rules, chain_definitions, chain_roots = _pair_path_chain_layout(compiled.chain_rules, flags_by_root, stats, mark_glyphs, _writer_token_universe(setup.groups, shipping, mark_kind_classes), reference=reference)
        body.extend(chain_definitions)
    if standalone:
        body.append('feature kern {')
    else:
        prelude_header = fea_header(PRELUDE_NAME, ufo_name=ufo_name, note='Top-level contextual classes and unregistered uniform-value helpers.', generator='ckernFeatureWriter.py', regen_cmd=regeneration)
        prelude.extend([prelude_header, *body[1:]])
        body = [header, '']
    if chain_roots:
        dispatch_name = f'{LOOKUP_NAME}_pair_dispatch'
        body.extend([f'lookup {dispatch_name} useExtension {{', 'lookupflag IgnoreMarks;', *chain_roots, f'}} {dispatch_name};'])
    split_classes = {**setup.token_classes, **compiled.first_classes}
    root_names = {LOOKUP_NAME}
    root_names.update((f'{(LOOKUP_NAME if members is None else filter_names[members][1])}_pair_disjoint' for members, bucket in direct_rules.items() if bucket))
    root_names.update((lookup for members, (_filter_class, lookup) in filter_names.items() if rules.get(members)))
    unknown_splits = set(split_lookups) - root_names
    if unknown_splits:
        raise ValueError(f"Unknown contextual lookup requested for splitting: {', '.join(sorted(unknown_splits))}")
    for members, bucket in direct_rules.items():
        if not bucket:
            continue
        root = LOOKUP_NAME if members is None else filter_names[members][1]
        name = f'{root}_pair_disjoint'
        body.extend(_emit_split_lookup(name, flags_by_root[root], _sorted_rule_lines(bucket), max_rules=MAX_CHAIN_RULES_PER_LOOKUP if name in split_lookups else None, class_members=split_classes))
    body.extend(_emit_split_lookup(LOOKUP_NAME, 'IgnoreMarks', _sorted_rule_lines(rules.get(None, [])), max_rules=MAX_CHAIN_RULES_PER_LOOKUP if LOOKUP_NAME in split_lookups else None, class_members=split_classes))
    for members, (filter_class, lookup) in filter_names.items():
        if not rules.get(members):
            continue
        body.append('')
        body.append('# Selected-mark companion lookup.')
        body.append("# The kern value is attached to the nearest preceding non-mark glyph before the pair's left side.")
        body.append('# If none exists, it is attached to the first non-mark glyph in the rule.')
        body.extend(_emit_split_lookup(lookup, f'UseMarkFilteringSet @{filter_class}', _sorted_rule_lines(rules[members]), max_rules=MAX_CHAIN_RULES_PER_LOOKUP if lookup in split_lookups else None, class_members=split_classes))
    if standalone:
        body.append('} kern;')
    text = '\n'.join(body) + '\n'
    if standalone and variable_records is None:
        text = _compact_contextual_lookups(text, shipping, stats, allow_nonadjacent=context_filter is not None)
    if autokern:
        if not standalone:
            raise ValueError('AUTO optimization requires standalone contextual FEA')
        if autokern_optimizer is None:
            raise ValueError('AUTO optimization requires a writer supplement')
        text, stats.emission_diagnostics['autokern'] = autokern_optimizer(text, shipping, tail_classes={**setup.ekern, **setup.context_classes})
    return (text, stats)

def emit_ckern_fea(doc: Dict[str, object], groups: Dict[str, Sequence[str]], shipping: Set[str], *, ufo_name: str, mark_glyphs: Set[str]=frozenset(), mark_class_members: Dict[str, Set[str]] | None=None, ordinals: Mapping[Tuple[str, str, int], int] | None=None, mark_kind_classes: Mapping[str, Set[str]] | None=None, mark_stems: Mapping[str, Set[str]] | None=None, context_class_members: Mapping[str, Sequence[str]] | None=None, authoring_groups: Dict[str, Sequence[str]] | None=None, length_first: bool | None=None, pair_path_first: bool | None=None, standalone: bool=True, prelude: List[str] | None=None, context_filter=None, source_padding=None, autokern: bool=False, autokern_optimizer: Callable[..., Tuple[str, dict]] | None=None, reference: bool=False, regeneration_flags: Sequence[str] | None=None, split_lookups: Sequence[str]=(), variable_records: Mapping[int, Tuple[str, str, str, str]] | None=None) -> Tuple[str, CKernStats]:
    """``ckern.fea`` text plus a report of what the liveness filter dropped.

    ``groups`` is expected to be the GOADB-filtered view
    (``GoadbFilteredKernAdapter.groups()``); ``shipping`` the active GOADB
    production names. A filtered view must supply its unfiltered
    ``authoring_groups`` too; otherwise ``groups`` supplies both views.
    Kind classes retain their full authoring membership until emission.
    ``context_class_members`` declares caller-supplied classes without changing
    the stored groups. These classes must contain shipping glyphs.

    ``mark_glyphs`` is every glyph in a ``markClass`` — what ``IgnoreMarks``
    skips. A rule naming one belongs in its selected-mark lookup, not in
    ``RTL_ckern`` (:func:`_marks_in_rule`). ``mark_class_members`` checks that a
    named mark really is in a ``markClass``, since only then does a filtering set
    naming it make it visible. With no map supplied every mark-bearing rule is
    dropped and reported. The project file writer supplies both.

    ``ordinals`` maps ``(first_key, second_key, candidate_index)`` to the slot
    canonical sequence position, and it *is* the tie-break after specificity rank
    (sequence order is priority within a pair path). It is derived from
    the document when the caller does not supply one. A supplied map must cover
    every candidate in ``doc``; a missing key is a caller bug and raises rather
    than silently reordering.

    Only a current ``com.adobe.type.cKern`` schemaVersion 1 document emits. The refusal is here rather than
    in the caller because this function is reached directly as well as through
    the project file writer, and a loader-only gate left a schema-2 document
    emitting real FEA.

    Standalone output defines uniform-value helpers above its kern feature.
    Fragment callers supply ``prelude`` and include its lines at top level,
    before their existing kern wrapper. Only contextual roots are registered.
    ``source_padding`` restricts padding through its ``padding_alphabets`` method.
    ``autokern`` requires an explicit ``autokern_optimizer`` writer supplement.
    """
    if isinstance(doc, Mapping) and any((isinstance(c, Mapping) and c.get('valueInvalid') for c in doc.get('candidates', ()))):
        raise ValueError('contextual rules contain valueInvalid and cannot be emitted')
    setup = _prepare_ckern_setup(doc, groups, shipping, mark_glyphs=mark_glyphs, mark_class_members=mark_class_members, ordinals=ordinals, mark_kind_classes=mark_kind_classes, mark_stems=mark_stems, context_class_members=context_class_members, authoring_groups=authoring_groups, length_first=length_first, pair_path_first=pair_path_first, standalone=standalone, prelude=prelude, context_filter=context_filter, variable_records=variable_records)
    compiled = _compile_ckern_candidates(setup, shipping, mark_glyphs=mark_glyphs, mark_kind_classes=mark_kind_classes, context_filter=context_filter, source_padding=source_padding, variable_records=variable_records)
    return _assemble_ckern_fea(setup, compiled, shipping, ufo_name=ufo_name, mark_glyphs=mark_glyphs, mark_kind_classes=mark_kind_classes, standalone=standalone, prelude=prelude, context_filter=context_filter, autokern=autokern, autokern_optimizer=autokern_optimizer, reference=reference, regeneration_flags=regeneration_flags, split_lookups=split_lookups, variable_records=variable_records)

def _split_rule_context(rule: str, class_members: Optional[Mapping[str, Sequence[str]]]) -> Dict[int, frozenset[str] | None]:
    """Align a single-marked generated rule at its input; unknown classes remain unknown."""
    from fontTools.feaLib.lexer import Lexer
    from ..io.fea_parse import expand_fea_class_token

    def members(token, seen=frozenset()):
        if not token.startswith('@'):
            return frozenset(expand_fea_class_token(token))
        name = token[1:]
        if name in seen or class_members is None or name not in class_members:
            return None
        result = set()
        for item in class_members[name]:
            resolved = members(item, seen | {name})
            if resolved is None:
                return None
            result.update(resolved)
        return frozenset(result)
    tokens = [(kind, value) for kind, value, _ in Lexer(re.sub('<[^>]*>', '', rule), '<contextual lookup split>') if kind != 'COMMENT']
    if not tokens or tokens[0] != ('NAME', 'pos') or tokens[-1] != ('SYMBOL', ';'):
        raise ValueError(f'Cannot split a non-positioning rule: {rule}')
    slots, marked, index = ([], [], 1)
    while index < len(tokens) - 1:
        kind, value = tokens[index]
        if value == "'":
            marked.append(len(slots) - 1)
            index += 1
            continue
        if kind == 'NAME' and value == 'lookup':
            index += 2
            continue
        if kind in ('NUMBER', 'FLOAT'):
            index += 1
            continue
        if value == '[':
            values = set()
            unknown = False
            index += 1
            while index < len(tokens) and tokens[index][1] != ']':
                item_kind, item = tokens[index]
                if item_kind not in ('NAME', 'GLYPHCLASS'):
                    raise ValueError(f'Cannot split this glyph expression: {rule}')
                resolved = members('@' + item if item_kind == 'GLYPHCLASS' else item)
                unknown |= resolved is None
                values.update(resolved or ())
                index += 1
            slots.append(None if unknown else frozenset(values))
        elif kind in ('NAME', 'GLYPHCLASS'):
            slots.append(members('@' + value if kind == 'GLYPHCLASS' else value))
        else:
            raise ValueError(f'Cannot split this positioning rule: {rule}')
        index += 1
    if len(marked) != 1 or marked[0] < 0:
        raise ValueError('Contextual lookup splitting requires exactly one marked glyph per rule')
    return {index - marked[0]: slot for index, slot in enumerate(slots)}

def _emit_split_lookup(name: str, lookupflag: str, rule_lines: Sequence[str], max_rules: int | None=None, class_members: Optional[Mapping[str, Sequence[str]]]=None) -> List[str]:
    """Split only on request; rules that can match at one position stay together."""
    if max_rules is not None and max_rules < 1:
        raise ValueError('max_rules must be positive')
    if max_rules is None or not rule_lines or len(rule_lines) <= max_rules:
        return [f'lookup {name} useExtension {{', f'lookupflag {lookupflag};', *rule_lines, f'}} {name};']
    contexts = [_split_rule_context(rule, class_members) for rule in rule_lines]
    parent = list(range(len(rule_lines)))

    def find(idx: int) -> int:
        while parent[idx] != idx:
            parent[idx] = parent[parent[idx]]
            idx = parent[idx]
        return idx
    by_glyph: Dict[str, List[int]] = defaultdict(list)
    unknown: List[int] = []
    for idx, context in enumerate(contexts):
        first = context[0]
        candidates = set(unknown)
        if first is None:
            candidates.update(range(idx))
            unknown.append(idx)
        else:
            for glyph in first:
                candidates.update(by_glyph[glyph])
                by_glyph[glyph].append(idx)
        for prev in sorted(candidates):
            ra, rb = (find(prev), find(idx))
            if ra == rb:
                continue
            earlier = contexts[prev]
            disjoint = any((earlier[position] is not None and context[position] is not None and earlier[position].isdisjoint(context[position]) for position in earlier.keys() & context.keys()))
            if not disjoint:
                parent[rb] = ra
    comp_indices: Dict[int, List[int]] = {}
    for idx in range(len(rule_lines)):
        comp_indices.setdefault(find(idx), []).append(idx)
    chunks: List[List[int]] = []
    current: List[int] = []
    for indices in comp_indices.values():
        if len(indices) > max_rules:
            raise ValueError(f'Lookup {name} has a single overlapping rule component of {len(indices)} rules exceeding max_rules={max_rules}')
        if current and len(current) + len(indices) > max_rules:
            chunks.append(sorted(current))
            current = []
        current.extend(indices)
    if current:
        chunks.append(sorted(current))
    lines: List[str] = []
    for chunk_index, indices in enumerate(chunks):
        chunk_name = name if chunk_index == 0 else f'{name}_p{chunk_index + 1}'
        if chunk_index > 0:
            lines.append('')
        lines.append(f'lookup {chunk_name} useExtension {{')
        lines.append(f'lookupflag {lookupflag};')
        lines.extend((rule_lines[idx] for idx in indices))
        lines.append(f'}} {chunk_name};')
    return lines

def _sorted_rule_lines(bucket: Sequence[Tuple[Tuple[object, ...], str]]) -> List[str]:
    """One lookup's rules in the two-sided specificity order the header claims."""
    return [rule for _, rule in sorted(bucket, key=lambda item: item[0])]

def _compact_contextual_lookups(text, shipping, stats, *, allow_nonadjacent=False):
    """Exact unions; a moved alternative must be disjoint from crossed rules."""
    from fontTools.feaLib import ast
    from fontTools.feaLib.parser import Parser
    tree = Parser(StringIO(text), glyphNames=shipping, followIncludes=False).parse()
    lines = text.splitlines(keepends=True)

    def match(statement):
        if isinstance(statement, ast.ChainContextPosStatement):
            glyphs = statement.glyphs
            action = tuple((tuple((lookup.name for lookup in lookups or ())) for lookups in statement.lookups))
        elif isinstance(statement, ast.SinglePosStatement) and (statement.prefix or statement.suffix or statement.forceChain):
            glyphs = [glyph for glyph, _ in statement.pos]
            action = tuple((value.asFea() if value is not None else None for _, value in statement.pos))
        else:
            return None
        return _contextual_match_identity(type(statement).__name__, [slot.glyphSet() for slot in statement.prefix], [slot.glyphSet() for slot in glyphs], [slot.glyphSet() for slot in statement.suffix], action)

    def rewrite(statement):
        index = statement.location.line - 1
        original = lines[index]
        if not original.lstrip().startswith('pos ') or original.count(';') != 1:
            raise ValueError('contextual compaction requires one generated positioning statement per line')
        lines[index] = original[:len(original) - len(original.lstrip())] + statement.asFea() + original.split(';', 1)[1]

    def remove(statement):
        index = statement.location.line - 1
        comment = lines[index].split(';', 1)[1].strip()
        lines[index] = comment + '\n' if comment else '\n'

    def visit(block):
        previous, seen = (None, set())
        contextual = []
        runs, run = ({}, 0)
        for statement in block.statements:
            if isinstance(statement, ast.Comment):
                continue
            if isinstance(statement, (ast.LookupBlock, ast.FeatureBlock)):
                visit(statement)
            current = match(statement)
            if current is None:
                previous, seen = (None, set())
                run += 1
                continue
            contextual.append(statement)
            runs[id(statement)] = run
            shape, slots = current
            identity = (shape, slots)
            if identity in seen:
                remove(statement)
                stats.compaction_duplicates += 1
                continue
            seen.add(identity)
            if previous is not None:
                earlier, earlier_shape, earlier_slots = previous
                different = [i for i, (a, b) in enumerate(zip(earlier_slots, slots)) if a != b]
                if shape == earlier_shape and len(different) == 1:
                    slot = different[0]
                    union = ast.GlyphClass(sorted(earlier_slots[slot] | slots[slot]))
                    start, count = (len(earlier.prefix), len(earlier.glyphs) if isinstance(earlier, ast.ChainContextPosStatement) else len(earlier.pos))
                    if slot < start:
                        earlier.prefix[slot] = union
                    elif slot >= start + count:
                        earlier.suffix[slot - start - count] = union
                    elif isinstance(earlier, ast.ChainContextPosStatement):
                        earlier.glyphs[slot - start] = union
                    else:
                        _, value = earlier.pos[slot - start]
                        earlier.pos[slot - start] = (union, value)
                    rewrite(earlier)
                    remove(statement)
                    stats.compaction_merged += 1
                    updated = list(earlier_slots)
                    updated[slot] |= slots[slot]
                    previous = (earlier, shape, tuple(updated))
                    seen.add((shape, tuple(updated)))
                    continue
            previous = (statement, shape, slots)
        alive = [item for item in contextual if lines[item.location.line - 1].lstrip().startswith('pos ')]
        matches = {id(item): match(item) for item in alive}

        def overlaps(left, right):
            left_shape, left_slots = matches[id(left)]
            right_shape, right_slots = matches[id(right)]
            a = {i - left_shape[1]: glyphs for i, glyphs in enumerate(left_slots)}
            b = {i - right_shape[1]: glyphs for i, glyphs in enumerate(right_slots)}
            return all((a[i] & b[i] for i in a.keys() & b.keys()))
        for index, earlier in enumerate(alive if allow_nonadjacent else []):
            if not lines[earlier.location.line - 1].lstrip().startswith('pos '):
                continue
            for later_index in range(index + 1, len(alive)):
                later = alive[later_index]
                if runs[id(earlier)] != runs[id(later)]:
                    break
                if not lines[later.location.line - 1].lstrip().startswith('pos '):
                    continue
                earlier_shape, earlier_slots = matches[id(earlier)]
                shape, slots = matches[id(later)]
                if shape != earlier_shape:
                    continue
                different = [i for i, (a, b) in enumerate(zip(earlier_slots, slots)) if a != b]
                if len(different) != 1:
                    continue
                crossed = [item for item in alive[index + 1:later_index] if lines[item.location.line - 1].lstrip().startswith('pos ')]
                if any((overlaps(later, item) for item in crossed)):
                    continue
                slot = different[0]
                union = ast.GlyphClass(sorted(earlier_slots[slot] | slots[slot]))
                start, count = earlier_shape[1:3]
                if slot < start:
                    earlier.prefix[slot] = union
                elif slot >= start + count:
                    earlier.suffix[slot - start - count] = union
                elif isinstance(earlier, ast.ChainContextPosStatement):
                    earlier.glyphs[slot - start] = union
                else:
                    _, value = earlier.pos[slot - start]
                    earlier.pos[slot - start] = (union, value)
                rewrite(earlier)
                matches[id(earlier)] = match(earlier)
                remove(later)
                stats.compaction_merged += 1
        if isinstance(block, ast.LookupBlock) and contextual:
            stats.compaction_counts[block.name] = (len(contextual), sum((lines[statement.location.line - 1].lstrip().startswith('pos ') for statement in contextual)))
    visit(tree)
    return ''.join(lines)

def contextual_emission_diagnostics(text, shipping):
    """Source counts, explicitly separate from measured compiled GPOS costs."""
    from collections import Counter
    from fontTools.feaLib import ast
    from fontTools.feaLib.parser import Parser
    tree = Parser(StringIO(text), glyphNames=shipping, followIncludes=False).parse()
    lookups = {}

    def visit(block):
        for item in block.statements:
            if isinstance(item, ast.LookupBlock):
                lengths, references = (Counter(), Counter())
                rules = 0
                for rule in item.statements:
                    if isinstance(rule, ast.ChainContextPosStatement):
                        rules += 1
                        lengths[len(rule.prefix) + len(rule.glyphs) + len(rule.suffix)] += 1
                        for at in rule.lookups:
                            references.update((lookup.name for lookup in at or ()))
                    elif isinstance(rule, ast.SinglePosStatement):
                        rules += 1
                        lengths[len(rule.prefix) + len(rule.pos) + len(rule.suffix)] += 1
                lookups[item.name] = {'positioning_rules': rules, 'sequence_lengths': dict(sorted(lengths.items())), 'references': dict(sorted(references.items()))}
                visit(item)
            elif isinstance(item, ast.FeatureBlock):
                visit(item)
    visit(tree)
    return {'lookups': lookups, 'helper_lookups': sum((name.startswith('CKERN_VALUE_') for name in lookups)), 'helper_references': sum((count for row in lookups.values() for name, count in row['references'].items() if name.startswith('CKERN_VALUE_'))), 'note': 'Source counts; use --check-built-font for serialized GPOS costs and formats.'}

def format_contextual_rule_output(candidate, groups, shipping, **kwargs):
    """Return one rule's actual emission and diagnostics, without writing an artifact."""
    if candidate.get('valueInvalid'):
        return ((), ('The stored positioning value is unreadable',))
    text, stats = emit_ckern_fea({'schemaVersion': CONTEXTUAL_KERN_SCHEMA_VERSION, 'candidates': [candidate]}, groups, shipping, ufo_name='authoring preview', **kwargs)
    diagnostics = tuple((line for line in format_stats(stats) if line.startswith('  dropped ')))
    if not stats.rules:
        return ((), diagnostics or ('The rule has no emittable form',))
    lines = tuple((line for line in text.splitlines() if line.startswith(('@', 'feature ', 'lookup ', 'lookupflag ', 'pos ', '} '))))
    carriers = tuple((f'# value carrier: slot {index}, {token}' for index, token in stats.value_carriers.values()))
    return (carriers + lines, diagnostics)

def _kern_rounding_fingerprints(ufo_path):
    from ..io.fea_parse import _read_fea_with_includes
    from ..io.goadb_parser import build_production_to_unicode, load_active_goadb_production_names
    ufo_path = ufo_path.resolve()
    root = ufo_path.parent
    lib_path = ufo_path / 'lib.plist'
    goadb_path = root / 'GlyphOrderAndAliasDB'
    paths = {lib_path, goadb_path, *(ufo_path / name for name in ('groups.plist', 'kerning.plist', 'features.fea'))}
    entry = ufo_path / 'features.fea'
    if entry.is_file():
        resolved, missing = (set(), [])
        _read_fea_with_includes(entry, resolve_includes=True, resolved=resolved, missing=missing)
        missing = _missing_mark_input_includes(ufo_path, missing)
        if missing:
            raise ValueError(f'Cannot fingerprint missing FEA inputs: {missing}')
        paths.update(map(Path, resolved))
    outside = sorted((str(path) for path in paths if not path.is_relative_to(root)))
    if outside:
        raise ValueError(f'Kerning inputs must be inside {root}: {outside}')
    fingerprints = {}
    for path in sorted(paths):
        if not path.is_file():
            continue
        if path == lib_path:
            data = plistlib.dumps(load_contextual_document(ufo_path))
        elif path == goadb_path:
            data = plistlib.dumps({'shipping': sorted(load_active_goadb_production_names(path)), 'unicode': build_production_to_unicode(path)})
        else:
            data = path.read_bytes()
        fingerprints[str(path.relative_to(root))] = hashlib.sha256(data).hexdigest()
    return fingerprints

def _missing_mark_input_includes(ufo_path: Path, paths: Sequence[str]) -> List[str]:
    """Missing authored inputs, excluding only this UFO's generated kern siblings."""
    generated = {(ufo_path.parent / name).resolve() for name in ('kern.fea', OUTPUT_NAME, PRELUDE_NAME, 'alef-ef-ctx.fea')}
    return [path for path in paths if Path(path).resolve() not in generated]

def _fea_marks_and_classes(ufo_path: Path) -> Tuple[Set[str], Dict[str, Set[str]]]:
    """``(every markClass glyph, markClass -> its glyphs)`` from the UFO's FEA.

    One parse, two answers off the same file: the flat union is what
    ``IgnoreMarks`` skips, and the map validates readable mark membership
    (``KERN_FEATURE_WRITER_SPEC.md`` §10.2.1). Rule-derived filters use that
    same inventory rather than borrowing a markClass's wider membership.

    **A parse failure raises.** Not knowing what a mark is is not a per-rule
    fact, so the context-expansion budget's drop-and-report policy
    does not cover it: the alternative is a build that silently emits every
    mark-bearing rule as unmatchable. No ``features.fea`` at all is a different
    answer — with no FEA there are no ``markClass`` statements and nothing is a
    mark.
    """
    fea_path = ufo_path / 'features.fea'
    if not fea_path.is_file():
        return (set(), {})
    fea = parse_fea(fea_path, resolve_includes=True)
    missing = _missing_mark_input_includes(ufo_path, fea.includes_missing)
    if missing:
        raise ValueError(f'cannot read markClass FEA includes: {missing}')
    return ({str(g) for g in fea.mark_class_glyphs}, {str(name): {str(g) for g in members} for name, members in fea.mark_class_members.items()})

def format_stats(stats: CKernStats, *, verbose: bool=True) -> Iterable[str]:
    packing = stats.emission_diagnostics.get('authored_packing')
    if packing is not None and (not packing.get('enabled')):
        yield f"warning: authored mark-blind packing unavailable: {packing['reason']}"
    if stats.source_padding.get('reason'):
        reason = ' '.join(stats.source_padding['reason'].split())
        yield f'warning: source padding analysis unavailable; retaining full padding: {reason}'
    elif stats.source_padding.get('enabled'):
        yield f"source padding: {stats.source_padding['variants_omitted']} variants omitted; {stats.source_padding['padding_positions_narrowed']} padding positions narrowed"
    for first, second in stats.pair_path_proof_limits:
        yield f'warning: context proof budget reached for {first}/{second}; retaining detector chain'
    for first, second in stats.rounding_proof_limits:
        yield f'warning: rounding differences remain unproved for {first}/{second}'
    for first, second, index in stats.redundancy_proof_limits:
        yield f'warning: redundancy proof budget reached for {first}/{second}/{index}; retaining rule'
    if not verbose:
        for reason, items in (('retired first sides', stats.dropped_first), ('retired second sides', stats.dropped_second), ('dead context tokens', stats.dropped_token), ('unemittable mark rules', stats.dropped_mark), ('over-budget candidates', stats.over_budget), ('corpus shaping/measurement disagreements', stats.yb_disagreements), ('YB largest-value fallbacks', stats.yb_fallbacks), ('proof specimens without KPLU boundaries', stats.proof_kplu_unavailable)):
            if items:
                yield f'warning: {len(items)} {reason}; use --verbose for details'
        return
    yield f'ckern.fea: {stats.rules} contextual rules, {stats.ekern_classes} EKERN_* bands, {stats.first_classes} kern1 classes'
    yield ('  YB rules: ' + ', '.join((f'{k}={v}' for k, v in sorted(stats.yb_buckets.items()))) + f'; alef swaps={stats.alef_swaps}; skipped={stats.yb_skipped}; ' + f'shaping/measurement disagreements={len(stats.yb_disagreements)}; ' + f'largest-value fallbacks={len(stats.yb_fallbacks)}')
    for key in stats.yb_fallbacks:
        yield f'  YB largest-value fallback: {key}'
    for detail in stats.yb_disagreements:
        yield f'  corpus word skipped: {detail}'
    if stats.proof_uncovered:
        yield f'  proof rules without selected examples: {len(stats.proof_uncovered)}; use --proof-uncovered to list'
    for label in stats.proof_kplu_unavailable:
        yield f'  proof specimen has no representable KPLU boundary: {label}'
    if stats.dropped_first:
        yield (f'  dropped {len(stats.dropped_first)} retired first side(s): ' + ', '.join(sorted(set(stats.dropped_first))))
    if stats.dropped_second:
        yield (f'  dropped {len(stats.dropped_second)} retired second side(s): ' + ', '.join(sorted(set(stats.dropped_second))))
    if stats.dropped_token:
        yield (f'  dropped {len(stats.dropped_token)} rule(s) on dead context token(s): ' + ', '.join(sorted(set(stats.dropped_token))))
    if stats.mark_visible_rules:
        yield (f'  routed {sum(stats.mark_visible_rules.values())} mark-bearing rule(s) into {len(stats.mark_visible_rules)} mark-visible lookup(s): ' + ', '.join((f'{name} ({count})' for name, count in stats.mark_visible_rules.items())))
    if stats.dropped_mark:
        yield (f'  dropped {len(stats.dropped_mark)} mark-bearing rule(s) with no emittable form — a mark in no markClass the writer could read cannot be made visible by any filtering set, or no base in the sequence can carry the value; the authored rule stays in the UFO: ' + '; '.join(stats.dropped_mark))
    if stats.over_budget:
        yield (f'  dropped {len(stats.over_budget)} candidate(s) over the context budget ({MAX_CONTEXT_TOKENS} tokens, {MAX_CONTEXT_GLYPHS} glyphs): ' + ', '.join(stats.over_budget))

_NOMINAL_RE = re.compile('^EKERN_(-?\\d+)(?:_(\\d+))?(_F)?$')
_EKERN_LABEL_RE = re.compile('^EKERN_[A-Za-z0-9._-]*$')

def _nominal_sort_key(label: str) -> Tuple[float, int, bool]:
    """Sort by nominal, then by collision suffix (buckets.ekern_label appends
    "_2", "_3", ... when two bands round to the same integer nominal) -- so
    EKERN_10 and EKERN_10_2 land next to each other in a deterministic order
    instead of both collapsing to the same (0.0) key on a no-match."""
    m = _NOMINAL_RE.match(label)
    if not m:
        return (0.0, 0, False)
    suffix = int(m.group(2)) if m.group(2) else 0
    return (float(m.group(1)), suffix, bool(m.group(3)))

def format_band_line(label: str, members: List[str]) -> str:
    at_name = label if label.startswith('@') else f'@{label}'
    body = ' '.join(members)
    return f'{at_name} = [ {body} ]; # ekern'

def _validate_class_members(label: str, members: object) -> List[str]:
    """Require a non-empty list[str] -- reject a plist <string> or any other
    shape that ``list(v)`` would silently accept (e.g. ``"ab"`` exploding
    into one-character "glyph names" ``["a", "b"]``)."""
    if not isinstance(members, list):
        raise SystemExit(f'EKERN_* class {label!r} must be a list of glyph names, got {type(members).__name__}: {members!r}')
    if not members:
        raise SystemExit(f'empty member list for {label}')
    for m in members:
        if not isinstance(m, str):
            raise SystemExit(f'EKERN_* class {label!r} member must be a string, got {type(m).__name__}: {m!r}')
    return members

def _validate_class_label(label: object) -> str:
    """Require an exported class label to be an ``EKERN_*`` name FEA can parse.

    Hand-authored band names are admitted. What is not admitted is a name FEA
    cannot read back: ``+`` is outside the glyph class name charset and ``;``
    terminates the statement mid-name, corrupting the rest of the file."""
    if not isinstance(label, str):
        raise SystemExit(f'EKERN_* class label must be a string, got {type(label).__name__}: {label!r}')
    bare_label = label[1:] if label.startswith('@') else label
    if not bare_label.startswith('EKERN_'):
        raise SystemExit(f'exported class label must use the EKERN_* namespace, got {label!r}')
    if not _EKERN_LABEL_RE.fullmatch(bare_label):
        raise SystemExit(f'EKERN_* class label must use only characters FEA allows in a glyph class name (letters, digits, underscore, period, hyphen), got {label!r}')
    return bare_label

def _validate_classes_container(classes: object, source_desc: str) -> Dict[str, object]:
    """Require a dict top level -- reject a JSON/plist top level that isn't
    an object (e.g. a bare list), which would otherwise reach ``.items()``
    and raise a raw ``AttributeError`` instead of a clear error."""
    if not isinstance(classes, dict):
        raise SystemExit(f'{source_desc} must be a JSON/plist object (label -> glyph list), got {type(classes).__name__}: {classes!r}')
    return classes
DEFAULT_SOURCE_NOTE = 'groups.plist (font.groups) — source for elevation-band membership.'

def emit_ekern_fea(classes: Dict[str, List[str]], *, source: str=DEFAULT_SOURCE_NOTE, regen_cmd: str='python -m scripts.kern.nastaliq_ekern.emit_ekern_fea_cli') -> str:
    """FEA class lines for *classes*, with *source* named in the header.

    *source* exists because the writer has two callers with different provenance
    and the header must not lie about which one ran: this CLI exports
    ``groups.plist``, while the panel's Export button (panel spec §4.2) exports the
    **draft** partition its controls describe, which may never have been applied.
    A designer who re-imports the file months later reads that line to know which
    it is.
    """
    classes = _validate_classes_container(classes, 'emit_ekern_fea() classes')
    for label, members in classes.items():
        _validate_class_label(label)
        _validate_class_members(label, members)
    header = f'# Ekern elevation bands — static rise, adaptive-max-spread banding\n# Normative (approved band set and its maxSpread): elevation-band specification\n# Source of this export: {source}\n# Role: import/export file for the elevation-kerning panel, on explicit user action.\n#       NOT a build input and NOT auto-regenerated.\n#       The compiled projection is ckern.fea, owned by ckernFeatureWriter.\n# Re-export: {regen_cmd}\n'
    lines = [format_band_line(label, members) for label, members in sorted(classes.items(), key=lambda kv: _nominal_sort_key(kv[0]))]
    return header + '\n'.join(lines) + '\n'

def load_ekern_classes_from_groups(ufo_path: Path) -> Dict[str, List[str]]:
    groups_path = ufo_path / 'groups.plist'
    if not groups_path.is_file():
        return {}
    groups = plistlib.loads(groups_path.read_bytes())
    groups = _validate_classes_container(groups, str(groups_path))
    return {str(k): _validate_class_members(str(k), v) for k, v in groups.items() if str(k).startswith('EKERN_')}
