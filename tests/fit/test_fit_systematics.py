"""Unit tests for the systematics of the fit."""

import logging
from types import SimpleNamespace

import numpy as np
import pytest

from xyh.config.systematics import Normalization, NtupleShift, SystematicsConfig
from xyh.fit.datacard import build_datacard_spec
from xyh.fit.mass_points import MassPoint
from xyh.fit.scope import FitBin
from xyh.fit.shapes import (
    BinShapes,
    Shape,
    build_bin_shapes,
    read_bin_systematics,
)
from xyh.fit.systematics import (
    FitSystematics,
    normalization_value,
    select_systematics,
)

POINT = MassPoint("y2b_h2tau", 2000, 500)
SIGNAL = POINT.signal_process
EDGES = np.arange(5, dtype=float)


def shape(values):
    values = np.array(values, dtype=float)
    return Shape(EDGES.copy(), values, values.copy())


def pair(up, down):
    return shape(up), shape(down)


def processes():
    return {
        "tt": shape([4, 4, 4, 4]),
        "dy": shape([1, 1, 1, 1]),
        SIGNAL: shape([1, 2, 3, 4]),
    }


class TestBuildBinShapes:
    def test_build_bin_shapes_systematics_rebinned_like_nominal(self):
        syst = {"tt": {"jes": pair([5, 5, 5, 5], [3, 3, 3, 3])}}
        result = build_bin_shapes(
            processes(), POINT, "asimov_bkg", rebin=2, systematics=syst
        )
        up, down = result.background_systematics["tt"]["jes"]
        np.testing.assert_allclose(up.values, [10, 10])
        np.testing.assert_allclose(down.values, [6, 6])
        np.testing.assert_allclose(up.edges, result.backgrounds["tt"].edges)

    def test_build_bin_shapes_systematics_same_grouping_as_nominal(self):
        # The total background is 5 per bin: the grouping at 3 real events
        # per group merges differently than a grouping by the shifted shape
        syst = {
            "tt": {"jes": pair([100, 0, 0, 0], [0, 0, 0, 100])},
            SIGNAL: {"jes": pair([1, 1, 1, 1], [2, 2, 2, 2])},
        }
        result = build_bin_shapes(
            processes(),
            POINT,
            "asimov_bkg",
            min_real_events=3.0,
            systematics=syst,
        )
        n_bins = len(result.backgrounds["tt"].values)
        assert n_bins == 2
        for up, down in (
            result.background_systematics["tt"]["jes"],
            result.signal_systematics["jes"],
        ):
            np.testing.assert_allclose(up.edges, result.backgrounds["tt"].edges)
            np.testing.assert_allclose(
                down.edges, result.backgrounds["tt"].edges
            )
        up, _ = result.background_systematics["tt"]["jes"]
        assert up.integral == pytest.approx(100.0)

    def test_build_bin_shapes_systematics_negative_clipped(self):
        syst = {"tt": {"jes": pair([-1, 2, 2, 2], [2, 2, 2, -1])}}
        result = build_bin_shapes(
            processes(), POINT, "asimov_bkg", systematics=syst
        )
        up, down = result.background_systematics["tt"]["jes"]
        assert up.values.min() >= 0.0
        assert down.values.min() >= 0.0

    def test_build_bin_shapes_missing_process_has_no_entry(self):
        syst = {"tt": {"jes": pair([5, 5, 5, 5], [3, 3, 3, 3])}}
        result = build_bin_shapes(
            processes(), POINT, "asimov_bkg", systematics=syst
        )
        assert "dy" not in result.background_systematics
        assert result.signal_systematics == {}

    def test_build_bin_shapes_asimov_data_unchanged_by_systematics(self):
        syst = {"tt": {"jes": pair([9, 9, 9, 9], [1, 1, 1, 1])}}
        plain = build_bin_shapes(processes(), POINT, "asimov_sb")
        result = build_bin_shapes(
            processes(), POINT, "asimov_sb", systematics=syst
        )
        np.testing.assert_allclose(
            result.data_obs.values, plain.data_obs.values
        )

    def test_build_bin_shapes_dropped_process_drops_systematics(self):
        syst = {"dy": {"jes": pair([1, 1, 1, 1], [1, 1, 1, 1])}}
        result = build_bin_shapes(
            processes(),
            POINT,
            "asimov_bkg",
            exclude=("dy",),
            systematics=syst,
        )
        assert result.background_systematics == {}


class FakeKey:
    def __init__(self, name):
        self.name = name

    def GetName(self):
        return self.name


class FakeHist:
    def __init__(self, values):
        self.values = values

    def GetNbinsX(self):
        return len(self.values)

    def GetXaxis(self):
        return SimpleNamespace(
            GetBinLowEdge=lambda i: float(i - 1),
            GetXmax=lambda: float(len(self.values)),
        )

    def GetBinContent(self, i):
        return self.values[i - 1]

    def GetBinError(self, i):
        return 1.0


class FakeFile:
    """Minimal stand-in for a ROOT file: path -> list of keys / hist."""

    def __init__(self, tree):
        self.tree = tree

    def GetName(self):
        return "fake.root"

    def GetDirectory(self, path):
        keys = self.tree.get(path)
        if keys is None:
            return None
        return SimpleNamespace(GetListOfKeys=lambda: [FakeKey(k) for k in keys])

    def Get(self, path):
        return self.tree.get(path)


def fake_file(shifts_of_tt, shifts_of_dy=()):
    base = "c/tt/cat"
    tree = {base: ["tt", "dy"]}
    for process, shifts in (("tt", shifts_of_tt), ("dy", shifts_of_dy)):
        keys = ["max_score__nominal", *shifts]
        tree[f"{base}/{process}"] = keys
        for key in keys:
            tree[f"{base}/{process}/{key}"] = FakeHist([1.0, 2.0])
    return FakeFile(tree)


class TestReadBinSystematics:
    def test_read_bin_systematics_process_without_shift_has_no_entry(self):
        root_file = fake_file(["max_score__jesUp", "max_score__jesDown"])
        result = read_bin_systematics(
            root_file, "c", "tt", "cat", "max_score", ["jes"]
        )
        assert set(result) == {"tt"}
        assert set(result["tt"]) == {"jes"}

    def test_read_bin_systematics_up_without_down_raises(self):
        root_file = fake_file(["max_score__jesUp"])
        with pytest.raises(ValueError, match="only the up"):
            read_bin_systematics(
                root_file, "c", "tt", "cat", "max_score", ["jes"]
            )

    def test_read_bin_systematics_down_without_up_raises(self):
        root_file = fake_file([], ["max_score__jesDown"])
        with pytest.raises(ValueError, match="only the down"):
            read_bin_systematics(
                root_file, "c", "tt", "cat", "max_score", ["jes"]
            )

    def test_read_bin_systematics_unselected_shift_ignored(self):
        root_file = fake_file(["max_score__jesUp", "max_score__jesDown"])
        result = read_bin_systematics(
            root_file, "c", "tt", "cat", "max_score", []
        )
        assert result == {}


def fit_bin(campaign="c1", channel="tt", cls="xyh"):
    return FitBin(campaign, channel, cls)


def bin_shapes(syst_bkg=None, syst_sig=None, backgrounds=("tt", "dy")):
    return BinShapes(
        shape([1, 1]),
        {name: shape([1, 1]) for name in backgrounds},
        shape([2, 2]),
        syst_sig or {},
        syst_bkg or {},
    )


def systematics(norms, campaigns=("c1",), channels=("tt",)):
    return FitSystematics(
        normalizations={
            (c, ch): tuple(norms) for c in campaigns for ch in channels
        }
    )


def find(spec, name):
    return [s for s in spec.systematics if s["name"] == name]


class TestBuildDatacardSpec:
    def test_build_datacard_spec_shape_lists_only_existing_processes(self):
        bins = {
            fit_bin(): bin_shapes(
                {"tt": {"jes": pair([1, 1], [1, 1])}},
                {"jes": pair([1, 1], [1, 1])},
            )
        }
        spec = build_datacard_spec(POINT, bins, systematics=FitSystematics())
        (entry,) = find(spec, "jes")
        assert entry["type"] == "shape"
        assert entry["value"] == 1.0
        assert entry["processes"] == sorted(["tt", SIGNAL])
        assert entry["bins"] == [fit_bin().name]

    def test_build_datacard_spec_shape_different_process_sets_split(self):
        pairs = {"jes": pair([1, 1], [1, 1])}
        bins = {
            fit_bin(channel="tt"): bin_shapes({"tt": pairs}),
            fit_bin(channel="mt"): bin_shapes({"dy": pairs}),
            fit_bin(channel="et"): bin_shapes({"tt": pairs}),
        }
        spec = build_datacard_spec(POINT, bins, systematics=FitSystematics())
        entries = find(spec, "jes")
        assert len(entries) == 2
        by_processes = {tuple(e["processes"]): e["bins"] for e in entries}
        assert by_processes[("tt",)] == [
            fit_bin(channel="tt").name,
            fit_bin(channel="et").name,
        ]
        assert by_processes[("dy",)] == [fit_bin(channel="mt").name]

    def test_build_datacard_spec_lnn_symmetric_applies_to_matching(self):
        norm = Normalization("lumi", 1.02, processes=("tt", "xyh_*"))
        bins = {fit_bin(): bin_shapes()}
        spec = build_datacard_spec(POINT, bins, systematics=systematics([norm]))
        (entry,) = find(spec, "lumi")
        assert entry["type"] == "lnN"
        assert entry["value"] == 1.02
        assert entry["processes"] == sorted(["tt", SIGNAL])
        assert entry["bins"] == [fit_bin().name]

    def test_build_datacard_spec_lnn_asymmetric_value(self):
        norm = Normalization("x", (0.97, 1.03))
        bins = {fit_bin(): bin_shapes()}
        spec = build_datacard_spec(POINT, bins, systematics=systematics([norm]))
        (entry,) = find(spec, "x")
        assert entry["value"] == [0.97, 1.03]

    def test_build_datacard_spec_lnn_per_campaign_values(self):
        norm = Normalization("lumi", {"c1": 1.01, "c2": 1.02})
        bins = {
            fit_bin("c1"): bin_shapes(),
            fit_bin("c2"): bin_shapes(),
            fit_bin("c2", "mt"): bin_shapes(),
        }
        syst = systematics(
            [norm], campaigns=("c1", "c2"), channels=("tt", "mt")
        )
        spec = build_datacard_spec(POINT, bins, systematics=syst)
        entries = {e["value"]: e["bins"] for e in find(spec, "lumi")}
        assert entries[1.01] == [fit_bin("c1").name]
        assert entries[1.02] == [
            fit_bin("c2").name,
            fit_bin("c2", "mt").name,
        ]

    def test_build_datacard_spec_lnn_campaign_and_channel_restriction(self):
        norm = Normalization("x", 1.1, campaigns=("c2",), channels=("tt",))
        bins = {fit_bin("c1"): bin_shapes(), fit_bin("c2"): bin_shapes()}
        syst = systematics([norm], campaigns=("c1", "c2"))
        spec = build_datacard_spec(POINT, bins, systematics=syst)
        (entry,) = find(spec, "x")
        assert entry["bins"] == [fit_bin("c2").name]

    def test_build_datacard_spec_lnn_without_value_skipped_with_warning(
        self, caplog
    ):
        norm = Normalization("lumi", None)
        bins = {
            fit_bin(): bin_shapes(),
            fit_bin(cls="t_tt"): bin_shapes(),
        }
        with caplog.at_level(logging.WARNING):
            spec = build_datacard_spec(
                POINT, bins, systematics=systematics([norm])
            )
        assert spec.systematics == ()
        warnings = [r for r in caplog.records if "lumi" in r.getMessage()]
        assert len(warnings) == 1

    def test_build_datacard_spec_lnn_missing_campaign_value_raises(self):
        norm = Normalization("lumi", {"other": 1.01})
        bins = {fit_bin(): bin_shapes()}
        with pytest.raises(ValueError, match="no value for c1"):
            build_datacard_spec(POINT, bins, systematics=systematics([norm]))

    def test_build_datacard_spec_no_systematics_unchanged(self):
        bins = {fit_bin(): bin_shapes()}
        spec = build_datacard_spec(POINT, bins)
        assert spec.systematics == ()
        assert spec == build_datacard_spec(
            POINT, bins, systematics=FitSystematics()
        )


class TestSelectSystematics:
    def entries(self):
        return [
            NtupleShift("a", "a"),
            NtupleShift("b", "b"),
            Normalization("lumi", 1.02),
        ]

    def test_select_systematics_splits_shifts_and_normalizations(self):
        shifts, norms = select_systematics(
            self.entries(), SystematicsConfig(enabled=True)
        )
        assert shifts == ("a", "b")
        assert [n.name for n in norms] == ["lumi"]

    def test_select_systematics_include_exclude_applied(self):
        config = SystematicsConfig(enabled=True, exclude=("b", "lumi"))
        shifts, norms = select_systematics(self.entries(), config)
        assert shifts == ("a",)
        assert norms == ()


class TestNormalizationValue:
    def test_normalization_value_sequence_becomes_tuple(self):
        assert normalization_value(Normalization("x", [0.9, 1.1]), "c") == (
            0.9,
            1.1,
        )

    def test_normalization_value_wrong_length_raises(self):
        norm = Normalization("x", (1.0, 1.1, 1.2))  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="down, up"):
            normalization_value(norm, "c")
