"""Unit tests for the entry point of the `discover_ntuples` stage.

The main is wrapped by `hydra_cli`. The tests call the undecorated function
(`__wrapped__`) with a composed config and mock the discovery itself.
"""

import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from omegaconf import OmegaConf

from xyh.core.specs.ntuple_index import NtupleDiscovery
from xyh.shape_processor import discover_ntuples as stage


def _cfg(systematics=None, refresh=None, **overrides):
    ntuples = {
        "xrootd_server": "root://server.example:1094",
        "base_dir": "/store/ntuples",
        "friends": ["ff", {"name": "kf", "channels": ["tt"]}],
    }
    if refresh is not None:
        ntuples["refresh_index"] = refresh
    cfg = {
        "log_level": "WARNING",
        "inventory": {
            "factory_fn": "pkg:inv",
            "factory_fn_kwargs": {"opt": 1},
            "campaigns": ["c1", "c2"],
            "channels": ["tt", "et"],
        },
        "ntuples": ntuples,
        "tags": {"ntuple_tag": "tag"},
        "ntuple_index_dir": "data/index",
        "graph_processing": {"num_workers": 3},
    }
    if systematics is not None:
        cfg["systematics"] = systematics
    cfg.update(overrides)
    return OmegaConf.create(cfg)


@pytest.fixture
def discover(monkeypatch):
    mock = MagicMock(return_value=NtupleDiscovery([], None))
    monkeypatch.setattr(stage, "discover_ntuples", mock)
    return mock


def _run(cfg):
    return stage.main.__wrapped__(cfg)


class TestMain:
    def test_main_forwards_inventory_and_ntuple_settings(self, discover):
        _run(_cfg())
        kwargs = discover.call_args.kwargs
        assert kwargs["inventory_factory_fn_path"] == "pkg:inv"
        assert kwargs["inventory_factory_kwargs"] == {"opt": 1}
        assert list(kwargs["campaigns"]) == ["c1", "c2"]
        assert list(kwargs["channels"]) == ["tt", "et"]
        assert kwargs["xrootd_server"] == "root://server.example:1094"
        assert kwargs["ntuple_tag"] == "tag"
        assert kwargs["num_workers"] == 3

    def test_main_forwards_paths_as_path_objects(self, discover):
        _run(_cfg())
        kwargs = discover.call_args.kwargs
        assert kwargs["ntuple_base_dir"] == Path("/store/ntuples")
        assert kwargs["index_dir"] == Path("data/index")

    def test_main_forwards_friends_unchanged(self, discover):
        _run(_cfg())
        friends = discover.call_args.kwargs["ntuple_friends"]
        assert friends[0] == "ff"
        assert friends[1]["name"] == "kf"

    @pytest.mark.parametrize(
        ("systematics", "expected"),
        [
            (None, False),
            ({"enabled": False}, False),
            ({"enabled": True}, True),
        ],
        ids=["missing", "disabled", "enabled"],
    )
    def test_main_queries_shifts_only_with_systematics(
        self, discover, systematics, expected
    ):
        _run(_cfg(systematics=systematics))
        assert discover.call_args.kwargs["query_shifts"] is expected

    @pytest.mark.parametrize(
        ("refresh", "expected"),
        [(None, False), (False, False), (True, True)],
        ids=["missing", "false", "true"],
    )
    def test_main_refresh_follows_ntuples_refresh_index(
        self, discover, refresh, expected
    ):
        _run(_cfg(refresh=refresh))
        assert discover.call_args.kwargs["refresh"] is expected

    def test_main_logs_number_of_datasets(self, discover, caplog):
        discover.return_value = NtupleDiscovery([object(), object()], None)
        with caplog.at_level(logging.INFO, logger=stage.__name__):
            _run(_cfg())
        assert "Discovered the ntuples of 2 datasets" in caplog.text

    def test_main_missing_config_key_raises(self, discover):
        cfg = _cfg()
        del cfg["ntuple_index_dir"]
        with pytest.raises(Exception, match="ntuple_index_dir"):
            _run(cfg)
        discover.assert_not_called()
