import logging
import multiprocessing
import resource
import time
from concurrent.futures import as_completed

import ROOT
from networkx import DiGraph, topological_sort

from xyh.core.graph.artifacts import ArtifactsStore
from xyh.core.graph.operations import get_operation_fn
from xyh.core.parallel import (
    _process_pool,
)

# Set up logging
logger = logging.getLogger(__name__)


def _subgraph_label(graph: DiGraph) -> str:
    """
    Return a human-readable label for a subgraph.

    The label is built from the campaign, channel, and dataset of the
    `input_files` nodes of the subgraph.

    Parameters
    ----------
    graph : DiGraph
        The subgraph to label.

    Returns
    -------
    str
        The label of the subgraph.
    """

    labels = sorted(
        {
            f"campaign='{n.data.campaign}', channel='{n.data.channel}', "
            f"dataset='{n.data.dataset}'"
            for n in (d["node"] for _, d in graph.nodes(data=True))
            if n.operation == "input_files"
        }
    )
    if not labels:
        return "subgraph without input files"
    return "; ".join(labels)


def _prune_graph(graph: DiGraph) -> DiGraph:
    """
    Prune the graph by removing nodes that do not contribute to the output.

    Parameters
    ----------
    graph : DiGraph
        The directed graph to prune.

    Returns
    -------
    DiGraph
        The pruned directed graph.
    """

    # Required nodes: missing outputs
    required = set()

    for node_hash in reversed(list(topological_sort(graph))):
        # Get the node
        node = graph.nodes[node_hash]["node"]

        # Check if node has missing outputs
        missing_outputs = any(not o.exists() for o in node.outputs.values())

        # Check if this is a leaf node
        is_leaf = graph.out_degree(node_hash) == 0

        # Check if this node is required by any other successor nodes
        is_required_by_successors = any(
            s in required for s in graph.successors(node_hash)
        )

        if (
            missing_outputs
            or (is_leaf and not node.outputs)
            or is_required_by_successors
        ):
            required.add(node_hash)

    # Avoid copying the graph if all nodes are required
    if len(required) == graph.number_of_nodes():
        return graph

    return graph.subgraph(required).copy()


_WRITE_OPERATIONS = {"write_histograms", "write_snapshots", "write_binning"}

_LEAF_OPERATIONS = {"histogram", "snapshot", "binning"}

_MAX_LEAF_NODES_REPORTED = 3


def _leaf_node_infos(graph: DiGraph) -> list[dict[str, str]]:
    """
    Describe the first few histogram, snapshot, and binning nodes of a graph.

    Parameters
    ----------
    graph : DiGraph
        The directed graph to describe.

    Returns
    -------
    list[dict[str, str]]
        Dictionaries with campaign, channel, category, dataset, process, and
        variation of at most `_MAX_LEAF_NODES_REPORTED` nodes.
    """

    infos = []
    for _, attrs in graph.nodes(data=True):
        node = attrs["node"]
        if node.operation not in _LEAF_OPERATIONS:
            continue

        # Histogram and binning specs carry the campaign, channel, and
        # category in their binning spec
        data = node.data
        source = getattr(data, "binning", data)
        infos.append(
            {
                "campaign": source.campaign,
                "channel": source.channel,
                "category": source.category,
                "dataset": data.dataset,
                "process": data.process,
                "variation": data.variation,
            }
        )
        if len(infos) >= _MAX_LEAF_NODES_REPORTED:
            break

    return infos


def _init_worker_mt(num_threads: int) -> None:
    """
    Enable ROOT implicit multi-threading once in a worker process.

    Parameters
    ----------
    num_threads : int
        The number of threads. Nothing is done for `num_threads <= 1`.
    """

    if num_threads > 1:
        ROOT.EnableImplicitMT(num_threads)


def _graph_cost(graph: DiGraph) -> int:
    """
    Estimate the relative cost of executing a graph.

    The cost is the number of files of the main trees of the input files times
    the number of histogram, snapshot, and binning leaf nodes (at least one).

    Parameters
    ----------
    graph : DiGraph
        The directed graph to estimate the cost for.

    Returns
    -------
    int
        The cost estimate.
    """

    n_files = 0
    n_leaves = 0
    for _, attrs in graph.nodes(data=True):
        node = attrs["node"]
        if node.operation == "input_files":
            n_files += len(node.data.files["main"])
        elif node.operation in _LEAF_OPERATIONS:
            n_leaves += 1
    return n_files * max(1, n_leaves)


def _execute_graph(graph: DiGraph) -> dict:
    """
    Execute a single directed graph and store artifacts for each node.

    The time of all `write_*` operations is reported as `"run"`, because they
    trigger the event loop. The time of all other operations is reported as
    `"declare"`.

    Parameters
    ----------
    graph : DiGraph
        The directed graph to execute.

    Returns
    -------
    dict
        A small, picklable profiling dictionary with the keys `"times_s"`,
        `"memory"`, `"leaf_nodes"`, `"n_leaf_nodes"`, `"n_nodes"`, and
        `"events_processed"`.
    """

    times = {"declare": 0.0, "run": 0.0, "write": 0.0}
    start = time.perf_counter()

    # Artifacts of all output nodes of this graph
    artifacts_store = ArtifactsStore()

    for node_hash in topological_sort(graph):
        # Get the node object
        node = graph.nodes[node_hash]["node"]

        # Get artifacts from parent nodes
        input_artifacts = artifacts_store.get(*graph.predecessors(node_hash))

        # Get the operation function and execute it
        operation = get_operation_fn(node)
        op_start = time.perf_counter()
        output_artifacts = operation(node, input_artifacts)
        key = "run" if node.operation in _WRITE_OPERATIONS else "declare"
        times[key] += time.perf_counter() - op_start

        # Put the output artifacts into the store
        artifacts_store.put(node_hash, output_artifacts)

    # Assemble the profiling information, which is cheap to transfer
    times["total"] = time.perf_counter() - start
    leaf_nodes = _leaf_node_infos(graph)
    n_leaf_nodes = sum(
        1
        for _, d in graph.nodes(data=True)
        if d["node"].operation in _LEAF_OPERATIONS
    )
    return {
        "times_s": {k: round(v, 3) for k, v in times.items()},
        "memory": {
            "rss_mb_end": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            / 1024.0
        },
        "leaf_nodes": leaf_nodes,
        "n_leaf_nodes": n_leaf_nodes,
        "n_nodes": graph.number_of_nodes(),
        "events_processed": 0,
    }


def execute(
    graphs: list[DiGraph],
    num_workers: int = 1,
    num_threads: int = 1,
) -> list[dict]:
    """
    Execute the given list of disjoint processing graphs.

    Parameters
    ----------
    graphs : list[DiGraph]
        List of disjoint processing graphs to execute.

    num_workers : int, optional
        The number of workers to use for parallel execution. (default: 1)

    num_threads : int, optional
        The number of threads to use for each worker. (default: 1)

    Returns
    -------
    list[dict]
        The profiling dictionaries of all executed subgraphs.
    """

    # Prune graphs to remove output nodes, for which the outputs already exist
    pruned_graphs = [
        g
        for g in (_prune_graph(graph) for graph in graphs)
        if g.number_of_nodes() > 0
    ]
    n_graphs = len(pruned_graphs)

    # Submit the most expensive graphs first to avoid long tails (stable)
    pruned_graphs.sort(key=_graph_cost, reverse=True)

    # Profiling dictionaries of all executed graphs
    profiles: list[dict] = []

    if num_workers == 1:
        # For a single worker, execute graphs sequentially with multi-threading
        # enabled once for all graphs
        _init_worker_mt(num_threads)
        try:
            for i, graph in enumerate(pruned_graphs):
                profiles.append(_execute_graph(graph))
                label = _subgraph_label(graph)
                logger.info(
                    f"Completed execution of subgraph {i + 1}/{n_graphs}: "
                    f"{label}"
                )
        finally:
            if num_threads > 1:
                ROOT.DisableImplicitMT()

    else:
        # For multiple workers, set up a multiprocessing pool
        with _process_pool(
            max_workers=num_workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_worker_mt,
            initargs=(num_threads,),
        ) as pool:
            # Submit all graphs to the pool for execution
            futures = {
                pool.submit(_execute_graph, graph): graph
                for graph in pruned_graphs
            }

            # Collect results as they complete
            for i, future in enumerate(as_completed(futures)):
                profiles.append(future.result())
                label = _subgraph_label(futures[future])
                logger.info(
                    f"Completed execution of subgraph {i + 1}/{n_graphs}: {label}"
                )

    return profiles
