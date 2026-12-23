"""Unit tests for the discovery of shifted columns."""

from xyh.core.specs.shifts import (
    parse_shifted_branches,
    shift_columns_to_json,
)


class TestParseShiftedBranches:
    def test_groups_quantities_by_shift(self):
        branches = ["pt", "pt__sUp", "pt__sDown", "eta__sUp", "w__tUp"]
        assert parse_shifted_branches(branches) == {
            "sUp": frozenset({"pt", "eta"}),
            "sDown": frozenset({"pt"}),
            "tUp": frozenset({"w"}),
        }

    def test_branches_without_direction_are_ignored(self):
        assert parse_shifted_branches(["a__b", "a__bUpX", "__sUp"]) == {}

    def test_splits_at_last_separator(self):
        assert parse_shifted_branches(["a__b__sUp"]) == {
            "sUp": frozenset({"a__b"})
        }


def test_shift_columns_to_json_sorts_quantities():
    data = {("c", "mt", "ds"): {"sUp": frozenset({"b", "a"})}}
    assert shift_columns_to_json(data) == [
        {
            "campaign": "c",
            "channel": "mt",
            "dataset": "ds",
            "shifts": {"sUp": ["a", "b"]},
        }
    ]
