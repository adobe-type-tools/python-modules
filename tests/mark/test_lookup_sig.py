"""Tests for contextual lookup signature builder (C1 v2)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


from contextual.cmark.lookup_sig import (
    LOOKUP_SIG_MAX_READABLE,
    bases_class_from_anchor,
    emit_lookup_sig,
    lookup_emit_from_anchor,
    lookup_hash_comment,
    lookup_name_from_anchor,
    lookup_sig_from_anchor,
    undefined_class_tokens,
    unmapped_tilde_tokens,
)


@pytest.mark.parametrize(
    "anchor,sig",
    [
        ("bottomAR.Hm-HvHm-Ef", "HmH_B_HmEf"),
        ("bottomAR.B0i-Yf*v2:3", "B0iYf_CURRENT_B2-3"),
        ("bottomAR.Of", "Of"),
        ("bottomAR.~Rl*", "CLASS-Rl_CURRENT"),
        ("bottomAR.~R*", "CLASS-R_CURRENT"),
        ("bottomAR.Km-M:Lm-M", "KmM-LmM"),
        ("topAR.K2f:~Km", "K2f-CLASS-Km"),
        ("topAR.~Bm^", "CLASS-Bm_A"),
        (
            "bottomAR.B0m-Av+Af:Ahf:A5f:Aaf:Awf:D",
            "B0mA_B_Af-Ahf-A5f-Aaf-Awf-D",
        ),
    ],
)
def test_lookup_sig_examples(anchor: str, sig: str) -> None:
    got, err, _ = lookup_sig_from_anchor(anchor)
    assert err is None
    assert got == sig


def test_lookup_and_bases_names() -> None:
    lookup, sig, err = lookup_name_from_anchor("bottomAR.Hm-HvHm-Ef")
    assert err is None
    assert sig == "HmH_B_HmEf"
    assert lookup == "MARK_BASE_bottomAR_HmH_B_HmEf"

    bases, sig2, err2 = bases_class_from_anchor("bottomAR.Hm-HvHm-Ef")
    assert err2 is None
    assert sig2 == sig
    assert bases == "@BASES_bottomAR_HmH_B_HmEf"


@pytest.mark.parametrize(
    "narrowed,aggregate",
    [
        ("bottomAR.v-", "bottomAR.v"),
        ("topAR.^-", "topAR.^"),
        ("bottomAR.Cm-Efv-", "bottomAR.Cm-Efv"),
        ("bottomAR.B0m-Av-", "bottomAR.B0m-Av"),
    ],
)
def test_narrowed_mark_slot_does_not_collide_with_aggregate(
    narrowed: str, aggregate: str
) -> None:
    """§11.3.5: ``v-`` (@TashkilBelow) is a *subset* of ``v`` (@MarksBelow).

    They select different chain-slot classes, so they must not share a lookup
    name -- a collision emits two ``lookup`` blocks under one name, which is a
    ``makeotf`` duplicate-lookup FATAL.
    """
    narrow_sig, narrow_err, _ = lookup_sig_from_anchor(narrowed)
    agg_sig, agg_err, _ = lookup_sig_from_anchor(aggregate)
    assert narrow_err is None, narrowed
    assert agg_err is None, aggregate
    assert narrow_sig != agg_sig, f"{narrowed} and {aggregate} share sig {narrow_sig}"

    narrow_lookup, _, _ = lookup_name_from_anchor(narrowed)
    agg_lookup, _, _ = lookup_name_from_anchor(aggregate)
    assert narrow_lookup != agg_lookup


@pytest.mark.parametrize(
    "anchor,sig",
    [
        ("bottomAR.v-", "_BT"),
        ("topAR.^-", "_AT"),
        ("bottomAR.Cm-Efv-", "CmEf_BT"),
        ("bottomAR.B0m-Av-", "B0mA_BT"),
    ],
)
def test_narrowed_mark_slot_sig_token(anchor: str, sig: str) -> None:
    """The narrowed slot decodes to ``BT``/``AT``, not a mangled letter core.

    ``Cm-Efv-`` previously swallowed the hyphen into the letter fragment and
    produced ``CmEfB_``; the tail is its own chain slot, so it joins with ``_``.
    """
    got, err, _ = lookup_sig_from_anchor(anchor)
    assert err is None
    assert got == sig


def test_unmapped_tilde_in_or_branch() -> None:
    assert unmapped_tilde_tokens("topAR.K2f:~Km") == []


def test_undefined_class_when_mapped_class_missing_from_fea() -> None:
    # ~Km maps to @KAF_M; if @KAF_M isn't in the project FEA, that's a
    # defect distinct from an unmapped token (C7 step 2).
    assert undefined_class_tokens("topAR.K2f:~Km", set()) == ["@KAF_M"]


def test_undefined_class_clean_when_class_present() -> None:
    assert undefined_class_tokens("topAR.K2f:~Km", {"@KAF_M"}) == []


def test_undefined_class_empty_for_non_contextual() -> None:
    assert undefined_class_tokens("topAR", set()) == []


def test_tilde_class_sig_uses_hyphen_disambiguator() -> None:
    """``~R`` vs ``~Rl`` must not collapse; ``_`` is reserved for slot joins only."""
    sig_r, err_r, _ = lookup_sig_from_anchor("bottomAR.~R*")
    sig_rl, err_rl, _ = lookup_sig_from_anchor("bottomAR.~Rl*")
    assert err_r is None and err_rl is None
    assert sig_r == "CLASS-R_CURRENT"
    assert sig_rl == "CLASS-Rl_CURRENT"
    assert sig_r != sig_rl


def test_emit_lookup_sig_readable_when_within_cap() -> None:
    sig = "A" * LOOKUP_SIG_MAX_READABLE
    emit, hashed = emit_lookup_sig(sig, "bottomAR.example")
    assert emit == sig
    assert hashed is False


def test_emit_lookup_sig_hashes_when_over_cap() -> None:
    sig = "A" * (LOOKUP_SIG_MAX_READABLE + 1)
    anchor = "bottomAR.very-long-chain"
    emit, hashed = emit_lookup_sig(sig, anchor)
    assert hashed is True
    assert emit.startswith("_h")
    assert len(emit) == 2 + 8


def test_lookup_hash_comment() -> None:
    sig = "B" * 50
    anchor = "bottomAR.x"
    assert lookup_hash_comment(anchor, sig) == f"# anchor: {anchor}  sig: {sig}"


def test_fea_name_sanitizes_hyphens() -> None:
    lookup, bases, sig, hashed, err = lookup_emit_from_anchor(
        "bottomAR.Km-M:Lm-M"
    )
    assert err is None
    assert hashed is False
    assert sig == "KmM-LmM"
    assert lookup == "MARK_BASE_bottomAR_KmM_LmM"
    assert bases == "@BASES_bottomAR_KmM_LmM"


def test_lookup_emit_hashes_long_sig() -> None:
    anchor = "bottomAR.Hm-HvHm-Ef"
    lookup, bases, sig, hashed, err = lookup_emit_from_anchor(anchor)
    assert err is None
    assert hashed is False
    assert lookup == "MARK_BASE_bottomAR_HmH_B_HmEf"
    assert bases == "@BASES_bottomAR_HmH_B_HmEf"

    long_sig = "X" * (LOOKUP_SIG_MAX_READABLE + 1)
    emit, hashed2 = emit_lookup_sig(long_sig, anchor)
    assert hashed2 is True
    lookup2 = f"MARK_BASE_bottomAR_{emit}"
    assert len(lookup2) < len(f"MARK_BASE_bottomAR_{long_sig}")
