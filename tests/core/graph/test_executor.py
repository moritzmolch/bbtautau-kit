import contextlib
import time
from concurrent.futures import Future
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


class TestGraphCost:
    def test_graph_cost_is_files_times_leaves(
        self, make_node, make_dataset, make_histogram
    ):
        root = Node(
            operation="input_files",
            data=make_dataset(files={"main": ["a", "b", "c"]}),
        )
        leaves = [
            Node(
                operation="histogram",
                data=make_histogram(variable=v),
                parents=(root,),
            )
            for v in ("x", "y")
        ]
        graph = builder.build_graph_from_leaf_nodes(leaves)
        assert executor._graph_cost(graph) == 6

    def test_graph_cost_without_leaves_counts_one_leaf(self, make_node):
        graph = builder.build_graph_from_leaf_nodes([make_node("root")])
        assert executor._graph_cost(graph) == 1


class TestExecute:
    @pytest.fixture
    def calls(self, monkeypatch):
        calls = []

        def fake_get_operation_fn(node):
            def op(n, input_artifacts):
                calls.append(n)
                return Artifacts(hash=n.hash)

            return op

        monkeypatch.setattr(executor, "get_operation_fn", fake_get_operation_fn)
        return calls

    def test_execute_all_outputs_present_runs_no_operation(
        self, calls, make_node, tmp_path
    ):
        root = make_node("root")
        leaf = make_node(
            "leaf", (root,), out_path=tmp_path / "leaf.root", exists=True
        )
        graph = builder.build_graph_from_leaf_nodes([leaf])
        assert executor.execute([graph]) == []
        assert calls == []

    def test_execute_runs_only_required_nodes(self, calls, make_node, tmp_path):
        root = make_node("root")
        done = make_node(
            "done", (root,), out_path=tmp_path / "d.root", exists=True
        )
        todo = make_node("todo", (root,), out_path=tmp_path / "t.root")
        graph = builder.build_graph_from_leaf_nodes([done, todo])
        result = executor.execute([graph])
        assert calls == [root, todo]
        assert [p["n_nodes"] for p in result] == [2]

    def test_execute_returns_one_profile_per_graph(self, calls, make_node):
        g1 = builder.build_graph_from_leaf_nodes(
            [make_node("l1", (make_node("r1"),))]
        )
        g2 = builder.build_graph_from_leaf_nodes(
            [make_node("l2", (make_node("r2"),))]
        )
        result = executor.execute([g1, g2])
        assert len(result) == 2
        assert all(isinstance(p, dict) for p in result)

    def test_execute_no_graphs_returns_empty_list(self, calls):
        assert executor.execute([]) == []

    def test_execute_empty_graph_returns_empty_list(self, calls):
        assert executor.execute([DiGraph()]) == []
        assert calls == []


class TestExecuteParallel:
    @pytest.fixture
    def calls(self, monkeypatch):
        calls = []

        def fake_get_operation_fn(node):
            def op(n, input_artifacts):
                calls.append(n)
                return Artifacts(hash=n.hash)

            return op

        monkeypatch.setattr(executor, "get_operation_fn", fake_get_operation_fn)
        return calls

    @pytest.fixture
    def pool(self, monkeypatch):
        """Replace the process pool by an in-process fake pool."""
        pool = MagicMock()
        pool_kwargs = {}

        def submit(fn, *args, **kwargs):
            future = Future()
            future.set_result(fn(*args, **kwargs))
            return future

        pool.submit.side_effect = submit

        @contextlib.contextmanager
        def fake_process_pool(**kwargs):
            pool_kwargs.update(kwargs)
            yield pool

        monkeypatch.setattr(executor, "_process_pool", fake_process_pool)
        pool.pool_kwargs = pool_kwargs
        return pool

    @pytest.fixture
    def two_graphs(self, make_node):
        l1 = make_node("l1", (make_node("r1"),))
        l2 = make_node("l2", (make_node("r2"),))
        graphs = [
            builder.build_graph_from_leaf_nodes([l1]),
            builder.build_graph_from_leaf_nodes([l2]),
        ]
        return graphs, [l1, l2]

    def test_execute_parallel_creates_spawn_pool_with_num_workers(
        self, calls, pool, two_graphs
    ):
        import multiprocessing

        executor.execute(two_graphs[0], num_workers=3)
        assert pool.pool_kwargs["max_workers"] == 3
        assert (
            pool.pool_kwargs["mp_context"].get_start_method()
            == multiprocessing.get_context("spawn").get_start_method()
        )

    def test_execute_parallel_submits_each_graph_with_num_threads(
        self, calls, pool, two_graphs
    ):
        executor.execute(two_graphs[0], num_workers=2, num_threads=5)
        assert pool.submit.call_count == 2
        for call in pool.submit.call_args_list:
            assert call.args[0] is executor._execute_graph
            assert call.kwargs == {}
        assert pool.pool_kwargs["initializer"] is executor._init_worker_mt
        assert pool.pool_kwargs["initargs"] == (5,)
        submitted = [c.args[1] for c in pool.submit.call_args_list]
        leaf_sets = [
            {h for h in g.nodes if g.out_degree(h) == 0} for g in submitted
        ]
        assert sorted(map(sorted, leaf_sets)) == sorted(
            [n.hash] for n in two_graphs[1]
        )

    def test_execute_parallel_returns_profiles_of_all_graphs(
        self, calls, pool, two_graphs
    ):
        result = executor.execute(two_graphs[0], num_workers=2)
        assert [p["n_nodes"] for p in result] == [2, 2]

    def test_execute_parallel_skips_graphs_without_nodes(
        self, calls, pool, two_graphs
    ):
        graphs = [DiGraph(), two_graphs[0][0], DiGraph()]
        result = executor.execute(graphs, num_workers=2)
        assert pool.submit.call_count == 1
        assert len(result) == 1

    def test_execute_parallel_all_outputs_present_runs_no_operation(
        self, calls, pool, make_node, tmp_path
    ):
        leaf = make_node(
            "leaf",
            (make_node("root"),),
            out_path=tmp_path / "leaf.root",
            exists=True,
        )
        graph = builder.build_graph_from_leaf_nodes([leaf])
        pool.submit.side_effect = None
        pool.submit.return_value = Future()
        pool.submit.return_value.set_result([])
        assert executor.execute([graph], num_workers=2) == []
        assert calls == []


class TestSubgraphLabel:
    @staticmethod
    def _graph(*nodes):
        return builder.build_graph_from_leaf_nodes(list(nodes))

    def test_subgraph_label_uses_campaign_channel_dataset(self, make_node):
        graph = self._graph(make_node("ds"))
        assert (
            executor._subgraph_label(graph)
            == "campaign='c', channel='ch', dataset='ds'"
        )

    def test_subgraph_label_joins_sorted_unique_input_nodes(self, make_node):
        a, b = make_node("b"), make_node("a")
        graph = self._graph(make_node("x", parents=(a, b)), a, b)
        assert executor._subgraph_label(graph) == (
            "campaign='c', channel='ch', dataset='a'; "
            "campaign='c', channel='ch', dataset='b'"
        )

    def test_subgraph_label_without_input_files_has_fallback(self, make_filter):
        graph = self._graph(Node(operation="filter", data=make_filter()))
        assert executor._subgraph_label(graph) == (
            "subgraph without input files"
        )


class TestExecuteScheduling:
    @pytest.fixture
    def graphs(self, make_dataset):
        def graph(name, n_files):
            node = Node(
                operation="input_files",
                data=make_dataset(
                    dataset=name, files={"main": ["f"] * n_files}
                ),
            )
            return builder.build_graph_from_leaf_nodes([node])

        return [graph("small", 1), graph("big", 5), graph("mid", 3)]

    def test_execute_sequential_runs_largest_graph_first(
        self, graphs, monkeypatch
    ):
        order = []

        def fake_get_operation_fn(node):
            def op(n, input_artifacts):
                order.append(n.data.dataset)
                return Artifacts()

            return op

        monkeypatch.setattr(executor, "get_operation_fn", fake_get_operation_fn)
        executor.execute(graphs)
        assert order == ["big", "mid", "small"]

    def test_execute_sequential_enables_and_disables_mt_once(
        self, graphs, monkeypatch
    ):
        root_mock = MagicMock()
        monkeypatch.setattr(executor, "ROOT", root_mock)
        monkeypatch.setattr(
            executor, "get_operation_fn", lambda n: lambda n, a: Artifacts()
        )
        executor.execute(graphs, num_threads=3)
        root_mock.EnableImplicitMT.assert_called_once_with(3)
        root_mock.DisableImplicitMT.assert_called_once_with()
