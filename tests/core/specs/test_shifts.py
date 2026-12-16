"""Unit tests for the discovery of shifted columns."""

import pytest

from xyh.core.specs import shifts as module
from xyh.core.specs.shifts import (
    parse_shifted_branches,
    query_shift_columns,
    shift_columns_to_json,
)
from xyh.core.specs.specs import Dataset


def _dataset(name="ds", files=None):
    return Dataset(
        campaign="c",
        channel="mt",
        dataset=name,
        files={"main": ["m0.root", "m1.root"]} if files is None else files,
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


@pytest.fixture
def branches(monkeypatch):
    listing = {}
    calls = []

    def fake(file, tree_name="ntuple"):
        calls.append(file)
        value = listing[file]
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(module, "list_branches", fake)
    return listing, calls


class TestQueryShiftColumns:
    def test_only_first_file_of_each_tree_is_read(self, branches):
        listing, calls = branches
        listing.update({"m0.root": ["pt", "pt__sUp"], "f0.root": ["s__sUp"]})
        dataset = _dataset(
            files={"main": ["m0.root", "m1.root"], "ff": ["f0.root"]}
        )
        result = query_shift_columns([dataset])
        assert sorted(calls) == ["f0.root", "m0.root"]
        assert result[("c", "mt", "ds")] == {"sUp": frozenset({"pt", "s"})}

    def test_skipped_datasets_are_not_queried(self, branches):
        listing, calls = branches
        listing["m0.root"] = ["pt__sUp"]
        result = query_shift_columns(
            [_dataset("data"), _dataset("mc")], skip_datasets={"data"}
        )
        assert list(result) == [("c", "mt", "mc")]
        assert calls == ["m0.root"]

    def test_unreadable_file_gives_empty_result_and_warning(
        self, branches, caplog
    ):
        listing, _ = branches
        listing["m0.root"] = OSError("boom")
        result = query_shift_columns([_dataset()])
        assert result[("c", "mt", "ds")] == {}
        assert "boom" in caplog.text

    def test_empty_file_list_is_not_queried(self, branches):
        _, calls = branches
        result = query_shift_columns([_dataset(files={"main": []})])
        assert result[("c", "mt", "ds")] == {} and calls == []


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
