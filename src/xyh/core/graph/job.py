"""
Jobs of the graph processing.

A job processes one dataset, or one chunk of a dataset in histogram mode. It
creates the filters and weights specs of its dataset, builds the graph, writes
its parts of the dumps as fragments (see `xyh.core.graph.fragments`), and
executes the graph. The jobs are independent of each other and run in the
worker processes, so that the specs and graphs of the whole production never
exist in a single process.
"""

import json
import logging
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

from networkx import DiGraph

from xyh.config.systematics import SystematicsConfig
from xyh.core.graph.builder import (
    build_binning_graph,
    build_histograms_graph,
    build_snapshots_graph,
)
from xyh.core.graph.executor import _execute_graph, _prune_graph, execute
from xyh.core.graph.fragments import write_fragment, write_fragment_text
from xyh.core.graph.serialization import graphs_to_specs, histogram_keys
from xyh.core.specs.dataset import split_dataset_spec
from xyh.core.specs.filters_and_weights import (
    create_filters_and_weights_specs,
)
from xyh.core.specs.shifts import ShiftColumns
from xyh.core.specs.specs import (
    Binning,
    Context,
    Dataset,
    FiltersAndWeights,
)
from xyh.core.specs.storage import SpecsStorage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GraphSettings:
    """
    Settings shared by all jobs of a graph processing.

    The settings are shipped once to each worker process. They only contain
    plain containers and picklable objects, so no Hydra configuration objects.

    Attributes
    ----------
    inventory_factory_fn_path : str
        The path of the inventory factory function.

    inventory_factory_kwargs : dict[str, Any]
        The arguments of the inventory factory function.

    categories : list[str]
        The category patterns to process.

    filters_fn_path, weights_fn_path : str
        The paths of the filter and weight functions.

    systematics_fn_path : str | None
        The path of the function returning the systematics of a campaign and
        channel.

    systematics_cfg : SystematicsConfig
        The systematics settings, already adjusted to the mode.

    mode : str
        The graph processing mode: `"histogram"`, `"snapshot"`, or
        `"binning"`.

    output_dir : str
        The directory of the output files of the mode.

    binning_specs : tuple[Binning, ...]
        The binning specs of all campaigns and channels.

    snapshot_columns : tuple[str, ...] | None
        The columns written to the snapshots. `None` writes the default
        columns. Only used in snapshot mode.

    data_processes : frozenset[str] | None
        In binning mode, the processes whose nominal contexts are kept.
        `None` keeps all contexts.

    fragment_dir : str
        The directory for the fragments of the dumps.

    execute : bool
        Whether the graphs are executed. If `False`, the jobs only build the
        graphs and write the fragments. Default: `True`.
    """

    inventory_factory_fn_path: str
    inventory_factory_kwargs: dict[str, Any]
    categories: list[str]
    filters_fn_path: str
    weights_fn_path: str
    systematics_fn_path: str | None
    systematics_cfg: SystematicsConfig
    mode: str
    output_dir: str
    binning_specs: tuple[Binning, ...]
    fragment_dir: str
    snapshot_columns: tuple[str, ...] | None = None
    data_processes: frozenset[str] | None = None
    execute: bool = True


@dataclass(frozen=True)
class GraphJob:
    """
    One dataset, or chunk of a dataset, to process.

    Attributes
    ----------
    index : int
        The position of the job in the stable order of all jobs. The dumps
        list the jobs in this order.

    dataset_spec : Dataset
        The spec of the dataset or chunk.

    shift_columns : ShiftColumns | None
        The shifted quantities of the dataset, `None` without systematics.

    write_specs : bool
        Whether the job writes the filters and weights specs of its dataset.
        It is set for one job per dataset.

    cost : int
        The relative cost of the job, used to submit expensive jobs first.
    """

    index: int
    dataset_spec: Dataset
    shift_columns: ShiftColumns | None
    write_specs: bool
    cost: int

    @property
    def campaign(self) -> str:
        """The campaign of the dataset."""
        return self.dataset_spec.campaign

    @property
    def channel(self) -> str:
        """The channel of the dataset."""
        return self.dataset_spec.channel

    @property
    def label(self) -> str:
        """A human-readable label of the job."""
        label = (
            f"campaign='{self.campaign}', channel='{self.channel}', "
            f"dataset='{self.dataset_spec.dataset}'"
        )
        if self.dataset_spec.chunk is not None:
            index, total = self.dataset_spec.chunk
            label += f", chunk {index + 1}/{total}"
        return label


@dataclass
class JobResult:
    """
    Result of a job.

    Attributes
    ----------
    index : int
        The index of the job.

    build_s : float
        The time in seconds to create the specs and to build the graphs.

    n_specs : int
        The number of filters and weights specs of the dataset.

    n_graphs : int
        The number of independent graphs that were built.

    profiles : list[dict]
        The profiling dictionaries of the executed graphs.

    unshifted_variables : set[tuple[str, str]]
        Pairs of variable and shift that are not shifted, although the
        selection is.

    missing_shifts : set[tuple[str, str, str]]
        Campaign, channel, and name of the configured shifts that the files
        of the dataset do not contain.

    specs_fragment, nodes_fragment, edges_fragment : str | None
        The paths of the fragments of the filters and weights specs, and of
        the nodes and edges of the graphs. `None` if there is nothing to
        write.

    keys_fragments : list[tuple[str, str]]
        The histogram files of the job and the paths of the fragments with
        their histogram keys.
    """

    index: int
    build_s: float = 0.0
    n_specs: int = 0
    n_graphs: int = 0
    profiles: list[dict] = field(default_factory=list)
    unshifted_variables: set[tuple[str, str]] = field(default_factory=set)
    missing_shifts: set[tuple[str, str, str]] = field(default_factory=set)
    specs_fragment: str | None = None
    nodes_fragment: str | None = None
    edges_fragment: str | None = None
    keys_fragments: list[tuple[str, str]] = field(default_factory=list)


def create_jobs(
    dataset_specs: Iterable[Dataset],
    shift_columns: dict[tuple[str, str, str], ShiftColumns] | None,
    mode: str,
) -> list[GraphJob]:
    """
    Create the jobs of the datasets.

    A dataset that is listed several times (e.g. because several processes
    share it) gives one job group, the last of the duplicates counts. In
    histogram mode, datasets with `files_per_chunk` are split into one job
    per chunk.

    Parameters
    ----------
    dataset_specs : Iterable[Dataset]
        The dataset specs.

    shift_columns : dict[tuple[str, str, str], ShiftColumns] | None
        The shifted quantities of the datasets by campaign, channel, and
        dataset, `None` without systematics.

    mode : str
        The graph processing mode. Only the histogram mode splits datasets.

    Returns
    -------
    list[GraphJob]
        The jobs in a stable order: the datasets in the order of their first
        occurrence, each followed by its chunks.
    """

    # Datasets with the same key are equal, so one spec per dataset is kept
    unique = {(s.campaign, s.channel, s.dataset): s for s in dataset_specs}

    jobs: list[GraphJob] = []
    for key, dataset_spec in unique.items():
        shifts = None if shift_columns is None else shift_columns.get(key, {})
        chunks = (
            split_dataset_spec(dataset_spec)
            if mode == "histogram"
            else [dataset_spec]
        )
        for position, chunk in enumerate(chunks):
            jobs.append(
                GraphJob(
                    index=len(jobs),
                    dataset_spec=chunk,
                    shift_columns=shifts,
                    write_specs=position == 0,
                    cost=len(chunk.files["main"])
                    * (1 + (0 if shifts is None else len(shifts))),
                )
            )
    return jobs


def find_unshifted_variables(
    specs: list[FiltersAndWeights],
    specs_storage: SpecsStorage,
    shifted_variables: Collection[str] | None,
) -> set[tuple[str, str]]:
    """
    Find the variables that are not shifted in contexts with shifted
    selection.

    The friends of the ntuples have no shifted branches yet, so a variable
    from a friend (e.g. a classifier score) only sees the shift in the
    selection and the weights.

    Parameters
    ----------
    specs : list[FiltersAndWeights]
        The filters and weights specs of the contexts.

    specs_storage : SpecsStorage
        The storage of the specs.

    shifted_variables : Collection[str] | None
        The variables that are filled in shifted contexts, `None` for all.

    Returns
    -------
    set[tuple[str, str]]
        Pairs of variable and shift.
    """

    nominal_filters = {
        (s.campaign, s.channel, s.category, s.dataset, s.process): s.filters
        for s in specs
        if s.variation == "nominal"
    }
    found: set[tuple[str, str]] = set()
    for spec in specs:
        if not spec.column_map:
            continue
        key = (spec.campaign, spec.channel, spec.category)
        base = nominal_filters.get((*key, spec.dataset, spec.process))
        if base is None or spec.filters == base:
            continue

        # The selection is shifted: find variables that are not
        context = _context(spec)
        shift = spec.variation.removesuffix("Up").removesuffix("Down")
        for variable in specs_storage.get_variables(context):
            if shifted_variables is not None and variable not in (
                shifted_variables
            ):
                continue
            shifted = specs_storage.get_histogram_spec(context, variable)
            nominal = specs_storage.get_histogram_spec(
                replace(context, variation="nominal"), variable
            )
            if shifted.binning.expression == nominal.binning.expression:
                found.add((variable, shift))
    return found


def _context(spec: FiltersAndWeights) -> Context:
    """Return the analysis context of a filters and weights spec."""
    return Context(
        campaign=spec.campaign,
        channel=spec.channel,
        category=spec.category,
        dataset=spec.dataset,
        process=spec.process,
        variation=spec.variation,
    )


def _build_graphs(
    settings: GraphSettings,
    contexts: list[Context],
    specs_storage: SpecsStorage,
) -> list[DiGraph]:
    """
    Build the graphs of the contexts of a job for the mode of the settings.

    Parameters
    ----------
    settings : GraphSettings
        The settings of the graph processing.

    contexts : list[Context]
        The contexts of the job.

    specs_storage : SpecsStorage
        The storage of the specs of the job.

    Returns
    -------
    list[DiGraph]
        The independent graphs.

    Raises
    ------
    ValueError
        If the mode is invalid.
    """

    output_dir = Path(settings.output_dir)
    match settings.mode:
        case "histogram":
            variables = settings.systematics_cfg.variables
            return build_histograms_graph(
                contexts,
                None,
                specs_storage,
                output_dir,
                shifted_variables=(
                    None if variables is None else list(variables)
                ),
            )
        case "snapshot":
            columns = settings.snapshot_columns
            return build_snapshots_graph(
                contexts,
                list(columns) if columns else None,
                specs_storage,
                output_dir,
            )
        case "binning":
            return build_binning_graph(contexts, specs_storage, output_dir)
        case _:
            raise ValueError(f"Invalid graph processing mode: {settings.mode}")


def _write_graph_fragments(
    settings: GraphSettings,
    job: GraphJob,
    graphs: list[DiGraph],
    result: JobResult,
) -> None:
    """
    Write the fragments of the graph dump and the histogram keys of a job.

    Parameters
    ----------
    settings : GraphSettings
        The settings of the graph processing.

    job : GraphJob
        The job.

    graphs : list[DiGraph]
        The graphs of the job, before pruning.

    result : JobResult
        The result of the job, which receives the paths of the fragments.
    """

    directory = Path(settings.fragment_dir)
    name = f"{job.index:08d}"

    # The nodes of the graphs of different jobs are disjoint, so the
    # fragments are joined without deduplication
    specs = graphs_to_specs(graphs)
    result.nodes_fragment = _as_str(
        write_fragment(directory / f"nodes-{name}.gz", specs["nodes"])
    )
    result.edges_fragment = _as_str(
        write_fragment(directory / f"edges-{name}.gz", specs["edges"])
    )

    # Histogram keys of each output file. They include the histograms of
    # outputs that already exist.
    if settings.mode != "histogram":
        return
    for number, graph in enumerate(graphs):
        for file_name, keys in histogram_keys([graph]).items():
            path = write_fragment_text(
                directory / f"keys-{name}-{number:04d}.gz",
                f"{json.dumps(file_name)}: {json.dumps(keys)}",
            )
            result.keys_fragments.append((file_name, str(path)))


def _as_str(path: Path | None) -> str | None:
    """Return the path as a string, `None` stays `None`."""
    return None if path is None else str(path)


# Settings of the worker process, see `init_job_worker`
_worker_settings: GraphSettings | None = None


def init_job_worker(settings: GraphSettings) -> None:
    """
    Keep the settings of the jobs in a worker process.

    The settings are shipped once per worker instead of once per job.

    Parameters
    ----------
    settings : GraphSettings
        The settings shared by all jobs.
    """

    global _worker_settings
    _worker_settings = settings


def run_graph_job(
    job: GraphJob, settings: GraphSettings | None = None
) -> JobResult:
    """
    Create the specs of a dataset, build its graphs, and execute them.

    The fragments of the dumps are written before the graphs are pruned and
    executed. Exceptions are not caught, so a failing job fails the
    processing.

    Parameters
    ----------
    job : GraphJob
        The job.

    settings : GraphSettings | None
        The settings. Default: `None`, the settings of the worker process, see
        `init_job_worker`.

    Returns
    -------
    JobResult
        The profiles of the executed graphs and the information that is
        collected in the main process.

    Raises
    ------
    RuntimeError
        If no settings are given and the worker has none.
    """

    if settings is None:
        settings = _worker_settings
    if settings is None:
        raise RuntimeError("The worker process has no graph settings")

    start = time.perf_counter()
    result = JobResult(index=job.index)
    dataset = job.dataset_spec
    key = (dataset.campaign, dataset.channel, dataset.dataset)
    directory = Path(settings.fragment_dir)

    # Create the specs of this dataset only
    binning_specs = [
        b
        for b in settings.binning_specs
        if (b.campaign, b.channel) == (dataset.campaign, dataset.channel)
    ]
    specs = create_filters_and_weights_specs(
        inventory_factory_fn_path=settings.inventory_factory_fn_path,
        inventory_factory_kwargs=settings.inventory_factory_kwargs,
        campaigns=[dataset.campaign],
        channels=[dataset.channel],
        categories=settings.categories,
        filters_fn_path=settings.filters_fn_path,
        weights_fn_path=settings.weights_fn_path,
        systematics_cfg=settings.systematics_cfg,
        systematics_fn_path=settings.systematics_fn_path,
        shift_columns=(
            None if job.shift_columns is None else {key: job.shift_columns}
        ),
        binning_specs=binning_specs,
        datasets=[dataset.dataset],
        missing_shifts=result.missing_shifts,
    )

    # In binning mode, keep only the nominal data events: the equipopulated
    # binning is optimized on data only
    if settings.data_processes is not None:
        specs = [
            s
            for s in specs
            if s.variation == "nominal" and s.process in settings.data_processes
        ]
    result.n_specs = len(specs)
    if job.write_specs:
        path = write_fragment(
            directory / f"specs-{job.index:08d}.gz",
            [asdict(s) for s in specs],
        )
        result.specs_fragment = _as_str(path)

    # A dataset without contexts has no graph
    if not specs:
        result.build_s = time.perf_counter() - start
        return result

    # Build the graphs of the contexts
    storage = SpecsStorage(
        dataset_specs=[dataset],
        filters_and_weights_specs=specs,
        binning_specs=binning_specs,
    )
    if settings.mode == "histogram" and settings.systematics_cfg.enabled:
        shifted = settings.systematics_cfg.variables
        result.unshifted_variables = find_unshifted_variables(
            specs, storage, shifted
        )
    graphs = _build_graphs(settings, [_context(s) for s in specs], storage)
    result.n_graphs = len(graphs)
    _write_graph_fragments(settings, job, graphs, result)
    result.build_s = time.perf_counter() - start

    # Execute the graphs, skipping the nodes with existing outputs
    if settings.execute:
        for graph in graphs:
            pruned = _prune_graph(graph)
            if pruned.number_of_nodes() == 0:
                continue
            profile = _execute_graph(pruned)
            profile["times_s"]["build"] = round(result.build_s, 3)
            result.profiles.append(profile)
    return result


def execute_jobs(
    jobs: Sequence[GraphJob],
    settings: GraphSettings,
    num_workers: int = 1,
    num_threads: int = 1,
    on_result: Callable[[GraphJob, JobResult], None] | None = None,
) -> list[JobResult]:
    """
    Run the jobs, the most expensive first.

    Parameters
    ----------
    jobs : Sequence[GraphJob]
        The jobs.

    settings : GraphSettings
        The settings shared by all jobs.

    num_workers : int
        The number of worker processes. One runs the jobs in this process.
        Default: 1.

    num_threads : int
        The number of threads of each worker. Default: 1.

    on_result : Callable[[GraphJob, JobResult], None] | None
        Called in this process with each finished job. Default: `None`.

    Returns
    -------
    list[JobResult]
        The results in the order the jobs finished.
    """

    if num_workers == 1:
        return execute(
            jobs,
            partial(run_graph_job, settings=settings),
            num_threads=num_threads,
            on_result=on_result,
        )
    return execute(
        jobs,
        run_graph_job,
        num_workers=num_workers,
        num_threads=num_threads,
        initializer=init_job_worker,
        initargs=(settings,),
        on_result=on_result,
    )
