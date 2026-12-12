"""Unit tests for contextual.ckern.ckern_model."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from unittest.mock import patch

from contextual.ckern import ckern_model
from contextual.ckern.ckern_model import (
    DUPLICATE_RULE_SIGNATURE,
    INVALID_CANDIDATE,
    INVALID_DOCUMENT,
    CandidateSnapshotPosition,
    CKernValidationError,
    analyze_ckern_document,
    build_pair_path_index,
    candidate_rule_signature,
    make_token_resolver,
    validate_ckern_document,
)


def _value(x_advance=-40):
    return {
        "xPlacement": 0,
        "yPlacement": 0,
        "xAdvance": x_advance,
        "yAdvance": 0,
    }


def _candidate(*, slots, kern1=0, kern2=1, value=None, **optional):
    return {
        "slots": slots,
        "kern1Index": kern1,
        "kern2Index": kern2,
        "value": _value() if value is None else value,
        **optional,
    }


def _document(*candidates, **extra):
    return {"schemaVersion": 1, "candidates": list(candidates), **extra}


class TestContextualKernDerivedPairPathIndex(unittest.TestCase):
    def test_index_groups_references_in_canonical_sequence_order(self):
        document = _document(
            _candidate(slots=["left", "right", "tail-a"], value=_value(-10)),
            _candidate(slots=["other", "right", "tail-b"], value=_value(-20)),
            _candidate(slots=["left", "right", "tail-c"], value=_value(-30)),
        )

        index = build_pair_path_index(document)

        self.assertEqual(
            index,
            {
                ("left", "right"): (
                    CandidateSnapshotPosition(0),
                    CandidateSnapshotPosition(2),
                ),
                ("other", "right"): (CandidateSnapshotPosition(1),),
            },
        )
        self.assertNotIn("pairPathIndex", document)
        self.assertEqual(document["candidates"][2]["value"]["xAdvance"], -30)

    def test_rebuild_after_insertion_returns_current_snapshot_positions(self):
        document = _document(
            _candidate(slots=["left", "right", "tail"]),
        )
        original_index = build_pair_path_index(document)
        original_position = original_index[("left", "right")][0]

        document["candidates"].insert(
            0,
            _candidate(slots=["new-left", "new-right", "new-tail"]),
        )
        rebuilt_index = build_pair_path_index(document)
        rebuilt_position = rebuilt_index[("left", "right")][0]

        self.assertEqual(original_position, CandidateSnapshotPosition(0))
        self.assertEqual(
            document["candidates"][original_position.sequence_index]["slots"][0],
            "new-left",
        )
        self.assertEqual(rebuilt_position, CandidateSnapshotPosition(1))
        self.assertEqual(
            document["candidates"][rebuilt_position.sequence_index]["slots"][0],
            "left",
        )

    def test_non_adjacent_pair_roles_accept_mark_only_interior(self):
        document = _document(
            _candidate(
                slots=["left", "mark-a", "mark-b", "right"],
                kern2=3,
            )
        )

        index = build_pair_path_index(
            document,
            is_mark_token=lambda token: token.startswith("mark-"),
        )

        self.assertEqual(index[("left", "right")], (CandidateSnapshotPosition(0),))

    def test_non_adjacent_pair_roles_reject_a_non_mark_interior_slot(self):
        document = _document(
            _candidate(slots=["left", "not-a-mark", "right"], kern2=2)
        )

        with self.assertRaisesRegex(CKernValidationError, "interior slot 1 is not a mark"):
            validate_ckern_document(document, is_mark_token=lambda token: False)


class TestContextualKernDocumentValidation(unittest.TestCase):
    def test_candidate_identity_uses_ordered_slots_and_pair_roles_not_value(self):
        first = _candidate(slots=["left", "right", "tail"], value=_value(-10))
        same_identity = _candidate(slots=["left", "right", "tail"], value=_value(-20))
        different_slot_order = _candidate(
            slots=["tail", "right", "left"], value=_value(-10)
        )
        different_pair_roles = _candidate(
            slots=["left", "right", "tail"], kern1=0, kern2=2, value=_value(-10)
        )

        self.assertEqual(
            candidate_rule_signature(first), candidate_rule_signature(same_identity)
        )
        self.assertNotEqual(
            candidate_rule_signature(first), candidate_rule_signature(different_slot_order)
        )
        self.assertNotEqual(
            candidate_rule_signature(first), candidate_rule_signature(different_pair_roles)
        )

    def test_token_policy_is_injected_and_default_is_nonempty_string(self):
        document = _document(_candidate(slots=["left", "right", "tail"]))

        validate_ckern_document(document)
        with self.assertRaisesRegex(CKernValidationError, "valid context token"):
            validate_ckern_document(
                document,
                token_is_valid=lambda token: token != "tail",
            )

    def test_invalid_raw_values_do_not_make_duplicate_identities_distinct(self):
        document = _document(
            _candidate(
                slots=["left", "right", "tail"],
                value=["raw", "first"],
                valueInvalid=True,
            ),
            _candidate(
                slots=["left", "right", "tail"],
                value={"different": "raw payload"},
                valueInvalid=True,
            ),
        )

        with self.assertRaisesRegex(CKernValidationError, "repeats the rule signature"):
            validate_ckern_document(document)

    def test_two_values_under_one_rule_signature_are_one_conflicting_rule(self):
        """`KERN_FEATURE_WRITER_SPEC.md` §1.1: ``value`` is outside the rule signature, so these are not two
        rules. The strict entry point refuses; the analyzer reports the conflict
        with both positions and both values for RA's sheet (`KERN_FEATURE_WRITER_SPEC.md` §1.3)."""
        document = _document(
            _candidate(slots=["left", "right", "tail"], value=_value(-10)),
            _candidate(slots=["left", "right", "tail"], value=_value(-20)),
        )

        with self.assertRaisesRegex(CKernValidationError, "repeats the rule signature"):
            validate_ckern_document(document)

        (issue,) = analyze_ckern_document(document)
        self.assertEqual(issue.code, DUPLICATE_RULE_SIGNATURE)
        self.assertEqual(issue.pair_path, ("left", "right"))
        self.assertEqual(issue.positions, (0, 1))
        self.assertEqual([v["xAdvance"] for v in issue.values], [-10, -20])

    def test_the_conflict_still_indexes_and_anything_else_does_not(self):
        """The one issue RA resolves rather than a reader refusing: the document
        loads, both candidates keep their values, and the index lists them."""
        conflicted = _document(
            _candidate(slots=["left", "right", "tail"], value=_value(-10)),
            _candidate(slots=["left", "right", "tail"], value=_value(-20)),
        )

        self.assertEqual(
            build_pair_path_index(conflicted),
            {
                ("left", "right"): (
                    CandidateSnapshotPosition(0),
                    CandidateSnapshotPosition(1),
                )
            },
        )

        with self.assertRaisesRegex(CKernValidationError, "at least 3 tokens"):
            build_pair_path_index(_document(_candidate(slots=["left", "right"])))

    def test_the_analyzer_reports_every_bad_candidate_not_just_the_first(self):
        """A report the panel can act on names all of them; the strict wrapper
        raises on the first. Same rule implementation behind both."""
        document = _document(
            _candidate(slots=["left", "right"]),
            _candidate(slots=["left", "right", "tail"]),
            _candidate(slots=["a", "b", "c"], kern1=0, kern2=2),
        )

        issues = analyze_ckern_document(document)
        self.assertEqual(
            [(i.code, i.sequence_index) for i in issues],
            [(INVALID_CANDIDATE, 0), (INVALID_CANDIDATE, 2)],
        )

    def test_a_document_shape_fault_stops_before_any_candidate(self):
        issues = analyze_ckern_document({"schemaVersion": 2, "candidates": []})
        self.assertEqual([i.code for i in issues], [INVALID_DOCUMENT])
        self.assertIsNone(issues[0].sequence_index)

    def test_optional_invalid_value_is_shaped(self):
        document = _document(
            _candidate(
                slots=["left", "right", "tail"],
                value=["raw", "unparseable"],
                valueInvalid=True,
            )
        )

        validate_ckern_document(document)
        malformed = _document(
            _candidate(
                slots=["left", "right", "tail"],
                value=["raw", "unparseable"],
                valueInvalid=False,
            )
        )
        with self.assertRaisesRegex(CKernValidationError, "valueInvalid must be true"):
            validate_ckern_document(malformed)

    def test_forbidden_persisted_index_and_retired_keys_are_rejected(self):
        with self.assertRaisesRegex(CKernValidationError, "forbidden derived"):
            validate_ckern_document(
                _document(
                    _candidate(slots=["left", "right", "tail"]),
                    pairPathIndex={"left/right": [0]},
                )
            )

        with self.assertRaisesRegex(CKernValidationError, "promotionSourceSpan"):
            validate_ckern_document(
                _document(
                    _candidate(
                        slots=["left", "right", "tail"],
                        promotionSourceSpan={"slots": [0], "tokens": ["left"]},
                    )
                )
            )

        with self.assertRaisesRegex(CKernValidationError, "authoringContext"):
            validate_ckern_document(
                _document(
                    _candidate(
                        slots=["left", "right", "tail"],
                        authoringContext={
                            "word": ["source-left", "source-mark", "source-right"],
                            "kern1Index": 0,
                            "kern2Index": 2,
                        },
                    )
                )
            )

    def test_model_imports_nothing_that_can_reach_the_disk(self):
        """The module's import set *is* the no-I/O claim.

        Patching ``builtins.open`` cannot carry this claim on its own: a
        ``pathlib.Path.write_text`` never touches ``builtins.open`` from the
        caller's namespace, so that arm passes while a file is written. Checked
        The import check restricts dependencies to non-I/O helpers.
        """
        source = Path(ckern_model.__file__).read_text(
            encoding="utf-8"
        )
        imported = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported, {"__future__", "dataclasses", "math", "typing"})

    def test_model_does_not_call_open(self):
        """The narrow runtime arm the import check above generalizes.

        Kept because it costs one line and fails on a direct ``open()`` added
        inside the module without a new import; it is not, on its own, evidence
        that nothing reaches the disk.
        """
        document = _document(_candidate(slots=["left", "right", "tail"]))

        with patch("builtins.open", side_effect=AssertionError("disk access")):
            validate_ckern_document(document)
            build_pair_path_index(document)


