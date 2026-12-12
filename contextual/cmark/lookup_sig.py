"""Lookup signature builder for contextual MARK_BASE_* / @BASES_* names (C1 v2, C2)."""
from __future__ import annotations
import hashlib
from typing import List, Optional, Sequence, Set, Tuple
from ..gsub.compact_anchor_resolver import AnchorBodyParse, ResolvedElement, parse_anchor_body
from ..io.named_class_map import extract_named_class_tokens, fea_class_for_token, fea_class_key_for_token, normalize_named_class_token
SLOT_JOIN = '_'
MARK_SET_BELOW = 'B'
MARK_SET_ABOVE = 'A'
MARK_SET_BELOW_NARROWED = 'BT'
MARK_SET_ABOVE_NARROWED = 'AT'
STAR_TOKEN = 'CURRENT'
CLASS_TOKEN = 'CLASS'
LOOKUP_SIG_MAX_READABLE = 48
_HASH_PREFIX = '_h'
_HASH_HEX_LEN = 8

def _named_class_sig(token: str) -> str:
    """``~Rl`` → ``CLASS-Rl``; ``~R`` → ``CLASS-R`` (hyphen — not ``_``)."""
    norm = normalize_named_class_token(token)
    if not norm:
        return f'{CLASS_TOKEN}-UNMAPPED'
    suffix = norm.lstrip('~')
    return f'{CLASS_TOKEN}-{suffix}' if suffix else f'{CLASS_TOKEN}-UNMAPPED'

def _fuse_letter_text(text: str) -> str:
    """Hyphen follower slots fuse (``B0m-A`` → ``B0mAf``); ``~`` → ``CLASS-*``."""
    from ..gsub.compact_anchor_resolver import signature_letter_parts
    named_class, fused = signature_letter_parts(text)
    return _named_class_sig(named_class) if named_class else fused

def _mark_glyph_code_fragment(indicator: str, codes: Sequence[str]) -> str:
    letter = MARK_SET_BELOW if indicator == 'v' else MARK_SET_ABOVE
    if not codes:
        return f'{SLOT_JOIN}{letter}'
    return f"{letter}{'-'.join(codes)}"

def _mark_literal_fragment(indicator: str, literals: Sequence[str]) -> str:
    """Alpha mark literals (``vHG``) — indicator prefix + literal, joined by ``-``."""
    letter = MARK_SET_BELOW if indicator == 'v' else MARK_SET_ABOVE
    if not literals:
        return f'{SLOT_JOIN}{letter}'
    return f"{letter}{'-'.join(literals)}"

def _mark_set_slot_sig(mark_indicator: str) -> str:
    """Mark-set / mark-glyph **chain slot** token for C1 sig (not a letter-code suffix)."""
    from ..gsub.compact_anchor_resolver import signature_mark_parts
    kind, indicator, codes = signature_mark_parts(mark_indicator)
    if kind == 'none':
        return ''
    if kind == 'bare':
        letter = MARK_SET_BELOW if indicator == 'v' else MARK_SET_ABOVE
        return f'{SLOT_JOIN}{letter}'
    if kind == 'narrowed':
        letter = MARK_SET_BELOW_NARROWED if indicator == 'v' else MARK_SET_ABOVE_NARROWED
        return f'{SLOT_JOIN}{letter}'
    return _mark_glyph_code_fragment(indicator, codes)

def _mark_set_slot_sig_from_prov(mark) -> str:
    if mark.scope == 'none':
        return ''
    if getattr(mark, 'literals', ()):
        return _mark_literal_fragment(mark.indicator, mark.literals)
    if mark.indicator in ('v', '^') and (not mark.codes):
        if getattr(mark, 'narrowed', False):
            letter = MARK_SET_BELOW_NARROWED if mark.indicator == 'v' else MARK_SET_ABOVE_NARROWED
            return f'{SLOT_JOIN}{letter}'
        letter = MARK_SET_BELOW if mark.indicator == 'v' else MARK_SET_ABOVE
        return f'{SLOT_JOIN}{letter}'
    if mark.codes:
        return _mark_glyph_code_fragment(mark.indicator, mark.codes)
    return _mark_set_slot_sig(mark.indicator)

def _split_letter_and_mark(text: str) -> Tuple[str, Optional[str]]:
    from ..gsub.compact_anchor_resolver import split_element_mark
    core, trailing = split_element_mark(text)
    return (core, trailing or None)

def _slot_text_fragment(text: str) -> str:
    """Signature fragment for one chain slot (``elem.original_text``).

    Contract: ``text`` is one slot — its provenance is a ``ResolvedElement``
    produced by ``_BodyParseEngine._parse_segment``, which ``.split("+")`` s
    the body first. A full body would flatten slots into a cross-product OR
    (§11.3.6 / §11.3.8).
    """
    from ..gsub.compact_anchor_resolver import signature_slot_parts
    return '-'.join((_fuse_letter_text(core) + (_mark_set_slot_sig(trailing) if trailing else '') for core, trailing in signature_slot_parts(text)))

def _element_slot_sig(elem: ResolvedElement) -> str:
    if elem.named_class:
        slot = _named_class_sig(elem.named_class)
        if elem.mark.scope == 'abutted_mark_slot':
            slot += _mark_set_slot_sig_from_prov(elem.mark)
        return slot
    if elem.mark.scope == 'mark_element':
        return _mark_set_slot_sig_from_prov(elem.mark)
    return _slot_text_fragment(elem.original_text)

def _slots_sig(elements: Sequence[ResolvedElement]) -> str:
    slots = [_element_slot_sig(e) for e in elements]
    slots = [s for s in slots if s]
    return SLOT_JOIN.join(slots)

def lookup_sig_from_anchor(anchor_name: str) -> Tuple[str, Optional[str], AnchorBodyParse]:
    """Return (sig, parse_error, parse)."""
    parsed = parse_anchor_body(anchor_name)
    if parsed.parse_error:
        return ('', parsed.parse_error, parsed)
    segments: List[str] = []
    from ..gsub.compact_anchor_resolver import has_position_star
    if has_position_star(anchor_name):
        if parsed.before_star:
            seg = _slots_sig(parsed.before_star)
            if seg:
                segments.append(seg)
        segments.append(STAR_TOKEN)
        if parsed.after_star:
            seg = _slots_sig(parsed.after_star)
            if seg:
                segments.append(seg)
    else:
        seg = _slots_sig((*parsed.before_star, *parsed.after_star))
        if seg:
            segments.append(seg)
    sig = SLOT_JOIN.join(segments) if segments else 'EMPTY'
    return (sig, None, parsed)

def emit_lookup_sig(sig: str, anchor_name: str) -> Tuple[str, bool]:
    """Apply C2 length policy: readable ``sig`` or ``_h`` + 8-char hash."""
    if len(sig) <= LOOKUP_SIG_MAX_READABLE:
        return (sig, False)
    digest = hashlib.sha256(anchor_name.encode('utf-8')).hexdigest()[:_HASH_HEX_LEN]
    return (f'{_HASH_PREFIX}{digest}', True)

def fea_namelabel(sig: str) -> str:
    """FEA lookup / glyph-class names cannot contain hyphens (``NAMELABEL``)."""
    return sig.replace('-', '_')

def lookup_hash_comment(anchor_name: str, sig: str) -> str:
    """Designer-readable FEA comment when lookup sig was hashed (C2)."""
    return f'# anchor: {anchor_name}  sig: {sig}'

def lookup_name_from_anchor(anchor_name: str) -> Tuple[str, str, Optional[str]]:
    """Return (MARK_BASE lookup name, full sig, parse_error)."""
    parsed = parse_anchor_body(anchor_name)
    if parsed.parse_error:
        return ('', '', parsed.parse_error)
    sig, err, _ = lookup_sig_from_anchor(anchor_name)
    if err:
        return ('', '', err)
    emit_sig, _ = emit_lookup_sig(sig, anchor_name)
    fea_sig = fea_namelabel(emit_sig)
    return (f'MARK_BASE_{parsed.base}_{fea_sig}', sig, None)

def bases_class_from_anchor(anchor_name: str) -> Tuple[str, str, Optional[str]]:
    """Return (@BASES class name, full sig, parse_error). Mirrors lookup emit sig."""
    parsed = parse_anchor_body(anchor_name)
    if parsed.parse_error:
        return ('', '', parsed.parse_error)
    sig, err, _ = lookup_sig_from_anchor(anchor_name)
    if err:
        return ('', '', err)
    emit_sig, _ = emit_lookup_sig(sig, anchor_name)
    fea_sig = fea_namelabel(emit_sig)
    return (f'@BASES_{parsed.base}_{fea_sig}', sig, None)

def lookup_emit_from_anchor(anchor_name: str) -> Tuple[str, str, str, bool, Optional[str]]:
    """Return (lookup_name, bases_class, full_sig, hashed, parse_error)."""
    parsed = parse_anchor_body(anchor_name)
    if parsed.parse_error:
        return ('', '', '', False, parsed.parse_error)
    sig, err, _ = lookup_sig_from_anchor(anchor_name)
    if err:
        return ('', '', '', False, err)
    emit_sig, hashed = emit_lookup_sig(sig, anchor_name)
    fea_sig = fea_namelabel(emit_sig)
    lookup = f'MARK_BASE_{parsed.base}_{fea_sig}'
    bases = f'@BASES_{parsed.base}_{fea_sig}'
    return (lookup, bases, sig, hashed, None)

def unmapped_tilde_tokens(anchor_name: str, fea_classes: Optional[Set[str]]=None) -> List[str]:
    """Return ~tokens in anchor body with no entry in named_class_map or FEA."""
    if '.' not in anchor_name:
        return []
    body = anchor_name.split('.', 1)[1]
    missing: List[str] = []
    for tok in extract_named_class_tokens(body):
        if not fea_class_key_for_token(tok, fea_classes=fea_classes):
            missing.append(tok)
    return missing

def undefined_class_tokens(anchor_name: str, fea_classes: Set[str]) -> List[str]:
    """Return mapped ``@Class`` names missing from ``features.fea`` (C7 step 2).

    ``fea_classes`` is the set of ``@``-prefixed class names actually defined
    in the project FEA (e.g. from ``FeatureFileParser.parse_file``). A token
    with no ``named_class_map`` entry is reported by ``unmapped_tilde_tokens``
    instead — this only covers the mapped-but-missing case.
    """
    if '.' not in anchor_name:
        return []
    body = anchor_name.split('.', 1)[1]
    missing: List[str] = []
    for tok in extract_named_class_tokens(body):
        fea_class = fea_class_for_token(tok, fea_classes=fea_classes)
        if fea_class and fea_class not in fea_classes:
            missing.append(fea_class)
    return missing
