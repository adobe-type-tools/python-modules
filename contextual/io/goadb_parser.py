"""
GOADB parser
============
Consolidated from: commentator.py, sort_goadb.py, adobe-arabic-charsets/parse_goadb.py

This module provides unified GOADB (GlyphOrderAndAliasDB) parsing.

Provides two interfaces:
1. Simple interface: parse_goadb_commented() - Returns set of commented production names
2. Rich interface: parse_goadb_entries() - Returns list of GoadbEntry dataclass objects
3. Unicode helpers: primary_scalar_from_goadb_glyph_name, primary_unicode_scalar_from_goadb_entry,
   build_production_to_unicode (column-3-first when the third column is a Unicode assignment field;
   ligature-style ``uni06440627`` column-0 names use the first BMP scalar chunk).

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/goadb_parser.py
This module is intentionally vendored between the repo tree and the RelationsAdjust.roboFontExt bundle so the extension installs standalone in RoboFont while the CLI/tests still exercise the same logic. Keep both sides in sync.
This is the editable copy. Re-run tools/sync_bundle_mirrors.py in relations-adjust-rf-ext after changing it.
"""
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from ..gsub.letter_codes import POSITION_MARKERS, get_letter_code_for_glyph_name
try:
    from fontTools.agl import AGL2UV
except ImportError:
    AGL2UV = {}
UNICODE_SCALAR_MAX = 1114111
_RE_COL3_UNI = re.compile('^uni([0-9A-Fa-f]+)$', re.I)
_RE_COL3_U = re.compile('^u([0-9A-Fa-f]+)$', re.I)

def _try_parse_one_col3_token(part: str) -> Optional[int]:
    """Parse a single MakeOTF-style column-3 assignment token (uni… / u…)."""
    part = part.strip()
    if not part:
        return None
    if part.lower().startswith('uni'):
        m = _RE_COL3_UNI.match(part)
        if not m:
            return None
        hx = m.group(1)
        if not hx:
            return None
        n = int(hx, 16)
    else:
        m = _RE_COL3_U.match(part)
        if not m:
            return None
        n = int(m.group(1), 16)
    if n < 0 or n > UNICODE_SCALAR_MAX:
        return None
    return n

def looks_like_col3_unicode_field(s: str) -> bool:
    """
    True if ``s`` looks like a GOADB column-3 Unicode assignment field (comma-separated
    ``uni…`` / ``u…`` tokens), not a production name. Matches the convention used in
    PaulScripts ``lib.goadb_unicode_tokens`` for module / cmap indexing.
    """
    s = (s or '').strip()
    if not s:
        return False
    parts = [p.strip() for p in s.split(',') if p.strip()]
    if not parts:
        return False
    return all((_try_parse_one_col3_token(p) is not None for p in parts))

@lru_cache(maxsize=1)
def _agl2uv() -> Dict[str, int]:
    return dict(AGL2UV)

def _agl_scalar_for_glyph_name(glyph_name: str) -> Optional[int]:
    """AGL fallback when column-0 ``uni…`` parsing does not apply."""
    agl = _agl2uv()
    if not agl or len(glyph_name) < 2:
        return None
    if glyph_name in agl:
        return agl[glyph_name]
    base = glyph_name.split('.', 1)[0]
    if base != glyph_name and base in agl:
        return agl[base]
    return None

def primary_scalar_from_goadb_glyph_name(glyph_name: str) -> Optional[int]:
    """
    Primary Unicode scalar from GOADB column 0 (final glyph name) when it encodes
    hex via ``uni…`` (AFDKO rules).

    - ``uni0627``, ``uni0627.init`` → U+0627
    - ``uni06440627`` (ligature / multi-scalar name) → first BMP scalar (U+0644)
    - Supplementary: up to 6 hex digits as one scalar when not a 4n-digit ligature tail
    - AGL names (``colon.arab``, ``guilsinglleft``, …) when ``uni…`` does not apply
    """
    if not glyph_name.startswith('uni'):
        return _agl_scalar_for_glyph_name(glyph_name)
    rest = glyph_name[3:].split('.')[0].split('_')[0]
    if not rest:
        return None
    hex_ok = all((c in '0123456789ABCDEFabcdef' for c in rest))
    if not hex_ok:
        return None
    if len(rest) <= 6:
        try:
            n = int(rest, 16)
        except ValueError:
            return None
        if n < 0 or n > UNICODE_SCALAR_MAX:
            return None
        return n
    if len(rest) % 4 == 0:
        try:
            n = int(rest[:4], 16)
        except ValueError:
            return None
        if n < 0 or n > UNICODE_SCALAR_MAX:
            return None
        return n
    try:
        n = int(rest[:4], 16)
    except ValueError:
        return None
    if n < 0 or n > UNICODE_SCALAR_MAX:
        return None
    return n

def unicode_scalars_from_goadb_glyph_name(glyph_name: str) -> List[int]:
    """**Every** scalar a GOADB column-0 name encodes, in order.

    ``primary_scalar_from_goadb_glyph_name`` answers with the first alone, which is
    right for bucketing a glyph by script and wrong for seeding: a shaper reaches
    ``arBeh0Reh.f`` by being handed beh *and* reh, so a seed builder needs both
    halves of ``uni066E0631.fina``.

    - ``uni0627``, ``uni0627.init`` → ``[0x0627]``
    - ``uni066E0631.fina`` → ``[0x066E, 0x0631]``
    - ``uni0042035F0048`` (``B_H``) → ``[0x0042, 0x035F, 0x0048]``
    - an AGL name, or a ``uni…`` tail that is not a whole number of 4-digit
      scalars → the single-scalar answer, or ``[]`` when there is none

    Same 4-digit chunking rule as the primary reader above, so a supplementary
    5- or 6-digit tail stays one scalar rather than being split into nonsense.
    """
    if not glyph_name.startswith('uni'):
        scalar = _agl_scalar_for_glyph_name(glyph_name)
        return [] if scalar is None else [scalar]
    out: List[int] = []
    for part in glyph_name[3:].split('.')[0].split('_'):
        if not part or not all((c in '0123456789ABCDEFabcdef' for c in part)):
            return []
        if len(part) <= 6 and len(part) % 4 != 0:
            chunks = [part]
        elif len(part) % 4 == 0:
            chunks = [part[i:i + 4] for i in range(0, len(part), 4)]
        else:
            chunks = [part]
        for chunk in chunks:
            try:
                n = int(chunk, 16)
            except ValueError:
                return []
            if n < 0 or n > UNICODE_SCALAR_MAX:
                return []
            out.append(n)
    return out

@dataclass
class GoadbEntry:
    """
    Represents a single GOADB entry with metadata.

    This is a simplified version suitable for basic parsing.
    Sorting metadata is handled separately.

    ``inline_comment`` preserves trailing ``#…`` text. It can hold language
    tags (``# SND, SRK``) on active rows and lineage directives such as
    ``# MERGED -> X`` or ``# RETIRED (component redirect) -> X`` on
    inactive rows.
    """
    original_line: str
    is_commented: bool
    glyph_name: str
    production_name: str
    unicode_aliases: str = ''
    inline_comment: str = ''

    @classmethod
    def from_line(cls, line: str, line_num: int=0) -> Optional['GoadbEntry']:
        """
        Parse a single GOADB line into a GoadbEntry.

        Args:
            line: Line from GOADB file
            line_num: Line number (for error reporting)

        Returns:
            GoadbEntry or None if line is invalid

        An **inline** ``#`` comment is split off before the columns are read
        and kept in ``inline_comment``. This matters because the comment is not
        always tab-separated from the column before it -- the retired rows use
        spaces (``arAlefMadda.f    # RETIRED (component redirect) -> arAlef.f``),
        so a tab-only split returned the production name with the whole comment
        glued to it. That fed 327 unusable "glyph names" into
        ``build_production_to_unicode``. Safe to key on the first ``#`` in the
        body: no column-0 value in this file contains one, and there are no
        doubly-commented lines.
        """
        original_line = line.rstrip('\n\r')
        is_commented = line.startswith('#')
        if is_commented:
            line = line[1:].lstrip()
        inline_comment = ''
        hash_at = line.find('#')
        if hash_at != -1:
            inline_comment = line[hash_at + 1:].strip()
            line = line[:hash_at]
        parts = line.strip().split('\t')
        if len(parts) < 2:
            return None
        glyph_name = parts[0].strip()
        production_name = parts[1].strip()
        unicode_aliases = parts[2].strip() if len(parts) > 2 else ''
        return cls(original_line=original_line, is_commented=is_commented, glyph_name=glyph_name, production_name=production_name, unicode_aliases=unicode_aliases, inline_comment=inline_comment)

def goadb_production_name_span(line: str):
    """Return the second-column span on an active or commented GOADB entry.

    Whitespace and trailing notes remain outside the span.
    MERGED and RETIRED note lines are not entries.
    """
    start = len(line) - len(line.lstrip())
    if start == len(line):
        return None
    if line[start] == '#':
        start += 1
    end = line.find('#', start)
    body = line[start:end if end >= 0 else len(line)]
    columns = list(re.finditer('\\S+', body))
    if len(columns) < 2:
        return None
    first, second = (column.group() for column in columns[:2])
    if first.startswith('@') or first.rstrip(':').upper() in {'MERGED', 'RETIRED'}:
        return None
    if not re.fullmatch('[A-Za-z_0-9.][A-Za-z_0-9.-]*', second):
        return None
    entry = GoadbEntry.from_line('\t'.join((column.group() for column in columns)))
    if entry is None or entry.production_name != second:
        return None
    return (start + columns[1].start(), start + columns[1].end())

def parse_goadb_commented(goadb_path: Path) -> Set[str]:
    """
    Parse GOADB file and extract production names from commented entries.

    This is a simple interface for scripts that only need commented production names
    (e.g., commentator.py).

    Args:
        goadb_path: Path to GlyphOrderAndAliasDB file

    Returns:
        Set of production names from commented entries

    Example:
        >>> commented_names = parse_goadb_commented(Path('GlyphOrderAndAliasDB'))
        >>> print(len(commented_names))
        42
        >>> 'arAlef.alt' in commented_names
        True

    Routed through ``parse_goadb_entries`` rather than re-splitting lines, so
    inline-comment handling cannot drift between the two. The hand-rolled split
    it replaced was tab-only and returned 327 of 516 names with the comment glued
    on (``'arPeh.m    # RETIRED (component redirect) -> arBeh0.m'``) -- worse here
    than elsewhere, because this returns a **set** callers test membership
    against, so every such name was a silent miss.
    """
    return {entry.production_name for entry in parse_goadb_entries(goadb_path) if entry.is_commented and entry.production_name}

def parse_goadb_entries(goadb_path: Path, verbose: bool=False) -> List[GoadbEntry]:
    """
    Parse GOADB file and return a list of GoadbEntry objects.

    This is a rich interface for scripts that need full entry information
    (e.g., for sorting, analysis, or transformation).

    Args:
        goadb_path: Path to GlyphOrderAndAliasDB file
        verbose: Print warnings for invalid lines

    Returns:
        List of GoadbEntry objects

    Example:
        >>> entries = parse_goadb_entries(Path('GlyphOrderAndAliasDB'))
        >>> for entry in entries[:5]:
        ...     print(f"{entry.glyph_name} -> {entry.production_name}")
        .notdef -> .notdef
        space -> space
        uni0627 -> arAlef
        uni0627.init -> arAlef.init
        uni0627.medi -> arAlef.medi
    """
    entries = []
    try:
        with open(goadb_path, 'r', encoding='utf-8') as f:
            for line_num, line in enumerate(f, 1):
                line = line.rstrip('\n\r')
                if not line.strip():
                    continue
                entry = GoadbEntry.from_line(line, line_num)
                if entry:
                    entries.append(entry)
                elif verbose:
                    print(f'Warning: Line {line_num} has insufficient parts: {line}')
    except FileNotFoundError:
        raise FileNotFoundError(f'GlyphOrderAndAliasDB file not found at {goadb_path}')
    except Exception as e:
        raise RuntimeError(f'Error reading GlyphOrderAndAliasDB: {e}')
    return entries

def primary_unicode_scalar_from_goadb_entry(entry: GoadbEntry) -> Optional[int]:
    """
    One scalar for tooling (Arabic detection, buckets, etc.).

    Prefers the **first** column-3 assignment scalar when column 3 is a Unicode field
    (e.g. ``uni06440627\\tarLamAlef\\tuniFEFB`` → U+FEFB). Otherwise uses column 0
    ``uni…`` rules including ligature-style names (first of paired BMP hex chunks).
    """
    col3 = (entry.unicode_aliases or '').strip()
    if col3 and looks_like_col3_unicode_field(col3):
        first = col3.split(',')[0].strip()
        n = _try_parse_one_col3_token(first)
        if n is not None:
            return n
    return primary_scalar_from_goadb_glyph_name(entry.glyph_name)

def build_production_to_unicode(goadb_path: Path, include_commented: bool=False) -> Dict[str, int]:
    """
    Map production glyph name → primary Unicode scalar for each GOADB row.

    Uses :func:`primary_unicode_scalar_from_goadb_entry` (column 3 first when present).
    If the same production name appears more than once, the first mapping wins.

    **Active rows only by default**, matching :func:`get_production_names` and
    :func:`get_glyph_to_production_map`. This function used to have no liveness
    filter at all, so it returned 494 extra keys for glyphs that do not ship --
    167 of them clean names (``arJeem.i``, ``arBeh0.i-U``) that made membership
    tests answer "yes, encoded" for retired glyphs, and 327 mangled by the
    inline-comment bug now fixed in :meth:`GoadbEntry.from_line`. The scalars for
    active glyphs were never wrong (all 57 active combining marks mapped
    correctly), so this is about *what is in the map*, not what it says: the
    hazard is callers that enumerate keys or test membership rather than look up
    a name they already have.

    Pass ``include_commented=True`` to get the historical behaviour when you
    deliberately want retired names -- lineage and reachability audits do.
    """
    out: Dict[str, int] = {}
    for entry in parse_goadb_entries(goadb_path):
        if entry.is_commented and (not include_commented):
            continue
        cp = primary_unicode_scalar_from_goadb_entry(entry)
        if cp is None:
            continue
        prod = entry.production_name
        if prod not in out:
            out[prod] = cp
    return out

def get_production_names(goadb_path: Path, include_commented: bool=True) -> List[str]:
    """
    Get list of all production names from GOADB file.

    Args:
        goadb_path: Path to GlyphOrderAndAliasDB file
        include_commented: Include production names from commented entries

    Returns:
        List of production names in order

    Example:
        >>> prod_names = get_production_names(Path('GlyphOrderAndAliasDB'))
        >>> print(prod_names[:5])
        ['.notdef', 'space', 'arAlef', 'arAlef.init', 'arAlef.medi']
    """
    entries = parse_goadb_entries(goadb_path)
    if include_commented:
        return [entry.production_name for entry in entries]
    else:
        return [entry.production_name for entry in entries if not entry.is_commented]

def get_glyph_to_production_map(goadb_path: Path, include_commented: bool=True) -> dict:
    """
    Get dictionary mapping glyph names to production names.

    Args:
        goadb_path: Path to GlyphOrderAndAliasDB file
        include_commented: Include mappings from commented entries

    Returns:
        Dictionary mapping glyph_name -> production_name

    Example:
        >>> mapping = get_glyph_to_production_map(Path('GlyphOrderAndAliasDB'))
        >>> mapping['uni0627']
        'arAlef'
        >>> mapping['uni0627.init']
        'arAlef.init'
    """
    entries = parse_goadb_entries(goadb_path)
    mapping = {}
    for entry in entries:
        if include_commented or not entry.is_commented:
            mapping[entry.glyph_name] = entry.production_name
    return mapping

def load_active_goadb_production_names(goadb_path: Path) -> Set[str]:
    """Production names from non-commented GOADB rows (makeotf ``-gs`` ship set)."""
    active: Set[str] = set()
    for entry in parse_goadb_entries(goadb_path):
        if not entry.is_commented and entry.production_name:
            active.add(entry.production_name)
    return active

def find_goadb_path(ufo_path: Path, repo_root: Optional[Path]=None) -> Path:
    """Locate ``GlyphOrderAndAliasDB`` next to the UFO, its parent, or repo root."""
    ufo_path = ufo_path.resolve()
    candidates = [ufo_path.parent / 'GlyphOrderAndAliasDB', ufo_path.parent.parent / 'GlyphOrderAndAliasDB']
    if repo_root is not None:
        candidates.append(repo_root / 'GlyphOrderAndAliasDB')
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    searched = ', '.join((str(c) for c in candidates))
    raise FileNotFoundError(f'GlyphOrderAndAliasDB not found (searched: {searched})')

class GoadbFilteredMarkAdapter:
    """Wrap a MarkAdapter so only active GOADB production names are visible."""

    def __init__(self, inner, shipping_glyphs: Set[str]):
        self._inner = inner
        self._shipping = shipping_glyphs

    def anchor_glyphs(self):
        return {name: glyph for name, glyph in self._inner.anchor_glyphs().items() if name in self._shipping}

    def glyph_order(self) -> Dict[str, int]:
        return {name: order for name, order in self._inner.glyph_order().items() if name in self._shipping}

    def groups(self) -> Dict[str, List[str]]:
        filtered: Dict[str, List[str]] = {}
        for name, members in self._inner.groups().items():
            live = [g for g in members if g in self._shipping]
            if live:
                filtered[name] = live
        return filtered

    def path(self) -> Path:
        return self._inner.path()

    def unique_name(self, prefix, position):
        return self._inner.unique_name(prefix, position)

    def anchor_position_string(self, position) -> str:
        return self._inner.anchor_position_string(position)

def load_shipping_glyphs(ufo_path: Path, *, goadb_path: Path | None=None, repo_root: Path | None=None) -> Tuple[Set[str], Path]:
    if goadb_path is None:
        goadb_path = find_goadb_path(ufo_path, repo_root=repo_root)
    return (load_active_goadb_production_names(goadb_path), goadb_path)


MERGED_RE = re.compile('MERGED\\s*->\\s*(\\S+)')
DECOMPOSED_RE = re.compile('decomposed\\s+upstream', re.I)
_SHADOW_RESOLVE_MAX_HOPS = 32
_ISOLATED_POSITIONS = frozenset({'', 's'})


def parse_goadb_shadow_map(goadb_path: Path) -> Dict[str, Tuple[str, str]]:
    """Return {shadow_prod_name: (survivor_prod_name, mechanism)}."""
    out: Dict[str, Tuple[str, str]] = {}
    text = goadb_path.read_text(encoding='utf-8')
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped.startswith('#'):
            continue
        body = stripped.lstrip('#').strip()
        if '#' not in body:
            continue
        mapping_part, _, comment_part = body.partition('#')
        parts = mapping_part.split()
        if len(parts) < 2:
            continue
        shadow = parts[1]
        comment = comment_part.strip()
        m = MERGED_RE.search(comment)
        if m:
            target = m.group(1)
            if shadow not in out or (out[shadow][0] == shadow and target != shadow):
                out[shadow] = (target, 'goadb-merge')
            continue
        if DECOMPOSED_RE.search(comment):
            out[shadow] = ('', 'goadb-decomposed')
    return out


def resolve_shadow_survivor(glyph: str, active: Set[str], shadows: Dict[str, Tuple[str, str]]) -> Optional[str]:
    """Follow ``# MERGED ->`` hops until a live production name or a dead end."""
    if glyph in active:
        return glyph
    seen: Set[str] = set()
    current = glyph
    for _hop in range(_SHADOW_RESOLVE_MAX_HOPS):
        if current in seen:
            return None
        seen.add(current)
        if current in active:
            return current
        entry = shadows.get(current)
        if entry is None:
            return None
        survivor, mechanism = entry
        if mechanism == 'goadb-decomposed':
            return None
        if not survivor or survivor == current:
            return None
        current = survivor
    return None


def glyph_reachability_status(glyph: Optional[str], active: Set[str], shadows: Dict[str, Tuple[str, str]]) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(issue_detail, survivor)`` when unreachable; ``(None, survivor)`` when OK."""
    if not glyph:
        return ('unresolved_token', None)
    if glyph in active:
        return (None, glyph)
    entry = shadows.get(glyph)
    if entry is None:
        return ('not_in_goadb', None)
    _survivor, mechanism = entry
    if mechanism == 'goadb-decomposed':
        return ('decomposed_upstream', _survivor or None)
    resolved = resolve_shadow_survivor(glyph, active, shadows)
    if resolved:
        return (None, resolved)
    if mechanism == 'goadb-merge':
        return ('goadb-merge', _survivor or None)
    return (mechanism, _survivor or None)


def resolve_goadb_merge_shadow(glyph: str, active: Set[str], shadows: Dict[str, Tuple[str, str]]) -> Optional[str]:
    """Return a GOADB ``# MERGED ->`` survivor name when the chain ends in ``active``."""
    if glyph in active:
        return glyph
    entry = shadows.get(glyph)
    if entry is None or entry[1] != 'goadb-merge':
        return None
    return resolve_shadow_survivor(glyph, active, shadows)


def extract_glyph_letter_and_position(glyph_name: str) -> Optional[Tuple[str, str]]:
    """Split a production glyph into ``(letter_code, position_marker)``."""
    code = get_letter_code_for_glyph_name(glyph_name)
    if not code:
        return None
    if '.' not in glyph_name:
        return (code, '')
    suffix = glyph_name.split('.', 1)[1]
    if suffix in POSITION_MARKERS:
        return (code, suffix)
    if '-' in suffix:
        pos_part = suffix.split('-', 1)[0]
        if pos_part in POSITION_MARKERS:
            return (code, pos_part)
    if suffix and suffix[0] in POSITION_MARKERS:
        end = 1
        while end < len(suffix) and suffix[end] not in '-':
            end += 1
        pos = suffix[:end]
        if pos in POSITION_MARKERS:
            return (code, pos)
    return None


def _position_form_group(position: str) -> str:
    if position in _ISOLATED_POSITIONS:
        return 'isol'
    if position == 'f':
        return 'fina'
    if position == 'i':
        return 'init'
    if position == 'm':
        return 'medi'
    return position


def _position_form_label(position: str) -> str:
    if position in _ISOLATED_POSITIONS:
        return 'isol'
    return position or 'isol'


def merge_shadow_shaping_equivalent(shadow: str, survivor: str, *, walker: Any = None) -> Tuple[bool, str]:
    """Return ``(True, '')`` when a GOADB merge redirect is shaping-safe."""
    if shadow == survivor:
        return (True, '')
    shadow_lp = extract_glyph_letter_and_position(shadow)
    survivor_lp = extract_glyph_letter_and_position(survivor)
    if shadow_lp is None or survivor_lp is None:
        return (False, f'cannot parse positional form for {shadow!r} or {survivor!r}')
    shadow_code, shadow_pos = shadow_lp
    survivor_code, survivor_pos = survivor_lp
    if shadow_code != survivor_code:
        return (False, f'letter code mismatch: {shadow_code} vs {survivor_code}')
    if _position_form_group(shadow_pos) != _position_form_group(survivor_pos):
        from ..gsub.letter_codes import joining_type_for_letter_code
        jt = joining_type_for_letter_code(shadow_code)
        shadow_label = _position_form_label(shadow_pos)
        survivor_label = _position_form_label(survivor_pos)
        if jt == 'R':
            return (False, f'right-joining {shadow_code}: positional forms {shadow_label} vs {survivor_label} are not interchangeable')
        return (False, f'positional form mismatch: {shadow_label} vs {survivor_label} on letter {shadow_code}')
    if walker is not None:
        try:
            shadow_out = walker.shape_sequence([shadow]).output_sequence
            survivor_out = walker.shape_sequence([survivor]).output_sequence
        except Exception as exc:
            return (False, f'walker could not shape {shadow!r} or {survivor!r}: {exc}')
        if shadow_out != survivor_out:
            return (False, f"GSUB shaped output differs: {' '.join(shadow_out)} vs {' '.join(survivor_out)}")
    return (True, '')


def infer_component_survivor(glif_path: Path) -> Optional[str]:
    """If glif is a single-component clone, return the base glyph name."""
    if not glif_path.is_file():
        return None
    text = glif_path.read_text(encoding='utf-8')
    comps = re.findall('<component base="([^"]+)"', text)
    gname_m = re.search('<glyph name="([^"]+)"', text)
    gname = gname_m.group(1) if gname_m else ''
    if len(comps) == 1 and comps[0] != gname:
        return comps[0]
    return None
