"""Unit tests for the stored discovery of ntuple files and shifted columns.

The XRootD file system and the reading of remote files are replaced by fakes,
the index files are written below `tmp_path`.
"""

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from xyh.core.io import dump_json, load_json
from xyh.core.specs import dataset as dataset_module
from xyh.core.specs import ntuple_index as ni
from xyh.core.specs.dataset import create_dataset_specs
from xyh.core.specs.ntuple_index import (
    TreeEntry,
    discover_ntuples,
    index_file,
    load_index,
    save_index,
)

SERVER = "root://server.example:1094"
BASE = Path("/store/ntuples")
TAG = "tag"
CAMPAIGN = "camp"
CHANNEL = "tt"


class _Aux(SimpleNamespace):
    """Stand-in for the `order` aux proxy: attribute access and call."""

    def __call__(self, key, *default):
        if hasattr(self, key):
            return getattr(self, key)
        if default:
            return default[0]
        raise KeyError(key)


def _dataset(name="ds", nicks=("nick",), is_data=False):
    return SimpleNamespace(
        name=name, x=_Aux(nicks=list(nicks)), is_data=is_data
    )


def _main_dir(nick="nick"):
    return f"{BASE}/{TAG}/CROWNRun/2024/{nick}/{CHANNEL}"


def _friend_dir(friend, nick="nick"):
    return f"{BASE}/{TAG}/CROWNFriend/{friend}/2024/{nick}/{CHANNEL}"


def _url(directory, name):
    return f"{SERVER}//{directory.lstrip('/')}/{name}"


class World:
    """The fake server and the datasets of the inventory."""

    def __init__(self):
        self.listings: dict[str, list[str]] = {}
        self.queried_dirs: list[str] = []
        self.query_calls: list[list[str]] = []
        # Shifts (or an error) the fake file query returns by file URL
        self.shifts: dict[str, dict[str, list[str]]] = {}
        self.failing_files: set[str] = set()
        self.datasets: list = []
        self.servers: list[str] = []

    @property
    def queried_files(self):
        return [f for call in self.query_calls for f in call]

    def reset_counters(self):
        self.queried_dirs.clear()
        self.query_calls.clear()

    def add_dataset(self, dataset, friends=(), files=("a.root",)):
        """Register a dataset and fill the directories of all its nicks."""

        self.datasets.append(dataset)
        for nick in dataset.x.nicks:
            self.listings[_main_dir(nick)] = list(files)
            for friend in friends:
                self.listings[_friend_dir(friend, nick)] = list(files)


@pytest.fixture
def world(monkeypatch):
    w = World()

    class FakeFileSystem:
        def __init__(self, server):
            w.servers.append(server)

        def dirlist(self, path, timeout=None):
            w.queried_dirs.append(path)
            names = w.listings.get(path)
            if names is None:
                return SimpleNamespace(ok=False), None
            return SimpleNamespace(ok=True), [
                SimpleNamespace(name=n) for n in names
            ]

    def fake_query_files(files, num_workers):
        w.query_calls.append(list(files))
        return {
            f: (
                (None, "boom")
                if f in w.failing_files
                else (w.shifts.get(f, {"JESUp": ["pt"]}), None)
            )
            for f in files
        }

    inventory = SimpleNamespace(
        campaign=SimpleNamespace(
            name=CAMPAIGN, x=SimpleNamespace(year=2024, postfix=None)
        ),
        channel=SimpleNamespace(name=CHANNEL),
    )
    monkeypatch.setattr(dataset_module, "FileSystem", FakeFileSystem)
    monkeypatch.setattr(
        dataset_module, "load_inventory", lambda *a, **kw: inventory
    )
    monkeypatch.setattr(
        dataset_module, "gen_dataset_insts", lambda inv: w.datasets
    )
    monkeypatch.setattr(ni, "gen_dataset_insts", lambda inv: w.datasets)
    monkeypatch.setattr(ni, "_query_files", fake_query_files)
    return w


@pytest.fixture
def discover(world, tmp_path):
    """Run the discovery against the fake world with overridable settings."""

    def run(**overrides):
        kwargs = {
            "inventory_factory_fn_path": "pkg:inv",
            "inventory_factory_kwargs": {},
            "campaigns": [CAMPAIGN],
            "channels": [CHANNEL],
            "xrootd_server": SERVER,
            "ntuple_base_dir": BASE,
            "ntuple_tag": TAG,
            "ntuple_friends": [],
            "index_dir": tmp_path / "index",
            "query_shifts": True,
            "num_workers": 2,
        }
        kwargs.update(overrides)
        return discover_ntuples(**kwargs)

    return run


@pytest.fixture
def path(tmp_path):
    return index_file(tmp_path / "index", TAG, CAMPAIGN, CHANNEL)


def _digests(specs):
    # Specs compare by identity, their digest covers all fields
    return [spec.digest for spec in specs]


def _stored(path):
    return load_json(path)["datasets"]


class TestIndexFile:
    def test_index_file_path_has_tag_campaign_and_channel(self):
        assert index_file(Path("d"), "t", "c", "ch") == Path(
            "d/t/c__ch.json.gz"
        )


HEADER = {"version": 1, "ntuple_tag": TAG}


class TestSaveAndLoadIndex:
    def test_load_index_missing_file_gives_empty_dict(self, tmp_path):
        assert load_index(tmp_path / "none.json.gz", HEADER) == {}

    def test_save_and_load_index_roundtrip(self, tmp_path):
        p = tmp_path / "sub" / "i.json.gz"
        datasets = {
            "ds": {
                "main": TreeEntry(
                    ["n"], ["f1", "f2"], {"JESUp": frozenset({"a", "b"})}
                ),
                "ff": TreeEntry(["n"], ["g"], None),
            }
        }
        save_index(p, HEADER, datasets)
        assert load_index(p, HEADER) == datasets

    def test_save_index_writes_sorted_shift_quantities(self, tmp_path):
        p = tmp_path / "i.json.gz"
        entry = TreeEntry(
            ["n"], ["f"], {"BUp": frozenset("ba"), "AUp": frozenset()}
        )
        save_index(p, HEADER, {"ds": {"main": entry}})
        shifts = load_json(p)["datasets"]["ds"]["main"]["shift_columns"]
        assert shifts == {"AUp": [], "BUp": ["a", "b"]}
        assert list(shifts) == ["AUp", "BUp"]

    def test_save_index_keeps_header_fields_in_file(self, tmp_path):
        p = tmp_path / "i.json.gz"
        save_index(p, HEADER, {})
        data = load_json(p)
        assert data["version"] == 1
        assert data["ntuple_tag"] == TAG
        assert data["datasets"] == {}

    @pytest.mark.parametrize(
        "changed",
        [{"version": 2}, {"ntuple_tag": "other"}],
        ids=["version", "tag"],
    )
    def test_load_index_header_mismatch_gives_empty_and_warns(
        self, tmp_path, caplog, changed
    ):
        p = tmp_path / "i.json.gz"
        save_index(
            p, {**HEADER, **changed}, {"ds": {"main": TreeEntry([], [])}}
        )
        with caplog.at_level(logging.WARNING, logger=ni.__name__):
            assert load_index(p, HEADER) == {}
        assert "Ignoring ntuple index" in caplog.text

    def test_save_index_overwrites_existing_file(self, tmp_path):
        p = tmp_path / "i.json.gz"
        save_index(p, HEADER, {"a": {"main": TreeEntry(["n"], ["f"])}})
        save_index(p, HEADER, {"b": {"main": TreeEntry(["n"], ["f"])}})
        assert set(load_index(p, HEADER)) == {"b"}

    def test_save_index_leaves_no_temporary_file(self, tmp_path):
        p = tmp_path / "i.json.gz"
        save_index(p, HEADER, {})
        assert [f.name for f in tmp_path.iterdir()] == ["i.json.gz"]

    def test_save_index_failing_write_keeps_old_file_and_no_temp(
        self, tmp_path, monkeypatch
    ):
        p = tmp_path / "i.json.gz"
        save_index(p, HEADER, {"a": {"main": TreeEntry(["n"], ["f"])}})

        def broken_dump(data, output_file):
            output_file.write_bytes(b"partial")
            raise OSError("disk full")

        monkeypatch.setattr(ni, "dump_json", broken_dump)
        with pytest.raises(OSError, match="disk full"):
            save_index(p, HEADER, {"b": {"main": TreeEntry(["n"], ["f"])}})
        assert [f.name for f in tmp_path.iterdir()] == ["i.json.gz"]
        assert set(load_index(p, HEADER)) == {"a"}

    def test_save_index_failing_replace_removes_temporary_file(
        self, tmp_path, monkeypatch
    ):
        p = tmp_path / "i.json.gz"

        def broken_replace(src, dst):
            raise OSError("no rename")

        monkeypatch.setattr(ni.os, "replace", broken_replace)
        with pytest.raises(OSError, match="no rename"):
            save_index(p, HEADER, {})
        assert list(tmp_path.iterdir()) == []


class TestQueryFile:
    @pytest.fixture(autouse=True)
    def no_sleep(self, monkeypatch):
        self.pauses = []
        monkeypatch.setattr(ni.time, "sleep", self.pauses.append)

    def test_query_file_parses_and_sorts_shifted_branches(self, monkeypatch):
        monkeypatch.setattr(
            ni,
            "list_branches",
            lambda f: ["pt", "pt__JESUp", "eta__JESUp", "pt__JESDown"],
        )
        shifts, error = ni._query_file("f")
        assert shifts == {"JESUp": ["eta", "pt"], "JESDown": ["pt"]}
        assert error is None
        assert self.pauses == []

    def test_query_file_retries_and_recovers(self, monkeypatch):
        calls = []

        def flaky(file):
            calls.append(file)
            if len(calls) < 3:
                raise OSError("timeout")
            return ["pt__JESUp"]

        monkeypatch.setattr(ni, "list_branches", flaky)
        shifts, error = ni._query_file("f")
        assert shifts == {"JESUp": ["pt"]}
        assert error is None
        assert len(calls) == 3
        assert self.pauses == [ni._RETRY_PAUSE, ni._RETRY_PAUSE]

    def test_query_file_gives_last_error_after_all_attempts(self, monkeypatch):
        errors = iter(["first", "second", "third"])

        def failing(file):
            raise OSError(next(errors))

        monkeypatch.setattr(ni, "list_branches", failing)
        shifts, error = ni._query_file("f")
        assert shifts is None
        assert error == "third"

    def test_query_file_does_not_catch_other_exceptions(self, monkeypatch):
        def broken(file):
            raise ValueError("bug")

        monkeypatch.setattr(ni, "list_branches", broken)
        with pytest.raises(ValueError, match="bug"):
            ni._query_file("f")

    def test_query_files_without_files_starts_no_pool(self, monkeypatch):
        def no_pool(*a, **kw):
            raise AssertionError("pool started")

        monkeypatch.setattr(ni, "_process_pool", no_pool)
        assert ni._query_files([], 4) == {}


class TestDiscoverNtuplesCold:
    def test_cold_run_lists_queries_and_stores(self, world, discover, path):
        world.add_dataset(_dataset(), friends=["ff"])
        result = discover(ntuple_friends=["ff"])
        main_url = _url(_main_dir(), "a.root")
        assert world.queried_dirs == [_main_dir(), _friend_dir("ff")]
        assert sorted(world.queried_files) == sorted(
            [main_url, _url(_friend_dir("ff"), "a.root")]
        )
        stored = _stored(path)["ds"]
        assert stored["main"]["files"] == [main_url]
        assert stored["main"]["nicks"] == ["nick"]
        assert stored["main"]["shift_columns"] == {"JESUp": ["pt"]}
        assert set(stored) == {"main", "ff"}
        (spec,) = result.dataset_specs
        assert set(spec.files) == {"main", "ff"}
        assert result.shift_columns == {
            (CAMPAIGN, CHANNEL, "ds"): {"JESUp": frozenset({"pt"})}
        }

    def test_cold_run_queries_only_first_file_of_each_tree(
        self, world, discover
    ):
        world.add_dataset(_dataset(), files=("b.root", "a.root"))
        discover()
        assert world.queried_files == [_url(_main_dir(), "b.root")]

    def test_cold_run_without_shifts_does_not_query_files(
        self, world, discover, path
    ):
        world.add_dataset(_dataset())
        result = discover(query_shifts=False)
        assert world.queried_files == []
        assert result.shift_columns is None
        assert _stored(path)["ds"]["main"]["shift_columns"] is None

    def test_data_dataset_gets_no_shift_query(self, world, discover, path):
        world.add_dataset(_dataset("data", is_data=True))
        world.add_dataset(_dataset("mc"))
        result = discover()
        assert world.queried_files == [_url(_main_dir(), "a.root")]
        assert list(result.shift_columns) == [(CAMPAIGN, CHANNEL, "mc")]
        assert len(result.dataset_specs) == 2
        assert _stored(path)["data"]["main"]["shift_columns"] is None

    def test_tree_without_files_gets_empty_shifts_without_query(
        self, world, discover
    ):
        world.add_dataset(_dataset(), files=())
        result = discover()
        assert world.queried_files == []
        assert result.shift_columns == {(CAMPAIGN, CHANNEL, "ds"): {}}

    def test_shifts_of_main_and_friends_are_merged(self, world, discover):
        world.add_dataset(_dataset(), friends=["ff"])
        world.shifts[_url(_main_dir(), "a.root")] = {
            "JESUp": ["pt"],
            "PUUp": ["w"],
        }
        world.shifts[_url(_friend_dir("ff"), "a.root")] = {"JESUp": ["mass"]}
        result = discover(ntuple_friends=["ff"])
        assert result.shift_columns[(CAMPAIGN, CHANNEL, "ds")] == {
            "JESUp": frozenset({"pt", "mass"}),
            "PUUp": frozenset({"w"}),
        }

    def test_friend_not_selected_for_dataset_is_not_listed(
        self, world, discover
    ):
        world.add_dataset(_dataset(), friends=["ff"])
        result = discover(
            ntuple_friends=[{"name": "ff", "exclude_datasets": ["^ds"]}]
        )
        assert _friend_dir("ff") not in world.queried_dirs
        assert set(result.dataset_specs[0].files) == {"main"}

    def test_no_dataset_gives_no_index_file(self, world, discover, path):
        result = discover()
        assert result.dataset_specs == []
        assert not path.exists()


class TestDiscoverNtuplesWarm:
    def test_warm_run_performs_no_listing_and_no_file_query(
        self, world, discover
    ):
        world.add_dataset(_dataset(), friends=["ff"])
        world.add_dataset(_dataset("data", is_data=True), friends=["ff"])
        first = discover(ntuple_friends=["ff"])
        world.reset_counters()
        world.servers.clear()
        second = discover(ntuple_friends=["ff"])
        assert world.queried_dirs == []
        assert world.servers == []
        assert world.queried_files == []
        assert _digests(second.dataset_specs) == _digests(first.dataset_specs)
        assert second.shift_columns == first.shift_columns

    def test_warm_run_does_not_rewrite_the_index(self, world, discover, path):
        world.add_dataset(_dataset())
        discover()
        before = path.stat().st_mtime_ns
        discover()
        assert path.stat().st_mtime_ns == before

    def test_warm_run_keeps_file_order(self, world, discover):
        world.add_dataset(_dataset(), files=("b.root", "a.root"))
        first = discover()
        second = discover()
        assert second.dataset_specs[0].files == first.dataset_specs[0].files
        assert [
            f.rsplit("/", 1)[1] for f in second.dataset_specs[0].files["main"]
        ] == ["b.root", "a.root"]

    def test_added_friend_lists_only_that_friend(self, world, discover):
        world.add_dataset(_dataset(), friends=["f1", "f2"])
        discover(ntuple_friends=["f1"])
        world.reset_counters()
        result = discover(ntuple_friends=["f1", "f2"])
        assert world.queried_dirs == [_friend_dir("f2")]
        assert world.queried_files == [_url(_friend_dir("f2"), "a.root")]
        assert set(result.dataset_specs[0].files) == {"main", "f1", "f2"}

    def test_removed_friend_keeps_its_entry_in_the_index(
        self, world, discover, path
    ):
        world.add_dataset(_dataset(), friends=["f1"])
        discover(ntuple_friends=["f1"])
        result = discover(ntuple_friends=[])
        assert set(result.dataset_specs[0].files) == {"main"}
        assert set(_stored(path)["ds"]) == {"main", "f1"}

    def test_changed_nicks_are_listed_and_queried_again(
        self, world, discover, path
    ):
        world.add_dataset(_dataset(nicks=("n1",)))
        discover()
        world.datasets.clear()
        world.add_dataset(_dataset(nicks=("n1", "n2")))
        world.reset_counters()
        result = discover()
        assert world.queried_dirs == [_main_dir("n1"), _main_dir("n2")]
        assert len(world.queried_files) == 1
        assert len(result.dataset_specs[0].files["main"]) == 2
        assert _stored(path)["ds"]["main"]["nicks"] == ["n1", "n2"]

    def test_changed_nicks_do_not_affect_other_datasets(self, world, discover):
        world.add_dataset(_dataset("a", nicks=("n1",)))
        world.add_dataset(_dataset("b", nicks=("m1",)))
        discover()
        world.datasets[0] = _dataset("a", nicks=("n2",))
        world.listings[_main_dir("n2")] = ["a.root"]
        world.reset_counters()
        discover()
        assert world.queried_dirs == [_main_dir("n2")]

    def test_refresh_queries_everything_again(self, world, discover):
        world.add_dataset(_dataset(), friends=["ff"])
        discover(ntuple_friends=["ff"])
        world.reset_counters()
        discover(ntuple_friends=["ff"], refresh=True)
        assert world.queried_dirs == [_main_dir(), _friend_dir("ff")]
        assert len(world.queried_files) == 2

    def test_refresh_picks_up_new_files(self, world, discover, path):
        world.add_dataset(_dataset())
        discover()
        world.listings[_main_dir()] = ["a.root", "new.root"]
        cached = discover()
        refreshed = discover(refresh=True)
        assert len(cached.dataset_specs[0].files["main"]) == 1
        assert len(refreshed.dataset_specs[0].files["main"]) == 2
        assert len(_stored(path)["ds"]["main"]["files"]) == 2

    @pytest.mark.parametrize(
        "change",
        [
            {"xrootd_server": "root://other.example"},
            {"ntuple_base_dir": Path("/elsewhere")},
        ],
        ids=["server", "base_dir"],
    )
    def test_header_mismatch_ignores_index_with_warning(
        self, world, discover, caplog, change
    ):
        world.add_dataset(_dataset())
        discover()
        # The datasets are found below the base directory of the new run
        if "ntuple_base_dir" in change:
            world.listings[_main_dir().replace(str(BASE), "/elsewhere")] = [
                "a.root"
            ]
        world.reset_counters()
        with caplog.at_level(logging.WARNING, logger=ni.__name__):
            discover(**change)
        assert "Ignoring ntuple index" in caplog.text
        assert len(world.queried_dirs) == 1
        assert len(world.queried_files) == 1

    def test_shifts_are_added_to_index_filled_without_them(
        self, world, discover, path
    ):
        world.add_dataset(_dataset(), friends=["ff"])
        discover(ntuple_friends=["ff"], query_shifts=False)
        world.reset_counters()
        result = discover(ntuple_friends=["ff"], query_shifts=True)
        assert world.queried_dirs == []
        assert len(world.queried_files) == 2
        stored = _stored(path)["ds"]
        assert stored["main"]["shift_columns"] == {"JESUp": ["pt"]}
        assert stored["ff"]["shift_columns"] == {"JESUp": ["pt"]}
        assert result.shift_columns[(CAMPAIGN, CHANNEL, "ds")]


class TestDiscoverNtuplesIncomplete:
    def test_incomplete_listing_is_used_but_not_stored(
        self, world, discover, path
    ):
        world.add_dataset(_dataset(nicks=("n1", "n2")))
        del world.listings[_main_dir("n2")]
        result = discover()
        assert len(result.dataset_specs[0].files["main"]) == 1
        assert "ds" not in _stored(path)

    def test_incomplete_listing_is_listed_again_in_next_run(
        self, world, discover
    ):
        world.add_dataset(_dataset(nicks=("n1", "n2")))
        del world.listings[_main_dir("n2")]
        discover()
        world.listings[_main_dir("n2")] = ["b.root"]
        world.reset_counters()
        result = discover()
        assert _main_dir("n2") in world.queried_dirs
        assert len(result.dataset_specs[0].files["main"]) == 2

    def test_incomplete_listing_logs_warning(self, world, discover, caplog):
        world.add_dataset(_dataset(nicks=("n1", "n2")))
        del world.listings[_main_dir("n2")]
        with caplog.at_level(logging.WARNING, logger=dataset_module.__name__):
            discover()
        assert "Failed to query main files for nick n2" in caplog.text

    def test_incomplete_friend_is_not_stored_but_main_is(
        self, world, discover, path
    ):
        world.add_dataset(_dataset(nicks=("n1", "n2")), friends=["ff"])
        del world.listings[_friend_dir("ff", "n2")]
        result = discover(ntuple_friends=["ff"])
        assert len(result.dataset_specs[0].files["ff"]) == 1
        assert set(_stored(path)["ds"]) == {"main"}

    def test_incomplete_main_listing_affects_its_friends(
        self, world, discover, path
    ):
        world.add_dataset(_dataset(nicks=("n1", "n2")), friends=["ff"])
        del world.listings[_main_dir("n2")]
        result = discover(ntuple_friends=["ff"])
        # The friend files of the failed nick are skipped and nothing is kept
        assert len(result.dataset_specs[0].files["main"]) == 1
        assert len(result.dataset_specs[0].files["ff"]) == 1
        assert "ds" not in _stored(path)

    def test_complete_friend_of_incomplete_main_is_listed_again(
        self, world, discover
    ):
        world.add_dataset(_dataset(nicks=("n1", "n2")), friends=["ff"])
        del world.listings[_main_dir("n2")]
        discover(ntuple_friends=["ff"])
        world.listings[_main_dir("n2")] = ["a.root"]
        world.reset_counters()
        result = discover(ntuple_friends=["ff"])
        assert _friend_dir("ff", "n2") in world.queried_dirs
        assert len(result.dataset_specs[0].files["ff"]) == 2

    def test_stored_friend_is_not_used_without_its_main_entry(
        self, world, discover, path
    ):
        # Friends of an index entry without main cannot be trusted
        world.add_dataset(_dataset(nicks=("n1", "n2")), friends=["ff"])
        discover(ntuple_friends=["ff"], query_shifts=False)
        data = load_json(path)
        del data["datasets"]["ds"]["main"]
        dump_json(data, path)
        world.reset_counters()
        discover(ntuple_friends=["ff"], query_shifts=False)
        assert world.queried_dirs == [
            _main_dir("n1"),
            _friend_dir("ff", "n1"),
            _main_dir("n2"),
            _friend_dir("ff", "n2"),
        ]


class TestDiscoverNtuplesFailures:
    def test_failing_file_raises_after_storing_successful_results(
        self, world, discover, path
    ):
        world.add_dataset(_dataset("good"))
        bad = _dataset("bad", nicks=("badnick",))
        world.add_dataset(bad)
        world.failing_files.add(_url(_main_dir("badnick"), "a.root"))
        with pytest.raises(RuntimeError, match="Cannot read the shifted") as e:
            discover()
        assert "bad (main)" in str(e.value)
        assert "boom" in str(e.value)
        stored = _stored(path)
        assert stored["good"]["main"]["shift_columns"] == {"JESUp": ["pt"]}
        assert stored["bad"]["main"]["shift_columns"] is None

    def test_failed_file_is_queried_again_but_good_ones_are_not(
        self, world, discover
    ):
        world.add_dataset(_dataset("good"))
        world.add_dataset(_dataset("bad", nicks=("badnick",)))
        bad_file = _url(_main_dir("badnick"), "a.root")
        world.failing_files.add(bad_file)
        with pytest.raises(RuntimeError):
            discover()
        world.failing_files.clear()
        world.reset_counters()
        result = discover()
        assert world.queried_dirs == []
        assert world.queried_files == [bad_file]
        assert len(result.shift_columns) == 2

    def test_failure_message_counts_all_failed_trees(self, world, discover):
        world.add_dataset(_dataset(), friends=["ff"])
        world.failing_files.update(
            [_url(_main_dir(), "a.root"), _url(_friend_dir("ff"), "a.root")]
        )
        with pytest.raises(RuntimeError, match="2 dataset trees"):
            discover(ntuple_friends=["ff"])


class TestDiscoverNtuplesDatasets:
    def test_duplicate_instances_are_queried_once_with_one_spec_each(
        self, world, discover
    ):
        world.add_dataset(_dataset("ds"), friends=["ff"])
        world.datasets.append(_dataset("ds"))
        result = discover(ntuple_friends=["ff"])
        assert world.queried_dirs == [_main_dir(), _friend_dir("ff")]
        assert len(world.queried_files) == 2
        assert len(result.dataset_specs) == 2
        assert result.dataset_specs[0].digest == result.dataset_specs[1].digest
        assert list(result.shift_columns) == [(CAMPAIGN, CHANNEL, "ds")]

    def test_entries_of_datasets_outside_the_run_survive_a_rewrite(
        self, world, discover, path
    ):
        world.add_dataset(_dataset("a"))
        world.add_dataset(_dataset("b"))
        discover()
        world.datasets[:] = [_dataset("a", nicks=("nick",))]
        world.listings[_main_dir()] = ["a.root", "c.root"]
        discover(refresh=True)
        stored = _stored(path)
        assert set(stored) == {"a", "b"}
        assert len(stored["a"]["main"]["files"]) == 2
        assert len(stored["b"]["main"]["files"]) == 1

    def test_dataset_added_to_the_inventory_is_the_only_one_listed(
        self, world, discover
    ):
        world.add_dataset(_dataset("a", nicks=("n1",)))
        discover()
        world.add_dataset(_dataset("b", nicks=("n2",)))
        world.reset_counters()
        result = discover()
        assert world.queried_dirs == [_main_dir("n2")]
        assert len(world.queried_files) == 1
        assert len(result.dataset_specs) == 2

    def test_dataset_without_nicks_is_not_listed(self, world, discover):
        world.add_dataset(_dataset("a"))
        world.datasets.append(_dataset("empty", nicks=()))
        with pytest.raises(ValueError, match="main tree"):
            discover()
        assert world.queried_dirs == [_main_dir()]

    def test_index_files_are_per_campaign_and_channel(
        self, world, discover, tmp_path, monkeypatch
    ):
        world.add_dataset(_dataset())
        discover()
        monkeypatch.setattr(
            ni.dataset_module,
            "load_inventory",
            lambda *a, **kw: SimpleNamespace(
                campaign=SimpleNamespace(
                    name="other", x=SimpleNamespace(year=2024, postfix=None)
                ),
                channel=SimpleNamespace(name=CHANNEL),
            ),
        )
        discover(campaigns=["other"])
        files = sorted(p.name for p in (tmp_path / "index" / TAG).iterdir())
        assert files == [f"{CAMPAIGN}__{CHANNEL}.json.gz", "other__tt.json.gz"]

    def test_no_temporary_files_remain_after_runs(self, world, discover, path):
        world.add_dataset(_dataset())
        discover()
        discover(refresh=True)
        assert [p.name for p in path.parent.iterdir()] == [path.name]

    def test_failing_write_leaves_no_temporary_file(
        self, world, discover, path, monkeypatch
    ):
        world.add_dataset(_dataset())
        discover()

        def broken_dump(data, output_file):
            output_file.write_bytes(b"partial")
            raise OSError("disk full")

        monkeypatch.setattr(ni, "dump_json", broken_dump)
        with pytest.raises(OSError, match="disk full"):
            discover(refresh=True)
        assert [p.name for p in path.parent.iterdir()] == [path.name]


class TestDiscoverNtuplesEquivalence:
    def test_result_equals_create_dataset_specs_for_same_server(
        self, world, discover, tmp_path
    ):
        world.add_dataset(_dataset("a", nicks=("n1", "n2")), friends=["ff"])
        world.add_dataset(_dataset("data", is_data=True), friends=["ff"])
        world.listings[_main_dir("n1")] = ["z.root", "a.root"]
        world.listings[_friend_dir("ff", "n1")] = ["z.root", "a.root"]
        friends = ["ff", {"name": "gg", "exclude_datasets": ["^data"]}]
        world.listings[_friend_dir("gg", "n1")] = ["a.root"]
        world.listings[_friend_dir("gg", "n2")] = ["a.root"]
        expected = create_dataset_specs(
            "pkg:inv", {}, [CAMPAIGN], [CHANNEL], SERVER, BASE, TAG, friends
        )
        cold = discover(ntuple_friends=friends)
        warm = discover(ntuple_friends=friends)
        assert _digests(cold.dataset_specs) == _digests(expected)
        assert _digests(warm.dataset_specs) == _digests(expected)
