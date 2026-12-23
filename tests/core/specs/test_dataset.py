"""Unit tests for the creation of dataset specs from XRootD listings."""

import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from omegaconf import OmegaConf

from xyh.core.specs import dataset as dataset_module
from xyh.core.specs.dataset import (
    apply_default_files_per_chunk,
    create_dataset_spec,
    create_dataset_specs,
    list_dataset_files,
    select_friends,
    split_dataset_spec,
)
from xyh.core.specs.specs import Dataset

SERVER = "root://server.example//"
BASE = Path("/store/ntuples")
TAG = "tag"


class FakeFileSystem:
    """XRootD `FileSystem` stand-in answering `dirlist` from a dict."""

    listings: dict[str, list[str] | None] = {}
    queried: list[str] = []
    server = None

    def __init__(self, server):
        type(self).server = server

    def dirlist(self, path, timeout=None):
        type(self).queried.append(path)
        names = type(self).listings.get(path)
        if names is None:
            return SimpleNamespace(ok=False), None
        return SimpleNamespace(ok=True), [
            SimpleNamespace(name=n) for n in names
        ]


@pytest.fixture
def listings(monkeypatch):
    FakeFileSystem.listings = {}
    FakeFileSystem.queried = []
    FakeFileSystem.server = None
    monkeypatch.setattr(dataset_module, "FileSystem", FakeFileSystem)
    return FakeFileSystem.listings


def _campaign(name="camp", year=2024, postfix=None):
    return SimpleNamespace(
        name=name, x=SimpleNamespace(year=year, postfix=postfix)
    )


class _Aux(SimpleNamespace):
    """Stand-in for the `order` aux proxy: attribute access and call."""

    def __call__(self, key, *default):
        if hasattr(self, key):
            return getattr(self, key)
        if default:
            return default[0]
        raise KeyError(key)


def _dataset(name="ds", nicks=("nick",), **aux):
    return SimpleNamespace(name=name, x=_Aux(nicks=list(nicks), **aux))


def _main_dir(nick="nick", channel="tt", campaign="2024"):
    return f"{BASE}/{TAG}/CROWNRun/{campaign}/{nick}/{channel}"


def _friend_dir(friend, nick="nick", channel="tt", campaign="2024"):
    return f"{BASE}/{TAG}/CROWNFriend/{friend}/{campaign}/{nick}/{channel}"


def _spec(friends=(), campaign=None, dataset=None, channel="tt"):
    return create_dataset_spec(
        campaign or _campaign(),
        SimpleNamespace(name=channel),
        dataset or _dataset(),
        SERVER,
        BASE,
        TAG,
        list(friends),
    )


class TestCreateDatasetSpec:
    def test_main_files_collected_as_xrootd_urls(self, listings):
        listings[_main_dir()] = ["b.root", "a.root"]
        spec = _spec()
        assert spec.campaign == "camp"
        assert spec.channel == "tt"
        assert spec.dataset == "ds"
        assert spec.files == {
            "main": [
                f"root://server.example//{_main_dir().lstrip('/')}/b.root",
                f"root://server.example//{_main_dir().lstrip('/')}/a.root",
            ]
        }
        assert FakeFileSystem.server == SERVER

    def test_non_root_files_are_ignored(self, listings):
        listings[_main_dir()] = ["a.root", "a.txt", "log", "b.root.bak"]
        (file,) = _spec().files["main"]
        assert file.endswith("/a.root")

    def test_campaign_postfix_is_part_of_the_directory(self, listings):
        listings[_main_dir(campaign="2024APV")] = ["a.root"]
        spec = _spec(campaign=_campaign(postfix="APV"))
        assert len(spec.files["main"]) == 1

    def test_files_of_all_nicks_are_concatenated(self, listings):
        listings[_main_dir("n1")] = ["a.root"]
        listings[_main_dir("n2")] = ["b.root"]
        spec = _spec(dataset=_dataset(nicks=("n1", "n2")))
        assert [f.rsplit("/", 1)[1] for f in spec.files["main"]] == [
            "a.root",
            "b.root",
        ]

    def test_failed_main_listing_skips_nick_with_warning(
        self, listings, caplog
    ):
        listings[_main_dir("n2")] = ["b.root"]
        with caplog.at_level(logging.WARNING, logger=dataset_module.__name__):
            spec = _spec(dataset=_dataset(nicks=("n1", "n2")))
        assert [f.rsplit("/", 1)[1] for f in spec.files["main"]] == ["b.root"]
        assert "Failed to query main files for nick n1" in caplog.text

    def test_all_listings_failing_raises_missing_main(self, listings):
        with pytest.raises(ValueError, match="main tree"):
            _spec()

    def test_empty_listing_gives_empty_main_list(self, listings):
        listings[_main_dir()] = []
        assert _spec().files == {"main": []}

    def test_string_friend_files_are_sorted(self, listings):
        listings[_main_dir()] = ["a.root"]
        listings[_friend_dir("ff")] = ["2.root", "1.root", "x.txt"]
        spec = _spec(friends=["ff"])
        assert [f.rsplit("/", 1)[1] for f in spec.files["ff"]] == [
            "1.root",
            "2.root",
        ]

    def test_failed_friend_listing_omits_friend_and_warns(
        self, listings, caplog
    ):
        listings[_main_dir()] = ["a.root"]
        with caplog.at_level(logging.WARNING, logger=dataset_module.__name__):
            spec = _spec(friends=["ff"])
        assert set(spec.files) == {"main"}
        assert "Failed to query friend files" in caplog.text

    def test_dict_friend_without_restrictions_is_used(self, listings):
        listings[_main_dir()] = ["a.root"]
        listings[_friend_dir("ff")] = ["1.root"]
        spec = _spec(friends=[{"name": "ff"}])
        assert len(spec.files["ff"]) == 1

    @pytest.mark.parametrize(
        "friend",
        [
            {"name": "ff", "channels": ["et"]},
            {"name": "ff", "campaigns": ["other"]},
            {"name": "ff", "exclude_datasets": ["^d"]},
            {"name": "ff", "exclude_datasets": ["nomatch", "ds$|^ds"]},
        ],
        ids=["channel", "campaign", "dataset", "second-pattern"],
    )
    def test_dict_friend_restrictions_skip_friend_without_query(
        self, listings, friend
    ):
        listings[_main_dir()] = ["a.root"]
        listings[_friend_dir("ff")] = ["1.root"]
        spec = _spec(friends=[friend])
        assert set(spec.files) == {"main"}
        assert _friend_dir("ff") not in FakeFileSystem.queried

    def test_dict_friend_matching_restrictions_is_used(self, listings):
        listings[_main_dir()] = ["a.root"]
        listings[_friend_dir("ff")] = ["1.root"]
        spec = _spec(
            friends=[
                {
                    "name": "ff",
                    "channels": ["tt"],
                    "campaigns": ["camp"],
                    "exclude_datasets": ["^other"],
                }
            ]
        )
        assert "ff" in spec.files

    def test_exclude_pattern_matches_at_start_of_dataset_name(self, listings):
        # `re.match` anchors at the start: a pattern for a suffix is no match
        listings[_main_dir()] = ["a.root"]
        listings[_friend_dir("ff")] = ["1.root"]
        spec = _spec(
            friends=[{"name": "ff", "exclude_datasets": ["s$"]}],
            dataset=_dataset(name="ds"),
        )
        assert "ff" in spec.files


class TestCreateDatasetSpecs:
    @pytest.fixture
    def patch_config(self, monkeypatch):
        created = []
        loads = []

        def fake_load_inventory(path, campaign, channel, **kwargs):
            loads.append((path, campaign, channel, kwargs))
            return SimpleNamespace(
                campaign=SimpleNamespace(name=campaign),
                channel=SimpleNamespace(name=channel),
            )

        def fake_create(campaign, channel, dataset, *args):
            created.append((campaign.name, channel.name, dataset.name, args))
            return (campaign.name, channel.name, dataset.name)

        monkeypatch.setattr(
            dataset_module, "load_inventory", fake_load_inventory
        )
        monkeypatch.setattr(
            dataset_module,
            "gen_dataset_insts",
            lambda inv: [
                SimpleNamespace(name="d1"),
                SimpleNamespace(name="d2"),
            ],
        )
        monkeypatch.setattr(dataset_module, "create_dataset_spec", fake_create)
        return created, loads

    def test_spec_created_per_campaign_channel_dataset(self, patch_config):
        created, loads = patch_config
        specs = create_dataset_specs(
            "pkg:fn",
            {"k": 1},
            ["c1", "c2"],
            ["tt", "et"],
            SERVER,
            BASE,
            TAG,
            ["f"],
        )
        assert len(specs) == 8
        assert specs[:2] == [("c1", "tt", "d1"), ("c1", "tt", "d2")]
        assert loads[0] == ("pkg:fn", "c1", "tt", {"k": 1})
        assert len(loads) == 4

    def test_arguments_are_forwarded_to_spec_creation(self, patch_config):
        created, _ = patch_config
        create_dataset_specs(
            "pkg:fn", {}, ["c"], ["tt"], SERVER, BASE, TAG, ["f"]
        )
        assert created[0][3] == (SERVER, BASE, TAG, ["f"])

    def test_no_campaigns_gives_empty_list(self, patch_config):
        assert (
            create_dataset_specs("p", {}, [], ["tt"], SERVER, BASE, TAG, [])
            == []
        )


class TestFilesPerChunkAux:
    def test_files_per_chunk_missing_aux_gives_none(self, listings):
        listings[_main_dir()] = ["a.root"]
        assert _spec().files_per_chunk is None

    def test_files_per_chunk_aux_is_stored_on_spec(self, listings):
        listings[_main_dir()] = ["a.root"]
        spec = _spec(dataset=_dataset(files_per_chunk=5))
        assert spec.files_per_chunk == 5
        assert spec.chunk is None

    @pytest.mark.parametrize("value", [0, -1, 1.5, "3", True])
    def test_files_per_chunk_invalid_value_raises(self, listings, value):
        listings[_main_dir()] = ["a.root"]
        with pytest.raises(ValueError, match="files_per_chunk"):
            _spec(dataset=_dataset(files_per_chunk=value))


def _files(n, prefix="main"):
    return [f"root://s//{prefix}/f{i}.root" for i in range(n)]


def _dataset_spec(n=5, friends=None, files_per_chunk=2):
    files = {"main": _files(n)}
    for name, friend_files in (friends or {}).items():
        files[name] = friend_files
    return Dataset(
        campaign="c",
        channel="ch",
        dataset="ds",
        files=files,
        files_per_chunk=files_per_chunk,
    )


class TestSplitDatasetSpec:
    @pytest.mark.parametrize("size", [None, 5, 10])
    def test_split_without_chunking_returns_same_spec(self, size):
        spec = _dataset_spec(n=5, files_per_chunk=size)
        assert split_dataset_spec(spec) == [spec]
        assert split_dataset_spec(spec)[0] is spec

    def test_split_slices_main_and_friends_with_same_indices(self):
        spec = _dataset_spec(n=5, friends={"ff": _files(5, "ff")})
        chunks = split_dataset_spec(spec)
        assert [c.chunk for c in chunks] == [(0, 3), (1, 3), (2, 3)]
        assert [len(c.files["main"]) for c in chunks] == [2, 2, 1]
        assert [c.files["ff"] for c in chunks] == [
            _files(5, "ff")[0:2],
            _files(5, "ff")[2:4],
            _files(5, "ff")[4:5],
        ]
        assert all(c.files_per_chunk == 2 for c in chunks)
        assert sum((c.files["main"] for c in chunks), []) == _files(5)

    def test_split_chunks_have_distinct_digests(self):
        chunks = split_dataset_spec(_dataset_spec())
        assert len({c.digest for c in chunks}) == len(chunks)

    def test_split_keeps_empty_friend_empty(self):
        spec = _dataset_spec(n=4, friends={"ff": []})
        chunks = split_dataset_spec(spec)
        assert [c.files["ff"] for c in chunks] == [[], []]

    def test_split_friend_length_mismatch_raises(self):
        spec = _dataset_spec(n=4, friends={"ff": _files(3, "ff")})
        with pytest.raises(ValueError, match="friend 'ff' has 3 files"):
            split_dataset_spec(spec)

    def test_split_friend_basename_mismatch_raises(self):
        friend = _files(4, "ff")
        friend[1], friend[2] = friend[2], friend[1]
        spec = _dataset_spec(n=4, friends={"ff": friend})
        with pytest.raises(ValueError, match="file 1 of friend 'ff'"):
            split_dataset_spec(spec)

    def test_split_without_chunking_skips_alignment_check(self):
        spec = _dataset_spec(
            n=4, friends={"ff": _files(3, "ff")}, files_per_chunk=None
        )
        assert split_dataset_spec(spec) == [spec]


class TestApplyDefaultFilesPerChunk:
    def test_apply_default_files_per_chunk_none_returns_specs_unchanged(self):
        specs = [_dataset_spec(files_per_chunk=None), _dataset_spec()]
        assert apply_default_files_per_chunk(specs, None) == specs

    def test_apply_default_files_per_chunk_sets_default_on_unset_spec(self):
        (result,) = apply_default_files_per_chunk(
            [_dataset_spec(files_per_chunk=None)], 4
        )
        assert result.files_per_chunk == 4

    def test_apply_default_files_per_chunk_keeps_own_value(self):
        (result,) = apply_default_files_per_chunk(
            [_dataset_spec(files_per_chunk=7)], 4
        )
        assert result.files_per_chunk == 7

    def test_apply_default_files_per_chunk_mixed_list_keeps_order(self):
        specs = [
            replace(_dataset_spec(files_per_chunk=None), dataset="a"),
            replace(_dataset_spec(files_per_chunk=7), dataset="b"),
            replace(_dataset_spec(files_per_chunk=None), dataset="c"),
        ]
        result = apply_default_files_per_chunk(specs, 4)
        assert [(s.dataset, s.files_per_chunk) for s in result] == [
            ("a", 4),
            ("b", 7),
            ("c", 4),
        ]

    def test_apply_default_files_per_chunk_does_not_mutate_input(self):
        spec = _dataset_spec(files_per_chunk=None)
        apply_default_files_per_chunk([spec], 4)
        assert spec.files_per_chunk is None

    @pytest.mark.parametrize(
        "value",
        [0, -1, True, 2.5, "3"],
        ids=["zero", "negative", "bool", "float", "str"],
    )
    def test_apply_default_files_per_chunk_invalid_value_raises(self, value):
        with pytest.raises(
            ValueError, match="graph_processing.files_per_chunk"
        ):
            apply_default_files_per_chunk([_dataset_spec()], value)


def _select(friends, channel="tt", campaign="camp", dataset="ds"):
    return select_friends(
        friends,
        _campaign(name=campaign),
        SimpleNamespace(name=channel),
        _dataset(name=dataset),
    )


class TestSelectFriends:
    def test_select_friends_empty_gives_empty_list(self):
        assert _select([]) == []

    def test_select_friends_plain_names_are_all_kept_in_order(self):
        assert _select(["b", "a"]) == ["b", "a"]

    def test_select_friends_dict_without_restrictions_gives_name(self):
        assert _select([{"name": "ff"}]) == ["ff"]

    def test_select_friends_mixed_keeps_configuration_order(self):
        friends = ["a", {"name": "b", "channels": ["et"]}, {"name": "c"}, "d"]
        assert _select(friends) == ["a", "c", "d"]

    def test_select_friends_accepts_omegaconf_entries(self):
        cfg = OmegaConf.create(
            [{"name": "ff", "channels": ["tt"]}, "plain", {"name": "no"}]
        )
        cfg[2]["campaigns"] = ["other"]
        assert _select(cfg) == ["ff", "plain"]

    @pytest.mark.parametrize(
        ("friend", "expected"),
        [
            ({"name": "ff", "channels": ["tt", "et"]}, ["ff"]),
            ({"name": "ff", "channels": ["et"]}, []),
            ({"name": "ff", "channels": []}, []),
            ({"name": "ff", "campaigns": ["camp"]}, ["ff"]),
            ({"name": "ff", "campaigns": ["other"]}, []),
            ({"name": "ff", "exclude_datasets": ["^d"]}, []),
            ({"name": "ff", "exclude_datasets": ["^x", "ds"]}, []),
            ({"name": "ff", "exclude_datasets": ["^x"]}, ["ff"]),
            ({"name": "ff", "exclude_datasets": ["s$"]}, ["ff"]),
        ],
        ids=[
            "channel-in",
            "channel-out",
            "channel-empty-list",
            "campaign-in",
            "campaign-out",
            "exclude-match",
            "exclude-second-pattern",
            "exclude-nomatch",
            "exclude-anchored-at-start",
        ],
    )
    def test_select_friends_restrictions(self, friend, expected):
        assert _select([friend]) == expected

    def test_select_friends_does_not_query_any_server(self, listings):
        _select(["ff", {"name": "gg"}])
        assert FakeFileSystem.queried == []


def _list(
    friends=(),
    trees=None,
    nicks=("nick",),
    channel="tt",
    campaign=None,
    fs=None,
):
    return list_dataset_files(
        fs or FakeFileSystem(SERVER),
        campaign or _campaign(),
        SimpleNamespace(name=channel),
        _dataset(nicks=nicks),
        SERVER,
        BASE,
        TAG,
        list(friends),
        trees=trees,
    )


def _names(files):
    return [f.rsplit("/", 1)[1] for f in files]


class TestListDatasetFiles:
    def test_list_dataset_files_all_trees_are_complete(self, listings):
        listings[_main_dir()] = ["a.root"]
        listings[_friend_dir("ff")] = ["a.root"]
        listing = _list(friends=["ff"])
        assert list(listing.files) == ["main", "ff"]
        assert listing.complete == {"ff": True, "main": True}

    def test_list_dataset_files_main_keeps_server_order(self, listings):
        listings[_main_dir()] = ["b.root", "a.root"]
        assert _names(_list().files["main"]) == ["b.root", "a.root"]

    def test_list_dataset_files_friend_files_are_sorted_per_nick(
        self, listings
    ):
        listings[_main_dir("n1")] = ["a.root"]
        listings[_main_dir("n2")] = ["a.root"]
        listings[_friend_dir("ff", "n1")] = ["z.root", "y.root"]
        listings[_friend_dir("ff", "n2")] = ["c.root", "b.root"]
        listing = _list(friends=["ff"], nicks=("n1", "n2"))
        assert _names(listing.files["ff"]) == [
            "y.root",
            "z.root",
            "b.root",
            "c.root",
        ]

    def test_list_dataset_files_urls_have_server_and_directory(self, listings):
        listings[_main_dir()] = ["a.root"]
        (url,) = _list().files["main"]
        assert url == f"root://server.example//{_main_dir().lstrip('/')}/a.root"

    def test_list_dataset_files_trees_limits_listing_to_given_friend(
        self, listings
    ):
        listings[_main_dir()] = ["a.root"]
        listings[_friend_dir("f1")] = ["a.root"]
        listings[_friend_dir("f2")] = ["a.root"]
        listing = _list(friends=["f1", "f2"], trees=["f2"])
        assert list(listing.files) == ["f2"]
        assert listing.complete == {"f2": True}
        assert FakeFileSystem.queried == [_friend_dir("f2")]

    def test_list_dataset_files_trees_with_main_skips_other_friends(
        self, listings
    ):
        listings[_main_dir()] = ["a.root"]
        listings[_friend_dir("f1")] = ["a.root"]
        listing = _list(friends=["f1", "f2"], trees=["main", "f1"])
        assert set(listing.files) == {"main", "f1"}
        assert _friend_dir("f2") not in FakeFileSystem.queried

    def test_list_dataset_files_unknown_tree_is_not_listed(self, listings):
        listings[_main_dir()] = ["a.root"]
        listing = _list(friends=["f1"], trees=["main", "other"])
        assert set(listing.files) == {"main"}

    def test_list_dataset_files_failed_main_nick_marks_all_incomplete(
        self, listings
    ):
        listings[_main_dir("n2")] = ["b.root"]
        listings[_friend_dir("ff", "n1")] = ["a.root"]
        listings[_friend_dir("ff", "n2")] = ["b.root"]
        listing = _list(friends=["ff"], nicks=("n1", "n2"))
        assert listing.complete == {"ff": False, "main": False}
        assert _names(listing.files["main"]) == ["b.root"]

    def test_list_dataset_files_failed_main_nick_skips_its_friends(
        self, listings
    ):
        listings[_main_dir("n2")] = ["b.root"]
        listings[_friend_dir("ff", "n1")] = ["a.root"]
        listings[_friend_dir("ff", "n2")] = ["b.root"]
        listing = _list(friends=["ff"], nicks=("n1", "n2"))
        assert _names(listing.files["ff"]) == ["b.root"]
        assert _friend_dir("ff", "n1") not in FakeFileSystem.queried

    def test_list_dataset_files_failed_friend_marks_only_that_friend(
        self, listings
    ):
        listings[_main_dir()] = ["a.root"]
        listings[_friend_dir("f2")] = ["a.root"]
        listing = _list(friends=["f1", "f2"])
        assert listing.complete == {"f1": False, "f2": True, "main": True}
        assert set(listing.files) == {"main", "f2"}

    def test_list_dataset_files_failed_friend_nick_keeps_other_nick_files(
        self, listings
    ):
        listings[_main_dir("n1")] = ["a.root"]
        listings[_main_dir("n2")] = ["b.root"]
        listings[_friend_dir("ff", "n2")] = ["b.root"]
        listing = _list(friends=["ff"], nicks=("n1", "n2"))
        assert listing.complete["ff"] is False
        assert _names(listing.files["ff"]) == ["b.root"]

    def test_list_dataset_files_without_main_listing_friends_are_complete(
        self, listings
    ):
        # The main tree is not queried, so its failures cannot be seen
        listings[_friend_dir("ff")] = ["a.root"]
        listing = _list(friends=["ff"], trees=["ff"])
        assert listing.complete == {"ff": True}
        assert _main_dir() not in FakeFileSystem.queried

    def test_list_dataset_files_all_failing_gives_no_files(self, listings):
        listing = _list(friends=["ff"])
        assert listing.files == {}
        assert listing.complete == {"ff": False, "main": False}

    def test_list_dataset_files_failure_logs_warning(self, listings, caplog):
        with caplog.at_level(logging.WARNING, logger=dataset_module.__name__):
            _list()
        assert "Failed to query main files for nick nick" in caplog.text

    def test_list_dataset_files_equals_create_dataset_spec_files(
        self, listings
    ):
        listings[_main_dir()] = ["b.root", "a.root", "x.txt"]
        listings[_friend_dir("ff")] = ["2.root", "1.root"]
        spec = _spec(friends=["ff"])
        assert _list(friends=["ff"]).files == spec.files
