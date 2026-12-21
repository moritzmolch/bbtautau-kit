import contextlib
import time
from concurrent.futures import Future
from dataclasses import dataclass
from unittest.mock import MagicMock

import pytest
from networkx import DiGraph

from xyh.core.graph import builder, executor
from xyh.core.graph.artifacts import Artifacts
from xyh.core.graph.node import Node, Output
from xyh.core.specs.specs import Binning, Histogram, Spec


@pytest.fixture
def make_node(make_dataset, make_filter):
    """Factory for filter/input nodes with optional file outputs."""

    def _make(name, parents=(), out_path=None, exists=False):
        outputs = {}
        if out_path is not None:
            outputs = {"out": Output(path=str(out_path))}
            if exists:
                out_path.write_text("x")
        if not parents:
            return Node(
                operation="input_files",
                data=make_dataset(dataset=name),
                outputs=outputs,
            )
        return Node(
            operation="filter",
            data=make_filter(name=name),
            parents=tuple(parents),
            outputs=outputs,
        )

    return _make


class TestPruneGraph:
    def test_prune_graph_all_outputs_exist_returns_empty_graph(
        self, make_node, tmp_path
    ):
        root = make_node("root")
        leaf = make_node(
            "leaf", (root,), out_path=tmp_path / "leaf.root", exists=True
        )
        graph = builder.build_graph_from_leaf_nodes([leaf])
        assert len(executor._prune_graph(graph)) == 0

    def test_prune_graph_no_outputs_exist_keeps_all_nodes(
        self, make_node, tmp_path
    ):
        root = make_node("root")
        mid = make_node("mid", (root,))
        leaf = make_node("leaf", (mid,), out_path=tmp_path / "leaf.root")
        graph = builder.build_graph_from_leaf_nodes([leaf])
        pruned = executor._prune_graph(graph)
        assert set(pruned.nodes) == set(graph.nodes)
        assert set(pruned.edges) == set(graph.edges)

    def test_prune_graph_two_sinks_one_done_keeps_missing_branch_and_prefix(
        self, make_node, tmp_path
    ):
        root = make_node("root")
        shared = make_node("shared", (root,))
        done = make_node(
            "done", (shared,), out_path=tmp_path / "done.root", exists=True
        )
        todo_mid = make_node("todo_mid", (shared,))
        todo = make_node("todo", (todo_mid,), out_path=tmp_path / "todo.root")
        graph = builder.build_graph_from_leaf_nodes([done, todo])
        pruned = executor._prune_graph(graph)
        assert set(pruned.nodes) == {
            root.hash,
            shared.hash,
            todo_mid.hash,
            todo.hash,
        }
        assert done.hash not in pruned

    def test_prune_graph_leaf_without_outputs_is_kept(self, make_node):
        root = make_node("root")
        leaf = make_node("leaf", (root,))
        graph = builder.build_graph_from_leaf_nodes([leaf])
        assert set(executor._prune_graph(graph).nodes) == {
            root.hash,
            leaf.hash,
        }

    def test_prune_graph_intermediate_with_existing_output_kept_if_needed(
        self, make_node, tmp_path
    ):
        root = make_node("root")
        mid = make_node(
            "mid", (root,), out_path=tmp_path / "mid.root", exists=True
        )
        leaf = make_node("leaf", (mid,), out_path=tmp_path / "leaf.root")
        graph = builder.build_graph_from_leaf_nodes([leaf])
        assert set(executor._prune_graph(graph).nodes) == {
            root.hash,
            mid.hash,
            leaf.hash,
        }

    def test_prune_graph_all_nodes_required_returns_same_graph(self, make_node):
        root = make_node("root")
        graph = builder.build_graph_from_leaf_nodes([root])
        pruned = executor._prune_graph(graph)
        assert pruned is graph
        assert pruned.nodes[root.hash]["node"] is root

    def test_prune_graph_partial_pruning_returns_copy_with_node_data(
        self, make_node, tmp_path
    ):
        root = make_node("root")
        done = make_node(
            "done", (root,), out_path=tmp_path / "d.root", exists=True
        )
        todo = make_node("todo", (root,), out_path=tmp_path / "t.root")
        graph = builder.build_graph_from_leaf_nodes([done, todo])
        pruned = executor._prune_graph(graph)
        assert pruned is not graph
        assert pruned.nodes[todo.hash]["node"] is todo
        assert done.hash in graph


class TestExecuteGraph:
    @pytest.fixture
    def calls(self, monkeypatch):
        """Install a recording fake operation resolver."""
        calls = []

        def fake_get_operation_fn(node):
            def op(n, input_artifacts):
                calls.append((n, dict(input_artifacts)))
                return Artifacts(
                    name=n.data.dataset
                    if n.operation == "input_files"
                    else n.data.name
                )

            return op

        monkeypatch.setattr(executor, "get_operation_fn", fake_get_operation_fn)
        return calls

    def test_execute_graph_runs_in_topological_order(self, calls, make_node):
        root = make_node("root")
        mid = make_node("mid", (root,))
        leaf = make_node("leaf", (mid,))
        graph = builder.build_graph_from_leaf_nodes([leaf])
        executor._execute_graph(graph)
        assert [c[0] for c in calls] == [root, mid, leaf]

    def test_execute_graph_passes_exactly_parent_artifacts(
        self, calls, make_node
    ):
        a = make_node("a")
        b = make_node("b")
        join = make_node("join", (a, b))
        unrelated = make_node("unrelated", (a,))
        graph = builder.build_graph_from_leaf_nodes([join, unrelated])
        executor._execute_graph(graph)
        inputs = {c[0].hash: c[1] for c in calls}
        assert inputs[a.hash] == {}
        assert set(inputs[join.hash]) == {a.hash, b.hash}
        assert inputs[join.hash][a.hash].name == "a"
        assert inputs[join.hash][b.hash].name == "b"
        assert set(inputs[unrelated.hash]) == {a.hash}

    def test_execute_graph_returns_profiling_dict_with_node_count(
        self, calls, make_node
    ):
        root = make_node("root")
        l1 = make_node("l1", (root,))
        l2 = make_node("l2", (root,))
        graph = builder.build_graph_from_leaf_nodes([l1, l2])
        result = executor._execute_graph(graph)
        assert isinstance(result, dict)
        assert result["n_nodes"] == 3
        assert set(result["times_s"]) == {"declare", "run", "write", "total"}
        assert result["memory"]["rss_mb_end"] > 0
        assert result["events_processed"] == 0
        assert result["leaf_nodes"] == []

    def test_execute_graph_result_is_picklable_without_artifacts(
        self, calls, make_node
    ):
        import pickle

        graph = builder.build_graph_from_leaf_nodes([make_node("root")])
        result = executor._execute_graph(graph)
        assert pickle.loads(pickle.dumps(result)) == result

    def test_execute_graph_reports_leaf_nodes_of_output_operations(
        self, make_node, monkeypatch
    ):
        monkeypatch.setattr(
            executor,
            "get_operation_fn",
            lambda node: lambda n, input_artifacts: Artifacts(),
        )
        root = make_node("root")
        hist = Node(
            operation="histogram",
            data=Histogram(
                binning=Binning(
                    campaign="c",
                    channel="ch",
                    category="cat",
                    variable="pt",
                    bin_edges=[0, 1],
                ),
                dataset="ds",
                process="p",
                variation="nominal",
            ),
            parents=(root,),
        )
        graph = builder.build_graph_from_leaf_nodes([hist])
        result = executor._execute_graph(graph)
        assert result["n_leaf_nodes"] == 1
        assert result["leaf_nodes"] == [
            {
                "campaign": "c",
                "channel": "ch",
                "category": "cat",
                "dataset": "ds",
                "process": "p",
                "variation": "nominal",
            }
        ]

    def test_execute_graph_write_operation_time_is_reported_as_run(
        self, make_node, monkeypatch
    ):
        root = make_node("root")
        writer = Node(
            operation="write_histograms",
            data=Spec(),
            parents=(root,),
        )
        graph = builder.build_graph_from_leaf_nodes([writer])

        def fake_get_operation_fn(node):
            def op(n, input_artifacts):
                if n.operation == "write_histograms":
                    time.sleep(0.02)
                return Artifacts()

            return op

        monkeypatch.setattr(executor, "get_operation_fn", fake_get_operation_fn)
        times = executor._execute_graph(graph)["times_s"]
        assert times["run"] >= 0.02
        assert times["total"] >= times["run"]

    def test_execute_graph_empty_graph_returns_profile_with_zero_nodes(
        self, calls
    ):
        result = executor._execute_graph(DiGraph())
        assert result["n_nodes"] == 0
        assert calls == []

    def test_execute_graph_does_not_toggle_implicit_mt(
        self, calls, make_node, monkeypatch
    ):
        root_mock = MagicMock()
        monkeypatch.setattr(executor, "ROOT", root_mock)
        graph = builder.build_graph_from_leaf_nodes([make_node("root")])
        executor._execute_graph(graph)
        root_mock.EnableImplicitMT.assert_not_called()
        root_mock.DisableImplicitMT.assert_not_called()


class TestInitWorkerMt:
    def test_init_worker_mt_single_thread_does_nothing(self, monkeypatch):
        root_mock = MagicMock()
        monkeypatch.setattr(executor, "ROOT", root_mock)
        executor._init_worker_mt(1)
        root_mock.EnableImplicitMT.assert_not_called()

    def test_init_worker_mt_multiple_threads_enables_implicit_mt(
        self, monkeypatch
    ):
        root_mock = MagicMock()
        monkeypatch.setattr(executor, "ROOT", root_mock)
        executor._init_worker_mt(4)
        root_mock.EnableImplicitMT.assert_called_once_with(4)


@dataclass(frozen=True)
class FakeJob:
    name: str
    cost: int = 1

    @property
    def label(self) -> str:
        return f"job {self.name}"


class TestExecute:
    def test_execute_no_jobs_returns_empty_list(self):
        assert executor.execute([], lambda job: job) == []

    def test_execute_sequential_runs_most_expensive_job_first(self):
        jobs = [FakeJob("small", 1), FakeJob("big", 5), FakeJob("mid", 3)]
        order = []

        def run(job):
            order.append(job.name)

        executor.execute(jobs, run)
        assert order == ["big", "mid", "small"]

    def test_execute_equal_costs_keep_the_given_order(self):
        jobs = [FakeJob(n) for n in "abc"]
        results = executor.execute(jobs, lambda job: job.name)
        assert results == ["a", "b", "c"]

    def test_execute_calls_on_result_with_job_and_result(self):
        seen = []
        executor.execute(
            [FakeJob("a")],
            lambda job: job.name.upper(),
            on_result=lambda job, result: seen.append((job.name, result)),
        )
        assert seen == [("a", "A")]

    def test_execute_failing_job_raises_in_this_process(self):
        def run(job):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            executor.execute([FakeJob("a")], run)

    def test_execute_logs_progress_per_job(self, caplog):
        with caplog.at_level("INFO", logger=executor.__name__):
            executor.execute([FakeJob("a"), FakeJob("b")], lambda job: None)
        assert "Completed job 1/2: job a" in caplog.text
        assert "Completed job 2/2: job b" in caplog.text

    def test_execute_sequential_enables_and_disables_mt_once(self, monkeypatch):
        root_mock = MagicMock()
        monkeypatch.setattr(executor, "ROOT", root_mock)
        executor.execute(
            [FakeJob("a"), FakeJob("b")], lambda job: None, num_threads=3
        )
        root_mock.EnableImplicitMT.assert_called_once_with(3)
        root_mock.DisableImplicitMT.assert_called_once_with()

    def test_execute_sequential_disables_mt_after_failure(self, monkeypatch):
        root_mock = MagicMock()
        monkeypatch.setattr(executor, "ROOT", root_mock)

        def run(job):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            executor.execute([FakeJob("a")], run, num_threads=2)
        root_mock.DisableImplicitMT.assert_called_once_with()


class TestExecuteParallel:
    @pytest.fixture
    def pool(self, monkeypatch):
        """Replace the process pool by an in-process fake pool."""
        pool = MagicMock()
        pool_kwargs = {}

        def submit(fn, *args, **kwargs):
            future = Future()
            try:
                future.set_result(fn(*args, **kwargs))
            except Exception as error:
                future.set_exception(error)
            return future

        pool.submit.side_effect = submit

        @contextlib.contextmanager
        def fake_process_pool(**kwargs):
            pool_kwargs.update(kwargs)
            yield pool

        monkeypatch.setattr(executor, "_process_pool", fake_process_pool)
        pool.pool_kwargs = pool_kwargs
        return pool

    def test_execute_parallel_creates_spawn_pool_with_num_workers(self, pool):
        import multiprocessing

        executor.execute([FakeJob("a")], lambda job: None, num_workers=3)
        assert pool.pool_kwargs["max_workers"] == 3
        assert (
            pool.pool_kwargs["mp_context"].get_start_method()
            == multiprocessing.get_context("spawn").get_start_method()
        )

    def test_execute_parallel_passes_initializers_to_the_workers(self, pool):
        init = MagicMock()
        executor.execute(
            [FakeJob("a")],
            lambda job: None,
            num_workers=2,
            num_threads=5,
            initializer=init,
            initargs=("settings",),
        )
        assert pool.pool_kwargs["initializer"] is executor._init_worker
        assert pool.pool_kwargs["initargs"] == (5, init, ("settings",))

    def test_execute_parallel_submits_jobs_most_expensive_first(self, pool):
        jobs = [FakeJob("small", 1), FakeJob("big", 5), FakeJob("mid", 3)]
        executor.execute(jobs, lambda job: None, num_workers=2)
        submitted = [c.args[1].name for c in pool.submit.call_args_list]
        assert submitted == ["big", "mid", "small"]

    def test_execute_parallel_returns_results_of_all_jobs(self, pool):
        results = executor.execute(
            [FakeJob("a"), FakeJob("b")],
            lambda job: job.name,
            num_workers=2,
        )
        assert sorted(results) == ["a", "b"]

    def test_execute_parallel_failing_job_raises(self, pool):
        def run(job):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            executor.execute([FakeJob("a")], run, num_workers=2)

    def test_execute_parallel_calls_on_result_for_each_job(self, pool):
        seen = []
        executor.execute(
            [FakeJob("a"), FakeJob("b")],
            lambda job: job.name,
            num_workers=2,
            on_result=lambda job, result: seen.append(result),
        )
        assert sorted(seen) == ["a", "b"]


class TestInitWorker:
    def test_init_worker_enables_mt_and_calls_initializer(self, monkeypatch):
        root_mock = MagicMock()
        monkeypatch.setattr(executor, "ROOT", root_mock)
        init = MagicMock()
        executor._init_worker(4, init, ("a", 1))
        root_mock.EnableImplicitMT.assert_called_once_with(4)
        init.assert_called_once_with("a", 1)

    def test_init_worker_without_initializer(self, monkeypatch):
        monkeypatch.setattr(executor, "ROOT", MagicMock())
        executor._init_worker(1, None, ())
