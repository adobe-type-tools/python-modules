"""Canonical Arabic and Hebrew letter romanization and joining tables.

This module is the single source of truth for letter codes, position markers,
joining sets, and glyph-name mappings. It is stdlib-only and mirrored to
RelationsAdjust, where a subset of constants is also parity-tested against
``config.py``.

Core registries:
- ``ROMANIZATION_MAP`` / ``ANCHOR_LETTER_TO_CODE``: letter name to suffix code.
- ``COMPOUND_GLYPH_NAMES`` / ``build_friendly_base_to_code()``: friendly glyph
  base lookup.
- ``LETTER_CODE_TO_CP`` / ``DECOMPOSE_BASE_BY_CODE``: Unicode codepoints and
  shaping seeds.
- ``POSITION_MARKERS`` / ``POS_TO_FEATURE``: ``f``, ``i``, ``m``, ``l`` to
  ``fina``, ``init``, ``medi``, ``isol``.
- ``RIGHT_JOINING_CODES`` / ``SPECIAL_MARKERS``: joining constraints and
  non-letter markers (``t`` tooth, ``X`` unenumerated multi-context).

Registry invariants:
- Positions come from joining context and drawn forms, never code length.
- ``l`` is isolated; ``s`` is not a valid position marker.
- No atomic code may collide with another code plus a position marker.
- Atomic codes have one capital letter and at most one modifier.
- Generic ligature tokens concatenate two atomic codes (max 4 characters).
- Assigned undrawn codes stay registered; using one in an anchor is an error.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/letter_codes.py
"""
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
import re
import sys
from typing import Optional, Dict, List, FrozenSet
LETTER_DATA = OrderedDict([('alef', 'A'), ('alefhamzaabove', 'Ah'), ('alefhamzabelow', 'A5'), ('alefmadda', 'Aa'), ('alefwasla', 'Aw'), ('beh', 'B'), ('behdotless', 'B0'), ('beeh', 'Be'), ('behdot2dotsb', 'Bx'), ('peh', 'P'), ('teh', 'T'), ('theh', 'Th'), ('tehring', 'To'), ('tteh', 'T6'), ('teheh', 'T4'), ('tehmarbuta', 'T2'), ('tehmarbutagoal', 'T9'), ('jeem', 'J'), ('tcheh', 'Ch'), ('hah', 'C'), ('khah', 'Kh'), ('hah3dots', 'C3'), ('hahhamza', 'C5'), ('dal', 'D'), ('dalring', 'Do'), ('ddal', 'D6'), ('dyeh', 'Dy'), ('ddal2dotsb', 'Dx'), ('thal', 'Dh'), ('reh', 'R'), ('jeh', 'Jh'), ('rreh', 'R6'), ('rehring', 'Ro'), ('rehdotab', 'Rb'), ('zain', 'Z'), ('seen', 'S'), ('sheen', 'Sh'), ('seendotab', 'Sb'), ('sad', 'Ss'), ('dad', 'Dd'), ('tah', 'Tt'), ('zah', 'Zz'), ('ain', 'O'), ('ghain', 'Gh'), ('feh', 'F'), ('fehdotless', 'F0'), ('fehdotb', 'F1'), ('feh3b', 'F3'), ('veh', 'V'), ('qaf', 'Q'), ('qafdotless', 'Q0'), ('qafdot', 'Q1'), ('qaf3dots', 'Q3'), ('kaf', 'K'), ('keheh', 'K2'), ('kafswash', 'Ks'), ('kafring', 'Ko'), ('gaf', 'G'), ('gueh', 'Gu'), ('graf', 'Gr'), ('lam', 'L'), ('lamtah', 'L6'), ('meem', 'M'), ('noon', 'N'), ('noonring', 'N0'), ('noonringb', 'No'), ('ng', 'Ng'), ('noonghunna', 'Nn'), ('noontah', 'N6'), ('rnoon', 'Nr'), ('heh', 'H'), ('hehgoal', 'H6'), ('goal', 'H6'), ('hehhamza', 'H5'), ('hehgoalhamza', 'H9'), ('heh2', 'H2'), ('hehdoachashmee', 'H2'), ('doheh', 'H2'), ('waw', 'W'), ('wawhamza', 'W5'), ('wawring', 'Wo'), ('wawdot', 'W1'), ('oe', 'Oe'), ('yeh', 'Y'), ('persianyeh', 'Yp'), ('yehhamza', 'Y5'), ('e', 'Y8'), ('yehtail', 'Yt'), ('kashmiriyeh', 'Yk'), ('alefmaksura', 'Ay'), ('yehbarree', 'E'), ('yehbarreehamza', 'E5'), ('hamza', 'Hz')])
ROMANIZATION_MAP: Dict[str, str] = dict(LETTER_DATA)
CONTEXT_ORDER: List[str] = list(dict.fromkeys(LETTER_DATA.values()))
ALIAS_NAMES = {'hehdoachashmee', 'doheh', 'goal'}
ANCHOR_LETTER_TO_CODE: Dict[str, str] = {name: code for name, code in LETTER_DATA.items() if name not in ALIAS_NAMES}
HEBREW_LETTER_TO_CODE: Dict[str, str] = {'heAlef': 'A', 'heBet': 'B', 'heGimel': 'G', 'heDalet': 'D', 'heHe': 'H', 'heVav': 'V', 'heZayin': 'Z', 'heHet': 'C', 'heTet': 'Tt', 'heYod': 'Y', 'heKaf': 'K', 'heLamed': 'L', 'heMem': 'M', 'heNun': 'N', 'heSamekh': 'S', 'heAyin': 'O', 'hePe': 'P', 'heTsadi': 'Ts', 'heQof': 'Q', 'heResh': 'R', 'heShin': 'Sh', 'heTav': 'T', 'heKafFin': 'Kf', 'heMemFin': 'Mf', 'heNunFin': 'Nf', 'hePeFin': 'Pf', 'heTsadiFin': 'Tsf'}
HEBREW_CODE_TO_GLYPH = {code: glyph for glyph, code in HEBREW_LETTER_TO_CODE.items()}
IRREGULAR_POSITIONAL_GLYPHS = {'Y': {None: 'arYeh', 'l': 'arYeh', 'f': 'arYeh.f', 'i': 'arYeh.i', 'm': 'arYeh.m'}, 'Yp': {None: 'faYeh', 'l': 'faYeh', 'f': 'arAlefMaksura.f', 'i': 'arYeh.i', 'm': 'arYeh.m'}, 'Yk': {None: 'ksYeh', 'l': 'ksYeh', 'f': 'ksYeh.f'}}
UNDRAWN_LETTER_CODES = frozenset({'Ks'})
COMPOUND_GLYPH_NAMES: Dict[str, str] = {'yehbarree': 'YehBarree', 'yehbarreehamza': 'YehBarreeHamza', 'alefmaksura': 'AlefMaksura', 'alefmadda': 'AlefMadda', 'alefhamza': 'AlefHamza', 'alefhamzab': 'AlefHamzaB', 'alefhamzabelow': 'AlefHamzaB', 'alefhamzaabove': 'AlefHamza', 'alefwasla': 'AlefWasla', 'lamalef': 'LamAlef', 'lamalefmadda': 'LamAlefMadda', 'lamalefhamza': 'LamAlefHamza', 'lamalefhamzab': 'LamAlefHamzaB', 'lamalefwasla': 'LamAlefWasla', 'behreh': 'Beh0Reh', 'behrreh': 'Beh0Rreh', 'behjeh': 'Beh0Jeh', 'behzain': 'Beh0Zain', 'tahreh': 'TahReh', 'tahrreh': 'TahRreh', 'tahjeh': 'TahJeh', 'tahzain': 'TahZain', 'hehreh': 'HehReh', 'hehrreh': 'HehRreh', 'hehjeh': 'HehJeh', 'hehzain': 'HehZain', 'hehgoalalef': 'HehGoalAlef', 'tehmarbuta': 'TehMarbuta', 'tehmarbutagoal': 'TehMarbutaGoal', 'hehgoal': 'HehGoal', 'hehgoalhamza': 'HehGoalHamza', 'hehhamza': 'HehHamza', 'noonghunna': 'NoonGhunna', 'wawhamza': 'WawHamza', 'behdotless': 'Beh0', 'fehdotless': 'Feh0', 'qafdotless': 'Qaf0', 'kafswash': 'KafSwash', 'behdot2dotsb': 'BehDot2DotsB', 'tehring': 'TehRing', 'hah3dots': 'Hah3Dots', 'dalring': 'DalRing', 'ddal2dotsb': 'Ddal2DotsB', 'rehring': 'RehRing', 'rehdotab': 'RehDotAB', 'seendotab': 'SeenDotAB', 'feh3b': 'Feh3B', 'kafring': 'KafRing', 'noonring': 'NoonRing', 'noonringb': 'NoonRingB', 'wawring': 'WawRing', 'yehtail': 'YehTail', 'persianyeh': 'Yeh', 'yehhamza': 'YehHamza', 'hahhamza': 'HahHamza', 'fehdotb': 'FehDotB', 'qafdot': 'QafDot', 'qaf3dots': 'Qaf3Dots', 'lamtah': 'LamTah', 'noontah': 'NoonTah', 'wawdot': 'WawDot', 'kashmiriyeh': 'ksYeh'}
RIGHT_JOINING_CODES = {'A', 'A5', 'Ah', 'Aa', 'Aw', 'D', 'D6', 'Dh', 'Do', 'Dx', 'R', 'R6', 'Z', 'Jh', 'Ro', 'Rb', 'W', 'E', 'W5', 'Wo', 'Oe', 'W1', 'E5', 'Yt', 'T2', 'T9', 'H5'}
DUAL_JOINING_CONTEXT_CODES = frozenset({'Y', 'F', 'B', 'B0', 'F0', 'J'})
POSITION_MARKERS = ['f', 'i', 'm', 'l']
POS_TO_FEATURE = {'i': 'init', 'm': 'medi', 'f': 'fina', 'l': 'isol'}
SPECIAL_MARKERS = ['t', 'X']
LETTER_CODE_TO_CP: Dict[str, int] = {'A': 1575, 'A5': 1573, 'Ah': 1571, 'Aa': 1570, 'Aw': 1649, 'Ay': 1609, 'B': 1576, 'B0': 1646, 'Be': 1659, 'Bx': 1876, 'C': 1581, 'C3': 1669, 'Ch': 1670, 'D': 1583, 'Do': 1673, 'Dd': 1590, 'Dh': 1584, 'D6': 1672, 'Dy': 1668, 'Dx': 1881, 'E': 1746, 'F': 1601, 'E5': 1747, 'F0': 1697, 'F1': 1698, 'F3': 1701, 'G': 1711, 'Gu': 1715, 'Gr': 2248, 'Gh': 1594, 'H': 1607, 'H2': 1726, 'H6': 1729, 'H5': 1728, 'H9': 1730, 'C5': 1665, 'Hz': 1569, 'J': 1580, 'Jh': 1688, 'K': 1603, 'Ko': 1707, 'K2': 1705, 'Ks': 1706, 'Kh': 1582, 'L': 1604, 'L6': 2247, 'M': 1605, 'N': 1606, 'N0': 2191, 'No': 1724, 'Nn': 1722, 'N6': 1896, 'Nr': 1723, 'Ng': 1709, 'O': 1593, 'Oe': 1734, 'P': 1662, 'Q': 1602, 'Q0': 1647, 'Q1': 1703, 'Q3': 1704, 'R': 1585, 'Ro': 1683, 'Rb': 1686, 'R6': 1681, 'S': 1587, 'Sb': 1690, 'Sh': 1588, 'Ss': 1589, 'T': 1578, 'To': 1660, 'T6': 1657, 'T4': 1663, 'T2': 1577, 'T9': 1731, 'Th': 1579, 'Tt': 1591, 'W': 1608, 'V': 1700, 'Wo': 1732, 'W5': 1572, 'W1': 1743, 'Y': 1610, 'Yp': 1740, 'Y5': 1574, 'Y8': 1744, 'Yk': 1568, 'Yt': 1741, 'Z': 1586, 'Zz': 1592}
DECOMPOSE_BASE_BY_CODE: Dict[str, str] = {'Y': 'arYeh', 'Yp': 'faYeh', 'Y5': 'arYehHamza'}
MARK_LITERAL_CODES: Dict[str, str] = {}
HEBREW_MARK_LITERAL_CODES: Dict[str, str] = {'M': 'heMeteg'}
DIGIT_MARK_ALIASES: Dict[str, str] = {'A5': 'arHamzaA', 'A6': 'arTahA', 'B5': 'arHamzaB'}
VARIANT_QUALIFIERS = []

def valid_suffix_codes() -> FrozenSet[str]:
    """Romanization suffix codes plus special markers (``t`` and ``X``)."""
    return frozenset(ANCHOR_LETTER_TO_CODE.values()) | frozenset(SPECIAL_MARKERS)
_SCRIPT_PREFIXES = ('ar', 'fa', 'ur', 'he')

def host_position(host_glyph: str) -> str:
    """Return the drawn position suffix, or an empty string for a bare glyph."""
    if '.' not in host_glyph:
        return ''
    tail = host_glyph.split('.', 1)[1].split('-', 1)[0]
    return tail if tail in POSITION_MARKERS and tail != 'l' else ''

def ligature_components(code: str) -> Optional[tuple[str, str]]:
    """Return two registered component codes for a generic ligature code."""
    capitals = [i for i, character in enumerate(code) if character.isupper()]
    if len(capitals) != 2 or capitals[0] != 0:
        return None
    first, second = (code[:capitals[1]], code[capitals[1]:])
    if not all((1 <= len(part) <= 2 and part in LETTER_CODE_TO_CP for part in (first, second))):
        return None
    return (first, second)

def is_valid_letter_code(code: str) -> bool:
    """Return whether a token is a letter code without a positional tag."""
    return code in ANCHOR_LETTER_TO_CODE.values() or ligature_components(code) is not None

def get_ligature_code_for_friendly_base(friendly: str, bases: Dict[str, str]) -> str:
    """Return a unique two-component code for a friendly ligature base."""
    candidates = sorted({first_code + second_code for first, first_code in bases.items() if friendly.startswith(first) for second, second_code in bases.items() if first + second == friendly and ligature_components(first_code + second_code) is not None})
    if len(candidates) > 1:
        raise ValueError(f'Ambiguous ligature code for {friendly!r}: {candidates!r}')
    return candidates[0] if candidates else ''

def extract_friendly_glyph_base(glyph_name: str) -> str:
    """UFO friendly base without script prefix or position suffix (``arBeh0.m`` → ``Beh0``)."""
    base_name = glyph_name.split('.', 1)[0]
    for prefix in _SCRIPT_PREFIXES:
        if base_name.startswith(prefix):
            return base_name[len(prefix):]
    return base_name

def build_friendly_base_to_code(letter_to_code: Dict[str, str], compound_glyph_names: Dict[str, str]) -> Dict[str, str]:
    """
    Inverse of contextual anchor ``build_glyph_name`` base step.

    Maps friendly UFO bases (``Beh0``, ``AlefHamza``) to suffix codes (``B0``, ``Ah``).
    Same algorithm as ``AnchorContextDecoder.base_to_code`` in ``compact_anchor_resolver.py``.
    """
    code_to_letter = {code: name for name, code in letter_to_code.items()}
    base_to_code: Dict[str, str] = {}
    for code, letter in code_to_letter.items():
        if code in IRREGULAR_POSITIONAL_GLYPHS:
            glyph = IRREGULAR_POSITIONAL_GLYPHS[code][None]
            if not glyph.startswith('fa'):
                base_to_code[glyph[2:] if glyph.startswith('ar') else glyph] = code
            continue
        friendly = compound_glyph_names.get(letter, f'{letter[0].upper()}{letter[1:]}' if letter else '')
        if friendly:
            base_to_code[friendly] = code
    return base_to_code

def get_letter_code_for_glyph_name(glyph_name: str, letter_to_code: Optional[Dict[str, str]]=None, compound_glyph_names: Optional[Dict[str, str]]=None) -> str:
    """
    Suffix code for a production glyph name (cursive list sort/filter).

    Uses ``COMPOUND_GLYPH_NAMES`` for friendly bases (``arBeh0`` → ``B0``),
    then falls back to romanization lookup on the stripped base.
    """
    if glyph_name in HEBREW_LETTER_TO_CODE:
        return HEBREW_LETTER_TO_CODE[glyph_name]
    letter_to_code = letter_to_code if letter_to_code is not None else ANCHOR_LETTER_TO_CODE
    compound_glyph_names = compound_glyph_names if compound_glyph_names is not None else COMPOUND_GLYPH_NAMES
    for code, positions in IRREGULAR_POSITIONAL_GLYPHS.items():
        if glyph_name.split('.', 1)[0] == positions[None] and code in letter_to_code.values():
            return code
    friendly = extract_friendly_glyph_base(glyph_name)
    code = build_friendly_base_to_code(letter_to_code, compound_glyph_names).get(friendly)
    if code:
        return code
    ligature = get_ligature_code_for_friendly_base(friendly, build_friendly_base_to_code(letter_to_code, compound_glyph_names))
    if ligature:
        return ligature
    return letter_to_code.get(friendly.lower(), '')

def get_letter_code(letter_name: str) -> Optional[str]:
    """
    Get romanization code for a letter name.

    Args:
        letter_name: Letter name (e.g., 'beh', 'alef', 'behdotless')

    Returns:
        Romanization code (e.g., 'B', 'A', 'B0') or None if not found

    Examples:
        >>> get_letter_code('beh')
        'B'
        >>> get_letter_code('behdotless')
        'B0'
        >>> get_letter_code('lamalef')
        'LA'
    """
    code = ROMANIZATION_MAP.get(letter_name.lower())
    if code is not None:
        return code
    friendly = COMPOUND_GLYPH_NAMES.get(letter_name.lower())
    return get_letter_code_for_glyph_name('ar' + friendly) or None if friendly else None

def parse_ligature(text: str, hyphenate_sequences: bool=False) -> Optional[str]:
    """
    Parse ligature string into romanized components using longest-match algorithm.

    Ligatures are compositional: concatenate atomic letter codes.
    Examples: behreh → BR, kafbari → KE (kaf + yehbarree)

    For sequences (not true ligatures), set hyphenate_sequences=True to get
    hyphenated output: kafmeem → K-M instead of KM

    Args:
        text: Ligature string (e.g., 'behreh', 'kafbari', 'lamalef', 'kafmeem')
        hyphenate_sequences: If True, join with hyphens instead of concatenating

    Returns:
        Romanized ligature (e.g., 'BR', 'KE', 'LA') or None if invalid
        If hyphenate_sequences=True, returns 'K-M' instead of 'KM'

    Examples:
        >>> parse_ligature('behreh')
        'BR'
        >>> parse_ligature('kafbari')
        'KE'
        >>> parse_ligature('kafmeem', hyphenate_sequences=True)
        'K-M'
        >>> parse_ligature('unknown')
        None
    """
    whole_code = get_letter_code(text)
    if whole_code is not None:
        return whole_code
    sorted_keys = sorted(ROMANIZATION_MAP.keys(), key=len, reverse=True)
    result = []
    remaining = text.lower()
    while remaining:
        found = False
        for key in sorted_keys:
            if remaining.startswith(key):
                result.append(ROMANIZATION_MAP[key])
                remaining = remaining[len(key):]
                found = True
                break
        if not found:
            return None
    if hyphenate_sequences and len(result) > 1:
        is_true_ligature = text.lower() in ROMANIZATION_MAP
        if is_true_ligature:
            return ''.join(result)
        else:
            return '-'.join(result)
    else:
        return ''.join(result)

def compose_context_code(letter_code: str, position: Optional[str]=None) -> str:
    """Compose positional context code from letter code and position marker."""
    if position and position in POSITION_MARKERS:
        return f'{letter_code}{position}'
    return letter_code

def parse_suffix_notation(pattern: str) -> Optional[str]:
    """
    Parse suffix notation patterns (letter + positional marker at end).

    Used in Glyphs App anchor contexts where position comes AFTER the letter.

    Handles:
    - Suffix notation: tchehm → Chm, tchehf → Chf, jeemf → Jf
    - Pattern: <letter>[m|f|i] where m/f/i is positional marker

    Args:
        pattern: Pattern string with suffix notation (e.g., 'tchehm', 'jeemf')

    Returns:
        Standardized context code or None if invalid

    Examples:
        >>> parse_suffix_notation('tchehm')
        'Chm'
        >>> parse_suffix_notation('tchehf')
        'Chf'
        >>> parse_suffix_notation('jeemf')
        'Jf'
        >>> parse_suffix_notation('behm')
        'Bm'
    """
    pattern_lower = pattern.lower()
    if len(pattern_lower) > 1:
        last_char = pattern_lower[-1]
        if last_char in POSITION_MARKERS:
            letter_part = pattern_lower[:-1]
            letter_code = get_letter_code(letter_part)
            if letter_code:
                return compose_context_code(letter_code, last_char)
    return None

def parse_inherited_pattern(pattern: str) -> Optional[str]:
    """
    Parse inherited naming patterns from legacy Glyphs file.

    Handles:
    - Positional prefixes: fmeem → Mf, fain → Of, falef → Af
    - Positional suffixes: tchehm → Chm, tchehf → Chf (NEW)
    - Ligature compounds: kafbari → KE, meembari → ME, ainbari → OE
    - Legacy connectors (obsolete): cbeh → B-t, cain → O-t
    - Common abbreviations: 'bari' → 'yehbarree' (E)

    Args:
        pattern: Inherited pattern string (e.g., 'fmeem', 'kafbari', 'cbeh', 'tchehm')

    Returns:
        Standardized context code or None if invalid

    Examples:
        >>> parse_inherited_pattern('fmeem')
        'Mf'
        >>> parse_inherited_pattern('tchehm')
        'Chm'
        >>> parse_inherited_pattern('kafbari')
        'KE'
        >>> parse_inherited_pattern('meembari')
        'ME'
        >>> parse_inherited_pattern('cbeh')
        'B-t'
        >>> parse_inherited_pattern('flamalef')
        'LAf'
    """
    pattern_lower = pattern.lower()
    if pattern_lower == 'goalbari':
        pattern_lower = 'goalyehbarree'
    elif pattern_lower == 'behdotabove':
        return 'Bd'
    elif pattern_lower == 'dotabove':
        return 'Bd'
    elif pattern_lower == 'high':
        return 'R'
    elif pattern_lower == 'kafbeh1':
        pattern_lower = 'kafbeh'
    elif pattern_lower in ('gafmeem', 'gafmeem1'):
        pattern_lower = 'kafmeem'
    pattern_lower = pattern_lower.replace('bari', 'yehbarree')
    if pattern_lower.startswith('f') and len(pattern_lower) > 1:
        letter_part = pattern_lower[1:]
        letter_code = get_letter_code(letter_part)
        if letter_code:
            return compose_context_code(letter_code, 'f')
        lig_code = parse_ligature(letter_part)
        if lig_code:
            return compose_context_code(lig_code, 'f')
    if pattern_lower.startswith('i') and len(pattern_lower) > 1:
        letter_part = pattern_lower[1:]
        letter_code = get_letter_code(letter_part)
        if letter_code:
            return compose_context_code(letter_code, 'i')
        lig_code = parse_ligature(letter_part)
        if lig_code:
            return compose_context_code(lig_code, 'i')
    if pattern_lower.startswith('m') and len(pattern_lower) > 1:
        letter_part = pattern_lower[1:]
        letter_code = get_letter_code(letter_part)
        if letter_code:
            return compose_context_code(letter_code, 'm')
        lig_code = parse_ligature(letter_part)
        if lig_code:
            return compose_context_code(lig_code, 'm')
    if pattern_lower.startswith('c') and len(pattern_lower) > 1:
        letter_part = pattern_lower[1:]
        letter_code = get_letter_code(letter_part)
        if letter_code:
            return f'{letter_code}-t'
    suffix_result = parse_suffix_notation(pattern_lower)
    if suffix_result:
        return suffix_result
    for prefix in ['f', 'i', 'm']:
        prefix_pattern = prefix + 'meem'
        if prefix_pattern in pattern_lower and (not pattern_lower.startswith(prefix)):
            before = pattern_lower[:pattern_lower.index(prefix_pattern)]
            after = prefix_pattern
            before_code = get_letter_code(before)
            after_code = parse_inherited_pattern(after)
            if before_code and after_code:
                return f'{before_code}-{after_code}'
    is_true_ligature = pattern_lower in ROMANIZATION_MAP
    use_hyphens = not is_true_ligature
    return parse_ligature(pattern_lower, hyphenate_sequences=use_hyphens)

def decompose_context_code(context_code: str) -> tuple:
    """Decompose a context code into ``(base_code, position)`` where position may be None."""
    if is_valid_letter_code(context_code):
        return (context_code, None)
    for marker in POSITION_MARKERS:
        if context_code.endswith(marker) and len(context_code) > 1:
            base_code = context_code[:-1]
            if is_valid_letter_code(base_code):
                return (base_code, marker)
    return (context_code, None)

def is_valid_context_code(code: str) -> bool:
    """Return True if *code* is a valid letter/positional context code or special marker."""
    if code in SPECIAL_MARKERS:
        return True
    if is_valid_letter_code(code):
        return True
    base_code, position = decompose_context_code(code)
    return is_valid_letter_code(base_code) and position in POSITION_MARKERS


_JOIN_LINE_RE = re.compile('^([0-9A-Fa-f]+)(?:\\.\\.([0-9A-Fa-f]+))?\\s*;\\s*([A-Za-z_]+)\\s*#')


def parse_derived_joining_type_file(path: Path) -> Dict[int, str]:
    """Parse ``DerivedJoiningType.txt`` → codepoint → single-letter Joining_Type."""
    out: Dict[int, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        m = _JOIN_LINE_RE.match(line)
        if not m:
            continue
        a = int(m.group(1), 16)
        b = int(m.group(2), 16) if m.group(2) else a
        typ = m.group(3)
        for cp in range(a, b + 1):
            out[cp] = typ
    return out


def would_join_cursive(j_left: str, j_right: str) -> bool:
    """Whether two adjacent characters participate in a default cursive join."""
    if j_left == 'T' or j_right == 'T':
        return True
    forward = j_left in ('D', 'L', 'C')
    backward = j_right in ('D', 'R', 'C')
    return forward and backward


def cannot_join_cursively_to_right(jt: str) -> bool:
    """True when this character cannot extend a join toward a following letter."""
    return jt not in ('D', 'L', 'C')


_UCD_DEPTH = 2
_MISSING_UCD_LOGGED = False


def default_derived_joining_type_path() -> Path:
    sibling = Path(__file__).with_name('DerivedJoiningType.txt')
    if sibling.is_file():
        return sibling
    return Path(__file__).resolve().parent.parent / 'io' / 'DerivedJoiningType.txt'


@lru_cache(maxsize=4)
def load_default_joining_type_map() -> Dict[int, str]:
    return parse_derived_joining_type_file(default_derived_joining_type_path())


def default_joining_type_map_available() -> bool:
    """Whether UCD joining data actually loaded."""
    return bool(load_default_joining_type_map())


def _warn_missing_ucd_once() -> None:
    """One-time stderr warning; this module has no logger in the vendored copy."""
    global _MISSING_UCD_LOGGED
    if _MISSING_UCD_LOGGED:
        return
    _MISSING_UCD_LOGGED = True
    print(f'[letter_codes] DerivedJoiningType.txt not found at {default_derived_joining_type_path()}; joining-type suffix advice is disabled (declining rather than reporting every letter as U).', file=sys.stderr)


def joining_type_for_letter_code(letter_code: str, jt_map: Optional[Dict[int, str]] = None) -> str:
    """Joining_Type letter for a ROMANIZATION suffix code, or ``U`` if unknown."""
    cp = LETTER_CODE_TO_CP.get(letter_code)
    if cp is None:
        return 'U'
    m = jt_map if jt_map is not None else load_default_joining_type_map()
    return m.get(cp, 'U')


def follower_bare_suffix_misleading(letter_code: str, jt_map: Optional[Dict[int, str]] = None) -> bool:
    """True when bare ``-X`` wrongly implies a medial follower (prefer ``-Xf``)."""
    if len(letter_code) != 1:
        return False
    if jt_map is None and (not default_joining_type_map_available()):
        _warn_missing_ucd_once()
        return False
    jt = joining_type_for_letter_code(letter_code, jt_map)
    return cannot_join_cursively_to_right(jt)


def should_prefer_explicit_f_suffix(letter_code: str, *, jt_map: Optional[Dict[int, str]] = None, latin_collision_letters: Optional[FrozenSet[str]] = None) -> bool:
    """Whether duplicate clusters / GOADB should prefer ``…-Xf`` over bare ``…-X``."""
    if len(letter_code) != 1:
        return False
    if follower_bare_suffix_misleading(letter_code, jt_map):
        return True
    if latin_collision_letters and letter_code in latin_collision_letters:
        return True
    return False
