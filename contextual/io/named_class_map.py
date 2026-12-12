"""Authoritative anchor ``~token`` → FEA ``@class`` map for Secure Attachments v1.1.

Imported by the dangling-anchor audit and the runtime named-class resolver.
Do not duplicate this table elsewhere — drift has broken parity before.

RoboFont runtime uses a vendored copy in
``RelationsAdjust.roboFontExt/lib/named_class_map.py`` (see
``tests/deduplication/test_named_class_map_mirrors.py``).

Census arithmetic (``AdobeUrdu-Regular.ufo``, 2026-06 headless scan):

- **47** context rows in ``named_class_deferred`` / decode-failed bucket (all ``~`` forms).
- **~40** of those are pilot ``~R`` / ``~Rl`` host×anchor rows → should resolve in v1.1.
- **~7** remain deferred (``~Bm`` / ``~Km`` / ``~Ttm`` top-mark forms).
- 40 + 7 = 47 (the ``sources/anchors`` row count for top-mark tokens is ~9; census
  counts unique host×anchor *paths*, not raw anchor-table lines).

**2026-06-18:** ``~Bm``, ``~Km``, ``~Ttm`` added to ``PILOT_RESOLVE_TOKENS``; census
holdouts cleared.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/named_class_map.py
This module is intentionally vendored between the repo tree and the RelationsAdjust.roboFontExt bundle so the extension installs standalone in RoboFont while the CLI/tests still exercise the same logic. Keep both sides in sync.
"""
from __future__ import annotations
import re
from pathlib import Path
from typing import Collection, FrozenSet, Iterator, Optional, Set
NAMED_CLASS_MAP: dict[str, str] = {'~Bm': '@BEH_M', '~Km': '@KAF_M', '~Ttm': '@TAH_M', '~R': '@GPOS_DESCENDERS', '~Rl': '@GPOS_REH_LONG'}
PILOT_RESOLVE_TOKENS: FrozenSet[str] = frozenset(NAMED_CLASS_MAP)
NAMED_CLASS_DEFERRED: FrozenSet[str] = frozenset()
_NAMED_CLASS_TOKEN_RE = re.compile('~[A-Za-z][A-Za-z0-9_]*')

def normalize_named_class_token(token: str) -> str:
    """Return token with leading ``~`` (e.g. ``Rl`` → ``~Rl``)."""
    token = token.strip()
    if not token:
        return token
    return token if token.startswith('~') else f'~{token}'

def fea_class_for_token(token: str, fea_classes: Optional[Collection[str]]=None) -> Optional[str]:
    """Map ``~Rl`` → ``@GPOS_REH_LONG`` or direct ``~CLASS`` → ``@CLASS``."""
    norm = normalize_named_class_token(token)
    mapped = NAMED_CLASS_MAP.get(norm)
    if mapped is not None:
        return mapped
    if fea_classes is not None and norm.startswith('~') and (len(norm) > 1):
        bare = norm[1:]
        at_name = f'@{bare}'
        if at_name in fea_classes or bare in fea_classes:
            return at_name
    return None

def fea_class_key_for_token(token: str, fea_classes: Optional[Collection[str]]=None) -> Optional[str]:
    """Map ``~Rl`` → ``GPOS_REH_LONG`` (bare key for ``classes_expanded``)."""
    fea_class = fea_class_for_token(token, fea_classes=fea_classes)
    if not fea_class:
        return None
    return fea_class[1:] if fea_class.startswith('@') else fea_class

def extract_named_class_tokens(text: str) -> list[str]:
    """All ``~Name`` tokens in an anchor body (longest-match per occurrence)."""
    return _NAMED_CLASS_TOKEN_RE.findall(text)

def iter_corpus_named_class_tokens(anchors_path: Path) -> Iterator[str]:
    """Yield unique ``~`` tokens from the ``sources/anchors`` TSV (anchor column).

    .. deprecated:: 2026-07-30
       The flat ``sources/anchors`` ledger was hand-maintained and drifted from the
       UFO (22 live anchors absent, 9 retired ones still listed). Use
       :func:`iter_ufo_named_class_tokens`, which reads the UFO directly. Retained
       only for reading an archived ledger snapshot.
    """
    seen: Set[str] = set()
    with anchors_path.open(encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            parts = line.split('\t')
            if len(parts) < 2:
                continue
            anchor_name = parts[1]
            for tok in extract_named_class_tokens(anchor_name):
                if tok not in seen:
                    seen.add(tok)
                    yield tok

def iter_ufo_named_class_tokens(ufo_path: Path) -> Iterator[str]:
    """Yield unique ``~`` tokens from every anchor name in a UFO.

    The UFO is the SSOT; this replaces the drifting flat-ledger scan above. Reads
    the ``.glif`` files directly rather than via ``UFOReader`` so the module stays
    dependency-free for the RoboFont bundle mirror.
    """
    import xml.etree.ElementTree as ET
    seen: Set[str] = set()
    glyphs_dir = Path(ufo_path) / 'glyphs'
    for glif in sorted(glyphs_dir.glob('*.glif')):
        try:
            root = ET.parse(glif).getroot()
        except ET.ParseError:
            continue
        for anchor in root.iter('anchor'):
            anchor_name = anchor.get('name')
            if not anchor_name:
                continue
            for tok in extract_named_class_tokens(anchor_name):
                if tok not in seen:
                    seen.add(tok)
                    yield tok

def corpus_tokens_accounted_for(corpus_tokens: Set[str]) -> bool:
    """True when every token is mapped or explicitly deferred (no silent fall-through)."""
    allowed = set(NAMED_CLASS_MAP) | set(NAMED_CLASS_DEFERRED)
    return corpus_tokens <= allowed
