"""Source closure preserves typed marks and sums surviving component riders."""

import pytest

from contextual.cmark.stack_cap import MarkStackCap


def test_typed_ligatures_and_produced_typed_marks_have_one_definition():
    model = MarkStackCap(
        {"dot", "hamza", "shadda", "fatha", "combined", "unused"},
        {"hamza", "shadda", "fatha"},
        [("letter", ("base", "dot", "hamza"))],
        [(("shadda", "fatha"), "combined")],
    )
    assert model.typed == {"hamza", "shadda", "fatha", "combined"}
    assert model.riders == {"dot", "unused"}
    assert "hamza" in model.produced
    assert model.cap({"base"}, {"hamza", "dot", "fatha"}) == 3
    assert model.cap({"plain"}, {"dot"}) == 0
    assert model.cap({"plain"}, {"fatha"}) == 1


def test_multistage_decomposition_and_ligature_component_riders_add_up():
    model = MarkStackCap(
        {"dot", "vowel"}, {"vowel"},
        [
            ("a", ("base_a", "dot")),
            ("base_a", ("final_a", "dot")),
            ("b", ("base_b", "dot")),
            ("lig", ("lig_variant",)),
        ],
        [(("final_a", "base_b"), "lig")],
    )
    assert model.cap({"final_a"}, {"dot"}) == 2
    assert model.cap({"lig_variant"}, {"dot"}) == 3
    assert model.cap({"lig_variant"}, {"dot", "vowel"}) == 4


@pytest.mark.parametrize("outputs", [(), ("base",), ("dot", "other_dot")])
def test_unproved_mark_rewrites_refuse_instead_of_undercounting(outputs):
    with pytest.raises(ValueError):
        MarkStackCap({"dot", "other_dot"}, (), [("dot", outputs)])


def test_encoded_precomposed_mark_decomposition_keeps_typed_closure():
    model = MarkStackCap(
        {"arShaddaKasra", "arShaddaFatha", "arShadda", "arKasra", "arFatha"},
        {"arShaddaKasra", "arShaddaFatha", "arShadda", "arKasra", "arFatha"},
        [
            ("arShaddaKasra", ("arShadda", "arKasra")),
            ("arShaddaFatha", ("arShadda", "arFatha")),
        ],
    )
    assert model.typed == {"arShaddaKasra", "arShaddaFatha", "arShadda", "arKasra", "arFatha"}
    assert model.riders == set()
    # Cross-plane decomposition contributes 1 per plane; same-plane contributes 2.
    assert model.cap({"plain"}, {"arKasra"}) == 1
    assert model.cap({"plain"}, {"arShadda", "arFatha"}) == 2


def test_base_only_multiple_substitution_preserves_carriers():
    model = MarkStackCap(
        {"dot"},
        set(),
        [
            ("seed", ("base", "dot")),
            ("base", ("kashida", "base_alt")),
        ],
    )
    assert model.cap({"base_alt"}, {"dot"}) == 1
    assert model.cap({"kashida"}, {"dot"}) == 0


def test_unbounded_produced_mark_cycle_refuses():
    with pytest.raises(ValueError):
        MarkStackCap({"dot"}, (), [("base", ("base", "dot"))])


def test_mixed_mark_ligature_refuses_instead_of_losing_its_produced_mark():
    with pytest.raises(ValueError):
        MarkStackCap(
            {"dot", "vowel", "combined"}, {"vowel"},
            [("seed", ("base", "dot"))],
            [(("dot", "vowel"), "combined")],
        )


def test_ligature_product_budget_is_checked_before_expansion(monkeypatch):
    from contextual.cmark import stack_cap as cap

    def forbidden_product(*args):
        pytest.fail("An unproved Cartesian product must not be expanded")

    monkeypatch.setattr(cap, "product", forbidden_product)
    marks = {f"dot_{i}" for i in range(12)}
    substitutions = [(f"seed_{i}", ("base", mark)) for i, mark in enumerate(sorted(marks))]
    with pytest.raises(ValueError):
        cap.MarkStackCap(marks, (), substitutions, [(("base",) * 4, "lig")])
