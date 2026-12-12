"""Can a contextual anchor's trigger occur? One oracle, and it fails closed.

``ANCHOR_AUDIT_CLEANUP_PLAN.md`` §4.2 (one advisory disposition, not a defect) and
§4.3 item 2 (HarfBuzz on a freshly built OTF is the candidate oracle). Three things
live here because all three are the same decision:

* the **closed reason-code vocabulary** (§4.2's table), so a reason is a code with
  optional detail and never free prose, and the reporter can group by it;
* the **freshness gate** — a stale OTF shapes with old rules and would pick the wrong
  follower variant, which is the one failure this whole check exists to catch;
* the **classifier**, over (claimed host, HarfBuzz-shaped host) only.

**The boundary fails closed.** ``shape_with_harfbuzz`` on a fresh OTF is the only
admissible source. There is no fallback: the connection-suffix choice at issue is
:data:`REASON_FOLLOWER_CODE_MISMATCH`'s own class, and the walker's answer for it
depends on how the caller built the walker — parsed without the ``markClass``
includes it drops the suffix entirely (``arBeh0.m`` for ``arBeh0.m-Ef``), because
``lookupflag IgnoreMarks`` goes inert. Tracked as **W18** in ``RA_TRACKER.md``
§ *Layer 2 & Walker Phase 2*; the construction rule is in the
``walker-harfbuzz-parity`` skill. A re-implementation whose correctness is a caller
concern is not an oracle, so a path that cannot reach the shaper emits
:data:`DISPOSITION_SEED_UNRESOLVED`, never a verdict.

Advisory only. ``MARK_FEATURE_WRITER_SPEC.md`` §7.6.5 (walker-driven decomposition
emit) already settled the house policy on shaping disagreement: a confirmed shape is
a liveness signal, and shaped glyphs are never spliced into the chain. Report it;
never rewrite the rule from it.
"""
from __future__ import annotations
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Tuple
from ..gsub.letter_codes import get_letter_code_for_glyph_name, host_position
from ..gsub.script_profiles import NASTALIQ_DIALECT


def _code_from_suffix_segment(segment: str) -> str:
    """Leading romanization token from one hyphen or colon segment."""
    code = ''
    for c in segment:
        if c.isupper():
            code += c
        elif c.islower() and code and (len(code) <= 2):
            if code[-1].isupper():
                code += c
            else:
                break
        elif c.isdigit() and code:
            code += c
        elif not code:
            continue
        else:
            break
    if code and code[0].isupper():
        return code
    return ''


def normalize_glyph_for_cursive_filter(glyph_name: str) -> str:
    """Drop trailing digit-only hyphen segments (clone indices) for suffix routing."""
    if '-' not in glyph_name:
        return glyph_name
    parts = glyph_name.split('-')
    base, suffix_parts = (parts[0], parts[1:])
    while suffix_parts and suffix_parts[-1].isdigit():
        suffix_parts.pop()
    if not suffix_parts:
        return base
    return base + '-' + '-'.join(suffix_parts)


def host_suffix_context_group(glyph_name: str) -> Optional[str]:
    """Raw follower-context suffix segment after the position marker, or ``None``."""
    normalized = normalize_glyph_for_cursive_filter(glyph_name)
    if '-' not in normalized:
        return None
    segment = normalized.split('-')[1]
    if segment == 'U':
        return None
    tokens = segment.split(':')
    if not tokens or not all((_code_from_suffix_segment(t) == t for t in tokens)):
        return None
    return segment


def host_suffix_context_token_is_fused(token: str) -> bool:
    """True when a context-group token commits to a fused form (``Ef``, ``Yf``, ``Bf``)."""
    if not token:
        return False
    last = token[-1]
    return last.isalpha() and last.islower()


def anchor_preview_category(anchor_name: str) -> Literal['cursive', 'mark', 'contextual']:
    """Normative anchor kind (RA_SPEC.md §8.3 subset)."""
    if anchor_name in ('entry', 'exit'):
        return 'cursive'
    if '.' not in anchor_name:
        return 'mark'
    return 'contextual'


def effective_context_anchor_name(anchor_name: str, glyph_name: str) -> str:
    """Fold host-suffix follower context into a plain mark anchor for decoding."""
    if anchor_preview_category(anchor_name) != 'mark':
        return anchor_name
    token = host_suffix_context_group(glyph_name)
    if token is None:
        return anchor_name
    return f'{anchor_name}.{token}'


_SYNTHETIC_ANCHOR_BASE = 'bottomAR'
ZWJ_GLYPH = 'ZWJ'
ZWJ_JOINING_TYPE = 'C'


def host_commitment_followers(host_glyph: str, walker: Any, *, glyph_names: Optional[Any] = None) -> List[str]:
    """Glyphs the host production name's own follower suffix commits to."""
    suffix = host_suffix_context_group(host_glyph)
    if suffix is None:
        return []
    code = get_letter_code_for_glyph_name(host_glyph.split('.', 1)[0]) or ''
    if not code:
        return []
    from ..gsub.compact_anchor_resolver import parse_anchor_body, semantic_chains
    name = f'{_SYNTHETIC_ANCHOR_BASE}.{code}{host_position(host_glyph)}-{suffix}'
    parsed = parse_anchor_body(name, walker=walker, glyph_names=glyph_names)
    if parsed.parse_error:
        return []
    _before, after = semantic_chains(name, parsed)
    elems = list(after)
    if not elems:
        return []
    elem = elems[0]
    if elem.host_glyph != normalize_glyph_for_cursive_filter(host_glyph):
        return []
    return list(elem.following_glyphs)


class PredecessorGroup(NamedTuple):
    """One producing rule's admissible predecessors for a host."""
    rule_ref: str
    atom: str
    members: Tuple[str, ...]


def producing_rule_predecessors(host_glyph: str, walker: Any) -> List[PredecessorGroup]:
    """Predecessors that may form *host_glyph*, grouped by producing rule."""
    from ..gsub.gsub_resolution_walker import _resolve_atom_to_glyphs, _strip_mark
    index = getattr(walker, 'index', None)
    if index is None:
        return []
    classes = index.fea.classes_expanded
    groups: List[PredecessorGroup] = []
    for rule in index.rules_producing.get(host_glyph, []):
        if not rule.marked_idx:
            continue
        atom = _strip_mark(rule.left_atoms[rule.marked_idx - 1])
        members = tuple(dict.fromkeys(_resolve_atom_to_glyphs(atom, classes)))
        if not members:
            continue
        groups.append(PredecessorGroup(_rule_ref(rule), atom, members))
    return groups


class ToothRunSeed(NamedTuple):
    """The run slots a raised-tooth host needs, as production glyph names."""
    before: Tuple[str, ...]
    after: Tuple[str, ...]
    note: str


_TOOTH_LOOKUPS: Dict[str, str] = dict(NASTALIQ_DIALECT.tooth_lookups)
_TOOTH_FINAL_NOON = NASTALIQ_DIALECT.tooth_final_noon
_TOOTH_BEHREH_RUN = NASTALIQ_DIALECT.tooth_behreh_run
_TOOTH_BEHREH_TAIL = NASTALIQ_DIALECT.tooth_behreh_tail
_TOOTH_EVEN_CLASS = NASTALIQ_DIALECT.tooth_even_class


def _tooth_follower_code(host_glyph: str) -> Optional[str]:
    """The follower code in a ``-t`` host's name, or ``None`` for a plain host."""
    if '.' not in host_glyph:
        return None
    parts = host_glyph.split('.', 1)[1].split('-')
    if 't' not in parts[1:]:
        return None
    return parts[parts.index('t') - 1] if parts.index('t') > 1 else ''


def _strip_tooth(host_glyph: str) -> str:
    """``arBeh0.m-B-t`` -> ``arBeh0.m-B``: the same host without its raise."""
    parts = host_glyph.split('-')
    return '-'.join((p for i, p in enumerate(parts) if not (i and p == 't')))


def _even_parity_terminator(walker: Any, *, glyph_names: Optional[Any] = None) -> Optional[str]:
    """A letter that ends a Beh run on even parity, read off ``@B_M_X_EVEN``."""
    index = getattr(walker, 'index', None)
    if index is None:
        return None
    for member in index.fea.classes_expanded.get(_TOOTH_EVEN_CLASS, ()):
        followers = host_commitment_followers(member, walker, glyph_names=glyph_names)
        if followers:
            return followers[0]
    return None


def tooth_run_seed(host_glyph: str, walker: Any, *, glyph_names: Optional[Any] = None) -> Optional[ToothRunSeed]:
    """The run a raised-tooth host needs, or ``None`` for a host that needs none."""
    code = _tooth_follower_code(host_glyph)
    if code is None:
        return None
    lookup = _TOOTH_LOOKUPS.get(code)
    if lookup is None:
        return None
    run = f"{host_glyph}'s raise is {lookup}"
    if code == 'A':
        return ToothRunSeed((_TOOTH_BEHREH_RUN,), (_TOOTH_BEHREH_RUN, _TOOTH_BEHREH_TAIL), f'{run}, so the run is three Beh and a Reh with the host second and the ligature left to rlig')
    if code == 'N':
        return ToothRunSeed((), (_TOOTH_FINAL_NOON,), f'{run}, which raises after a final Noon only')
    after = tuple(host_commitment_followers(_strip_tooth(host_glyph), walker, glyph_names=glyph_names))
    if not after:
        return None
    note = f"{run}, following {', '.join(after)} from the host's own follower code"
    if code == 'B':
        terminator = _even_parity_terminator(walker, glyph_names=glyph_names)
        if terminator is None:
            return None
        after += (terminator,)
        note += f", then {terminator} to keep the run's parity even"
    return ToothRunSeed((), after, note)


def _rule_ref(rule: Any) -> str:
    """``LOOKUP (file:line)`` for a rule, falling back to its feature tag."""
    record = getattr(rule, 'record', None)
    name = getattr(record, 'lookup', None) or getattr(record, 'feature', None) or '?'
    source = getattr(record, 'source_file', '') or '?'
    return f"{name} ({Path(source).name}:{getattr(record, 'source_line', 0)})"
REASON_PRE_TOOTH_STALE = 'pre_tooth_stale'
REASON_CLONE_INDEX_MISMATCH = 'clone_index_mismatch'
REASON_FOLLOWER_CODE_MISMATCH = 'follower_code_mismatch'
REASON_TOOTH_TERMINATOR_UNDERSPECIFIED = 'tooth_terminator_underspecified'
DEFECT_REASON_CODES = (REASON_PRE_TOOTH_STALE, REASON_CLONE_INDEX_MISMATCH, REASON_FOLLOWER_CODE_MISMATCH, REASON_TOOTH_TERMINATOR_UNDERSPECIFIED)
DISPOSITION_UNREACHABLE_PROVEN = 'unreachable_proven'
DISPOSITION_SEED_UNRESOLVED = 'seed_unresolved'
DISPOSITIONS = (DISPOSITION_UNREACHABLE_PROVEN, DISPOSITION_SEED_UNRESOLVED)
DISPOSITION_LABELS = {DISPOSITION_UNREACHABLE_PROVEN: 'no host witness in tested domain'}
_INCLUDE_RE = re.compile('^[ \\t]*include\\s*\\(\\s*([^)]+?)\\s*\\)\\s*;', re.M)

def _walk_includes(fea_path: Path) -> Tuple[Tuple[Path, ...], Tuple[str, ...]]:
    """One traversal, two answers: the existing files and the absent ones.

    Both callers want the same walk, so it is written once — a second traversal for
    the absent half is how the two answers drift apart.
    """
    seen: Dict[Path, None] = {}
    missing: Dict[str, None] = {}
    queue = [fea_path]
    while queue:
        current = queue.pop()
        current = current.resolve()
        if current in seen or not current.is_file():
            continue
        seen[current] = None
        for target in _INCLUDE_RE.findall(current.read_text(encoding='utf-8')):
            nxt = current.parent / target
            if nxt.is_file():
                queue.append(nxt)
            else:
                missing[f'{current.name} -> {target}'] = None
    return (tuple(sorted(seen)), tuple(sorted(missing)))

def fea_include_closure(fea_path: Path) -> Tuple[Path, ...]:
    """``fea_path`` plus every existing ``.fea`` it includes, transitively.

    Sorted, deduplicated, resolved relative to each including file's own directory —
    which is what makes the UFO's ``include (../mark.fea)`` land at the repo root.
    A named-but-absent include is not here — it has no mtime to compare — and is
    reported by :func:`fea_missing_includes`, which the gate treats as fail-closed.
    """
    return _walk_includes(fea_path)[0]

def fea_missing_includes(fea_path: Path) -> Tuple[str, ...]:
    """``"includer -> target"`` for every named-but-absent include, transitively.

    Its own answer rather than a silent drop, because an incomplete closure is doubt
    about the OTF's age and :func:`oracle_status` resolves doubt by refusing. The
    compiler states the build error better, but it is not the thing being run here:
    a `.fea` that cannot compile cannot have produced the OTF on disk, so the binary
    beside it was built from something else.
    """
    return _walk_includes(fea_path)[1]

def features_fea_sha256_prefix(fea_path: Path) -> str:
    """16 hex chars of the file's own bytes — ``stage1_reconcile.py:350``'s convention.

    Deliberately **not** hashed over :func:`fea_include_closure`: the point of
    matching that convention is that the two stamps compare, and a closure hash
    would silently answer a different question under the same name. The closure is
    what the mtime gate walks; this hash is the one value a stored stamp is checked
    against (§4.4).
    """
    return hashlib.sha256(fea_path.read_bytes()).hexdigest()[:16]

@dataclass(frozen=True)
class OracleStatus:
    """Whether the shaper may be consulted at all, and the fea stamp either way."""
    available: bool
    reason: str = ''
    features_fea_sha256_prefix: str = ''

def oracle_status(otf_path: Optional[Path], fea_path: Path, goadb_path: Optional[Path]=None) -> OracleStatus:
    """Fail-closed availability: any doubt about the OTF's age is unavailable.

    Every ``.fea`` in the include closure counts, not just ``features.fea`` — the
    generated ``cmark-pre.fea`` and ``curs.fea`` change what shapes just as much, and
    the direction to be wrong in is "do not consult the shaper".

    ``goadb_path`` joins the same comparison when given, because it is a shaping input
    the closure does not reach: :class:`TriggerOracle` reads ``shipping_glyphs`` from it
    fresh and gates every host on that set (:meth:`TriggerOracle.verdict`), so a GOADB
    edit that retires or adds a glyph moves the answer while every ``.fea`` mtime holds
    still. The UFO's ``.glif`` files are deliberately **not** here: an anchor-only edit
    is a GPOS change, so including them would close the gate on edits that cannot change
    what shapes.
    """
    if otf_path is None:
        stamp = features_fea_sha256_prefix(fea_path) if fea_path.is_file() else ''
        return OracleStatus(False, 'no built OTF configured for this source', stamp)
    if not otf_path.is_file():
        return OracleStatus(False, f'no built OTF at {os.path.relpath(otf_path.resolve(), Path.cwd().resolve())}')
    if not fea_path.is_file():
        return OracleStatus(False, f'no feature file at {fea_path}')
    stamp = features_fea_sha256_prefix(fea_path)
    missing = fea_missing_includes(fea_path)
    if missing:
        return OracleStatus(False, f"{fea_path.name} names an absent include ({', '.join(missing)}) — the closure is incomplete, so the OTF's age cannot be established", stamp)
    otf_mtime = otf_path.stat().st_mtime
    inputs = list(fea_include_closure(fea_path))
    if goadb_path is not None:
        if not goadb_path.is_file():
            return OracleStatus(False, f"no GOADB at {goadb_path} — it is a shaping input this gate was asked to compare, so the OTF's age cannot be established", stamp)
        inputs.append(goadb_path)
    newer = [p.name for p in inputs if p.stat().st_mtime >= otf_mtime]
    if newer:
        return OracleStatus(False, f"{otf_path.name} is not newer than {', '.join(sorted(newer))} — rebuild", stamp)
    return OracleStatus(True, '', stamp)

class TriggerOracle:

    @classmethod
    def build(cls, *, otf_path, fea_path, goadb_path, **kwargs):
        status = oracle_status(otf_path, fea_path, goadb_path)
        if status.available:
            raise ValueError('A fresh built-font trigger check requires an oracle_factory callback')
        instance = cls()
        instance.status = status
        return instance
