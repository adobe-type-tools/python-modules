"""
mark_anchor_stem.py — the one rule for stripping a ligature-component index
off an anchor name (``NAMING_IMPLEMENTATION.md`` §11.2 / NAMING_IMPLEMENTATION.md §"Ligature component
anchors").

A ligature-component anchor carries the index of the component it positions.
``STEM_DIRECTION`` defines the direction aggregates shared by discovery and writer policy.
Three spellings are canonically equivalent, and this module reduces all of them
to the same family stem so that a base anchor pairs with its mark anchor:

    bare digit   topAR1      (canonical in AdobeUrdu)
    underscored  topAR_1     (spec form)
    ordinal      aboveAR1ST  (Adobe house form: MyriadArabic, AdobeClean-Arabic,
                             SourceArabicSans, AdobeNaskh, AUB-Fonts, …)

All three -> ``topAR`` / ``aboveAR``, which is the name the ``_``-prefixed mark
anchor actually carries. Fonts using the ordinal form only ever define
``_aboveAR`` / ``_belowAR``, never ``_aboveAR1ST``, so a stem rule blind to
``ST|ND|RD|TH`` resolves no anchor pair at all: the mark silently does not draw
(RelationsAdjust preview) and the mark glyph silently falls out of the
``@MarksAbove`` / ``@MarksBelow`` filtering aggregates (headless mark writer).

Every consumer shares this regex rather than re-deriving it. Three independent
copies existed before — ``ui_helpers._TRAILING_LIGATURE_DIGIT_RE`` (``_?\\d+$``)
and two ``rstrip("0123456789")`` spellings in ``mark_picker`` / ``emit_cmark``
— and they had already drifted: ``rstrip`` leaves ``topAR_1`` as ``topAR_``,
where the regex correctly yields ``topAR``.

Deliberately dependency-free (stdlib ``re`` only). The RelationsAdjust bundle
cannot import ``emit_cmark``, which pulls in ``ufo_reader``, so a tiny
vendored module is what lets both runtimes share one rule.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/mark_anchor_stem.py
This module is intentionally vendored between the repo tree and the RelationsAdjust.roboFontExt bundle so the extension installs standalone in RoboFont while the CLI/tests still exercise the same logic. Keep both sides in sync.
"""
from __future__ import annotations
import re
from typing import Optional, Tuple
from contextual.gsub.script_profiles import COMPONENT_INDEX_PATTERN, STEM_DIRECTION, ctx_base_regex
TRAILING_COMPONENT_INDEX_RE = re.compile(COMPONENT_INDEX_PATTERN + '$')
CTX_BASE_RE = ctx_base_regex(COMPONENT_INDEX_PATTERN)

def ctx_base_re() -> re.Pattern[str]:
    """Return the current contextual base-anchor regex for all registered script tags."""
    return ctx_base_regex(COMPONENT_INDEX_PATTERN)

def split_component_index(anchor_name: str) -> Tuple[str, Optional[int], str]:
    """Split an anchor name into ``(stem, component_index, context_body)``.

    ``topAR2.Lf`` -> ``("topAR", 2, ".Lf")``; ``_commaAR`` -> ``("_commaAR",
    None, "")``. All three index spellings reduce alike and the ``_`` prefix is
    preserved, exactly as :func:`anchor_stem` does — this is that same one rule,
    handing back the two parts it throws away.

    A consumer that needs the index, or needs to know an anchor carries a
    ``NAMING_IMPLEMENTATION.md`` §11.3 contextual body, calls this rather than
    re-deriving the split. Re-deriving it is how the three copies this module
    replaced drifted apart in the first place.
    """
    if not anchor_name:
        return ('', None, '')
    name = str(anchor_name)
    head = name.split('.')[0].split('+')[0].split('*')[0]
    body = name[len(head):]
    match = TRAILING_COMPONENT_INDEX_RE.search(head)
    if match is None:
        return (head, None, body)
    digits = ''.join((char for char in match.group() if char.isdigit()))
    return (head[:match.start()], int(digits) if digits else None, body)

def anchor_stem(anchor_name: str) -> str:
    """Family stem of an anchor name: ``aboveAR1ST`` -> ``aboveAR``.

    Strips the ``NAMING_IMPLEMENTATION.md`` §11.3 contextual body first (``topAR1.Lf`` -> ``topAR1``), then
    the component index. The ``_`` prefix of a mark anchor is preserved —
    ``_bottomAR2ND`` -> ``_bottomAR`` — so this is usable on either side of a
    pair; see :func:`mark_anchor_family` for the mark-side-typed alias.

    Returns ``""`` for an empty/None input.
    """
    return split_component_index(anchor_name)[0]

def mark_anchor_family(mark_anchor_name: str) -> str:
    """Family stem of a mark (``_``-prefixed) anchor: ``_bottomAR2`` -> ``_bottomAR``.

    Alias of :func:`anchor_stem` named for the mark side, which is how the
    direction maps (``STEM_DIRECTION``,
    ``mark_picker.MARK_FAMILY_DIRECTION``) are keyed.
    """
    return anchor_stem(mark_anchor_name)
