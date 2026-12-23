"""Unit tests for the merging of the per-dataset histograms."""

import os
from types import SimpleNamespace

import pytest
import ROOT
from order import Channel

from xyh.config.systematics import NtupleShift, SystematicsConfig
from xyh.core import systematics
from xyh.core.histograms import merging
from xyh.core.histograms.merging import merge_histograms
from xyh.core.io import dump_json, load_json


@pytest.fixture(autouse=True)
def restore_th1_directory_status():
    # `load_all` disables the ROOT directory ownership of histograms globally.
    previous = ROOT.TH1.AddDirectoryStatus()
    ROOT.TH1.AddDirectory(False)
    yield
    ROOT.TH1.AddDirectory(previous)


def make_variation(name, skip_processes=()):
    class Variation:
        def __init__(
            self,
            campaign_inst,
            channel_inst,
            category_inst,
            process_inst,
            dataset_inst=None,
        ):
            self.process_inst = process_inst

        def skip(self):
            return self.process_inst.name in skip_processes

    Variation.name = name
    return Variation


def _channel(name, categories, categories_aux):
    channel_inst = Channel(name=name, id=1)
    for c in categories:
        channel_inst.add_category(name=c, id="+", aux=categories_aux.get(c, {}))
    return channel_inst


def _inventory(
    channel,
    categories=("cat",),
    processes=("proc",),
    variables=("pt",),
    categories_aux=None,
):
    categories_aux = categories_aux or {}
    return SimpleNamespace(
        campaign=SimpleNamespace(name="c"),
        channel=_channel(channel, categories, categories_aux),
        processes=[SimpleNamespace(name=p) for p in processes],
        variables=SimpleNamespace(get=lambda n: SimpleNamespace(name=n)),
    )


@pytest.fixture
def datasets():
    return {"proc": ["ds1", "ds2"], "other": ["ds3"]}


@pytest.fixture
def setup(monkeypatch, datasets):
    """Patch the inventory loading and the process/dataset generation."""
    state = SimpleNamespace(inventories={}, loads=[])

    def fake_load_inventory(path, campaign, channel, **kwargs):
        state.loads.append((path, campaign, channel, kwargs))
        return state.inventories[channel]

    monkeypatch.setattr(merging, "load_inventory", fake_load_inventory)
    monkeypatch.setattr(
        merging, "gen_process_insts", lambda inv: list(inv.processes)
    )
    monkeypatch.setattr(
        merging,
        "gen_dataset_insts",
        lambda inv, process: [
            SimpleNamespace(name=d) for d in datasets[process.name]
        ],
    )
    monkeypatch.setattr(systematics, "default_variations", [])
    return state


def _write_inputs(tmp_path, contents):
    """Write `histograms_in.root` and `histogram_keys.json.gz`."""
    path = tmp_path / "histograms_in.root"
    root_file = ROOT.TFile.Open(str(path), "RECREATE")
    for key, values in contents.items():
        dir_name, _, name = key.rpartition("/")
        directory = root_file.GetDirectory(dir_name) or root_file.mkdir(
            dir_name
        )
        directory.cd()
        hist = ROOT.TH1D(name, name, len(values), 0.0, float(len(values)))
        for i, v in enumerate(values, start=1):
            hist.SetBinContent(i, v)
        hist.Write()
    root_file.Close()
    dump_json(
        {path.name: sorted(contents)}, tmp_path / "histogram_keys.json.gz"
    )


def _key(process, dataset, variable="pt", variation="nominal", channel="tt"):
    return f"c/{channel}/cat/{process}/{dataset}/{variable}__{variation}"


def _read(path):
    root_file = ROOT.TFile.Open(str(path), "READ")
    result = {}

    def walk(directory, prefix):
        for key in directory.GetListOfKeys():
            obj = key.ReadObj()
            name = f"{prefix}{key.GetName()}"
            if obj.InheritsFrom("TDirectory"):
                walk(obj, name + "/")
            else:
                result[name] = (
                    obj.GetName(),
                    obj.GetTitle(),
                    [
                        obj.GetBinContent(i)
                        for i in range(1, obj.GetNbinsX() + 1)
                    ],
                )

    walk(root_file, "")
    root_file.Close()
    return result


def _run(tmp_path, **overrides):
    kwargs = {
        "inventory_factory_fn_path": "pkg:fn",
        "inventory_factory_kwargs": {"opt": 1},
        "campaigns": ["c"],
        "channels": ["tt"],
        "categories": ["cat"],
        "variables": ["pt"],
        "histograms_dir": tmp_path,
        "output_file": tmp_path / "merged.root",
    }
    kwargs.update(overrides)
    merge_histograms(**kwargs)
    return kwargs["output_file"]


def _run_pair_in_process(tmp_path, monkeypatch, **overrides):
    """Call `_process_pair` directly, so that mocks see the calls."""
    monkeypatch.setattr(
        merging,
        "_histogram_keys",
        load_json(tmp_path / "histogram_keys.json.gz"),
    )
    output_file = tmp_path / "merged.root"
    ROOT.TFile.Open(str(output_file), "RECREATE").Close()
    kwargs = {
        "inventory_factory_fn_path": "pkg:fn",
        "inventory_factory_kwargs": {"opt": 1},
        "campaign": "c",
        "channel": "tt",
        "categories": ["cat"],
        "variables": ["pt"],
        "variable_names": ["pt"],
        "histograms_dir": tmp_path,
        "output_file": output_file,
    }
    kwargs.update(overrides)
    return merging._process_pair(**kwargs), output_file


class TestMergeHistograms:
    def test_datasets_summed_per_process(self, tmp_path, setup):
        setup.inventories["tt"] = _inventory("tt")
        _write_inputs(
            tmp_path,
            {_key("proc", "ds1"): [1, 2, 3], _key("proc", "ds2"): [10, 20, 30]},
        )
        out = _read(_run(tmp_path))
        assert out == {
            "c/tt/cat/proc/pt__nominal": (
                "pt__nominal",
                "pt__nominal",
                [11, 22, 33],
            )
        }

    def test_inventory_loaded_with_path_and_kwargs(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        _write_inputs(
            tmp_path, {_key("proc", "ds1"): [1], _key("proc", "ds2"): [1]}
        )
        n_written, _ = _run_pair_in_process(tmp_path, monkeypatch)
        assert n_written == 1
        assert setup.loads == [("pkg:fn", "c", "tt", {"opt": 1})]

    def test_variations_are_merged_and_skipped_ones_omitted(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt", processes=("proc", "other"))
        monkeypatch.setattr(
            systematics,
            "default_variations",
            [
                make_variation("up"),
                make_variation("down", skip_processes=("other",)),
            ],
        )
        contents = {}
        for dataset, process in (
            ("ds1", "proc"),
            ("ds2", "proc"),
            ("ds3", "other"),
        ):
            for variation in ("nominal", "up", "down"):
                contents[_key(process, dataset, variation=variation)] = [1.0]
        _write_inputs(tmp_path, contents)
        out = _read(_run(tmp_path))
        assert sorted(out) == [
            "c/tt/cat/other/pt__nominal",
            "c/tt/cat/other/pt__up",
            "c/tt/cat/proc/pt__down",
            "c/tt/cat/proc/pt__nominal",
            "c/tt/cat/proc/pt__up",
        ]
        assert out["c/tt/cat/proc/pt__up"][2] == [2.0]
        assert out["c/tt/cat/other/pt__up"][2] == [1.0]

    def test_jetfakes_taken_from_jetfakes_dataset(
        self, tmp_path, setup, datasets
    ):
        setup.inventories["tt"] = _inventory("tt", processes=("jetfakes",))
        # `gen_dataset_insts` must not be needed for jetfakes
        datasets.clear()
        _write_inputs(tmp_path, {_key("jetfakes", "jetfakes"): [4, 5]})
        out = _read(_run(tmp_path))
        assert out["c/tt/cat/jetfakes/pt__nominal"][2] == [4, 5]

    def test_channel_restricted_variable_skipped_in_other_channels(
        self, tmp_path, setup
    ):
        setup.inventories["tt"] = _inventory("tt")
        setup.inventories["et"] = _inventory("et")
        contents = {}
        for channel in ("tt", "et"):
            for variable in ("pt", "mass"):
                for ds in ("ds1", "ds2"):
                    contents[_key("proc", ds, variable, channel=channel)] = [1]
        _write_inputs(tmp_path, contents)
        out = _read(
            _run(
                tmp_path,
                channels=["tt", "et"],
                variables=["pt", "mass[tt]"],
            )
        )
        assert sorted(out) == [
            "c/et/cat/proc/pt__nominal",
            "c/tt/cat/proc/mass__nominal",
            "c/tt/cat/proc/pt__nominal",
        ]

    def test_category_not_in_channel_is_skipped(self, tmp_path, setup):
        setup.inventories["tt"] = _inventory("tt", categories=("cat",))
        _write_inputs(
            tmp_path, {_key("proc", "ds1"): [1], _key("proc", "ds2"): [1]}
        )
        out = _read(_run(tmp_path, categories=["missing", "cat"]))
        assert list(out) == ["c/tt/cat/proc/pt__nominal"]

    def test_regex_categories_are_expanded_to_category_names(
        self, tmp_path, setup
    ):
        setup.inventories["tt"] = _inventory(
            "tt", categories=("cat_a", "cat_b", "other")
        )
        contents = {}
        for category in ("cat_a", "cat_b"):
            for dataset in ("ds1", "ds2"):
                contents[f"c/tt/{category}/proc/{dataset}/pt__nominal"] = [1.0]
        _write_inputs(tmp_path, contents)
        out = _read(_run(tmp_path, categories=[r"cat_.*"]))
        assert sorted(out) == [
            "c/tt/cat_a/proc/pt__nominal",
            "c/tt/cat_b/proc/pt__nominal",
        ]

    def test_missing_output_parent_directory_is_created(self, tmp_path, setup):
        setup.inventories["tt"] = _inventory("tt")
        _write_inputs(
            tmp_path, {_key("proc", "ds1"): [1], _key("proc", "ds2"): [1]}
        )
        output_file = tmp_path / "a" / "b" / "merged.root"
        assert _run(tmp_path, output_file=output_file).exists()

    def test_nothing_selected_writes_empty_file(self, tmp_path, setup):
        setup.inventories["tt"] = _inventory("tt", categories=())
        _write_inputs(tmp_path, {_key("proc", "ds1"): [1]})
        assert _read(_run(tmp_path)) == {}

    def test_missing_input_histogram_raises_value_error(self, tmp_path, setup):
        setup.inventories["tt"] = _inventory("tt")
        _write_inputs(tmp_path, {_key("proc", "ds1"): [1]})  # ds2 missing
        with pytest.raises(RuntimeError, match="ValueError"):
            _run(tmp_path)

    def test_missing_variation_input_raises_value_error(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        monkeypatch.setattr(
            systematics, "default_variations", [make_variation("up")]
        )
        _write_inputs(
            tmp_path, {_key("proc", "ds1"): [1], _key("proc", "ds2"): [1]}
        )
        with pytest.raises(RuntimeError, match="ValueError"):
            _run(tmp_path)

    def test_invalid_variable_argument_raises(self, tmp_path, setup):
        setup.inventories["tt"] = _inventory("tt")
        _write_inputs(tmp_path, {_key("proc", "ds1"): [1]})
        with pytest.raises(ValueError, match="expected pattern"):
            _run(tmp_path, variables=["pt[tt"])


class TestMergeHistogramsSkippedProcesses:
    """Processes skipped by the category need no input and give no output."""

    @staticmethod
    def _skip_other(process_inst):
        return process_inst.name == "other"

    def test_skipped_process_needs_no_input_and_gives_no_output(
        self, tmp_path, setup
    ):
        setup.inventories["tt"] = _inventory(
            "tt",
            processes=("proc", "other"),
            categories_aux={"cat": {"skip_process_inst": self._skip_other}},
        )
        # Inputs only exist for the kept process
        _write_inputs(
            tmp_path,
            {_key("proc", "ds1"): [1.0], _key("proc", "ds2"): [2.0]},
        )
        out = _read(_run(tmp_path))
        assert sorted(out) == ["c/tt/cat/proc/pt__nominal"]

    def test_skipped_process_variations_are_not_merged(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory(
            "tt",
            processes=("proc", "other"),
            categories_aux={"cat": {"skip_process_inst": self._skip_other}},
        )
        monkeypatch.setattr(
            systematics, "default_variations", [make_variation("up")]
        )
        _write_inputs(
            tmp_path,
            {
                _key("proc", "ds1"): [1.0],
                _key("proc", "ds2"): [1.0],
                _key("proc", "ds1", variation="up"): [1.0],
                _key("proc", "ds2", variation="up"): [1.0],
            },
        )
        out = _read(_run(tmp_path))
        assert sorted(out) == [
            "c/tt/cat/proc/pt__nominal",
            "c/tt/cat/proc/pt__up",
        ]

    def test_unskipped_process_missing_input_still_raises(
        self, tmp_path, setup
    ):
        # Category defines the aux, but does not skip the process without input
        setup.inventories["tt"] = _inventory(
            "tt",
            processes=("proc", "other"),
            categories_aux={"cat": {"skip_process_inst": lambda p: False}},
        )
        _write_inputs(
            tmp_path,
            {_key("proc", "ds1"): [1.0], _key("proc", "ds2"): [2.0]},
        )
        with pytest.raises(RuntimeError, match="ValueError"):
            _run(tmp_path)


class TestMergeHistogramsPerPair:
    def test_each_pair_processed_in_own_child_with_keys_loaded_once(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        setup.inventories["et"] = _inventory("et")
        contents = {}
        for channel in ("tt", "et"):
            for ds in ("ds1", "ds2"):
                contents[_key("proc", ds, channel=channel)] = [1.0]
        _write_inputs(tmp_path, contents)

        # The calls happen in the children, so they are recorded in a file
        calls_file = tmp_path / "calls.txt"
        real_load_all = merging.load_all

        def spy_load_all(*args, **kwargs):
            with open(calls_file, "a") as f:
                f.write(
                    f"{os.getpid()} {kwargs['campaigns']} "
                    + f"{kwargs['channels']} {kwargs['variables']}\n"
                )
            return real_load_all(*args, **kwargs)

        json_loads = []
        real_load_json = merging.load_json

        def spy_load_json(path):
            json_loads.append(path)
            return real_load_json(path)

        monkeypatch.setattr(merging, "load_all", spy_load_all)
        monkeypatch.setattr(merging, "load_json", spy_load_json)
        out = _read(_run(tmp_path, channels=["tt", "et"]))

        lines = calls_file.read_text().splitlines()
        pids = [line.split(" ", 1)[0] for line in lines]
        assert [line.split(" ", 1)[1] for line in lines] == [
            "['c'] ['tt'] ['pt']",
            "['c'] ['et'] ['pt']",
        ]
        assert len(set(pids)) == 2
        assert str(os.getpid()) not in pids
        assert len(json_loads) == 1
        assert merging._histogram_keys is None
        assert sorted(out) == [
            "c/et/cat/proc/pt__nominal",
            "c/tt/cat/proc/pt__nominal",
        ]

    def test_pairs_are_appended_to_the_output_file(self, tmp_path, setup):
        setup.inventories["tt"] = _inventory("tt")
        setup.inventories["et"] = _inventory("et")
        contents = {}
        for channel in ("tt", "et"):
            for ds in ("ds1", "ds2"):
                contents[_key("proc", ds, channel=channel)] = [1.0]
        _write_inputs(tmp_path, contents)
        out = _read(_run(tmp_path, channels=["tt", "et"]))
        assert len(out) == 2

    def test_failing_pair_raises_runtime_error_and_resets_keys(
        self, tmp_path, setup
    ):
        setup.inventories["tt"] = _inventory("tt")
        setup.inventories["et"] = _inventory("et")
        # Only the first pair has its inputs, the second one fails
        _write_inputs(
            tmp_path,
            {_key("proc", "ds1"): [1.0], _key("proc", "ds2"): [1.0]},
        )
        with pytest.raises(RuntimeError, match="channel et"):
            _run(tmp_path, channels=["tt", "et"])
        assert merging._histogram_keys is None
        assert list(_read(tmp_path / "merged.root")) == [
            "c/tt/cat/proc/pt__nominal"
        ]

    def test_process_pair_returns_number_of_written_histograms(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        _write_inputs(
            tmp_path, {_key("proc", "ds1"): [1], _key("proc", "ds2"): [2]}
        )
        n_written, output_file = _run_pair_in_process(tmp_path, monkeypatch)
        assert n_written == 1
        assert _read(output_file)["c/tt/cat/proc/pt__nominal"][2] == [3]

    def test_missing_histogram_error_names_context(self, tmp_path, setup):
        setup.inventories["tt"] = _inventory("tt")
        _write_inputs(tmp_path, {_key("proc", "ds1"): [1]})  # ds2 missing
        with pytest.raises(RuntimeError, match="dataset ds2") as exc_info:
            _run(tmp_path)
        message = str(exc_info.value)
        for part in (
            "campaign c",
            "channel tt",
            "category cat",
            "process proc",
        ):
            assert part in message

    def test_processes_and_datasets_evaluated_once_per_pair(
        self, tmp_path, setup, monkeypatch, datasets
    ):
        setup.inventories["tt"] = _inventory("tt", categories=("a", "b"))
        calls = {"process": 0, "dataset": 0}

        def gen_processes(inv):
            calls["process"] += 1
            return list(inv.processes)

        def gen_datasets(inv, process):
            calls["dataset"] += 1
            return [SimpleNamespace(name=d) for d in datasets[process.name]]

        monkeypatch.setattr(merging, "gen_process_insts", gen_processes)
        monkeypatch.setattr(merging, "gen_dataset_insts", gen_datasets)
        monkeypatch.setattr(
            systematics, "default_variations", [make_variation("up")]
        )
        contents = {}
        for category in ("a", "b"):
            for variation in ("nominal", "up"):
                for ds in ("ds1", "ds2"):
                    contents[f"c/tt/{category}/proc/{ds}/pt__{variation}"] = [
                        1.0
                    ]
        _write_inputs(tmp_path, contents)
        _run_pair_in_process(tmp_path, monkeypatch, categories=["a", "b"])
        assert calls == {"process": 1, "dataset": 1}


class TestMergeHistogramsSystematics:
    """Shifted variations are merged with a fallback to the nominal ones."""

    @staticmethod
    def _enable(setup, monkeypatch, shifts=("S",), **cfg):
        monkeypatch.setattr(
            merging,
            "load_fn",
            lambda path: (
                lambda campaign, channel: [
                    NtupleShift(name=s, shift=s) for s in shifts
                ]
            ),
        )
        return {
            "systematics_cfg": SystematicsConfig(enabled=True, **cfg),
            "systematics_fn_path": "pkg:systematics",
        }

    def test_missing_shifted_dataset_histogram_falls_back_to_nominal(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        kwargs = self._enable(setup, monkeypatch)
        _write_inputs(
            tmp_path,
            {
                _key("proc", "ds1"): [1.0],
                _key("proc", "ds2"): [10.0],
                _key("proc", "ds1", variation="SUp"): [5.0],
                # ds2 has no SUp and no SDown, ds1 has no SDown
            },
        )
        out = _read(_run(tmp_path, **kwargs))
        assert sorted(out) == [
            "c/tt/cat/proc/pt__SDown",
            "c/tt/cat/proc/pt__SUp",
            "c/tt/cat/proc/pt__nominal",
        ]
        assert out["c/tt/cat/proc/pt__SUp"][2] == [15.0]
        assert out["c/tt/cat/proc/pt__SDown"][2] == [11.0]

    def test_missing_nominal_with_shift_still_raises(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        kwargs = self._enable(setup, monkeypatch)
        _write_inputs(
            tmp_path,
            {
                _key("proc", "ds1"): [1.0],
                _key("proc", "ds1", variation="SUp"): [1.0],
                _key("proc", "ds2", variation="SUp"): [1.0],
            },
        )
        with pytest.raises(RuntimeError, match="ValueError"):
            _run(tmp_path, **kwargs)

    def test_fake_factor_shifts_are_not_written_but_fake_factors_are(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        monkeypatch.setattr(
            systematics, "default_variations", [make_variation("fake_factors")]
        )
        kwargs = self._enable(setup, monkeypatch, shifts=("S",))
        contents = {}
        for ds in ("ds1", "ds2"):
            for variation in (
                "nominal",
                "fake_factors",
                "SUp",
                "SDown",
                "fake_factors-SUp",
                "fake_factors-SDown",
            ):
                contents[_key("proc", ds, variation=variation)] = [1.0]
        _write_inputs(tmp_path, contents)
        out = _read(_run(tmp_path, **kwargs))
        assert sorted(out) == [
            "c/tt/cat/proc/pt__SDown",
            "c/tt/cat/proc/pt__SUp",
            "c/tt/cat/proc/pt__fake_factors",
            "c/tt/cat/proc/pt__nominal",
        ]

    @pytest.mark.parametrize("enabled", [False, None])
    def test_disabled_systematics_leave_output_unchanged(
        self, tmp_path, setup, monkeypatch, enabled
    ):
        setup.inventories["tt"] = _inventory("tt")
        kwargs = self._enable(setup, monkeypatch)
        if enabled is None:
            kwargs = {}
        else:
            kwargs["systematics_cfg"] = SystematicsConfig(enabled=False)
        contents = {}
        for ds in ("ds1", "ds2"):
            for variation in ("nominal", "SUp", "SDown"):
                contents[_key("proc", ds, variation=variation)] = [1.0]
        _write_inputs(tmp_path, contents)
        out = _read(_run(tmp_path, **kwargs))
        assert list(out) == ["c/tt/cat/proc/pt__nominal"]

    def test_shifts_only_merged_for_configured_variables(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        kwargs = self._enable(setup, monkeypatch, variables=("mass",))
        contents = {}
        for variable in ("pt", "mass"):
            for ds in ("ds1", "ds2"):
                contents[_key("proc", ds, variable)] = [1.0]
        contents[_key("proc", "ds1", "mass", "SUp")] = [2.0]
        _write_inputs(tmp_path, contents)
        out = _read(_run(tmp_path, variables=["pt", "mass"], **kwargs))
        # `pt` has no shifted histograms and gets no nominal replacement
        assert sorted(out) == [
            "c/tt/cat/proc/mass__SDown",
            "c/tt/cat/proc/mass__SUp",
            "c/tt/cat/proc/mass__nominal",
            "c/tt/cat/proc/pt__nominal",
        ]

    def test_jetfakes_shifts_taken_from_jetfakes_histograms(
        self, tmp_path, setup, monkeypatch, datasets
    ):
        setup.inventories["tt"] = _inventory("tt", processes=("jetfakes",))
        datasets.clear()
        kwargs = self._enable(setup, monkeypatch)
        _write_inputs(
            tmp_path,
            {
                _key("jetfakes", "jetfakes"): [4.0],
                _key("jetfakes", "jetfakes", variation="SUp"): [6.0],
                _key("jetfakes", "jetfakes", variation="SDown"): [3.0],
            },
        )
        out = _read(_run(tmp_path, **kwargs))
        assert out["c/tt/cat/jetfakes/pt__SUp"][2] == [6.0]
        assert out["c/tt/cat/jetfakes/pt__SDown"][2] == [3.0]

    def test_jetfakes_without_shifted_histogram_not_written(
        self, tmp_path, setup, monkeypatch, datasets
    ):
        setup.inventories["tt"] = _inventory("tt", processes=("jetfakes",))
        datasets.clear()
        kwargs = self._enable(setup, monkeypatch)
        _write_inputs(tmp_path, {_key("jetfakes", "jetfakes"): [4.0]})
        out = _read(_run(tmp_path, **kwargs))
        assert sorted(out) == ["c/tt/cat/jetfakes/pt__nominal"]

    def test_shift_without_shifted_histograms_not_written(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        kwargs = self._enable(setup, monkeypatch)
        _write_inputs(
            tmp_path,
            {_key("proc", "ds1"): [1.0], _key("proc", "ds2"): [2.0]},
        )
        out = _read(_run(tmp_path, **kwargs))
        assert sorted(out) == ["c/tt/cat/proc/pt__nominal"]

    def test_shift_in_one_direction_writes_both_with_nominal_fallback(
        self, tmp_path, setup, monkeypatch
    ):
        setup.inventories["tt"] = _inventory("tt")
        kwargs = self._enable(setup, monkeypatch)
        _write_inputs(
            tmp_path,
            {
                _key("proc", "ds1"): [1.0],
                _key("proc", "ds2"): [2.0],
                _key("proc", "ds1", variation="SUp"): [5.0],
            },
        )
        out = _read(_run(tmp_path, **kwargs))
        assert out["c/tt/cat/proc/pt__SUp"][2] == [7.0]
        assert out["c/tt/cat/proc/pt__SDown"][2] == [3.0]

    def test_enabled_without_systematics_fn_raises(self, tmp_path, setup):
        setup.inventories["tt"] = _inventory("tt")
        _write_inputs(tmp_path, {_key("proc", "ds1"): [1.0]})
        with pytest.raises(ValueError, match="systematics_fn"):
            _run(tmp_path, systematics_cfg=SystematicsConfig(enabled=True))
