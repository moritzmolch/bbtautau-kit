import logging
import multiprocessing
import resource
import time
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
from typing import Protocol

import ROOT
from networkx import DiGraph, topological_sort

from xyh.core.graph.artifacts import ArtifactsStore
from xyh.core.graph.operations import get_operation_fn
from xyh.core.parallel import (
    _process_pool,
)

# Set up logging
logger = logging.getLogger(__name__)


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


class Job(Protocol):
    """A job for `execute`, which is submitted by its cost."""

    @property
    def cost(self) -> int: ...

    @property
    def label(self) -> str: ...


def _init_worker(
    num_threads: int,
    initializer: Callable[..., None] | None,
    initargs: tuple,
) -> None:
    """
    Initialize a worker process of the pool.

    Parameters
    ----------
    num_threads : int
        The number of threads, see `_init_worker_mt`.

    initializer : Callable[..., None] | None
        Function that is called with `initargs` afterwards.

    initargs : tuple
        The arguments of `initializer`.
    """

    _init_worker_mt(num_threads)
    if initializer is not None:
        initializer(*initargs)


def execute[J: Job, R](
    jobs: Sequence[J],
    run_job: Callable[[J], R],
    num_workers: int = 1,
    num_threads: int = 1,
    initializer: Callable[..., None] | None = None,
    initargs: tuple = (),
    on_result: Callable[[J, R], None] | None = None,
) -> list[R]:
    """
    Run independent jobs, the most expensive first.

    A failing job raises its exception in this process. Finished jobs are
    not retained, only their results.

    Parameters
    ----------
    jobs : Sequence[J]
        The jobs. The most expensive jobs are submitted first (stable).

    run_job : Callable[[J], R]
        Function that runs a job. For several workers, it and the jobs must be
        picklable.

    num_workers : int, optional
        The number of workers. One worker runs the jobs in this process.
        (default: 1)

    num_threads : int, optional
        The number of threads to use for each worker. (default: 1)

    initializer : Callable[..., None] | None, optional
        Function that is called once in each worker process with `initargs`.
        (default: `None`)

    initargs : tuple, optional
        The arguments of `initializer`. (default: `()`)

    on_result : Callable[[J, R], None] | None, optional
        Called in this process with each finished job and its result.
        (default: `None`)

    Returns
    -------
    list[R]
        The results in the order the jobs finished.
    """

    # Submit the most expensive jobs first to avoid long tails (stable)
    ordered = sorted(jobs, key=lambda job: job.cost, reverse=True)
    n_jobs = len(ordered)
    results: list[R] = []

    def finish(job: J, result: R) -> None:
        results.append(result)
        if on_result is not None:
            on_result(job, result)
        logger.info(f"Completed job {len(results)}/{n_jobs}: {job.label}")

    if num_workers == 1:
        # For a single worker, run the jobs sequentially with multi-threading
        # enabled once for all jobs
        _init_worker_mt(num_threads)
        try:
            for job in ordered:
                finish(job, run_job(job))
        finally:
            if num_threads > 1:
                ROOT.DisableImplicitMT()

    else:
        # For multiple workers, set up a multiprocessing pool
        with _process_pool(
            max_workers=num_workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_worker,
            initargs=(num_threads, initializer, initargs),
        ) as pool:
            pending = {pool.submit(run_job, job): job for job in ordered}

            # Collect the results as the jobs finish and drop the futures
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    finish(pending.pop(future), future.result())

    return results
