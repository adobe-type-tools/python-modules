"""Pure contextual-kern slot validation and derived pair-path indexing.

The stored format is ``com.adobe.type.cKern`` at ``schemaVersion`` 1
(``CONTEXTUAL_KERNING_SLOTS.md``); the retired ``com.contextualKerning``
schema-3 key is read only by the explicit namespace migrator.

This module has no loader, writer, RoboFont, plist, or filesystem
dependency.  It enforces the slot-document invariants in
``CONTEXTUAL_KERNING_SLOTS.md`` §§1.1-1.4 and exposes the derived, in-memory
pair-path index.

Two dispositions, one rule implementation, two entry points
(``CONTEXTUAL_KERNING_SPEC.md`` §2.8 — the validation tiers):
``analyze_ckern_document`` returns the issues as data, for RA's conflict
sheet; ``validate_ckern_document`` raises on the first of them, for a
headless writer or emitter that must refuse.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/ckern_model.py
This module is intentionally vendored between the repo tree and the RelationsAdjust.roboFontExt bundle so the extension installs standalone in RoboFont while the CLI/tests still exercise the same logic. Keep both sides in sync.
This is the editable copy. Re-run tools/sync_bundle_mirrors.py in relations-adjust-rf-ext after changing it.
"""
from __future__ import annotations
from dataclasses import dataclass
from math import isfinite
from typing import Any, Callable, Dict, Iterable, Mapping, Tuple
CONTEXTUAL_KERN_LIB_KEY = 'com.adobe.type.cKern'
CONTEXTUAL_KERN_SCHEMA_VERSION = 1
LEGACY_CONTEXTUAL_KERN_LIB_KEY = 'com.contextualKerning'
LEGACY_CONTEXTUAL_KERN_SCHEMA_VERSION = 3
NAMESPACE_MIGRATION_COMMAND = 'restore migrate_lib_plist() from scripts/lib/ufo_lib_namespace_migration.py at commit cb101e5c5'
CONTEXTUAL_KERN_CANDIDATES_KEY = 'candidates'
DERIVED_PAIR_PATH_INDEX_KEY = 'pairPathIndex'
INVALID_DOCUMENT = 'invalid-document'
INVALID_CANDIDATE = 'invalid-candidate'
DUPLICATE_RULE_SIGNATURE = 'duplicate-rule-signature'
_SCHEMA_VERSION_KEY = 'schemaVersion'
_SLOTS_KEY = 'slots'
_KERN1_INDEX_KEY = 'kern1Index'
_KERN2_INDEX_KEY = 'kern2Index'
_VALUE_KEY = 'value'
_VALUE_INVALID_KEY = 'valueInvalid'
_PROMOTION_SOURCE_SPAN_KEY = 'promotionSourceSpan'
_VALUE_FIELDS = frozenset({'xPlacement', 'yPlacement', 'xAdvance', 'yAdvance'})
_CANDIDATE_FIELDS = frozenset({_SLOTS_KEY, _KERN1_INDEX_KEY, _KERN2_INDEX_KEY, _VALUE_KEY, _VALUE_INVALID_KEY})
TokenPredicate = Callable[[str], bool]
PairPath = Tuple[str, str]
RuleSignature = Tuple[Tuple[str, ...], int, int]

class CKernValidationError(ValueError):
    """The in-memory document violates a contextual-kern storage invariant."""

class LibNamespaceError(ValueError):
    """A lib holds a retired namespace key, alone or beside its replacement."""

def is_ckern_schema_version(value: Any) -> bool:
    """True only for the integer current version; ``True`` is not ``1``."""
    return type(value) is int and value == CONTEXTUAL_KERN_SCHEMA_VERSION

def require_current_lib_namespace(lib: Mapping[str, Any], key: str, legacy_key: str) -> None:
    """Refuse a lib that still holds *legacy_key*, before any absent-key default.

    Ordinary readers call this before reading *key*.  The legacy payload is
    never read here: its presence alone is the refusal, so legacy data cannot
    look absent and be replaced by an empty store.  Both keys together refuse
    too, even when their payloads look equal.
    """
    if legacy_key not in lib:
        return
    if key in lib:
        raise LibNamespaceError(f'lib holds both {legacy_key} and {key}; refusing to choose one. Review the partial migration before any further use.')
    raise LibNamespaceError(f'lib holds retired key {legacy_key}; ordinary readers accept only {key}. Migrate explicitly: {NAMESPACE_MIGRATION_COMMAND}')

def ckern_lib_payload(lib: Mapping[str, Any] | None) -> Any:
    """The raw ``com.adobe.type.cKern`` payload, or ``None`` when absent.

    Raises :class:`LibNamespaceError` when the retired key is present.
    """
    if not lib:
        return None
    require_current_lib_namespace(lib, CONTEXTUAL_KERN_LIB_KEY, LEGACY_CONTEXTUAL_KERN_LIB_KEY)
    return lib.get(CONTEXTUAL_KERN_LIB_KEY)

@dataclass(frozen=True)
class CKernIssue:
    """One violation, as data rather than as a raised error.

    ``positions`` and ``values`` are populated only for
    ``DUPLICATE_RULE_SIGNATURE``, where the conflict sheet needs both sequence
    positions and both numbers to let the author pick a survivor
    (``CONTEXTUAL_KERNING_SLOTS.md`` §1.3).
    """
    code: str
    message: str
    sequence_index: int | None = None
    pair_path: PairPath | None = None
    positions: Tuple[int, ...] = ()
    values: Tuple[Any, ...] = ()

@dataclass(frozen=True, order=True)
class CandidateSnapshotPosition:
    """A position valid only for the canonical sequence snapshot indexed.

    Rebuild the pair-path index after every insertion, deletion, or reorder.
    This is deliberately not a candidate identity and must not be persisted.
    """
    sequence_index: int

def analyze_ckern_document(document: Mapping[str, Any], *, token_is_valid: TokenPredicate | None=None, is_mark_token: TokenPredicate | None=None) -> Tuple[CKernIssue, ...]:
    """Every schema violation in an in-memory document, in document order.

    This is the lower-level half of the validation boundary: it reports, and the
    caller decides.  One issue per offending candidate — the message names the
    first violation found on it, the way the raising path always has.

    ``token_is_valid`` lets the active policy supply its shipping-glyph/group
    grammar.  Its absence deliberately means only a non-empty string is
    required.  ``is_mark_token`` is needed only for non-adjacent pair roles:
    all interior slots must then be marks.
    """
    try:
        if not isinstance(document, Mapping):
            raise CKernValidationError('contextual-kern document is not a mapping')
        _validate_document_keys(document)
        _validate_document_version(document)
        candidates = document.get(CONTEXTUAL_KERN_CANDIDATES_KEY)
        if not isinstance(candidates, list):
            raise CKernValidationError('contextual-kern document candidates is not a list')
    except CKernValidationError as error:
        return (CKernIssue(code=INVALID_DOCUMENT, message=str(error)),)
    predicate = token_is_valid or _is_nonempty_string
    issues: list[CKernIssue] = []
    first_seen: Dict[RuleSignature, int] = {}
    for sequence_index, candidate in enumerate(candidates):
        try:
            signature = _validate_candidate(candidate, sequence_index, token_is_valid=predicate, is_mark_token=is_mark_token)
        except CKernValidationError as error:
            issues.append(CKernIssue(code=INVALID_CANDIDATE, message=str(error), sequence_index=sequence_index))
            continue
        earlier = first_seen.setdefault(signature, sequence_index)
        if earlier != sequence_index:
            slots, kern1_index, kern2_index = signature
            issues.append(CKernIssue(code=DUPLICATE_RULE_SIGNATURE, message=f'contextual-kern candidate {sequence_index} repeats the rule signature of candidate {earlier}', sequence_index=sequence_index, pair_path=(slots[kern1_index], slots[kern2_index]), positions=(earlier, sequence_index), values=(candidates[earlier].get(_VALUE_KEY), candidate.get(_VALUE_KEY))))
    return tuple(issues)

def validate_ckern_document(document: Mapping[str, Any], *, token_is_valid: TokenPredicate | None=None, is_mark_token: TokenPredicate | None=None) -> None:
    """Refuse an in-memory contextual-kern document any writer or emitter must refuse.

    The strict half of the validation boundary.  It raises rather than returning a
    report so that a headless caller cannot stay unsafe by ignoring one.
    """
    issues = analyze_ckern_document(document, token_is_valid=token_is_valid, is_mark_token=is_mark_token)
    if issues:
        raise CKernValidationError(issues[0].message)

@dataclass(frozen=True)
class SlotView:
    """One candidate's slot sequence, split at the two pair roles.

    The schema-3 replacement for reading ``beforeContext``/``afterContext`` off
    a schema-2 candidate.  It carries *interior* as well, which is the half the
    retired pair tree could not hold: the pair endpoints need not be adjacent,
    and every slot strictly between them is a mark
    (``CONTEXTUAL_KERNING_SLOTS.md`` §1.3).  Reading context through this view
    is what keeps a reader from seeing a sequence one slot short of the
    authored one.
    """
    sequence_index: int
    first: str
    second: str
    before: Tuple[str, ...]
    interior: Tuple[str, ...]
    after: Tuple[str, ...]

    @property
    def pair_path(self) -> PairPath:
        return (self.first, self.second)

    @property
    def slots(self) -> Tuple[str, ...]:
        return self.before + (self.first,) + self.interior + (self.second,) + self.after

    @property
    def is_adjacent(self) -> bool:
        return not self.interior

    @property
    def context_tokens(self) -> Tuple[str, ...]:
        """Every slot that is not a pair role, in authored order."""
        return self.before + self.interior + self.after

def candidate_slot_parts(candidate: Mapping[str, Any], ordinal: int) -> Tuple[list[Any], int, int]:
    """``(slots, kern1Index, kern2Index)`` with the index invariants enforced."""
    slots = candidate.get(_SLOTS_KEY)
    kern1 = candidate.get(_KERN1_INDEX_KEY)
    kern2 = candidate.get(_KERN2_INDEX_KEY)
    if not isinstance(slots, list):
        raise CKernValidationError(f'contextual-kern candidate {ordinal} slots are not a list')
    if isinstance(kern1, bool) or isinstance(kern2, bool) or (not isinstance(kern1, int)) or (not isinstance(kern2, int)) or (not 0 <= kern1 < kern2 < len(slots)):
        raise CKernValidationError(f'contextual-kern candidate {ordinal} has invalid kern pair indices')
    return (slots, kern1, kern2)

def slot_view(candidate: Mapping[str, Any], sequence_index: int) -> SlotView:
    """Split one candidate's slots at its two pair roles."""
    slots, kern1, kern2 = candidate_slot_parts(candidate, sequence_index)
    return SlotView(sequence_index=sequence_index, first=str(slots[kern1]), second=str(slots[kern2]), before=tuple((str(token) for token in slots[:kern1])), interior=tuple((str(token) for token in slots[kern1 + 1:kern2])), after=tuple((str(token) for token in slots[kern2 + 1:])))

def slot_views(document: Mapping[str, Any]) -> Tuple[SlotView, ...]:
    """Every candidate's slot view, in canonical sequence order."""
    candidates = document.get(CONTEXTUAL_KERN_CANDIDATES_KEY)
    if not isinstance(candidates, list):
        raise CKernValidationError(f'contextual-kern document {CONTEXTUAL_KERN_CANDIDATES_KEY!r} is not a candidate list')
    views = []
    for sequence_index, candidate in enumerate(candidates):
        if not isinstance(candidate, Mapping):
            raise CKernValidationError(f'contextual-kern candidate {sequence_index} is not a mapping')
        views.append(slot_view(candidate, sequence_index))
    return tuple(views)

def group_by_pair_path(document: Mapping[str, Any]) -> Dict[PairPath, Tuple[Tuple[Mapping[str, Any], SlotView], ...]]:
    """Candidates grouped by pair path, each keeping its slot view.

    Pair-path grouping is what emission and the priority tiers are stated over
    (``CONTEXTUAL_KERNING_SPEC.md``), and it is a *derived* view of the
    canonical sequence rather than a stored tree — the distinction that
    retiring schema 2 turns on.  Groups keep first-appearance order and each
    group keeps sequence order, so array order is still application priority.
    """
    candidates = document.get(CONTEXTUAL_KERN_CANDIDATES_KEY)
    if not isinstance(candidates, list):
        raise CKernValidationError(f'contextual-kern document {CONTEXTUAL_KERN_CANDIDATES_KEY!r} is not a candidate list')
    grouped: Dict[PairPath, list] = {}
    for view in slot_views(document):
        grouped.setdefault(view.pair_path, []).append((candidates[view.sequence_index], view))
    return {path: tuple(entries) for path, entries in grouped.items()}

def build_pair_path_index(document: Mapping[str, Any], *, token_is_valid: TokenPredicate | None=None, is_mark_token: TokenPredicate | None=None) -> Dict[PairPath, Tuple[CandidateSnapshotPosition, ...]]:
    """Regenerate the non-persisted pair-path index from canonical order.

    The returned positions identify entries in the exact
    ``document["candidates"]`` sequence just indexed.  They never own candidate
    data, so callers cannot mutate the index into a second authority or change
    per-pair priority independently of the sequence.

    A duplicate rule signature does **not** stop the index: that document loads
    in RA with both candidates and both values intact, and the index is what
    lists them for the conflict sheet.  Anything else raises.
    """
    blocking = [issue for issue in analyze_ckern_document(document, token_is_valid=token_is_valid, is_mark_token=is_mark_token) if issue.code != DUPLICATE_RULE_SIGNATURE]
    if blocking:
        raise CKernValidationError(blocking[0].message)
    candidates = document.get(CONTEXTUAL_KERN_CANDIDATES_KEY)
    if not isinstance(candidates, list):
        raise CKernValidationError(f'contextual-kern document {CONTEXTUAL_KERN_CANDIDATES_KEY!r} is not a candidate list')
    groups: Dict[PairPath, list[CandidateSnapshotPosition]] = {}
    for sequence_index, candidate in enumerate(candidates):
        slots = candidate[_SLOTS_KEY]
        pair_path = (slots[candidate[_KERN1_INDEX_KEY]], slots[candidate[_KERN2_INDEX_KEY]])
        groups.setdefault(pair_path, []).append(CandidateSnapshotPosition(sequence_index))
    return {path: tuple(references) for path, references in groups.items()}

def candidate_rule_signature(candidate: Mapping[str, Any]) -> RuleSignature:
    """The candidate identity: ordered slots and the two pair-role indices.

    Call this only after slot-document validation. ``value`` is deliberately not
    part of the identity, so a conflicting value does not identify another rule.
    """
    return (tuple(candidate[_SLOTS_KEY]), candidate[_KERN1_INDEX_KEY], candidate[_KERN2_INDEX_KEY])

def _validate_document_version(document: Mapping[str, Any]) -> None:
    """The namespace version check, kept apart from the slot invariants."""
    if not is_ckern_schema_version(document.get(_SCHEMA_VERSION_KEY)):
        raise CKernValidationError(f'{CONTEXTUAL_KERN_LIB_KEY} document must declare schemaVersion {CONTEXTUAL_KERN_SCHEMA_VERSION}')

def _validate_document_keys(document: Mapping[str, Any]) -> None:
    keys = set(document)
    if DERIVED_PAIR_PATH_INDEX_KEY in keys:
        raise CKernValidationError('contextual-kern document persists forbidden derived pairPathIndex')
    if 'compensations' in keys:
        raise CKernValidationError('Stored automatic compensations are unsupported; the document must be reviewed without discarding its positioning data')
    unexpected = keys - {_SCHEMA_VERSION_KEY, CONTEXTUAL_KERN_CANDIDATES_KEY}
    if unexpected:
        raise CKernValidationError(f'contextual-kern document has forbidden stored key(s): {sorted(unexpected)!r}')

def _validate_candidate(candidate: Any, sequence_index: int, *, token_is_valid: TokenPredicate, is_mark_token: TokenPredicate | None) -> RuleSignature:
    prefix = f'contextual-kern candidate {sequence_index}'
    if not isinstance(candidate, Mapping):
        raise CKernValidationError(f'{prefix} is not a mapping')
    if _PROMOTION_SOURCE_SPAN_KEY in candidate:
        raise CKernValidationError(f'{prefix} carries forbidden promotionSourceSpan')
    missing = {_SLOTS_KEY, _KERN1_INDEX_KEY, _KERN2_INDEX_KEY, _VALUE_KEY} - set(candidate)
    if missing:
        raise CKernValidationError(f'{prefix} is missing required key(s): {sorted(missing)!r}')
    retired_mark_keys = {'markAbove', 'markBelow'} & set(candidate)
    if retired_mark_keys:
        key = sorted(retired_mark_keys)[0]
        raise CKernValidationError(f'{prefix} {key} is retired; if the rule should match that glyph, put it in slots at the correct position relative to kern1Index/kern2Index; remove the {key} key regardless')
    unexpected = set(candidate) - _CANDIDATE_FIELDS
    if unexpected:
        raise CKernValidationError(f'{prefix} has forbidden stored key(s): {sorted(unexpected)!r}')
    slots = candidate[_SLOTS_KEY]
    if not isinstance(slots, list) or len(slots) < 3:
        raise CKernValidationError(f'{prefix} slots must be a list of at least 3 tokens')
    for slot_index, token in enumerate(slots):
        if not _is_nonempty_string(token) or not token_is_valid(token):
            raise CKernValidationError(f'{prefix} slot {slot_index} is not a valid context token')
    kern1_index = _validate_index(candidate, _KERN1_INDEX_KEY, prefix)
    kern2_index = _validate_index(candidate, _KERN2_INDEX_KEY, prefix)
    if not 0 <= kern1_index < kern2_index < len(slots):
        raise CKernValidationError(f'{prefix} has invalid pair-role indices')
    if kern2_index > kern1_index + 1:
        if is_mark_token is None:
            raise CKernValidationError(f'{prefix} needs an is_mark_token predicate for its interior slots')
        for slot_index in range(kern1_index + 1, kern2_index):
            if not is_mark_token(slots[slot_index]):
                raise CKernValidationError(f'{prefix} interior slot {slot_index} is not a mark')
    if _VALUE_INVALID_KEY in candidate:
        if candidate[_VALUE_INVALID_KEY] is not True:
            raise CKernValidationError(f'{prefix} valueInvalid must be true when present')
    else:
        _validate_value(candidate[_VALUE_KEY], prefix)
    return candidate_rule_signature(candidate)

def _validate_index(candidate: Mapping[str, Any], key: str, prefix: str) -> int:
    value = candidate[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise CKernValidationError(f'{prefix} {key} must be an integer')
    return value

def _validate_value(value: Any, prefix: str) -> None:
    if not isinstance(value, Mapping) or set(value) != _VALUE_FIELDS:
        raise CKernValidationError(f'{prefix} value must be the four-field positioning record')
    for key, component in value.items():
        if isinstance(component, bool) or not isinstance(component, (int, float)) or (isinstance(component, float) and (not isfinite(component))):
            raise CKernValidationError(f'{prefix} value {key} must be a finite number')

def _is_nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value)

def make_token_resolver(glyphs: Iterable[str]=(), groups: Iterable[str]=()) -> TokenPredicate:
    """The ``token_is_valid`` predicate for one font's vocabulary.

    A slot token names a glyph or a ``font.groups`` key
    (``CONTEXTUAL_KERNING_SPEC.md`` §2.6); membership is not the question here,
    only whether the token names anything at all. Without this predicate
    validation asks only for a non-empty string, so a token naming nothing
    passes and the emitter drops its rule instead.

    *groups* takes the group *keys*, not the members: ``EKERN_*`` bands and
    ``public.kern1/2.*`` keys are both in it, which is what makes one frozen set
    answer for every token shape the store uses.
    """
    vocabulary = frozenset((str(name) for name in glyphs)) | frozenset((str(name) for name in groups))

    def token_is_valid(token: Any) -> bool:
        return _is_nonempty_string(token) and token in vocabulary
    return token_is_valid
