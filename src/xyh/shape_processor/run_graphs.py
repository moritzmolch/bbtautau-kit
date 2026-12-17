import cProfile
import io
import itertools
import logging
import pstats
import resource
from dataclasses import asdict, replace
from pathlib import Path
from time import time
from typing import Any, cast

from omegaconf import DictConfig, OmegaConf

from xyh import ROOT_DIR
from xyh.config.systematics import SystematicsConfig
from xyh.core.binning import load_binning_overrides
from xyh.core.cli import hydra_cli
from xyh.core.config import load_inventory
from xyh.core.config.util import gen_dataset_insts
from xyh.core.graph.builder import (
    build_binning_graph,
    build_histograms_graph,
    build_snapshots_graph,
)
from xyh.core.graph.executor import execute
from xyh.core.graph.serialization import graphs_to_specs, histogram_keys
from xyh.core.io import dump_json
from xyh.core.specs.binning import create_binning_specs
from xyh.core.specs.dataset import (
    apply_default_files_per_chunk,
    create_dataset_specs,
)
from xyh.core.specs.filters_and_weights import create_filters_and_weights_specs
from xyh.core.specs.inputs import resolve_processes
from xyh.core.specs.shifts import (
    query_shift_columns,
    shift_columns_to_json,
)
from xyh.core.specs.specs import Context, FiltersAndWeights
from xyh.core.specs.storage import SpecsStorage

logger = logging.getLogger(__name__)


@hydra_cli("run_graphs")
def main(cfg: DictConfig):
    # Set the logging level
    logging.basicConfig(level=cfg["log_level"])

    # Get the profiling settings
    profiling_cfg = cfg.get("profiling", {})
    use_cprofile = bool(profiling_cfg.get("enabled", False)) and bool(
        profiling_cfg.get("cprofile", True)
    )

    if use_cprofile:
        report = _run_with_cprofile(cfg, profiling_cfg)
    else:
        report = _run(cfg, profiling_cfg)

    # Dump the profiling report and print a summary if profiling is enabled
    if report is not None:
        dump_json(report, Path(cfg.get("profiling_report_file")))
        _log_report_summary(report)


def _get_systematics_config(cfg: DictConfig, mode: str) -> SystematicsConfig:
    """
    Get the systematics settings, disabled for modes without shifts.

    Only the histogram mode produces shifted contexts. Snapshots keep only the
    nominal and fake factor contexts and the binning is derived from nominal
    data.

    Parameters
    ----------
    cfg : DictConfig
        The composed hydra configuration.

    mode : str
        The graph processing mode.

    Returns
    -------
    SystematicsConfig
        The settings.
    """

    systematics_cfg = SystematicsConfig.from_cfg(cfg.get("systematics"))
    if systematics_cfg.enabled and mode != "histogram":
        logger.info(
            f"Systematic variations are skipped in {mode} mode, only the "
            "nominal and fake factor contexts are processed"
        )
        return replace(systematics_cfg, enabled=False)
    return systematics_cfg


def _get_data_dataset_names(cfg: DictConfig) -> set[str]:
    """
    Get the names of the data datasets of the inventory.

    Parameters
    ----------
    cfg : DictConfig
        The composed hydra configuration.

    Returns
    -------
    set[str]
        The names of the datasets that are data.
    """

    names = set()
    for campaign, channel in itertools.product(
        cfg["inventory"]["campaigns"],
        cfg["inventory"]["channels"],
    ):
        inventory = load_inventory(
            cfg["inventory"]["factory_fn"],
            campaign,
            channel,
            **cfg["inventory"]["factory_fn_kwargs"],
        )
        names.update(d.name for d in gen_dataset_insts(inventory) if d.is_data)
    return names


def _warn_unshifted_variables(
    specs: list[FiltersAndWeights],
    specs_storage: SpecsStorage,
    shifted_variables: list[str] | None,
) -> None:
    """
    Warn about variables that are not shifted in contexts with shifted
    selection.

    The friends of the ntuples have no shifted branches yet, so a variable
    from a friend (e.g. a classifier score) only sees the shift in the
    selection and the weights. A warning is logged once for every pair of
    variable and shift.

    Parameters
    ----------
    specs : list[FiltersAndWeights]
        The filters and weights specs of all contexts.

    specs_storage : SpecsStorage
        The storage of the specs.

    shifted_variables : list[str] | None
        The variables that are filled in shifted contexts, `None` for all.
    """

    nominal_filters = {
        (s.campaign, s.channel, s.category, s.dataset, s.process): s.filters
        for s in specs
        if s.variation == "nominal"
    }
    warned: set[tuple[str, str]] = set()
    for spec in specs:
        if not spec.column_map:
            continue
        key = (spec.campaign, spec.channel, spec.category)
        base = nominal_filters.get((*key, spec.dataset, spec.process))
        if base is None or spec.filters == base:
            continue

        # The selection is shifted: find variables that are not
        context = Context(
            campaign=spec.campaign,
            channel=spec.channel,
            category=spec.category,
            dataset=spec.dataset,
            process=spec.process,
            variation=spec.variation,
        )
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
            if shifted.binning.expression != nominal.binning.expression:
                continue
            if (variable, shift) in warned:
                continue
            warned.add((variable, shift))
            logger.warning(
                f"Variable '{variable}' has no shifted columns, but the "
                f"selection of the shift '{shift}' is shifted"
            )


def _peak_rss_mb() -> float:
    """Return the peak resident set size of this process in megabyte."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _run(cfg: DictConfig, profiling_cfg: DictConfig, cprofile: bool = False):
    """Run the graph processing and return the profiling report, if any.

    Parameters
    ----------
    cfg : DictConfig
        The composed hydra configuration.

    profiling_cfg : DictConfig
        The `profiling` section of the configuration.

    cprofile : bool
        Whether the whole entry point was run under `cProfile`. Only affects
        the metadata stored in the profiling report.
    """
    # Initialize the profiling report
    report = None
    if bool(profiling_cfg.get("enabled", False)):
        report = {
            "python": {
                "cprofile": cprofile,
                "mode": cfg["graph_processing"].get("mode", "n/a"),
                "num_workers": cfg["graph_processing"]["num_workers"],
                "num_threads": cfg["graph_processing"].get("num_threads", 1),
            },
            "subgraphs": [],
        }

    wall_start = time()

    # Create the dataset specs
    dataset_specs = create_dataset_specs(
        inventory_factory_fn_path=cfg["inventory"]["factory_fn"],
        inventory_factory_kwargs=cfg["inventory"]["factory_fn_kwargs"],
        campaigns=cfg["inventory"]["campaigns"],
        channels=cfg["inventory"]["channels"],
        xrootd_server=cfg["ntuples"]["xrootd_server"],
        ntuple_base_dir=Path(cfg["ntuples"]["base_dir"]),
        ntuple_tag=cfg["tags"]["ntuple_tag"],
        ntuple_friends=cfg["ntuples"]["friends"],
    )

    # Graph processing mode and whether the binning is derived in this run
    mode = cfg["graph_processing"]["mode"]
    is_binning = mode == "binning"

    # In binning mode, optionally limit the ntuple files per dataset
    n_files = cfg["binning"].get("n_files") if is_binning else None
    if n_files:
        dataset_specs = [
            replace(
                dataset_spec,
                files={
                    key: files[:n_files]
                    for key, files in dataset_spec.files.items()
                },
            )
            for dataset_spec in dataset_specs
        ]

    # Split datasets with many files into chunks, unless they define their own
    files_per_chunk = cfg["graph_processing"].get("files_per_chunk")
    if files_per_chunk is not None and mode != "histogram":
        logger.info(
            "graph_processing.files_per_chunk only applies in histogram "
            f"mode, ignoring it in {mode} mode."
        )
    dataset_specs = apply_default_files_per_chunk(
        dataset_specs, files_per_chunk
    )

    # Load the binning that overrides the one of the inventory, if configured
    binning_overrides = None
    binning_file = cfg.get("binning_overrides", {}).get("file")
    if binning_file:
        binning_overrides = load_binning_overrides(ROOT_DIR / binning_file)

    # Create the histogram specs. In binning mode, only the variables of the
    # `binning` configuration are considered.
    binning_specs = create_binning_specs(
        inventory_factory_fn_path=cfg["inventory"]["factory_fn"],
        inventory_factory_kwargs=cfg["inventory"]["factory_fn_kwargs"],
        campaigns=cfg["inventory"]["campaigns"],
        channels=cfg["inventory"]["channels"],
        categories=cfg["inventory"]["categories"],
        variables=(
            list(cfg["binning"].get("variables", {}).keys())
            if is_binning
            else cfg["inventory"]["variables"]
        ),
        binning_overrides=binning_overrides,
    )

    # Query the shifted columns of the datasets, if systematics are produced.
    # Data has no shifts.
    systematics_cfg = _get_systematics_config(cfg, mode)
    shift_columns = None
    if systematics_cfg.enabled:
        shift_columns = query_shift_columns(
            dataset_specs,
            skip_datasets=_get_data_dataset_names(cfg),
        )
        dump_json(
            shift_columns_to_json(shift_columns),
            Path(cfg["shift_columns_file"]),
        )

    # Create the filter and weight specs
    filters_and_weights_specs = create_filters_and_weights_specs(
        inventory_factory_fn_path=cfg["inventory"]["factory_fn"],
        inventory_factory_kwargs=cfg["inventory"]["factory_fn_kwargs"],
        campaigns=cfg["inventory"]["campaigns"],
        channels=cfg["inventory"]["channels"],
        categories=cfg["inventory"]["categories"],
        filters_fn_path=cfg["inventory"]["filters_fn"],
        weights_fn_path=cfg["inventory"]["weights_fn"],
        systematics_cfg=systematics_cfg,
        systematics_fn_path=cfg["inventory"].get("systematics_fn"),
        shift_columns=shift_columns,
        binning_specs=binning_specs,
    )

    # In binning mode, keep only the nominal data events: the equipopulated
    # binning is optimized on data only. The axes labels of the variables are
    # collected for the control plots.
    binning_labels: dict[tuple[str, str], str] = {}
    if is_binning:
        data_processes = set()
        for campaign, channel in itertools.product(
            cfg["inventory"]["campaigns"],
            cfg["inventory"]["channels"],
        ):
            inventory = load_inventory(
                cfg["inventory"]["factory_fn"],
                campaign,
                channel,
                **cfg["inventory"]["factory_fn_kwargs"],
            )
            data_processes.update(
                resolve_processes(
                    inventory, cfg["binning"]["data_process_group"]
                )
            )
            for variable in inventory.variables:
                binning_labels[(channel, variable.name)] = (
                    variable.x_title or variable.name
                )
        filters_and_weights_specs = [
            spec
            for spec in filters_and_weights_specs
            if spec.variation == "nominal" and spec.process in data_processes
        ]

    # Dump specs to output file
    dump_json(
        [asdict(d) for d in dataset_specs],
        Path(cfg["dataset_specs_file"]),
    )
    dump_json(
        [asdict(b) for b in binning_specs],
        Path(cfg["binning_specs_file"]),
    )
    dump_json(
        [asdict(fw) for fw in filters_and_weights_specs],
        Path(cfg["filters_and_weights_specs_file"]),
    )

    # Set output dir based on mode
    if mode == "histogram":
        output_dir = Path(cfg["histograms_output_dir"])
    elif mode == "snapshot":
        output_dir = Path(cfg["snapshots_output_dir"])
    elif mode == "binning":
        output_dir = Path(cfg["binning_output_dir"])
    else:
        raise ValueError(f"Invalid graph processing mode: {mode}")

    # Build the graphs from the individual specs. Every filters and weights
    # spec defines the analysis context of one chain of operations.
    specs_storage = SpecsStorage(
        dataset_specs=dataset_specs,
        filters_and_weights_specs=filters_and_weights_specs,
        binning_specs=binning_specs,
    )
    contexts = [
        Context(
            campaign=spec.campaign,
            channel=spec.channel,
            category=spec.category,
            dataset=spec.dataset,
            process=spec.process,
            variation=spec.variation,
        )
        for spec in filters_and_weights_specs
    ]
    if mode == "histogram":
        shifted_variables = (
            list(systematics_cfg.variables)
            if systematics_cfg.variables is not None
            else None
        )
        if systematics_cfg.enabled:
            _warn_unshifted_variables(
                filters_and_weights_specs, specs_storage, shifted_variables
            )
        graphs = build_histograms_graph(
            contexts,
            None,
            specs_storage,
            output_dir,
            shifted_variables=shifted_variables,
        )
    elif mode == "snapshot":
        snapshot_columns = cfg["snapshots"].get("columns")
        graphs = build_snapshots_graph(
            contexts,
            list(snapshot_columns) if snapshot_columns else None,
            specs_storage,
            output_dir,
        )
    else:
        graphs = build_binning_graph(contexts, specs_storage, output_dir)
    logger.info(f"Built {len(graphs)} independent graphs")

    # Dump the graph specs for the downstream stages
    dump_json(graphs_to_specs(graphs), Path(cfg["graph_specs_file"]))

    # Run graph processing and production of output files
    graph_start = time()
    profiles = execute(
        graphs,
        num_workers=cfg["graph_processing"]["num_workers"],
        num_threads=cfg["graph_processing"]["num_threads"],
    )
    graph_wall_s = round(time() - graph_start, 3)

    # In histogram mode, list the histogram keys of each output file for the
    # downstream stages
    if mode == "histogram":
        dump_json(
            histogram_keys(graphs),
            Path(cfg["histogram_keys_file"]),
        )

    # In binning mode, derive the equipopulated binning from the values that
    # were written by the graphs and store it as binning overrides
    if is_binning:
        from xyh.binning import derive_binning

        binning_settings = cast(
            dict[str, Any],
            OmegaConf.to_container(cfg["binning"], resolve=True),
        )
        derive_binning(
            output_dir,
            ROOT_DIR / Path(cfg["binning"]["output_file"]),
            ROOT_DIR / Path(cfg["binning"]["plots_dir"]),
            binning_settings,
            labels=binning_labels,
        )

    # Finalize the profiling report
    if report is not None:
        report["subgraphs_wall_s"] = graph_wall_s
        report["memory"] = {"peak_rss_mb": round(_peak_rss_mb(), 3)}
        report["subgraphs"] = profiles
        report["totals"] = {
            "subgraphs": len(graphs),
            "run_s": graph_wall_s,
            "nodes_declared": sum(p["n_nodes"] for p in profiles),
            "leaf_nodes": sum(p["n_leaf_nodes"] for p in profiles),
            "events_processed": sum(p["events_processed"] for p in profiles),
        }
        report["python"]["total_wall_s"] = round(time() - wall_start, 3)

    return report


def _summarize_cprofile_stats(cprofile_file: Path) -> str | None:
    """Return a text summary of a cProfile statistics file.

    The summary is generated from the marshalled statistics file on disk
    rather than from a `cProfile.Profile` instance, so it does not depend
    on the internal state of the profiler object. All failures are
    swallowed and `None` is returned, such that profiling output can never
    break the processing.
    """
    try:
        summary = io.StringIO()
        stats = pstats.Stats(str(cprofile_file), stream=summary)
        stats.strip_dirs()
        stats.sort_stats("cumulative")
        stats.print_stats(30)
        return summary.getvalue()
    except Exception:
        logger.warning(
            "Failed to summarize cProfile output %s",
            cprofile_file,
            exc_info=True,
        )
        return None


def _run_with_cprofile(cfg: DictConfig, profiling_cfg: DictConfig):
    """Run `_run` under `cProfile` and store the profiling data.

    The profiler only covers the Python code executed in the main process of
    the entry point. The heavy lifting happens inside ROOT and, for
    `num_workers > 1`, inside the worker subprocesses; both are reflected in
    the per-subgraph profiling report.
    """
    profiler = cProfile.Profile()
    profiler.enable()
    try:
        report = _run(cfg, profiling_cfg, cprofile=True)
    finally:
        profiler.disable()

    # Store the raw profiling data
    cprofile_file = Path(cfg.get("cprofile_file", "profile_output.prof"))
    cprofile_file.parent.mkdir(parents=True, exist_ok=True)
    profiler.dump_stats(str(cprofile_file))

    # Summarize the most time-consuming functions from the dumped file
    summary_text = _summarize_cprofile_stats(cprofile_file)
    if summary_text is not None:
        logger.info("cProfile summary (top 30, cumulative):\n%s", summary_text)

    if report is not None:
        report["python"]["cprofile_file"] = str(cprofile_file)
        report["python"]["cprofile_summary"] = summary_text

    return report


def _log_report_summary(report):
    """Print a summary of the profiling report to the log."""
    totals = report.get("totals", {})
    memory = report.get("memory", {})
    logger.info(
        "Profiling report: %d subgraphs, %d nodes declared, %d leaf outputs, "
        "%d events processed, subgraph processing %.2f s, peak RSS %.1f MB",
        totals.get("subgraphs", 0),
        totals.get("nodes_declared", 0),
        totals.get("leaf_nodes", 0),
        totals.get("events_processed", 0),
        totals.get("run_s", 0.0),
        memory.get("peak_rss_mb", -1.0),
    )

    for profile in report.get("subgraphs", []):
        times = profile.get("times_s", {})
        memory = profile.get("memory", {})
        leaf_nodes = profile.get("leaf_nodes", [])
        if leaf_nodes:
            first = leaf_nodes[0]
            name = "__".join(
                str(first.get(key, "?"))
                for key in (
                    "campaign",
                    "channel",
                    "category",
                    "dataset",
                    "process",
                    "variation",
                )
            )
        else:
            name = "no leaf outputs"

        logger.info(
            "Subgraph %s: declare %.2f s, run %.2f s, write %.2f s, total %.2f s, "
            "events %d, rss %.1f MB",
            name,
            times.get("declare", 0.0),
            times.get("run", 0.0),
            times.get("write", 0.0),
            times.get("total", times.get("declare", 0.0)),
            profile.get("events_processed", 0),
            memory.get("rss_mb_end", -1.0),
        )


if __name__ == "__main__":
    main()
