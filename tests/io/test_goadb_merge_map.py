"""Unit tests for GOADB shadow → survivor resolution."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path


from contextual.io.goadb_parser import (
    extract_glyph_letter_and_position,
    glyph_reachability_status,
    merge_shadow_shaping_equivalent,
    resolve_shadow_survivor,
    resolve_goadb_merge_shadow,
)


class TestGoadbMergeMap(unittest.TestCase):
    def setUp(self) -> None:
        self.active = {"arFeh0.m-M", "arKaf.m-M", "arZain.f"}
        self.shadows = {
            "arFeh0.m-Mf": ("arFeh0.m-M", "goadb-merge"),
            "arFeh0.m-Mf-alt": ("arFeh0.m-Mf", "goadb-merge"),
            "arGhost.m": ("", "goadb-decomposed"),
            "arLoop.a": ("arLoop.b", "goadb-merge"),
            "arLoop.b": ("arLoop.a", "goadb-merge"),
        }

    def test_resolve_single_hop(self) -> None:
        self.assertEqual(
            resolve_shadow_survivor("arFeh0.m-Mf", self.active, self.shadows),
            "arFeh0.m-M",
        )

    def test_resolve_multi_hop(self) -> None:
        self.assertEqual(
            resolve_shadow_survivor("arFeh0.m-Mf-alt", self.active, self.shadows),
            "arFeh0.m-M",
        )

    def test_active_glyph_returns_self(self) -> None:
        self.assertEqual(
            resolve_shadow_survivor("arFeh0.m-M", self.active, self.shadows),
            "arFeh0.m-M",
        )

    def test_unknown_glyph_returns_none(self) -> None:
        self.assertIsNone(
            resolve_shadow_survivor("arMissing.m", self.active, self.shadows)
        )

    def test_decomposed_upstream_returns_none(self) -> None:
        self.assertIsNone(
            resolve_shadow_survivor("arGhost.m", self.active, self.shadows)
        )

    def test_cycle_returns_none(self) -> None:
        self.assertIsNone(
            resolve_shadow_survivor("arLoop.a", self.active, self.shadows)
        )

    def test_glyph_reachability_active(self) -> None:
        detail, surv = glyph_reachability_status("arFeh0.m-M", self.active, self.shadows)
        self.assertIsNone(detail)
        self.assertEqual(surv, "arFeh0.m-M")

    def test_glyph_reachability_shadow_resolves(self) -> None:
        detail, surv = glyph_reachability_status("arFeh0.m-Mf", self.active, self.shadows)
        self.assertIsNone(detail)
        self.assertEqual(surv, "arFeh0.m-M")

    def test_glyph_reachability_decomposed(self) -> None:
        detail, surv = glyph_reachability_status("arGhost.m", self.active, self.shadows)
        self.assertEqual(detail, "decomposed_upstream")
        self.assertIsNone(surv)

    def test_resolve_goadb_merge_shadow_rejects_active_without_shadow(self) -> None:
        self.assertEqual(
            resolve_goadb_merge_shadow("arZain.f", self.active, self.shadows),
            "arZain.f",
        )

    def test_resolve_goadb_merge_shadow_accepts_merge_chain(self) -> None:
        self.assertEqual(
            resolve_goadb_merge_shadow("arFeh0.m-Mf", self.active, self.shadows),
            "arFeh0.m-M",
        )

    def test_extract_glyph_letter_and_position_medial_context(self) -> None:
        self.assertEqual(
            extract_glyph_letter_and_position("arFeh0.m-Mf"),
            ("F0", "m"),
        )
        self.assertEqual(
            extract_glyph_letter_and_position("arFeh0.m-M"),
            ("F0", "m"),
        )

    def test_extract_glyph_letter_and_position_zain_final(self) -> None:
        self.assertEqual(extract_glyph_letter_and_position("arZain.f"), ("Z", "f"))
        self.assertEqual(extract_glyph_letter_and_position("arZain"), ("Z", ""))

    def test_merge_shadow_shaping_equivalent_feh_medial_pass(self) -> None:
        ok, reason = merge_shadow_shaping_equivalent("arFeh0.m-Mf", "arFeh0.m-M")
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_merge_shadow_shaping_equivalent_undrawn_final_still_judged(self) -> None:
        """The gate is name-only by design; absent ``.f`` names never reach it.

        ``arWaw.f`` is not drawn in Adobe Urdu (bare ``arWaw`` *is* the final
        form), so on names alone this pair reads as fina→isol on a right-joining
        letter and the gate rejects it — correctly, for the information it has.
        Such a pair is never formed in the first place: the anchor decoder falls
        an absent ``.f`` back to its bare base at parse time, so no phantom
        shadow/survivor pair exists to judge. See
        ``compact_anchor_resolver._BodyParseEngine._suppress_absent_final``.
        """
        ok, reason = merge_shadow_shaping_equivalent("arWaw.f", "arWaw")
        self.assertFalse(ok)
        self.assertIn("right-joining", reason)

    def test_merge_shadow_shaping_equivalent_zain_final_fail(self) -> None:
        ok, reason = merge_shadow_shaping_equivalent("arZain.f", "arZain")
        self.assertFalse(ok)
        self.assertIn("right-joining", reason)
        self.assertIn("Z", reason)

    def test_merge_shadow_shaping_equivalent_walker_mismatch_returns_false(self) -> None:
        class _Result:
            def __init__(self, seq):
                self.output_sequence = seq

        class _Walker:
            def shape_sequence(self, seq):
                if seq == ["arFeh0.m-Mf"]:
                    return _Result(["shadow"])
                return _Result(["survivor"])

        ok, reason = merge_shadow_shaping_equivalent(
            "arFeh0.m-Mf", "arFeh0.m-M", walker=_Walker()
        )
        self.assertFalse(ok)
        self.assertIn("GSUB shaped output differs", reason)

    def test_merge_shadow_shaping_equivalent_walker_failure_fails_closed(self) -> None:
        """A walker exception is a defect on this redirect, not a scan-wide crash.

        Neither the old silent ``except: pass`` (which passed the merge as
        shaping-safe) nor an uncaught propagation (which would abort the whole
        scan/emit pass over every other pair) matches this gate's fail-closed
        contract.
        """

        class _Walker:
            def shape_sequence(self, seq):
                raise RuntimeError(f"bad walker for {seq[0]}")

        ok, reason = merge_shadow_shaping_equivalent(
            "arFeh0.m-Mf", "arFeh0.m-M", walker=_Walker()
        )
        self.assertFalse(ok)
        self.assertIn("bad walker", reason)


if __name__ == "__main__":
    unittest.main()
