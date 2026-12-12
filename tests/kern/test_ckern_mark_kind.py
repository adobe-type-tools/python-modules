from __future__ import annotations

import sys
from pathlib import Path

import pytest


from contextual.ckern.ckern_mark_kind import (
    HARAKAT,
    IJAM,
    CKERN_HARAKAT_ABOVE_ARAB,
    CKERN_HARAKAT_BELOW_ARAB,
    CKERN_HARAKAT_CENTER_ARAB,
    CKERN_IJAM_ABOVE_ARAB,
    CKERN_IJAM_BELOW_ARAB,
    CKERN_IJAM_CENTER_ARAB,
    UNRULED_MARKS,
    KernMarkSideError,
    classify_mark_kind,
    derive_mark_kind_classes,
    mark_side_for_stem,
    require_mark_sides,
    substitution_roles,
)


def test_substitution_shape_separates_decomposition_from_composition():
    decomposed, composed = substitution_roles(
        [
            (1, ["arBeh0", "B1"]),
            (1, ["arFeh0", "C1"]),
            (2, ["arShaddaFatha"]),
        ]
    )

    assert decomposed == {"arBeh0", "B1", "arFeh0", "C1"}
    assert composed == {"arShaddaFatha"}
    assert classify_mark_kind("B1", decomposed, composed) == IJAM
    assert classify_mark_kind("C1", decomposed, composed) == IJAM
    assert classify_mark_kind("arShaddaFatha", decomposed, composed) == HARAKAT


def test_composition_precedes_decomposition_except_for_declared_i_jam():
    assert classify_mark_kind("B1", {"B1"}, {"B1"}) == HARAKAT
    assert classify_mark_kind("arHamzaA", set(), {"arHamzaA"}) == IJAM


@pytest.mark.parametrize(("name", "kind"), [
    ("VA", IJAM),
    ("arHamzaWavyB", IJAM),
    ("arNoonGhunnaA", HARAKAT),
])
def test_orthographic_ruling_overrides_substitution_roles(name, kind):
    assert classify_mark_kind(name, set(), set()) == kind
    assert classify_mark_kind(name, {name}, {name}) == kind
    assert name not in UNRULED_MARKS


def test_unknown_kind_still_defaults_to_harakat():
    assert classify_mark_kind("unknownMark", set(), set()) == HARAKAT


def test_anchor_stems_resolve_both_sides_without_group_storage():
    assert mark_side_for_stem("_topAR") == "above"
    assert mark_side_for_stem("strokeAR") == "above"
    assert require_mark_sides("B0", ["_ringAR"]) == frozenset({"below"})
    assert require_mark_sides("C0", ["_centerAR"]) == frozenset({"center"})
    assert require_mark_sides("B6", ["_commaAR"]) == frozenset({"below"})
    assert require_mark_sides("multi", ["topAR", "commaAR"]) == frozenset(
        {"above", "below"}
    )


@pytest.mark.parametrize("stem", ["unknownAR", "_unknownAR"])
def test_named_mark_with_unplaceable_stem_refuses(stem):
    assert mark_side_for_stem(stem) is None
    with pytest.raises(KernMarkSideError, match="unplaceable"):
        require_mark_sides("B0", [stem])


def test_named_mark_without_any_stem_refuses():
    with pytest.raises(KernMarkSideError, match="no mark-anchor stem"):
        require_mark_sides("B0", [])


def test_derive_mark_kind_classes_places_ring_and_center_marks():
    derivation = derive_mark_kind_classes(
        {
            "B6": ["_commaAR"],
            "B0": ["_ringAR"],
            "C0": ["_centerAR"],
            "C1": ["_centerAR"],
            "arShaddaFatha": ["_topAR"],
            "VA": ["topAR"],
            "arKasra": ["bottomAR"],
            "arHamzaWavyB": ["_bottomAR"],
            "arNoonGhunnaA": ["_topAR"],
        },
        [
            (1, ["arBeh0", "B6"]),
            (1, ["arBase", "B0", "C0"]),
            (1, ["arFeh0", "C1"]),
            (2, ["arShaddaFatha"]),
        ],
    )

    assert derivation.classes == {
        CKERN_IJAM_ABOVE_ARAB: frozenset({"VA"}),
        CKERN_IJAM_BELOW_ARAB: frozenset({"B0", "B6", "arHamzaWavyB"}),
        CKERN_IJAM_CENTER_ARAB: frozenset({"C0", "C1"}),
        CKERN_HARAKAT_ABOVE_ARAB: frozenset({"arNoonGhunnaA", "arShaddaFatha"}),
        CKERN_HARAKAT_BELOW_ARAB: frozenset({"arKasra"}),
        CKERN_HARAKAT_CENTER_ARAB: frozenset(),
    }
    assert derivation.kinds["C1"] == IJAM
    assert derivation.sides["C1"] == frozenset({"center"})
    assert derivation.unplaced == {}
    assert derivation.harakat == frozenset({
        "arNoonGhunnaA", "arKasra", "arShaddaFatha",
    })
    assert derivation.flagged == frozenset()
    assert require_mark_sides("C1", derivation.stems["C1"]) == frozenset({"center"})


def test_center_harakat_class_uses_the_same_derivation():
    derivation = derive_mark_kind_classes(
        {"vocalicCenter": ["_centerAR"]}, [(2, ["vocalicCenter"])],
    )
    assert derivation.classes[CKERN_HARAKAT_CENTER_ARAB] == frozenset({"vocalicCenter"})
    assert derivation.classes[CKERN_IJAM_CENTER_ARAB] == frozenset()
    assert derivation.unplaced == {}
