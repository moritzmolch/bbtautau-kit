import gzip
import json
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path

import pytest

from xyh.config.systematics import SystematicsConfig
from xyh.core.graph import builder, job
from xyh.core.graph.dumps import ChannelDumper, join_histogram_keys
from xyh.core.graph.job import (
    GraphJob,
    GraphSettings,
    JobResult,
    create_jobs,
    execute_jobs,
    find_unshifted_variables,
    init_job_worker,
    run_graph_job,
)
from xyh.core.graph.serialization import graphs_to_specs, histogram_keys
from xyh.core.specs.specs import (
    Binning,
    Context,
    Dataset,
    Filter,
    FiltersAndWeights,
    Weight,
)
from xyh.core.specs.storage import SpecsStorage

CAMPAIGN = "c"
CHANNEL = "ch"


def _dataset(name, n_files, files_per_chunk=None, channel=CHANNEL):
    return Dataset(
        campaign=CAMPAIGN,
        channel=channel,
        dataset=name,
        files={"main": [f"{name}_{i}.root" for i in range(n_files)]},
        files_per_chunk=files_per_chunk,
    )


def _faw(dataset, process, variation, channel=CHANNEL, column_map=()):
    expression = "x > 0" if variation == "nominal" else "x_up > 0"
    return FiltersAndWeights(
        campaign=CAMPAIGN,
        channel=channel,
        category="cat",
        process=process,
        dataset=dataset,
        variation=variation,
        filters=[Filter(name="f", expression=expression)],
        weights=[Weight(name="w", expression="2.0")],
        column_map=column_map,
    )


def _binning(variable, channel=CHANNEL):
    return Binning(
        campaign=CAMPAIGN,
        channel=channel,
        category="cat",
        variable=variable,
        expression=variable,
        bin_edges=[0.0, 1.0, 2.0],
    )


@pytest.fixture
def datasets():
    # A dataset with chunks, one without, one without any context, and a
    # dataset of another channel
    return [
        _dataset("data", 3, files_per_chunk=2),
        _dataset("mc", 1),
        _dataset("orphan", 1),
        _dataset("other", 1, channel="ch2"),
    ]


@pytest.fixture
def all_faw():
    return [
        _faw("data", "data_proc", "nominal"),
        _faw("mc", "mc_proc", "nominal"),
        _faw("mc", "mc_proc", "up", column_map=(("x", "x_up"),)),
        _faw("mc", "other_proc", "nominal"),
        _faw("other", "mc_proc", "nominal", channel="ch2"),
    ]


@pytest.fixture
def binnings():
    return [
        _binning("x"),
        _binning("y"),
        _binning("x", channel="ch2"),
    ]


@pytest.fixture
def fake_create(monkeypatch, all_faw):
    """Replace the creation of the filters and weights specs."""
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        if kwargs["missing_shifts"] is not None:
            kwargs["missing_shifts"].add(
                (CAMPAIGN, kwargs["channels"][0], "missing")
            )
        return [
            s
            for s in all_faw
            if s.campaign in kwargs["campaigns"]
            and s.channel in kwargs["channels"]
            and (kwargs["datasets"] is None or s.dataset in kwargs["datasets"])
        ]

    monkeypatch.setattr(job, "create_filters_and_weights_specs", create)
    return calls


def _settings(tmp_path, binnings, mode="histogram", **kwargs):
    fragment_dir = tmp_path / "fragments"
    fragment_dir.mkdir(exist_ok=True)
    defaults = {
        "inventory_factory_fn_path": "pkg:inventory",
        "inventory_factory_kwargs": {"opt": 1},
        "categories": ["cat"],
        "filters_fn_path": "pkg:filters",
        "weights_fn_path": "pkg:weights",
        "systematics_fn_path": None,
        "systematics_cfg": SystematicsConfig(),
        "mode": mode,
        "output_dir": str(tmp_path / "out"),
        "binning_specs": tuple(binnings),
        "fragment_dir": str(fragment_dir),
        "execute": False,
    }
    defaults.update(kwargs)
    return GraphSettings(**defaults)


def _joint(datasets, faw, binnings, settings):
    """Build the graphs of all contexts at once, as the joint build did."""
    storage = SpecsStorage(datasets, faw, list(binnings))
    contexts = [
        Context(
            campaign=s.campaign,
            channel=s.channel,
            category=s.category,
            dataset=s.dataset,
            process=s.process,
            variation=s.variation,
        )
        for s in faw
    ]
    output_dir = Path(settings.output_dir)
    match settings.mode:
        case "histogram":
            return builder.build_histograms_graph(
                contexts, None, storage, output_dir
            )
        case "snapshot":
            return builder.build_snapshots_graph(
                contexts, None, storage, output_dir
            )
        case _:
            return builder.build_binning_graph(contexts, storage, output_dir)


def _load(path):
    with gzip.open(path, "rt") as f:
        return json.load(f)


def _canonical(specs):
    """
    Nodes by id and set of edges of a node-link graph.

    The ids of the write nodes are replaced by their output files. They
    depend on the order of their parents, which is the iteration order of a
    set of node hashes and differs between processes.
    """

    specs = json.loads(json.dumps(specs))
    ids = {
        n["id"]: json.dumps(sorted(n["spec"]["outputs"].values()))
        for n in specs["nodes"]
        if n["type"].startswith("Write")
    }
    rename = lambda i: ids.get(i, i)  # noqa: E731
    return (
        {rename(n["id"]): dict(n, id=rename(n["id"])) for n in specs["nodes"]},
        {(rename(e["source"]), rename(e["target"])) for e in specs["edges"]},
    )


def _job_of(jobs, dataset):
    """Return the first job of a dataset."""
    return next(j for j in jobs if j.dataset_spec.dataset == dataset)


def _run_jobs(datasets, settings, tmp_path, shifts=None, order=None):
    """Run all jobs in-process and join the dumps of the channels."""
    jobs = create_jobs(datasets, shifts, settings.mode)
    dumper = ChannelDumper(jobs, tmp_path / "graphs", tmp_path / "specs")
    results = []
    for j in order(jobs) if order else jobs:
        result = run_graph_job(j, settings)
        dumper.add(j, result)
        results.append(result)
    return jobs, results, dumper


@pytest.mark.parametrize("mode", ["histogram", "snapshot", "binning"])
@pytest.mark.parametrize("chunked", [True, False])
class TestJobsMatchJointBuild:
    @pytest.fixture
    def case(
        self, mode, chunked, datasets, all_faw, binnings, fake_create, tmp_path
    ):
        if not chunked:
            datasets = [replace(d, files_per_chunk=None) for d in datasets]
        data_processes = frozenset({"data_proc"}) if mode == "binning" else None
        settings = _settings(
            tmp_path, binnings, mode, data_processes=data_processes
        )
        faw = all_faw
        if data_processes is not None:
            faw = [
                s
                for s in all_faw
                if s.variation == "nominal" and s.process in data_processes
            ]
        return datasets, faw, settings

    def test_graphs_equal_the_joint_graphs(
        self, case, binnings, tmp_path, mode
    ):
        datasets, faw, settings = case
        _run_jobs(datasets, settings, tmp_path)
        known = [d for d in datasets if d.dataset != "orphan"]
        for channel in (CHANNEL, "ch2"):
            expected_specs = graphs_to_specs(
                _joint(
                    [d for d in known if d.channel == channel],
                    [s for s in faw if s.channel == channel],
                    binnings,
                    settings,
                )
            )
            path = tmp_path / "graphs" / f"{CAMPAIGN}__{channel}.json.gz"
            if not expected_specs["nodes"]:
                assert _canonical(_load(path)) == ({}, set())
                continue
            assert _canonical(_load(path)) == _canonical(expected_specs)

    def test_filters_and_weights_dump_has_each_spec_once(self, case, tmp_path):
        datasets, faw, settings = case
        _run_jobs(datasets, settings, tmp_path)
        dumped = _load(tmp_path / "specs" / f"{CAMPAIGN}__{CHANNEL}.json.gz")
        expected = [asdict(s) for s in faw if s.channel == CHANNEL]
        key = partial(json.dumps, sort_keys=True)
        assert sorted(map(key, dumped)) == sorted(map(key, expected))

    def test_histogram_keys_equal_the_joint_keys(
        self, case, binnings, tmp_path, mode
    ):
        datasets, faw, settings = case
        if mode != "histogram":
            pytest.skip("only histogram mode has histogram keys")
        _, results, _ = _run_jobs(datasets, settings, tmp_path)
        keys_file = tmp_path / "histogram_keys.json.gz"
        join_histogram_keys(keys_file, results)
        expected = histogram_keys(
            _joint(
                [d for d in datasets if d.dataset != "orphan"],
                faw,
                binnings,
                settings,
            )
        )
        loaded = _load(keys_file)
        assert loaded == expected
        assert list(loaded) == list(expected)


class TestJobsOrderAndFragments:
    def test_dumps_are_independent_of_completion_order(
        self, datasets, binnings, fake_create, tmp_path
    ):
        settings = _settings(tmp_path, binnings)
        _run_jobs(datasets, settings, tmp_path / "a")
        _run_jobs(datasets, settings, tmp_path / "b", order=lambda js: js[::-1])
        for name in (
            f"graphs/{CAMPAIGN}__{CHANNEL}.json.gz",
            f"specs/{CAMPAIGN}__{CHANNEL}.json.gz",
        ):
            assert _load(tmp_path / "a" / name) == _load(tmp_path / "b" / name)

    def test_chunked_dataset_writes_specs_once(
        self, datasets, binnings, fake_create, tmp_path
    ):
        settings = _settings(tmp_path, binnings)
        jobs, results, _ = _run_jobs(datasets, settings, tmp_path)
        by_dataset = {}
        for j, r in zip(jobs, results, strict=True):
            by_dataset.setdefault(j.dataset_spec.dataset, []).append(
                r.specs_fragment is not None
            )
        assert by_dataset["data"] == [True, False]

    def test_dataset_without_contexts_gives_no_graph_and_no_error(
        self, datasets, binnings, fake_create, tmp_path
    ):
        settings = _settings(tmp_path, binnings)
        jobs = create_jobs(datasets, None, "histogram")
        (orphan,) = [j for j in jobs if j.dataset_spec.dataset == "orphan"]
        result = run_graph_job(orphan, settings)
        assert result.n_graphs == 0
        assert result.n_specs == 0
        assert result.nodes_fragment is None
        assert result.keys_fragments == []
        assert result.profiles == []

    def test_job_creates_only_the_specs_of_its_dataset(
        self, datasets, binnings, fake_create, tmp_path
    ):
        settings = _settings(tmp_path, binnings)
        jobs = create_jobs(datasets, None, "histogram")
        run_graph_job(jobs[0], settings)
        (kwargs,) = fake_create
        assert kwargs["datasets"] == ["data"]
        assert kwargs["campaigns"] == [CAMPAIGN]
        assert kwargs["channels"] == [CHANNEL]
        assert kwargs["inventory_factory_kwargs"] == {"opt": 1}
        assert {b.channel for b in kwargs["binning_specs"]} == {CHANNEL}

    def test_missing_shifts_are_returned_not_logged(
        self, datasets, binnings, fake_create, tmp_path, caplog
    ):
        settings = _settings(tmp_path, binnings)
        jobs = create_jobs(datasets, None, "histogram")
        with caplog.at_level("INFO"):
            result = run_graph_job(jobs[0], settings)
        assert result.missing_shifts == {(CAMPAIGN, CHANNEL, "missing")}
        assert "missing" not in caplog.text

    def test_shift_columns_are_passed_for_the_dataset_only(
        self, datasets, binnings, fake_create, tmp_path
    ):
        settings = _settings(tmp_path, binnings)
        shifts = {(CAMPAIGN, CHANNEL, "mc"): {"s": frozenset({"x"})}}
        jobs = create_jobs(datasets, shifts, "histogram")
        for j in jobs:
            run_graph_job(j, settings)
        passed = {
            kwargs["datasets"][0]: kwargs["shift_columns"]
            for kwargs in fake_create
        }
        assert passed["mc"] == shifts
        assert passed["data"] == {(CAMPAIGN, CHANNEL, "data"): {}}

    def test_failing_job_raises(
        self, datasets, binnings, monkeypatch, tmp_path
    ):
        def create(**kwargs):
            raise RuntimeError("no specs")

        monkeypatch.setattr(job, "create_filters_and_weights_specs", create)
        jobs = create_jobs(datasets, None, "histogram")
        with pytest.raises(RuntimeError, match="no specs"):
            run_graph_job(jobs[0], _settings(tmp_path, binnings))

    def test_invalid_mode_raises(
        self, datasets, binnings, fake_create, tmp_path
    ):
        jobs = create_jobs(datasets, None, "histogram")
        settings = _settings(tmp_path, binnings, mode="bogus")
        with pytest.raises(ValueError, match="Invalid graph processing mode"):
            run_graph_job(_job_of(jobs, "mc"), settings)

    def test_job_without_settings_in_worker_raises(self, datasets, monkeypatch):
        monkeypatch.setattr(job, "_worker_settings", None)
        with pytest.raises(RuntimeError, match="no graph settings"):
            run_graph_job(create_jobs(datasets, None, "histogram")[0])

    def test_worker_settings_are_used_without_explicit_settings(
        self, datasets, binnings, fake_create, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(job, "_worker_settings", None)
        init_job_worker(_settings(tmp_path, binnings))
        result = run_graph_job(
            _job_of(create_jobs(datasets, None, "histogram"), "mc")
        )
        assert result.n_graphs == 1


class TestExecutionOfJobs:
    def test_graphs_are_pruned_and_executed_with_build_time(
        self, datasets, binnings, fake_create, tmp_path, monkeypatch
    ):
        executed = []

        def fake_execute(graph):
            executed.append(graph)
            return {
                "times_s": {"total": 1.0},
                "n_nodes": graph.number_of_nodes(),
            }

        monkeypatch.setattr(job, "_execute_graph", fake_execute)
        settings = _settings(tmp_path, binnings, execute=True)
        jobs = create_jobs(datasets, None, "histogram")
        result = run_graph_job(_job_of(jobs, "mc"), settings)
        assert len(executed) == 1
        (profile,) = result.profiles
        assert profile["times_s"]["total"] == 1.0
        assert profile["times_s"]["build"] == round(result.build_s, 3)
        assert result.build_s > 0

    def test_graph_with_existing_outputs_is_not_executed(
        self, datasets, all_faw, binnings, fake_create, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            job, "_execute_graph", lambda g: pytest.fail("executed")
        )
        settings = _settings(tmp_path, binnings, execute=True)
        jobs = create_jobs(datasets, None, "histogram")

        # Create the output file of the graph of the dataset `mc`
        (graph,) = _joint(
            [datasets[1]],
            [s for s in all_faw if s.dataset == "mc"],
            binnings,
            settings,
        )
        for _, attributes in graph.nodes(data=True):
            for output in attributes["node"].outputs.values():
                Path(output.path).parent.mkdir(parents=True, exist_ok=True)
                Path(output.path).write_text("x")

        result = run_graph_job(_job_of(jobs, "mc"), settings)
        assert result.profiles == []
        assert result.n_graphs == 1

        # The keys are listed although the output exists
        assert len(result.keys_fragments) == 1

    def test_execute_false_builds_without_executing(
        self, datasets, binnings, fake_create, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            job, "_execute_graph", lambda g: pytest.fail("executed")
        )
        settings = _settings(tmp_path, binnings, execute=False)
        result = run_graph_job(
            _job_of(create_jobs(datasets, None, "histogram"), "mc"), settings
        )
        assert result.n_graphs == 1
        assert result.profiles == []


class TestCreateJobs:
    def test_duplicate_datasets_give_one_job(self):
        dataset = _dataset("mc", 2)
        jobs = create_jobs([dataset, dataset, replace(dataset)], None, "x")
        assert len(jobs) == 1

    def test_jobs_are_indexed_in_order_of_first_occurrence(self):
        specs = [_dataset("a", 1), _dataset("b", 1), _dataset("a", 1)]
        jobs = create_jobs(specs, None, "histogram")
        assert [(j.index, j.dataset_spec.dataset) for j in jobs] == [
            (0, "a"),
            (1, "b"),
        ]

    def test_histogram_mode_gives_one_job_per_chunk(self):
        jobs = create_jobs(
            [_dataset("a", 5, files_per_chunk=2)], None, "histogram"
        )
        assert [j.dataset_spec.chunk for j in jobs] == [(0, 3), (1, 3), (2, 3)]
        assert [j.write_specs for j in jobs] == [True, False, False]
        assert [len(j.dataset_spec.files["main"]) for j in jobs] == [2, 2, 1]

    @pytest.mark.parametrize("mode", ["snapshot", "binning"])
    def test_other_modes_do_not_split(self, mode):
        jobs = create_jobs([_dataset("a", 5, files_per_chunk=2)], None, mode)
        assert len(jobs) == 1
        assert jobs[0].dataset_spec.chunk is None

    def test_cost_is_main_files_times_one_plus_shifts(self):
        shifts = {
            (CAMPAIGN, CHANNEL, "a"): {"s1": frozenset(), "s2": frozenset()}
        }
        jobs = create_jobs(
            [_dataset("a", 4), _dataset("b", 4)], shifts, "histogram"
        )
        assert [j.cost for j in jobs] == [12, 4]

    def test_cost_without_shift_columns_is_the_number_of_files(self):
        (j,) = create_jobs([_dataset("a", 4)], None, "histogram")
        assert j.cost == 4
        assert j.shift_columns is None

    def test_label_names_dataset_and_chunk(self):
        jobs = create_jobs(
            [_dataset("a", 3, files_per_chunk=2)], None, "histogram"
        )
        assert jobs[1].label == (
            "campaign='c', channel='ch', dataset='a', chunk 2/2"
        )

    def test_jobs_and_settings_are_picklable(self, binnings, tmp_path):
        import pickle

        jobs = create_jobs([_dataset("a", 3, files_per_chunk=2)], None, "x")
        copies = pickle.loads(pickle.dumps(jobs))
        assert [asdict(j.dataset_spec) for j in copies] == [
            asdict(j.dataset_spec) for j in jobs
        ]
        assert [j.cost for j in copies] == [j.cost for j in jobs]
        settings = _settings(tmp_path, binnings)
        copy = pickle.loads(pickle.dumps(settings))
        assert copy.fragment_dir == settings.fragment_dir
        assert [b.digest for b in copy.binning_specs] == [
            b.digest for b in settings.binning_specs
        ]


class TestExecuteJobs:
    @pytest.fixture
    def execute(self, monkeypatch):
        calls = []

        def fake(jobs, run_job, **kwargs):
            calls.append((jobs, run_job, kwargs))
            return ["result"]

        monkeypatch.setattr(job, "execute", fake)
        return calls

    def test_single_worker_runs_in_process_with_settings(
        self, execute, binnings, tmp_path
    ):
        settings = _settings(tmp_path, binnings)
        assert execute_jobs(["j"], settings, num_threads=3) == ["result"]
        jobs, run_job, kwargs = execute[0]
        assert jobs == ["j"]
        assert run_job.func is run_graph_job
        assert run_job.keywords == {"settings": settings}
        assert kwargs["num_threads"] == 3
        assert "initializer" not in kwargs

    def test_several_workers_ship_settings_once_per_worker(
        self, execute, binnings, tmp_path
    ):
        settings = _settings(tmp_path, binnings)
        execute_jobs(["j"], settings, num_workers=4)
        _, run_job, kwargs = execute[0]
        assert run_job is run_graph_job
        assert kwargs["initializer"] is init_job_worker
        assert kwargs["initargs"] == (settings,)
        assert kwargs["num_workers"] == 4


class TestFindUnshiftedVariables:
    @pytest.fixture
    def storage_and_specs(self):
        specs = [
            _faw("mc", "mc_proc", "nominal"),
            _faw(
                "mc",
                "mc_proc",
                "scaleUp",
                column_map=(("x", "x_up"),),
            ),
            _faw(
                "mc",
                "mc_proc",
                "scaleDown",
                column_map=(("x", "x_down"),),
            ),
        ]
        binnings = [_binning("x"), _binning("y")]
        storage = SpecsStorage([_dataset("mc", 1)], specs, binnings)
        return storage, specs

    def test_variable_without_shifted_column_is_reported_once(
        self, storage_and_specs
    ):
        storage, specs = storage_and_specs
        assert find_unshifted_variables(specs, storage, None) == {
            ("y", "scale")
        }

    def test_variable_restriction_is_applied(self, storage_and_specs):
        storage, specs = storage_and_specs
        assert find_unshifted_variables(specs, storage, ["x"]) == set()


def test_result_defaults_are_independent():
    a, b = JobResult(index=0), JobResult(index=1)
    a.profiles.append({})
    assert b.profiles == []


def test_graph_job_is_frozen():
    (j,) = create_jobs([_dataset("a", 1)], None, "histogram")
    assert isinstance(j, GraphJob)
    with pytest.raises(AttributeError):
        j.cost = 1  # pyright: ignore[reportAttributeAccessIssue]
