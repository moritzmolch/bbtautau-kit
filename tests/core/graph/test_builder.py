import logging
import os
from dataclasses import replace
from unittest.mock import create_autospec

import networkx as nx
import pytest

from xyh.core.graph import builder
from xyh.core.graph.node import Node
from xyh.core.graph.serialization import histogram_keys
from xyh.core.specs.dataset import apply_default_files_per_chunk
from xyh.core.specs.specs import Context, Defines, Filter, HistogramsOutput
from xyh.core.specs.storage import SpecsStorage


@pytest.fixture
def context():
    return Context(
        campaign="c",
        channel="ch",
        category="cat",
        dataset="ds",
        process="p",
        variation="nominal",
    )


@pytest.fixture
def storage(make_dataset, make_filter, make_weight, make_histogram):
    s = create_autospec(SpecsStorage, instance=True)
    s.get_dataset_spec.return_value = make_dataset()
    s.get_filters_specs.return_value = [
        make_filter(name="f1"),
        make_filter(name="f2"),
    ]
    s.get_weights_specs.return_value = [
        make_weight(name="w1"),
        make_weight(name="w2"),
    ]
    s.get_histogram_spec.side_effect = lambda ctx, var: make_histogram(
        variable=var, dataset=ctx.dataset, process=ctx.process
    )
    s.get_variables.return_value = ["pt", "eta"]
    return s


def _chain(node):
    out = []
    while node is not None:
        out.append(node)
        node = node.parents[0] if node.parents else None
    return out[::-1]


def _chains(contexts, storage, registry=None, with_weights=True):
    if registry is None:
        registry = builder._NodeRegistry()
    return builder._build_dataset_chains(
        contexts, storage, registry, with_weights
    )


def _hist_leaves(context, storage, variables, registry=None):
    if registry is None:
        registry = builder._NodeRegistry()
    (chain,) = _chains([context], storage, registry)
    return builder._build_context_nodes_for_histograms(
        chain, storage, variables, registry
    )


def _other_context(context, **kwargs):
    values = {
        "campaign": context.campaign,
        "channel": context.channel,
        "category": context.category,
        "dataset": context.dataset,
        "process": context.process,
        "variation": context.variation,
    }
    values.update(kwargs)
    return Context(**values)


class TestDatasetChains:
    def test_chain_order_is_input_define_filters(self, context, storage):
        (chain,) = _chains([context], storage)
        ops = [n.operation for n in _chain(chain.node)]
        assert ops == ["input_files", "define", "filter", "filter"]

    def test_chain_preserves_spec_order_and_single_parents(
        self, context, storage
    ):
        (chain,) = _chains([context], storage)
        nodes = _chain(chain.node)
        assert all(len(n.parents) <= 1 for n in nodes)
        assert [n.data.name for n in nodes[2:]] == ["f1", "f2"]

    def test_deferred_filters_are_placed_last_in_original_order(
        self, context, storage, make_filter
    ):
        storage.get_filters_specs.return_value = [
            Filter(name="d1", expression="a", deferred=True),
            make_filter(name="f1"),
            Filter(name="d2", expression="b", deferred=True),
            make_filter(name="f3"),
        ]
        (chain,) = _chains([context], storage)
        names = [n.data.name for n in _chain(chain.node)[2:]]
        assert names == ["f1", "f3", "d1", "d2"]

    def test_define_node_holds_union_of_weights_with_unique_names(
        self, context, storage, make_weight
    ):
        storage.get_weights_specs.return_value = [
            make_weight(name="w1", expression="a"),
            make_weight(name="w2", expression="b"),
        ]
        (chain,) = _chains([context], storage)
        define = _chain(chain.node)[1]
        assert isinstance(define.data, Defines)
        names = [n for n, _ in define.data.columns]
        assert len(names) == 3
        assert all(
            n.startswith(("__weight_w1__", "__weight_w2__", "__total_weight__"))
            for n in names
        )
        expressions = dict(define.data.columns)
        w1, w2 = (c for _, c in chain.weights.weight_columns)
        assert expressions[w1] == "a"
        assert expressions[w2] == "b"
        assert expressions[chain.weights.total_weight_column] == f"{w1} * {w2}"

    def test_weight_column_names_contain_hash_of_expression(self, make_weight):
        a = builder._weight_column_name(make_weight(name="w", expression="a"))
        b = builder._weight_column_name(make_weight(name="w", expression="b"))
        assert a != b
        assert a.startswith("__weight_w__")
        assert len(a.rsplit("__", 1)[1]) == 10

    def test_same_weight_name_with_different_expressions_do_not_collide(
        self, context, storage, make_weight
    ):
        other = _other_context(context, category="cat2")
        storage.get_weights_specs.side_effect = lambda c: [
            make_weight(
                name="w", expression="a" if c.category == "cat" else "b"
            )
        ]
        chains = _chains([context, other], storage)
        define = _chain(chains[0].node)[1]
        assert define in _chain(chains[1].node)
        assert len(define.data.columns) == 4
        assert (
            chains[0].weights.weight_columns != chains[1].weights.weight_columns
        )

    def test_identical_weights_across_contexts_are_defined_once(
        self, context, storage
    ):
        others = [
            _other_context(context, category="cat2"),
            _other_context(context, variation="up"),
        ]
        chains = _chains([context, *others], storage)
        defines = {_chain(c.node)[1] for c in chains}
        assert len(defines) == 1
        (define,) = defines
        # Two weights plus one total weight, independent of the contexts
        assert len(define.data.columns) == 3
        assert len({c.weights.total_weight_column for c in chains}) == 1

    def test_total_weight_columns_are_deduplicated(
        self, context, storage, make_weight
    ):
        other = _other_context(context, category="cat2")
        storage.get_weights_specs.side_effect = lambda c: [
            make_weight(name="w1", expression="a"),
            *(
                [make_weight(name="w2", expression="b")]
                if c.category == "cat2"
                else []
            ),
        ]
        chains = _chains([context, other], storage)
        define = _chain(chains[0].node)[1]
        totals = [n for n, _ in define.data.columns if "__total_weight__" in n]
        assert len(totals) == 2

    def test_no_weights_define_total_weight_one(self, context, storage):
        storage.get_weights_specs.return_value = []
        (chain,) = _chains([context], storage)
        define = _chain(chain.node)[1]
        assert chain.weights.weight_columns == ()
        assert define.data.columns == (
            (chain.weights.total_weight_column, "1.0"),
        )

    def test_one_input_and_define_node_per_dataset(
        self, context, storage, make_dataset
    ):
        storage.get_dataset_spec.side_effect = lambda c: make_dataset(
            dataset=c.dataset, files={"main": [f"{c.dataset}.root"]}
        )
        contexts = [
            context,
            _other_context(context, category="cat2"),
            _other_context(context, dataset="ds2"),
        ]
        chains = _chains(contexts, storage)
        inputs = {_chain(c.node)[0] for c in chains}
        defines = {_chain(c.node)[1] for c in chains}
        assert len(inputs) == 2
        assert len(defines) == 2

    def test_categories_share_filter_prefix_nodes(
        self, context, storage, make_filter
    ):
        other = _other_context(context, category="cat2")
        storage.get_filters_specs.side_effect = lambda c: [
            make_filter(name="f1"),
            make_filter(name="f2"),
            Filter(name=f"clf_{c.category}", expression="x", deferred=True),
        ]
        a, b = _chains([context, other], storage)
        nodes_a, nodes_b = _chain(a.node), _chain(b.node)
        assert nodes_a[:4] == nodes_b[:4]
        assert nodes_a[3] is nodes_b[3]
        assert nodes_a[4] is not nodes_b[4]

    def test_without_weights_no_define_node_is_created(self, context, storage):
        (chain,) = _chains([context], storage, with_weights=False)
        ops = [n.operation for n in _chain(chain.node)]
        assert ops == ["input_files", "filter", "filter"]
        assert chain.weights is None

    def test_no_filters_chain_ends_at_define_node(self, context, storage):
        storage.get_filters_specs.return_value = []
        (chain,) = _chains([context], storage)
        assert [n.operation for n in _chain(chain.node)] == [
            "input_files",
            "define",
        ]

    def test_chain_is_deterministic(self, context, storage):
        a = _chains([context], storage)[0].node
        b = _chains([context], storage)[0].node
        assert a.hash == b.hash

    def test_chains_are_returned_in_context_order(self, context, storage):
        contexts = [
            _other_context(context, category="c2"),
            context,
        ]
        chains = _chains(contexts, storage)
        assert [c.context for c in chains] == contexts


class TestHistograms:
    def test_one_leaf_per_variable_with_shared_parent(self, context, storage):
        leaves = _hist_leaves(context, storage, ["pt", "eta", "mass"])
        assert [n.operation for n in leaves] == ["histogram"] * 3
        assert [n.data.binning.variable for n in leaves] == [
            "pt",
            "eta",
            "mass",
        ]
        parent = leaves[0].parents[0]
        assert parent.operation == "filter"
        assert all(n.parents == (parent,) for n in leaves)
        assert len({n.hash for n in leaves}) == 3

    def test_histogram_specs_requested_per_variable(self, context, storage):
        _hist_leaves(context, storage, ["pt", "eta"])
        calls = [c.args for c in storage.get_histogram_spec.call_args_list]
        assert calls == [(context, "pt"), (context, "eta")]

    def test_variables_none_uses_variables_of_context(self, context, storage):
        leaves = _hist_leaves(context, storage, None)
        storage.get_variables.assert_called_once_with(context)
        assert [n.data.binning.variable for n in leaves] == ["pt", "eta"]

    def test_explicit_variables_do_not_query_context_variables(
        self, context, storage
    ):
        _hist_leaves(context, storage, ["pt"])
        storage.get_variables.assert_not_called()

    def test_no_variables_returns_empty_list(self, context, storage):
        assert _hist_leaves(context, storage, []) == []

    def test_histogram_node_carries_total_weight_column(self, context, storage):
        (chain,) = _chains([context], storage)
        registry = builder._NodeRegistry()
        (leaf,) = builder._build_context_nodes_for_histograms(
            chain, storage, ["pt"], registry
        )
        assert leaf.data.weight_column == chain.weights.total_weight_column
        assert leaf.data.weight_column.startswith("__total_weight__")

    def test_histogram_without_weights_raises(self, context, storage):
        (chain,) = _chains([context], storage, with_weights=False)
        with pytest.raises(ValueError, match="weights"):
            builder._build_context_nodes_for_histograms(
                chain, storage, ["pt"], builder._NodeRegistry()
            )

    def test_histogram_key_is_independent_of_weight_column(
        self, context, storage
    ):
        from dataclasses import replace

        from xyh.core.graph.serialization import _histogram_key

        (leaf,) = _hist_leaves(context, storage, ["pt"])
        bare = replace(leaf.data, weight_column=None)
        assert _histogram_key(leaf.data) == _histogram_key(bare)
        assert _histogram_key(leaf.data) == "c/ch/cat/p/ds/pt__nominal"


class TestBuildGraphFromLeafNodes:
    def test_empty_leaf_list_gives_empty_graph(self):
        graph = builder.build_graph_from_leaf_nodes([])
        assert graph.number_of_nodes() == 0
        assert graph.number_of_edges() == 0

    def test_single_node_without_parents_gives_one_node_no_edges(
        self, make_dataset
    ):
        node = Node(operation="input_files", data=make_dataset())
        graph = builder.build_graph_from_leaf_nodes([node])
        assert graph.number_of_nodes() == 1
        assert graph.number_of_edges() == 0

    def test_linear_chain_has_edges_from_parent_to_child(
        self, make_dataset, make_filter, make_histogram
    ):
        inp = Node(operation="input_files", data=make_dataset())
        flt = Node(operation="filter", data=make_filter(), parents=(inp,))
        hist = Node(
            operation="histogram", data=make_histogram(), parents=(flt,)
        )
        graph = builder.build_graph_from_leaf_nodes([hist])
        assert graph.number_of_nodes() == 3
        assert graph.number_of_edges() == 2
        assert set(graph.edges) == {
            (inp.hash, flt.hash),
            (flt.hash, hist.hash),
        }

    def test_full_context_with_three_variables_counts(self, context, storage):
        leaves = _hist_leaves(context, storage, ["pt", "eta", "mass"])
        graph = builder.build_graph_from_leaf_nodes(leaves)
        assert graph.number_of_nodes() == 7
        assert graph.number_of_edges() == 6
        last_filter = leaves[0].parents[0]
        assert graph.out_degree(last_filter.hash) == 3

    def test_node_ids_are_hashes_and_attribute_is_original_node(
        self, context, storage
    ):
        leaves = _hist_leaves(context, storage, ["pt", "eta"])
        graph = builder.build_graph_from_leaf_nodes(leaves)
        for leaf in leaves:
            assert leaf.hash in graph
            assert graph.nodes[leaf.hash]["node"] is leaf
        parent = leaves[0].parents[0]
        assert graph.nodes[parent.hash]["node"] is parent

    def test_equal_content_distinct_objects_collapse_to_one_node(
        self, make_dataset
    ):
        a = Node(operation="input_files", data=make_dataset())
        b = Node(operation="input_files", data=make_dataset())
        assert a is not b
        assert a.hash == b.hash
        graph = builder.build_graph_from_leaf_nodes([a, b])
        assert graph.number_of_nodes() == 1
        assert graph.nodes[a.hash]["node"] is a

    def test_duplicate_leaf_is_added_once(self, make_dataset, make_filter):
        inp = Node(operation="input_files", data=make_dataset())
        flt = Node(operation="filter", data=make_filter(), parents=(inp,))
        graph = builder.build_graph_from_leaf_nodes([flt, flt])
        assert graph.number_of_nodes() == 2
        assert graph.number_of_edges() == 1

    def test_diamond_adds_shared_grandparent_once(
        self, make_dataset, make_filter, make_histogram
    ):
        root = Node(operation="input_files", data=make_dataset())
        left = Node(operation="filter", data=make_filter(), parents=(root,))
        right = Node(
            operation="filter", data=make_filter(name="g"), parents=(root,)
        )
        child = Node(
            operation="histogram",
            data=make_histogram(),
            parents=(left, right),
        )
        graph = builder.build_graph_from_leaf_nodes([child])
        assert graph.number_of_nodes() == 4
        assert graph.number_of_edges() == 4
        assert graph.out_degree(root.hash) == 2
        assert graph.in_degree(child.hash) == 2

    def test_two_contexts_share_common_prefix_only(
        self, context, storage, make_filter
    ):
        registry = builder._NodeRegistry()
        leaves_a = _hist_leaves(context, storage, ["pt"], registry)
        # Second context differs from the first one from the second filter on
        storage.get_filters_specs.return_value = [
            make_filter(name="f1"),
            make_filter(name="f3"),
        ]
        leaves_b = _hist_leaves(context, storage, ["pt"], registry)
        graph = builder.build_graph_from_leaf_nodes(leaves_a + leaves_b)
        # Shared: input_files, define and f1. Distinct: f2/f3 and the
        # histograms -> 3 + 2 + 2 nodes.
        assert graph.number_of_nodes() == 7
        assert graph.number_of_edges() == 6
        shared = leaves_a[0].parents[0]
        while shared.operation != "define":
            shared = shared.parents[0]
        assert graph.out_degree(shared.hash) == 1
        f1 = next(iter(graph.successors(shared.hash)))
        assert graph.out_degree(f1) == 2

    def test_identical_contexts_collapse_completely(self, context, storage):
        registry = builder._NodeRegistry()
        leaves_a = _hist_leaves(context, storage, ["pt"], registry)
        leaves_b = _hist_leaves(context, storage, ["pt"], registry)
        graph = builder.build_graph_from_leaf_nodes(leaves_a + leaves_b)
        assert graph.number_of_nodes() == 5
        assert graph.number_of_edges() == 4

    def test_result_is_dag_with_leaves_as_sinks_and_input_as_source(
        self, context, storage
    ):
        leaves = _hist_leaves(context, storage, ["pt", "eta", "mass"])
        graph = builder.build_graph_from_leaf_nodes(leaves)
        assert nx.is_directed_acyclic_graph(graph)
        assert all(graph.out_degree(n.hash) == 0 for n in leaves)
        sources = [n for n in graph if graph.in_degree(n) == 0]
        assert len(sources) == 1
        assert graph.nodes[sources[0]]["node"].operation == "input_files"


BUG_LEAF_COMPREHENSION = (
    "build_histograms_graph: leaf comprehension uses subgraph.out_degree(n) "
    "before n is assigned (UnboundLocalError)"
)
BUG_STRUCTURAL_HASH = (
    "weisfeiler_lehman_graph_hash without node attributes is purely "
    "structural: same-structure subgraphs get the same subgraph_hash"
)


class TestBuildHistogramsGraph:
    @pytest.fixture
    def contexts(self, context):
        return [
            context,
            Context(
                campaign="c",
                channel="ch",
                category="cat",
                dataset="ds2",
                process="p",
                variation="nominal",
            ),
        ]

    @pytest.fixture
    def storage_two_datasets(self, storage, make_dataset):
        storage.get_dataset_spec.side_effect = lambda ctx: make_dataset(
            dataset=ctx.dataset, files={"main": [f"{ctx.dataset}.root"]}
        )
        return storage

    @staticmethod
    def _write_nodes(graph):
        return [
            d["node"]
            for _, d in graph.nodes(data=True)
            if d["node"].operation == "write_histograms"
        ]

    def test_empty_contexts_returns_empty_list(self, storage, tmp_path):
        assert (
            builder.build_histograms_graph([], ["pt"], storage, tmp_path) == []
        )

    def test_one_graph_per_dataset_and_graphs_are_disjoint(
        self, contexts, storage_two_datasets, tmp_path
    ):
        graphs = builder.build_histograms_graph(
            contexts, ["pt", "eta"], storage_two_datasets, tmp_path
        )
        assert len(graphs) == 2
        assert not set(graphs[0].nodes) & set(graphs[1].nodes)

    def test_each_graph_has_one_write_node_over_histogram_leaves(
        self, contexts, storage_two_datasets, tmp_path
    ):
        graphs = builder.build_histograms_graph(
            contexts, ["pt", "eta"], storage_two_datasets, tmp_path
        )
        for graph in graphs:
            writers = self._write_nodes(graph)
            assert len(writers) == 1
            writer = writers[0]
            hist_nodes = {
                h
                for h, d in graph.nodes(data=True)
                if d["node"].operation == "histogram"
            }
            assert len(hist_nodes) == 2
            assert {p.hash for p in writer.parents} == hist_nodes
            assert set(graph.predecessors(writer.hash)) == hist_nodes
            sinks = [n for n in graph if graph.out_degree(n) == 0]
            assert sinks == [writer.hash]

    def test_write_node_output_dir_is_stringified_output_dir(
        self, context, storage, tmp_path
    ):
        (graph,) = builder.build_histograms_graph(
            [context], ["pt"], storage, tmp_path
        )
        (writer,) = self._write_nodes(graph)
        assert isinstance(writer.data, HistogramsOutput)
        assert writer.data.output_dir == str(tmp_path)

    def test_write_node_has_hists_file_output(self, context, storage, tmp_path):
        (graph,) = builder.build_histograms_graph(
            [context], ["pt"], storage, tmp_path
        )
        (writer,) = self._write_nodes(graph)
        assert writer.outputs["hists_file"].path == os.path.join(
            str(tmp_path), f"histograms_{writer.data.subgraph_hash}.root"
        )

    def test_graphs_are_dags(self, contexts, storage_two_datasets, tmp_path):
        graphs = builder.build_histograms_graph(
            contexts, ["pt"], storage_two_datasets, tmp_path
        )
        assert all(nx.is_directed_acyclic_graph(g) for g in graphs)

    def test_same_structure_different_specs_give_different_subgraph_hash(
        self, contexts, storage_two_datasets, tmp_path
    ):
        graphs = builder.build_histograms_graph(
            contexts, ["pt"], storage_two_datasets, tmp_path
        )
        hashes = {self._write_nodes(g)[0].data.subgraph_hash for g in graphs}
        assert len(hashes) == 2


class TestBuildSnapshotsGraph:
    @pytest.fixture
    def contexts(self, context):
        return [
            context,
            Context(
                campaign="c",
                channel="ch",
                category="cat",
                dataset="ds2",
                process="p",
                variation="nominal",
            ),
        ]

    @pytest.fixture
    def storage_two_datasets(self, storage, make_dataset):
        storage.get_dataset_spec.side_effect = lambda ctx: make_dataset(
            dataset=ctx.dataset, files={"main": [f"{ctx.dataset}.root"]}
        )
        return storage

    @staticmethod
    def _nodes(graph, operation):
        return [
            d["node"]
            for _, d in graph.nodes(data=True)
            if d["node"].operation == operation
        ]

    def test_empty_contexts_returns_empty_list(self, storage, tmp_path):
        assert builder.build_snapshots_graph([], None, storage, tmp_path) == []

    def test_one_disjoint_graph_per_dataset(
        self, contexts, storage_two_datasets, tmp_path
    ):
        graphs = builder.build_snapshots_graph(
            contexts, None, storage_two_datasets, tmp_path
        )
        assert len(graphs) == 2
        assert not set(graphs[0].nodes) & set(graphs[1].nodes)
        assert all(nx.is_directed_acyclic_graph(g) for g in graphs)

    def test_snapshot_node_carries_context_and_columns(
        self, context, storage, tmp_path
    ):
        (graph,) = builder.build_snapshots_graph(
            [context], ["pt", "eta*"], storage, tmp_path
        )
        (snap,) = self._nodes(graph, "snapshot")
        assert snap.parents[0].operation == "filter"
        assert (
            snap.data.campaign,
            snap.data.channel,
            snap.data.category,
            snap.data.dataset,
            snap.data.process,
            snap.data.variation,
        ) == ("c", "ch", "cat", "ds", "p", "nominal")
        assert snap.data.columns == ["pt", "eta*"]

    def test_snapshot_node_carries_total_weight_and_weight_columns(
        self, context, storage, tmp_path
    ):
        (graph,) = builder.build_snapshots_graph(
            [context], None, storage, tmp_path
        )
        (snap,) = self._nodes(graph, "snapshot")
        assert snap.data.total_weight_column.startswith("__total_weight__")
        assert [n for n, _ in snap.data.weight_columns] == ["w1", "w2"]
        define = next(n for n in _chain(snap) if n.operation == "define")
        defined = {n for n, _ in define.data.columns}
        assert snap.data.total_weight_column in defined
        assert {c for _, c in snap.data.weight_columns} <= defined

    def test_columns_none_is_passed_to_snapshot_spec(
        self, context, storage, tmp_path
    ):
        (graph,) = builder.build_snapshots_graph(
            [context], None, storage, tmp_path
        )
        (snap,) = self._nodes(graph, "snapshot")
        assert snap.data.columns is None

    def test_snapshot_output_path_layout(self, context, storage, tmp_path):
        (graph,) = builder.build_snapshots_graph(
            [context], None, storage, tmp_path
        )
        (snap,) = self._nodes(graph, "snapshot")
        assert snap.outputs["snapshot_file"].path == os.path.join(
            str(tmp_path), "c", "ch__cat", "p__ds__nominal.root"
        )

    def test_write_node_is_single_sink_with_outputs_keyed_by_leaf_hash(
        self, contexts, storage, tmp_path
    ):
        # Both contexts share the same dataset -> a single connected graph
        # with two snapshot leaves
        contexts[1] = Context(
            campaign="c",
            channel="ch",
            category="cat",
            dataset="ds",
            process="p2",
            variation="nominal",
        )
        (graph,) = builder.build_snapshots_graph(
            contexts, None, storage, tmp_path
        )
        (writer,) = self._nodes(graph, "write_snapshots")
        snaps = self._nodes(graph, "snapshot")
        assert len(snaps) == 2
        assert {p.hash for p in writer.parents} == {s.hash for s in snaps}
        assert set(writer.outputs) == {s.hash for s in snaps}
        for s in snaps:
            assert writer.outputs[s.hash] is s.outputs["snapshot_file"]
        assert [n for n in graph if graph.out_degree(n) == 0] == [writer.hash]


class TestBuildBinningGraph:
    @staticmethod
    def _nodes(graph, operation):
        return [
            d["node"]
            for _, d in graph.nodes(data=True)
            if d["node"].operation == operation
        ]

    def test_empty_contexts_returns_empty_list(self, storage, tmp_path):
        assert builder.build_binning_graph([], storage, tmp_path) == []

    def test_one_binning_leaf_per_variable_with_binning_file_output(
        self, context, storage, tmp_path
    ):
        (graph,) = builder.build_binning_graph(
            [context], storage, tmp_path, variables=["pt", "eta"]
        )
        leaves = self._nodes(graph, "binning")
        assert sorted(n.data.binning.variable for n in leaves) == [
            "eta",
            "pt",
        ]
        for leaf in leaves:
            assert leaf.parents[0].operation == "filter"
            assert leaf.outputs["binning_file"].path == os.path.join(
                str(tmp_path),
                "c",
                "ch__cat",
                leaf.data.binning.variable,
                "ds.npz",
            )

    def test_binning_graph_has_no_define_node(self, context, storage, tmp_path):
        (graph,) = builder.build_binning_graph(
            [context], storage, tmp_path, variables=["pt"]
        )
        assert not self._nodes(graph, "define")

    def test_variables_none_uses_variables_of_context(
        self, context, storage, tmp_path
    ):
        (graph,) = builder.build_binning_graph([context], storage, tmp_path)
        storage.get_variables.assert_called_once_with(context)
        leaves = self._nodes(graph, "binning")
        assert sorted(n.data.binning.variable for n in leaves) == [
            "eta",
            "pt",
        ]

    def test_explicit_variables_do_not_query_context_variables(
        self, context, storage, tmp_path
    ):
        builder.build_binning_graph(
            [context], storage, tmp_path, variables=["pt"]
        )
        storage.get_variables.assert_not_called()

    def test_write_node_outputs_keyed_by_leaf_hash(
        self, context, storage, tmp_path
    ):
        (graph,) = builder.build_binning_graph([context], storage, tmp_path)
        (writer,) = self._nodes(graph, "write_binning")
        leaves = self._nodes(graph, "binning")
        assert {p.hash for p in writer.parents} == {n.hash for n in leaves}
        assert set(writer.outputs) == {n.hash for n in leaves}
        for leaf in leaves:
            assert writer.outputs[leaf.hash] is leaf.outputs["binning_file"]
        assert [n for n in graph if graph.out_degree(n) == 0] == [writer.hash]

    def test_different_datasets_give_disjoint_graphs(
        self, context, storage, make_dataset, tmp_path
    ):
        storage.get_dataset_spec.side_effect = lambda ctx: make_dataset(
            dataset=ctx.dataset, files={"main": [f"{ctx.dataset}.root"]}
        )
        other = Context(
            campaign="c",
            channel="ch",
            category="cat",
            dataset="ds2",
            process="p",
            variation="nominal",
        )
        graphs = builder.build_binning_graph(
            [context, other], storage, tmp_path, variables=["pt"]
        )
        assert len(graphs) == 2
        assert not set(graphs[0].nodes) & set(graphs[1].nodes)


class TestBuildHistogramsGraphVariables:
    def test_variables_none_uses_per_context_variables(
        self, context, storage, tmp_path
    ):
        (graph,) = builder.build_histograms_graph(
            [context], None, storage, tmp_path
        )
        storage.get_variables.assert_called_once_with(context)
        variables = sorted(
            d["node"].data.binning.variable
            for _, d in graph.nodes(data=True)
            if d["node"].operation == "histogram"
        )
        assert variables == ["eta", "pt"]


class TestNodeRegistry:
    def test_node_same_content_returns_same_object(self, make_filter):
        registry = builder._NodeRegistry()
        a = registry.node("filter", make_filter())
        b = registry.node("filter", make_filter())
        assert a is b
        assert len(registry) == 1

    def test_node_different_content_returns_different_objects(
        self, make_filter
    ):
        registry = builder._NodeRegistry()
        a = registry.node("filter", make_filter(expression="x > 0"))
        b = registry.node("filter", make_filter(expression="x > 1"))
        assert a is not b
        assert len(registry) == 2

    def test_node_registries_are_independent(self, make_filter):
        a = builder._NodeRegistry().node("filter", make_filter())
        b = builder._NodeRegistry().node("filter", make_filter())
        assert a is not b
        assert a.hash == b.hash

    def test_identical_chains_share_node_objects(self, context, storage):
        registry = builder._NodeRegistry()
        a = _chains([context], storage, registry)[0].node
        b = _chains([context], storage, registry)[0].node
        assert a is b
        assert a.parents[0] is b.parents[0]

    def test_histogram_leaves_of_identical_contexts_share_parent(
        self, context, storage
    ):
        registry = builder._NodeRegistry()
        leaves_a = _hist_leaves(context, storage, ["pt"], registry)
        leaves_b = _hist_leaves(context, storage, ["pt"], registry)
        assert leaves_a[0] is leaves_b[0]


class TestChunking:
    @pytest.fixture
    def chunk_storage(self, storage, make_dataset):
        storage.get_dataset_spec.side_effect = lambda ctx: replace(
            make_dataset(
                files={"main": [f"{i}.root" for i in range(5)]},
            ),
            files_per_chunk=2,
        )
        return storage

    @staticmethod
    def _nodes(graphs, operation):
        return [
            d["node"]
            for g in graphs
            for _, d in g.nodes(data=True)
            if d["node"].operation == operation
        ]

    def test_histograms_graph_has_one_subgraph_per_chunk(
        self, context, chunk_storage, tmp_path
    ):
        graphs = builder.build_histograms_graph(
            [context], None, chunk_storage, tmp_path
        )
        assert len(graphs) == 3
        inputs = self._nodes(graphs, "input_files")
        assert sorted(n.data.chunk for n in inputs) == [(0, 3), (1, 3), (2, 3)]
        paths = {
            n.outputs["hists_file"].path
            for n in self._nodes(graphs, "write_histograms")
        }
        assert len(paths) == 3

    def test_histograms_graph_chunks_have_identical_histogram_keys(
        self, context, chunk_storage, tmp_path
    ):
        graphs = builder.build_histograms_graph(
            [context], None, chunk_storage, tmp_path
        )
        keys = [histogram_keys([g]) for g in graphs]
        values = [tuple(v) for k in keys for v in k.values()]
        assert len(values) == 3
        assert len(set(values)) == 1
        assert len(values[0]) == 2

    def test_histograms_graph_chunk_has_full_chains(
        self, context, chunk_storage, tmp_path
    ):
        (graph, *_) = builder.build_histograms_graph(
            [context], None, chunk_storage, tmp_path
        )
        counts = {
            op: len(self._nodes([graph], op))
            for op in ("input_files", "define", "filter", "histogram")
        }
        assert counts == {
            "input_files": 1,
            "define": 1,
            "filter": 2,
            "histogram": 2,
        }

    def test_histograms_graph_default_files_per_chunk_splits_into_chunks(
        self, context, storage, make_dataset, tmp_path
    ):
        spec = make_dataset(files={"main": [f"{i}.root" for i in range(5)]})
        (spec,) = apply_default_files_per_chunk([spec], 2)
        storage.get_dataset_spec.side_effect = lambda ctx: spec
        graphs = builder.build_histograms_graph(
            [context], None, storage, tmp_path
        )
        assert len(graphs) == 3

    def test_histograms_graph_without_files_per_chunk_is_not_split(
        self, context, storage, tmp_path
    ):
        graphs = builder.build_histograms_graph(
            [context], None, storage, tmp_path
        )
        assert len(graphs) == 1

    def test_snapshots_graph_is_not_split(
        self, context, chunk_storage, tmp_path, caplog
    ):
        with caplog.at_level(logging.DEBUG, logger=builder.__name__):
            graphs = builder.build_snapshots_graph(
                [context], None, chunk_storage, tmp_path
            )
        assert len(graphs) == 1
        assert "Not splitting dataset ds" in caplog.text

    def test_binning_graph_is_not_split(self, context, chunk_storage, tmp_path):
        graphs = builder.build_binning_graph([context], chunk_storage, tmp_path)
        assert len(graphs) == 1


class TestNodeRegistryLookup:
    def test_node_hit_returns_same_object_without_constructing_node(
        self, make_filter, monkeypatch
    ):
        registry = builder._NodeRegistry()
        first = registry.node("filter", make_filter(name="f"))

        # A distinct but equal spec must hit without creating a candidate
        def _fail(*args, **kwargs):
            raise AssertionError("Node constructed on a registry hit")

        monkeypatch.setattr(builder, "Node", _fail)
        second = registry.node("filter", make_filter(name="f"))

        assert second is first
        assert len(registry) == 1

    def test_node_miss_for_different_parents_creates_new_node(
        self, make_filter
    ):
        registry = builder._NodeRegistry()
        a = registry.node("filter", make_filter(name="a"))
        b = registry.node("filter", make_filter(name="b"))
        c1 = registry.node("filter", make_filter(name="c"), (a,))
        c2 = registry.node("filter", make_filter(name="c"), (b,))

        assert c1 is not c2
        assert c1.hash != c2.hash

    def test_node_key_agrees_with_node_hash(self, make_filter):
        registry = builder._NodeRegistry()
        spec = make_filter(name="f")
        node = registry.node("filter", spec)
        assert node.hash == Node(operation="filter", data=spec).hash
