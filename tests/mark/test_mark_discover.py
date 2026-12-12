"""discover_marks_from_anchors bucketing (C8 aggregate composition, MARK_FEATURE_WRITER_SPEC.md §7.2.3)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path


from contextual.io.ufo_reader import GlyphAnchor
from contextual.cmark.emit_cmark import (
    STEM_DIRECTION,
    discover_marks_from_anchors,
)


def _anchor(glyph: str, name: str) -> GlyphAnchor:
    return GlyphAnchor(glyph_name=glyph, anchor_name=name, x=0, y=0)


class TestDiscoverMarks(unittest.TestCase):
    def test_center_ar_is_neither_aggregate(self) -> None:
        # MARK_FEATURE_WRITER_SPEC.md §7.2.3 Option 1: centerAR is its own zone — not below, not above.
        # It filters on @MC_centerAR and never widens, so it must not appear in
        # @MarksBelow (nor @MarksAbove).
        above, below = discover_marks_from_anchors([_anchor("C1", "_centerAR")])
        self.assertEqual(above, [])
        self.assertEqual(below, [])

    def test_comma_ar_only_is_below(self) -> None:
        above, below = discover_marks_from_anchors(
            [_anchor("B6", "_commaAR"), _anchor("B6", "bottomAR")]
        )
        self.assertEqual(above, [])
        self.assertEqual(below, ["B6"])

    def test_stroke_ar_only_is_above(self) -> None:
        above, below = discover_marks_from_anchors([_anchor("SA", "_strokeAR")])
        self.assertEqual(above, ["SA"])
        self.assertEqual(below, [])

    def test_bottom_plus_center_stays_below_only(self) -> None:
        # A glyph carrying both _bottomAR and _centerAR is below (from bottom),
        # and center contributes nothing — center is its own zone.
        above, below = discover_marks_from_anchors(
            [_anchor("RG", "_bottomAR"), _anchor("RG", "_centerAR")]
        )
        self.assertEqual(above, [])
        self.assertEqual(below, ["RG"])

    def test_non_mark_anchor_ignored(self) -> None:
        above, below = discover_marks_from_anchors([_anchor("X", "bottomAR")])
        self.assertEqual(above, [])
        self.assertEqual(below, [])

    def test_glyph_with_both_families_is_in_both_aggregates(self) -> None:
        # A glyph carrying anchors from both directions is a member of both
        # aggregates (C8: membership per stem, not exclusive bucketing).
        above, below = discover_marks_from_anchors(
            [_anchor("X", "_topAR"), _anchor("X", "_bottomAR")]
        )
        self.assertEqual(above, ["X"])
        self.assertEqual(below, ["X"])

    def test_trailing_digit_component_suffix_still_matches_stem(self) -> None:
        # `_topAR2` strips to `_topAR` → above.
        above, below = discover_marks_from_anchors([_anchor("A1", "_topAR2")])
        self.assertEqual(above, ["A1"])
        self.assertEqual(below, [])

    def test_every_component_index_spelling_matches_the_stem(self) -> None:
        # The three canonical spellings (NAMING_IMPLEMENTATION.md §11.2) must reduce alike. The ordinal
        # form is the Adobe house spelling and the one AFDKO's markFeatureWriter
        # documents for mark-to-ligature; the `rstrip("0123456789")` rule this
        # replaced silently missed it (and left `_topAR_1` as `_topAR_`), so such
        # a mark dropped out of both aggregates with no error.
        for anchor_name in ("_topAR2", "_topAR_2", "_topAR1ST", "_topAR3RD"):
            with self.subTest(anchor_name=anchor_name):
                above, below = discover_marks_from_anchors(
                    [_anchor("A1", anchor_name)]
                )
                self.assertEqual(above, ["A1"])
                self.assertEqual(below, [])

    def test_unknown_stem_is_skipped(self) -> None:
        # A stem absent from STEM_DIRECTION contributes to neither aggregate.
        above, below = discover_marks_from_anchors([_anchor("X", "_topHE")])
        self.assertEqual(above, [])
        self.assertEqual(below, [])


class TestStemDirectionMap(unittest.TestCase):
    def test_center_maps_to_none(self) -> None:
        self.assertIsNone(STEM_DIRECTION["_centerAR"])

    def test_arabic_directions(self) -> None:
        self.assertEqual(STEM_DIRECTION["_topAR"], "above")
        self.assertEqual(STEM_DIRECTION["_strokeAR"], "above")
        self.assertEqual(STEM_DIRECTION["_bottomAR"], "below")
        self.assertEqual(STEM_DIRECTION["_commaAR"], "below")


if __name__ == "__main__":
    unittest.main()
