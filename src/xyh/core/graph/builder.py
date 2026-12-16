import hashlib
import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from networkx import (
    DiGraph,
    weakly_connected_components,
)

from xyh.core.graph.node import Node, Output
from xyh.core.specs.dataset import split_dataset_spec
from xyh.core.specs.specs import (
    Context,
    Defines,
    Filter,
    HistogramsOutput,
    Snapshot,
    Spec,
    Weight,
)
from xyh.core.specs.storage import SpecsStorage

logger = logging.getLogger(__name__)


# Variations whose contexts always get histograms of all variables. All other
# variations (systematic shifts) can be restricted to a subset of variables.
_UNRESTRICTED_VARIATIONS = ("nominal", "fake_factors")


class _NodeRegistry:
    """
    Registry that interns nodes by the ingredients of their hash.

    Nodes with identical operation, data, parents, and outputs have the same
    hash. The registry looks up nodes by a cheap key made of exactly these
    ingredients (the spec digest, the parent hashes and the output paths) and
    only constructs a `Node` on a miss. It returns the first node object that
    was created for a key, so that identical chains of operations share the
    same node objects and their cached hashes. A registry is local to one
    graph build.
    """

    def __init__(self):
        self._nodes: dict[tuple, Node] = {}

    def __len__(self) -> int:
        return len(self._nodes)

    def node(
        self,
        operation: str,
        data: Spec,
        parents: tuple[Node, ...] = (),
        outputs: dict[str, Output] | None = None,
    ) -> Node:
        """
        Return the node for the given arguments, creating it if necessary.

        Parameters
        ----------
        operation : str
            The operation of the node.

        data : Spec
            The spec data of the node.

        parents : tuple[Node, ...]
            The parent nodes. Default: `()`.

        outputs : dict[str, Output] | None
            The outputs of the node. Default: `None`.

        Returns
        -------
        Node
            The existing node with the same key, or the new node.
        """

        # The key contains the same ingredients as `Node.hash`, but is cheaper
        # to compute because the digests and hashes are cached on the specs and
        # the parent nodes
        outputs = outputs or {}
        key = (
            operation,
            data.digest,
            tuple(p.hash for p in parents),
            tuple(sorted((k, v.path) for k, v in outputs.items())),
        )
        node = self._nodes.get(key)
        if node is None:
            node = Node(
                operation=operation,
                data=data,
                parents=parents,
                outputs=outputs,
            )
            self._nodes[key] = node
        return node


def build_graph_from_leaf_nodes(
    leaf_nodes: list[Node],
) -> DiGraph:
    """
    Build a `DiGraph` from a list of nodes.

    The connections between nodes are established based on the parent-child
    relationships. These are defined by the `parents` attribute of each node.
    The list `nodes` only needs to contain the leaf nodes of the graph.

    Parameters
    ----------
    leaf_nodes : list[Node]
        The leaf nodes of the graph.

    Returns
    -------
    DiGraph
        A directed graph representing the relationships between computation
        nodes.
    """

    # Create an empty directed grapb
    graph = DiGraph()

    # Function to recursively add nodes and edges starting from the leaves
    def _add_nodes_and_edges(node: Node):
        # Terminate if node has already been added to the graph
        if node.hash in graph:
            return

        # Add the current node to the graph
        graph.add_node(node.hash, node=node)

        # Take care of parent nodes: add the nodes (with recursive function
        # call) and add parent -> node edges when both nodes are present
        for parent in node.parents:
            _add_nodes_and_edges(parent)
            graph.add_edge(parent.hash, node.hash)

    # Fill the graph with the nodes and edges starting from the lead nodes
    for leaf_node in leaf_nodes:
        _add_nodes_and_edges(leaf_node)

    return graph


@dataclass(frozen=True)
class _ContextWeights:
    """
    Weight columns of an analysis context.

    Attributes
    ----------
    weight_columns : tuple[tuple[str, str], ...]
        Pairs of weight name and name of the column holding the weight.

    total_weight_column : str
        Name of the column holding the product of all weights of the context.

    defines : tuple[tuple[str, str], ...]
        Pairs of column name and expression of all columns that have to be
        defined for the context: the weight columns and the total weight
        column.
    """

    weight_columns: tuple[tuple[str, str], ...]
    total_weight_column: str
    defines: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class _ContextChain:
    """
    Result of building the shared part of the chain for a context.

    Attributes
    ----------
    context : Context
        The analysis context.

    node : Node
        The last filter node of the context. If the context has no filters, it
        is the node the filters would hang from.

    weights : _ContextWeights | None
        The weight columns of the context, `None` if no weights are defined.
    """

    context: Context
    node: Node
    weights: _ContextWeights | None


def _weight_column_name(weight: Weight) -> str:
    """
    Get the name of the column holding a weight.

    The name contains a hash of the expression, so that weights with equal
    names but different expressions in different contexts of a dataset never
    collide.

    Parameters
    ----------
    weight : Weight
        The weight spec.

    Returns
    -------
    str
        The column name `__weight_{name}__{hash}`.
    """

    digest = hashlib.sha256(weight.expression.encode()).hexdigest()[:10]
    return f"__weight_{weight.name}__{digest}"


def _get_context_weights(
    context: Context,
    specs_storage: SpecsStorage,
) -> _ContextWeights:
    """
    Get the weight columns of a context.

    The total weight column is named after the ordered list of its weight
    columns, so that contexts with identical weights share it. Without weights
    the total weight is `1.0`.

    Parameters
    ----------
    context : Context
        The analysis context.

    specs_storage : SpecsStorage
        The storage containing the weights specs.

    Returns
    -------
    _ContextWeights
        The weight columns and column definitions of the context.
    """

    # Name the weight columns after their expressions
    weights = specs_storage.get_weights_specs(context)
    weight_columns = tuple((w.name, _weight_column_name(w)) for w in weights)
    columns = [column for _, column in weight_columns]

    # Name the total weight column after the ordered weight columns
    total_expression = " * ".join(columns) if columns else "1.0"
    digest = hashlib.sha256(" * ".join(columns).encode()).hexdigest()[:10]
    total_column = f"__total_weight__{digest}"

    defines = tuple(
        (column, w.expression)
        for w, column in zip(weights, columns, strict=True)
    ) + ((total_column, total_expression),)

    return _ContextWeights(
        weight_columns=weight_columns,
        total_weight_column=total_column,
        defines=defines,
    )


def _order_filters(filters: list[Filter]) -> list[Filter]:
    """
    Order filters such that deferred filters come last.

    The relative order of the non-deferred and of the deferred filters is
    preserved.

    Parameters
    ----------
    filters : list[Filter]
        The filter specs in configuration order.

    Returns
    -------
    list[Filter]
        The non-deferred filters followed by the deferred filters.
    """

    return [f for f in filters if not f.deferred] + [
        f for f in filters if f.deferred
    ]


def _build_dataset_chains(
    contexts: list[Context],
    specs_storage: SpecsStorage,
    registry: _NodeRegistry,
    with_weights: bool,
    chunk: bool = False,
) -> list[_ContextChain]:
    """
    Build the chains of input file, define, and filter nodes for contexts.

    The contexts are grouped by their dataset. Each dataset gets one input
    files node and, if `with_weights` is set, one define node holding the union
    of the weight columns of all its contexts. The filter chain of each context
    hangs from this shared node, so the weights are defined once per dataset
    and evaluated at most once per event.

    If `chunk` is set, datasets with `files_per_chunk` are split into chunks.
    Each chunk gets its own input files and define nodes and its own copy of
    the filter chains of all contexts of the dataset. Since the chunks have
    different dataset specs, they end up in disjoint subgraphs.

    Parameters
    ----------
    contexts : list[Context]
        The analysis contexts.

    specs_storage : SpecsStorage
        The storage containing specifications for datasets, filters, and
        weights.

    registry : _NodeRegistry
        The registry used to share identical nodes between contexts.

    with_weights : bool
        Whether to define the weight columns. If `False`, no define node is
        created.

    chunk : bool
        Whether to split datasets into chunks. If `False`, datasets are never
        split and a debug message is logged for datasets with
        `files_per_chunk`. Default: `False`.

    Returns
    -------
    list[_ContextChain]
        The entries of each context, in the order of `contexts`. Each context
        has one entry per chunk of its dataset, or one entry if the dataset is
        not split.
    """

    # First pass: group the contexts by dataset and collect their weights
    dataset_specs = {}
    dataset_contexts: dict[str, list[int]] = {}
    weights: list[_ContextWeights | None] = []
    for index, context in enumerate(contexts):
        dataset_spec = specs_storage.get_dataset_spec(context)
        dataset_specs[dataset_spec.digest] = dataset_spec
        dataset_contexts.setdefault(dataset_spec.digest, []).append(index)
        weights.append(
            _get_context_weights(context, specs_storage)
            if with_weights
            else None
        )

    # Second pass: build the shared nodes and the filter chains
    parents: dict[int, list[Node]] = {}
    for digest, indices in dataset_contexts.items():
        dataset_spec = dataset_specs[digest]
        if chunk:
            chunk_specs = split_dataset_spec(dataset_spec)
        else:
            chunk_specs = [dataset_spec]
            if dataset_spec.files_per_chunk is not None:
                logger.debug(
                    "Not splitting dataset %s into chunks of %d files",
                    dataset_spec.dataset,
                    dataset_spec.files_per_chunk,
                )

        for chunk_spec in chunk_specs:
            n = registry.node("input_files", chunk_spec)

            # Define the union of the weight columns of the dataset
            defines: list[tuple[str, str]] = []
            for i in indices:
                context_weights = weights[i]
                if context_weights is not None:
                    defines.extend(context_weights.defines)
            if defines:
                n = registry.node(
                    "define", Defines(columns=tuple(defines)), (n,)
                )

            # Create the filter nodes of each context, deferred filters last
            for i in indices:
                node = n
                filters = _order_filters(
                    specs_storage.get_filters_specs(contexts[i])
                )
                for filter_spec in filters:
                    node = registry.node("filter", filter_spec, (node,))
                parents.setdefault(i, []).append(node)

    return [
        _ContextChain(context=c, node=node, weights=weights[i])
        for i, c in enumerate(contexts)
        for node in parents[i]
    ]


def _build_context_nodes_for_histograms(
    chain: _ContextChain,
    spec_storage: SpecsStorage,
    variables: list[str] | None,
    registry: _NodeRegistry,
    shifted_variables: Sequence[str] | None = None,
) -> list[Node]:
    """
    Build the histogram nodes for a context.

    Parameters
    ----------
    chain : _ContextChain
        The context together with the last node of its filter chain and its
        weights.

    spec_storage : SpecsStorage
        The storage containing specifications for histograms.

    variables : list[str] | None
        The variables for which histograms are created. If `None`, all
        variables of the context are used.

    registry : _NodeRegistry
        The registry used to share identical nodes between contexts.

    shifted_variables : Sequence[str] | None
        If given, the variables of contexts of systematic shifts (all
        variations except `nominal` and `fake_factors`) are restricted to
        these. Default: `None`.

    Returns
    -------
    list[Node]
        The histogram nodes of the context.
    """

    # Histograms need the total weight column
    if chain.weights is None:
        raise ValueError("Histograms require the weights of the context.")

    # Create the histogram nodes carrying the weight column
    if variables is None:
        variables = spec_storage.get_variables(chain.context)

    # Restrict the variables of shifted contexts
    if (
        shifted_variables is not None
        and chain.context.variation not in _UNRESTRICTED_VARIATIONS
    ):
        variables = [v for v in variables if v in shifted_variables]
    return [
        registry.node(
            "histogram",
            replace(
                spec_storage.get_histogram_spec(chain.context, variable),
                weight_column=chain.weights.total_weight_column,
            ),
            (chain.node,),
        )
        for variable in variables
    ]


def _build_context_nodes_for_snapshot(
    chain: _ContextChain,
    columns: list[str] | None,
    output_dir: Path,
    registry: _NodeRegistry,
) -> Node:
    """
    Build the snapshot node for a context.

    Parameters
    ----------
    chain : _ContextChain
        The context together with the last node of its filter chain and its
        weights.

    columns : list[str] | None
        The columns written to the snapshot. `None` writes all columns.

    output_dir : Path
        The directory where the generated snapshots will be saved. The save path
        is `snapshot_dir/{campaign}/{channel}__{category}/{process}__{dataset}__{variation}.root`.

    registry : _NodeRegistry
        The registry used to share identical nodes between contexts.

    Returns
    -------
    Node
        The snapshot node.
    """

    # Snapshots need the weight columns
    if chain.weights is None:
        raise ValueError("Snapshots require the weights of the context.")
    context = chain.context

    # Construct snapshot data and output objects
    data = Snapshot(
        campaign=context.campaign,
        channel=context.channel,
        category=context.category,
        dataset=context.dataset,
        process=context.process,
        variation=context.variation,
        columns=columns,
        total_weight_column=chain.weights.total_weight_column,
        weight_columns=chain.weights.weight_columns,
    )
    outputs = {
        "snapshot_file": Output(
            path=os.path.join(
                output_dir,
                context.campaign,
                f"{context.channel}__{context.category}",
                f"{context.process}__{context.dataset}__{context.variation}.root",
            ),
        )
    }

    return registry.node("snapshot", data, (chain.node,), outputs)


def build_histograms_graph(
    contexts: list[Context],
    variables: list[str] | None,
    spec_storage: SpecsStorage,
    output_dir: Path,
    shifted_variables: Sequence[str] | None = None,
) -> list[DiGraph]:
    """
    Build a directed graph of nodes for histogram creation.

    The result is returned as a list of graphs, which are disjoint from each
    other and which can be processed independently. Datasets with
    `files_per_chunk` are split into chunks, each of which is a separate graph
    with its own output file. The same histogram keys therefore occur in the
    output files of all chunks and have to be summed when loading them.

    Parameters
    ----------
    contexts : list[Context]
        A list of analysis contexts, each containing campaign, channel,
        category, dataset, process, and variation information.

    variables : list[str] | None
        List of variables for which histograms will be created. If `None`,
        histograms are created for all variables with a binning spec in the
        context.

    specs_storage : SpecsStorage
        The storage containing specifications for datasets, filters, weights,
        and histograms.

    output_dir : Path
        The directory where the generated histograms will be saved.

    shifted_variables : Sequence[str] | None
        If given, histograms of systematic shifts (all variations except
        `nominal` and `fake_factors`) are only created for these variables.
        Default: `None`.

    Returns
    -------
    list[DiGraph]
        List of disjoint processing graphs for histogram creation.
    """

    # Create a list to hold all leaf nodes for the graph and a registry that
    # shares identical nodes between contexts
    all_leaf_nodes = []
    registry = _NodeRegistry()

    # Build the shared input, define, and filter nodes of all contexts
    chains = _build_dataset_chains(
        contexts, spec_storage, registry, with_weights=True, chunk=True
    )

    # Iterate over each context (and chunk) to build the leaf nodes
    for chain in chains:
        leaf_nodes = _build_context_nodes_for_histograms(
            chain=chain,
            spec_storage=spec_storage,
            variables=variables,
            registry=registry,
            shifted_variables=shifted_variables,
        )

        # Add the leaf nodes to the overall list
        all_leaf_nodes.extend(leaf_nodes)

    # Build the directed graph from all leaf nodes for histogram creation
    graph = build_graph_from_leaf_nodes(all_leaf_nodes)

    # Find disjoint subgraphs
    subgraphs = [
        graph.subgraph(c).copy() for c in weakly_connected_components(graph)
    ]

    # Append a "write_histograms" node to each subgraph
    for subgraph in subgraphs:
        # Get the subgraph's hash for output file naming
        subgraph_hash = hashlib.sha256(
            json.dumps(
                {
                    "nodes": sorted(subgraph.nodes),
                    "edges": sorted(subgraph.edges),
                },
            ).encode()
        ).hexdigest()

        # Get the leaf nodes of the subgraph
        leaf_nodes = [
            subgraph.nodes[h]["node"]
            for h in subgraph.nodes
            if subgraph.out_degree(h) == 0
        ]

        # Append a "write_histograms" node with all leaf nodes as parents
        n = Node(
            operation="write_histograms",
            data=HistogramsOutput(
                output_dir=str(output_dir),
                subgraph_hash=subgraph_hash,
            ),
            parents=tuple(leaf_nodes),
            outputs={
                "hists_file": Output(
                    path=os.path.join(
                        str(output_dir),
                        f"histograms_{subgraph_hash}.root",
                    ),
                ),
            },
        )
        subgraph.add_node(n.hash, node=n)
        subgraph.add_edges_from((leaf.hash, n.hash) for leaf in leaf_nodes)

    return subgraphs


def build_snapshots_graph(
    contexts: list[Context],
    columns: list[str] | None,
    spec_storage: SpecsStorage,
    output_dir: Path,
) -> list[DiGraph]:
    """
    Build a directed graph of nodes for snapshot creation.

    The result is returned as a list of graphs, which are disjoint from each
    other and which can be processed independently.

    Parameters
    ----------
    contexts : list[Context]
        A list of analysis contexts, each containing campaign, channel,
        category, dataset, process, and variation information.

    columns : list[str]
        List of columns which are written to the snapshots.

    specs_storage : SpecsStorage
        The storage containing specifications for datasets, filters, weights,
        and histograms.

    output_dir : Path
        The directory where the generated snapshots will be saved.

    Returns
    -------
    list[DiGraph]
        List of disjoint processing graphs for snapshot creation.
    """

    # Create a list to hold all leaf nodes for the graph and a registry that
    # shares identical nodes between contexts
    all_leaf_nodes = []
    registry = _NodeRegistry()

    # Build the shared input, define, and filter nodes of all contexts
    chains = _build_dataset_chains(
        contexts, spec_storage, registry, with_weights=True
    )

    # Iterate over each context to build the corresponding leaf nodes
    for chain in chains:
        leaf_node = _build_context_nodes_for_snapshot(
            chain=chain,
            columns=columns,
            output_dir=output_dir,
            registry=registry,
        )

        # Add the leaf node to the overall list
        all_leaf_nodes.append(leaf_node)

    # Build the directed graph from all leaf nodes for histogram creation
    graph = build_graph_from_leaf_nodes(all_leaf_nodes)

    # Find disjoint subgraphs
    subgraphs = [
        graph.subgraph(c).copy() for c in weakly_connected_components(graph)
    ]

    # Append a "write_snapshots" node to each subgraph
    for subgraph in subgraphs:
        # Get the leaf nodes of the subgraph
        leaf_nodes = [
            subgraph.nodes[h]["node"]
            for h in subgraph.nodes
            if subgraph.out_degree(h) == 0
        ]

        # Get leaf node outputs
        leaf_outputs = {
            leaf.hash: leaf.outputs["snapshot_file"] for leaf in leaf_nodes
        }

        # Append a "write_snapshots" node with all leaf nodes as parents
        n = Node(
            operation="write_snapshots",
            data=Spec(),
            parents=tuple(leaf_nodes),
            outputs=leaf_outputs,
        )
        subgraph.add_node(n.hash, node=n)
        subgraph.add_edges_from((leaf.hash, n.hash) for leaf in leaf_nodes)

    return subgraphs


def build_binning_graph(
    contexts: list[Context],
    spec_storage: SpecsStorage,
    output_dir: Path,
    variables: list[str] | None = None,
) -> list[DiGraph]:
    """
    Build a directed graph of nodes for retrieving the values of variables.

    The values are written to `"*.npz"` files at
    `{output_dir}/{campaign}/{channel}__{category}/{variable}/{dataset}.npz`.
    The result is returned as a list of graphs, which are disjoint from each
    other and which can be processed independently.

    Parameters
    ----------
    contexts : list[Context]
        A list of analysis contexts, each containing campaign, channel,
        category, dataset, process, and variation information.

    spec_storage : SpecsStorage
        The storage containing specifications for datasets, filters, weights,
        and binnings.

    output_dir : Path
        The directory where the value files will be saved.

    variables : list[str] | None
        List of variables for which values are retrieved. If `None`, all
        variables with a binning spec in the context are used.

    Returns
    -------
    list[DiGraph]
        List of disjoint processing graphs for retrieving binning values.
    """

    all_leaf_nodes = []
    registry = _NodeRegistry()

    # Binning takes unweighted values, so no weights are defined
    chains = _build_dataset_chains(
        contexts, spec_storage, registry, with_weights=False
    )
    for chain in chains:
        context = chain.context
        n = chain.node

        # Create one binning node per variable
        for variable in (
            variables
            if variables is not None
            else spec_storage.get_variables(context)
        ):
            all_leaf_nodes.append(
                registry.node(
                    "binning",
                    spec_storage.get_histogram_spec(context, variable),
                    (n,),
                    {
                        "binning_file": Output(
                            path=os.path.join(
                                output_dir,
                                context.campaign,
                                f"{context.channel}__{context.category}",
                                variable,
                                f"{context.dataset}.npz",
                            ),
                        )
                    },
                )
            )

    # Build the graph and find disjoint subgraphs
    graph = build_graph_from_leaf_nodes(all_leaf_nodes)
    subgraphs = [
        graph.subgraph(c).copy() for c in weakly_connected_components(graph)
    ]

    # Append a "write_binning" node to each subgraph
    for subgraph in subgraphs:
        leaf_nodes = [
            subgraph.nodes[h]["node"]
            for h in subgraph.nodes
            if subgraph.out_degree(h) == 0
        ]
        n = Node(
            operation="write_binning",
            data=Spec(),
            parents=tuple(leaf_nodes),
            outputs={
                leaf.hash: leaf.outputs["binning_file"] for leaf in leaf_nodes
            },
        )
        subgraph.add_node(n.hash, node=n)
        subgraph.add_edges_from((leaf.hash, n.hash) for leaf in leaf_nodes)

    return subgraphs
