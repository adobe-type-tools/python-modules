"""Unit tests for the anchor-grammar hub (``contextual/gsub/compact_anchor_resolver.py``).

Direct coverage of helpers extracted from
``scripts/anchors/anchor_consolidation_scan.py`` — bare-base validation,
mark-literal-token recognition, letter-slot validation, LA-composite decode,
and (walker-independent) code/position extraction.

The scanner-level behavior-invariance check lives in
``test_audit_anchors.py`` and the top-level scan invariant (474
nonconforming rows). This module guards the hub API itself against future
regressions.
"""

from __future__ import annotations

import unittest

from contextual.gsub.compact_anchor_resolver import (
    AR_BASES,
    CURS_BASES,
    MARK_BASES,
    MARK_DIGIT_FILTER_RE,
    MARK_GLYPH_RE,
    MULTI_COMPONENT_RE,
    WALKER_REMAP_MAX_DEPTH,
    anchor_name_conformance_issue,
    is_mark_literal_token,
    is_valid_bare_base,
    is_valid_letter_token,
    lam_alef_token_to_glyph,
    letter_code_and_position_from_glyph,
    longest_letter_code,
    walker_remap_glyph,
)


class TestBareBase(unittest.TestCase):
    def test_ar_bases_recognised(self):
        for base in AR_BASES:
            self.assertTrue(is_valid_bare_base(base), base)

    def test_mark_bases_recognised(self):
        for base in MARK_BASES:
            self.assertTrue(is_valid_bare_base(base), base)

    def test_curs_bases_recognised(self):
        for base in CURS_BASES:
            self.assertTrue(is_valid_bare_base(base), base)

    def test_multi_component_regex_underscored(self):
        for name in ("topAR_1", "bottomAR_2", "entry_3", "exit_10"):
            self.assertTrue(is_valid_bare_base(name), name)
            self.assertIsNotNone(MULTI_COMPONENT_RE.match(name), name)

    def test_multi_component_regex_bare_digit(self):
        # Adobe Urdu canonical form: no underscore between stem and ordinal.
        # NAMING_IMPLEMENTATION.md §11 documents both as canonically equivalent.
        for name in ("topAR1", "topAR2", "bottomAR1", "bottomAR2", "entry1", "exit10"):
            self.assertTrue(is_valid_bare_base(name), name)
            self.assertIsNotNone(MULTI_COMPONENT_RE.match(name), name)

    def test_multi_component_rejects_wrong_base(self):
        # ``commaAR_1`` and ``centerAR_1`` are not in the multi-component
        # whitelist (``NAMING_IMPLEMENTATION.md`` §11.2 lists only top/bottom/entry/exit).
        for name in ("commaAR_1", "strokeAR_1", "centerAR_1", "topARfoo",
                     "commaAR1", "strokeAR2", "centerAR3"):
            self.assertFalse(is_valid_bare_base(name), name)

    def test_unknown_bases_rejected(self):
        for name in ("bottom", "topArabic", "myAnchor", "arAnchor", ""):
            self.assertFalse(is_valid_bare_base(name), name)

    def test_ring_ar_bases_recognised(self):
        for name in ("ringAR", "ringAR1", "ringAR2"):
            self.assertTrue(is_valid_bare_base(name), name)
            self.assertIsNone(anchor_name_conformance_issue(name), name)
    def test_simple_letter_codes(self):
        # Base codes + typical positional variants.
        for code in ("B", "Bf", "Bm", "Bi", "B0", "B0m", "M", "Mf", "K2m", "H6"):
            self.assertTrue(is_valid_letter_token(code), code)

    def test_long_variant(self):
        # ``NAMING_IMPLEMENTATION.md`` §11.4 legacy Glyphs long variant (Rl, Zl, …).
        self.assertTrue(is_valid_letter_token("Rl"))

    def test_lam_alef_composites(self):
        for tok in ("LA", "LAf", "LAhf", "LAbf", "LAmf", "LAwf", "LAi", "LAm"):
            self.assertTrue(is_valid_letter_token(tok), tok)

    def test_lam_alef_rejects_unknown_variant(self):
        # Only h/b/m/w are legal Lam-Alef variant markers.
        for tok in ("LAxf", "LAqf", "LAff"):
            self.assertFalse(is_valid_letter_token(tok), tok)

    def test_empty_or_bogus(self):
        for code in ("", "zzz", "1", "-B"):
            self.assertFalse(is_valid_letter_token(code), code)

    def test_longest_letter_code_prefers_longer(self):
        # ``B0m`` is a valid full code — matches greedily.
        code, rest = longest_letter_code("B0m")
        self.assertEqual((code, rest), ("B0m", ""))

    def test_longest_letter_code_leaves_remainder(self):
        code, rest = longest_letter_code("Bm-M")
        self.assertEqual(code, "Bm")
        self.assertEqual(rest, "-M")

    def test_longest_letter_code_no_match(self):
        self.assertEqual(longest_letter_code("xxx"), ("", "xxx"))


class TestMarkLiteralToken(unittest.TestCase):
    def test_bare_mark_arrows(self):
        # Bare ``v`` / ``^`` are chain-slot mark-set elements, not literals.
        for tok in ("v", "^"):
            self.assertTrue(MARK_GLYPH_RE.match(tok), tok)
            self.assertTrue(is_mark_literal_token(tok), tok)

    def test_digit_mark_glyphs(self):
        for tok in ("v2", "v2:3", "^1", "^1:3", "v6"):
            self.assertTrue(is_mark_literal_token(tok), tok)
            self.assertTrue(MARK_DIGIT_FILTER_RE.match(tok), tok)

    def test_production_mark_glyph_names(self):
        # Bare production mark glyph names in chain slots (B2, A3, B6, …).
        for tok in ("B2", "A3", "B6"):
            self.assertTrue(is_mark_literal_token(tok), tok)

    def test_letter_codes_not_marks(self):
        # These are letter tokens, not mark literals.
        for tok in ("B", "Bm", "B0m", "M", "K", "K2", "H2"):
            self.assertFalse(
                is_mark_literal_token(tok), f"{tok!r} classified as mark literal"
            )


class TestLamAlefTokenToGlyph(unittest.TestCase):
    def test_defaults_to_final(self):
        # No position marker → final (LamAlef only has right-join geometry).
        self.assertEqual(lam_alef_token_to_glyph("LA"), "arLamAlef.f")

    def test_explicit_positions(self):
        # ``LAf`` = plain lamalef, final. ``LAi`` = plain lamalef, initial.
        # Note ``LAm`` is *not* medial lamalef — the token grammar
        # ``LA([hbmw]?)([imsf]?)`` reads the ``m`` as the **madda** variant
        # marker (position defaults to final); explicit medial spelling
        # would be ``LAmm`` (madda + medial) which is not attested.
        self.assertEqual(lam_alef_token_to_glyph("LAf"), "arLamAlef.f")
        self.assertEqual(lam_alef_token_to_glyph("LAi"), "arLamAlef.i")

    def test_variants(self):
        self.assertEqual(lam_alef_token_to_glyph("LAhf"), "arLamAlefHamza.f")
        self.assertEqual(
            lam_alef_token_to_glyph("LAbf"), "arLamAlefHamzaB.f"
        )
        self.assertEqual(lam_alef_token_to_glyph("LAmf"), "arLamAlefMadda.f")
        self.assertEqual(lam_alef_token_to_glyph("LAwf"), "arLamAlefWasla.f")

    def test_non_lam_alef_returns_none(self):
        self.assertIsNone(lam_alef_token_to_glyph("Bm"))
        self.assertIsNone(lam_alef_token_to_glyph("B6"))
        self.assertIsNone(lam_alef_token_to_glyph("LAxf"))


class TestAnchorNameConformance(unittest.TestCase):
    def test_bare_bases_ok(self):
        for name in ("topAR", "bottomAR", "_topAR", "entry", "exit", "entry_2"):
            self.assertIsNone(
                anchor_name_conformance_issue(name),
                f"{name} unexpectedly flagged",
            )

    def test_grammar_conformant_contexts(self):
        conformant = [
            "bottomAR.Of",
            "topAR.F0m-A^Km-M:Km-Mf^",
            "bottomAR.B0i-Y*v2:3",
            "bottomAR.Hm-HvHm-Ef",
            "topAR.~Bm^",
            "bottomAR.B0m-Av",
            "topAR.M:Mf",
            "bottomAR.LAf",
            "bottomAR.Rl",
        ]
        for name in conformant:
            self.assertIsNone(
                anchor_name_conformance_issue(name), f"{name!r} flagged"
            )

    def test_unknown_base(self):
        self.assertEqual(
            anchor_name_conformance_issue("mystery.Bm"),
            "unknown_base_anchor",
        )

    def test_bad_separator_double_dot(self):
        # Multi-dot forms fail early with ``bad_separator``.
        self.assertEqual(
            anchor_name_conformance_issue("bottomAR.Bm.foo"),
            "bad_separator",
        )

    def test_empty_context(self):
        # Base + trailing dot with no context.
        issue = anchor_name_conformance_issue("bottomAR.")
        self.assertIn(issue, ("empty_context", "unparseable"))

    def test_afdko_whitelist(self):
        # ``@`` is not in the AFDKO whitelist for anchor names.
        self.assertEqual(
            anchor_name_conformance_issue("bottomAR.@Bm"), "unparseable"
        )

    def test_whole_chain_or_conformant(self):
        """``NAMING_IMPLEMENTATION.md`` §11.3.6b: top-level ``|`` splits into independently-valid branches.

        Distinct from the deprecated ``v|`` lookupflag prefix above -- these are
        real shipping spellings, so a validator that treated ``|`` as a bad
        separator would silently drop them from every consolidation scan.
        """
        for name in (
            "bottomAR.B0m-Ef|B0m-S+Sm-Ef",
            "bottomAR.Hm-AfvKm-Ef:Lm-Ef|Hm-HvHm-Ef",
            "commaAR.B0m-Ef|B0m-Av+Km-Ef:Lm-Ef|B0m-A+Km-Ef:Lm-Ef",
            "bottomAR.F0m-Ef|F0m-Ef^|~R*F0m-Ef|~R*F0m-Ef^",
        ):
            self.assertIsNone(
                anchor_name_conformance_issue(name), f"{name!r} flagged"
            )

    def test_whole_chain_or_malformed_boundaries(self):
        # An empty branch is not a chain: leading / trailing / doubled ``|``.
        for name in ("bottomAR.|Of", "bottomAR.Of|", "bottomAR.Of||Om-Ef"):
            self.assertEqual(
                anchor_name_conformance_issue(name), "bad_separator", name
            )

    def test_whole_chain_or_branch_must_itself_be_valid(self):
        # Each branch is parsed on its own -- one bad branch fails the name.
        self.assertEqual(
            anchor_name_conformance_issue("bottomAR.Of|@Bm"), "unparseable"
        )

    def test_two_stars_in_one_branch(self):
        # ``NAMING_IMPLEMENTATION.md`` §11.3.7: ``*`` is the current glyph and occurs at most once per branch.
        self.assertEqual(
            anchor_name_conformance_issue("bottomAR.v-*Cm-Ef*v-"), "bad_separator"
        )

    def test_adjacent_mark_slots_unparseable(self):
        # ``NAMING_IMPLEMENTATION.md`` §11.3.5 "Not yet supported": no letter code between two mark slots.
        for name in ("bottomAR.vv", "bottomAR.v-v-", "bottomAR.v2^"):
            self.assertEqual(
                anchor_name_conformance_issue(name), "unparseable", name
            )


class TestLetterCodeAndPosition(unittest.TestCase):
    def test_positional_glyphs(self):
        self.assertEqual(
            letter_code_and_position_from_glyph("arHah.m"), ("C", "m")
        )
        self.assertEqual(
            letter_code_and_position_from_glyph("arSad.i"), ("Ss", "i")
        )
        self.assertEqual(
            letter_code_and_position_from_glyph("arBeh0.f"), ("B0", "f")
        )

    def test_no_position(self):
        pair = letter_code_and_position_from_glyph("arBeh")
        self.assertEqual(pair, ("B", ""))

    def test_compound_suffix_bails(self):
        # ``arHeh.m-Ef`` is a valid production glyph but not a plain positional
        # target; walker-remap semantics require the plain positional form.
        self.assertIsNone(
            letter_code_and_position_from_glyph("arHeh.m-Ef")
        )

    def test_unknown_glyph(self):
        self.assertIsNone(
            letter_code_and_position_from_glyph("arNotAGlyph")
        )


class TestWalkerRemapEdgeCases(unittest.TestCase):
    """Walker-remap requires a live GSUB walker; here we cover the
    walker-free early-return paths."""

    def test_no_walker_returns_none(self):
        self.assertIsNone(walker_remap_glyph("arJeem.m", None, set()))

    def test_glyph_without_dot_returns_none(self):
        self.assertIsNone(walker_remap_glyph("arJeem", object(), set()))

    def test_unknown_position_suffix_returns_none(self):
        # ``.foo`` is not one of i/m/f/s — cannot walker-remap.
        self.assertIsNone(walker_remap_glyph("arJeem.foo", object(), set()))

    def test_walker_max_depth_positive(self):
        # Sanity: iteration budget is positive and small.
        self.assertGreaterEqual(WALKER_REMAP_MAX_DEPTH, 2)
        self.assertLess(WALKER_REMAP_MAX_DEPTH, 20)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
