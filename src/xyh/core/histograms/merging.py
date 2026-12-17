import logging
import multiprocessing
import traceback
from itertools import product
from pathlib import Path
from time import time
from typing import Any

import ROOT

from xyh.config.systematics import SystematicsConfig
from xyh.core.config import load_fn, load_inventory
from xyh.core.config.util import (
    gen_category_insts,
    gen_dataset_insts,
    gen_process_insts,
    skip_process_in_category,
)
from xyh.core.histograms.util import (
    add_histograms,
    index_histograms_by_key,
    load_all,
)
from xyh.core.io import load_json
from xyh.core.specs.binning import _parse_variable_name
from xyh.core.systematics import ShiftVariation, gen_variations

# Set up logging
logger = logging.getLogger(__name__)

# Histogram keys shared with the child processes, set by `merge_histograms`
_histogram_keys: dict[str, list[str]] | None = None


def _find_input_histogram(
    index: dict[tuple[str, str, str, str, str, str, str], Any],
    campaign: str,
    channel: str,
    category: str,
    process: str,
    dataset: str,
    variable: str,
    variation: str,
):
    """Get an input histogram from the index or `None` if it is missing."""
    key = (campaign, channel, category, variable, variation, process, dataset)
    return index.get(key)


def _shift_pair(variation: str) -> tuple[str, str]:
    """Get the up and down variation names of a shifted variation."""
    for direction in ("Up", "Down"):
        if variation.endswith(direction):
            name = variation.removesuffix(direction)
            return f"{name}Up", f"{name}Down"
    raise ValueError(f"Variation {variation} is not a shift")


def _shift_exists(
    index: dict[tuple[str, str, str, str, str, str, str], Any],
    campaign: str,
    channel: str,
    category: str,
    process: str,
    datasets: list[str],
    variable: str,
    variation: str,
) -> bool:
    """
    Check whether any dataset of a process has a histogram of a shift.

    Both directions are checked, so that the up and down histograms of a
    shift are either both written or both skipped. A process without any
    shifted histogram is not affected by the shift: the shift is not in the
    files of its datasets or changes none of their contexts.
    """
    return any(
        _find_input_histogram(
            index,
            campaign,
            channel,
            category,
            process,
            dataset,
            variable,
            name,
        )
        is not None
        for name in _shift_pair(variation)
        for dataset in datasets
    )


def _get_input_histogram(
    index: dict[tuple[str, str, str, str, str, str, str], Any],
    campaign: str,
    channel: str,
    category: str,
    process: str,
    dataset: str,
    variable: str,
    variation: str,
):
    """Get an input histogram from the index or raise a `ValueError`."""
    hist = _find_input_histogram(
        index,
        campaign,
        channel,
        category,
        process,
        dataset,
        variable,
        variation,
    )
    if hist is None:
        raise ValueError(
            "No matching histogram found for campaign "
            + f"{campaign}, channel {channel}, category {category}, process "
            + f"{process}, dataset {dataset}, variable {variable}, variation "
            + variation
        )
    return hist


def _get_shifted_input_histogram(
    index: dict[tuple[str, str, str, str, str, str, str], Any],
    campaign: str,
    channel: str,
    category: str,
    process: str,
    dataset: str,
    variable: str,
    variation: str,
):
    """
    Get the input histogram of a shifted variation of a dataset.

    The creation of the specs skips shifted contexts that change nothing and
    shifts that are missing in the files of a dataset. In both cases the
    nominal histogram of the dataset is the correct shifted histogram, so it
    is returned if the shifted histogram is missing. A missing nominal
    histogram raises a `ValueError`.
    """
    hist = _find_input_histogram(
        index,
        campaign,
        channel,
        category,
        process,
        dataset,
        variable,
        variation,
    )
    if hist is not None:
        return hist
    return _get_input_histogram(
        index,
        campaign,
        channel,
        category,
        process,
        dataset,
        variable,
        "nominal",
    )


def merge_histograms(
    inventory_factory_fn_path: str,
    inventory_factory_kwargs: dict[str, Any],
    campaigns: list[str],
    channels: list[str],
    categories: list[str],
    variables: list[str],
    histograms_dir: Path,
    output_file: Path,
    systematics_cfg: SystematicsConfig | None = None,
    systematics_fn_path: str | None = None,
):
    """
    Merge the per-dataset histograms into one file with a histogram per process.

    Parameters
    ----------
    inventory_factory_fn_path, inventory_factory_kwargs
        The inventory factory function and its arguments.

    campaigns, channels, categories, variables
        The campaigns, channels, category patterns and variables to merge.

    histograms_dir : Path
        Directory with the per-dataset input histograms.

    output_file : Path
        The merged output file.

    systematics_cfg : SystematicsConfig | None
        The systematics settings. `None` or disabled merges only the nominal
        and the default variations (e.g. `fake_factors`).

    systematics_fn_path : str | None
        Path of the function returning the systematics of a campaign and
        channel. Required if systematics are enabled.

    Raises
    ------
    ValueError
        If systematics are enabled without `systematics_fn_path`.
    """
    global _histogram_keys

    if (
        systematics_cfg is not None
        and systematics_cfg.enabled
        and not systematics_fn_path
    ):
        raise ValueError(
            "Systematics are enabled, but the inventory does not define "
            "'systematics_fn'."
        )

    # Variable names without channel restrictions, used to select the inputs
    variable_names = [_parse_variable_name(v)[0] for v in variables]

    # Parse the histogram keys once, since this is slow for large productions.
    # They are shared with the child processes through the module global
    # instead of being pickled for every pair.
    _histogram_keys = load_json(histograms_dir / "histogram_keys.json.gz")

    # Create the parent directory of the output file
    parent_dir = output_file.parent
    if not parent_dir.exists():
        parent_dir.mkdir(parents=True, exist_ok=True)
        logger.debug(f"Created directory {parent_dir}")

    # Create an empty output file, which the pairs are appended to
    ROOT.TFile.Open(str(output_file), "RECREATE").Close()

    # Every pair is processed in a fresh child process. ROOT registers the
    # UUID of each directory it reads in a global table, which is never pruned
    # and searched linearly when directories are deleted. Reading many
    # directories in one process therefore makes every further pair slower.
    # The "fork" context lets the children inherit the keys and the state of
    # this module without pickling.
    context = multiprocessing.get_context("fork")
    try:
        for campaign, channel in product(campaigns, channels):
            start = time()

            # Run the pair in a child process and wait for it
            receiver, sender = context.Pipe(duplex=False)
            process = context.Process(
                target=_pair_worker,
                kwargs={
                    "connection": sender,
                    "inventory_factory_fn_path": inventory_factory_fn_path,
                    "inventory_factory_kwargs": dict(inventory_factory_kwargs),
                    "campaign": campaign,
                    "channel": channel,
                    "categories": list(categories),
                    "variables": list(variables),
                    "variable_names": variable_names,
                    "histograms_dir": histograms_dir,
                    "output_file": output_file,
                    "systematics_cfg": systematics_cfg,
                    "systematics_fn_path": systematics_fn_path,
                },
            )
            process.start()
            sender.close()
            try:
                # Receive the result before joining, so that a large message
                # can never block the child
                message = receiver.recv() if receiver.poll(None) else None
            except EOFError:
                message = None
            finally:
                receiver.close()
                process.join()

            # Raise if the child failed
            if message is None or message[0] != "ok":
                details = message[1] if message else "no error message"
                raise RuntimeError(
                    f"Merging histograms for campaign {campaign}, channel "
                    + f"{channel} failed (exit code {process.exitcode}): "
                    + details
                )

            logger.info(
                f"Merged {message[1]} histograms for campaign "
                + f"{campaign}, channel {channel} in "
                + f"{round(time() - start, 2)} s"
            )
    finally:
        _histogram_keys = None

    logger.info(f"Wrote merged histograms to {output_file}")


def _pair_worker(connection: Any, **kwargs: Any):
    """Run `_process_pair` in a child process and report the outcome.

    Sends `("ok", n_histograms)` or `("error", traceback)` through the
    connection.
    """
    try:
        n_histograms = _process_pair(**kwargs)
        connection.send(("ok", n_histograms))
    except BaseException:
        connection.send(("error", traceback.format_exc()))
        raise
    finally:
        connection.close()


def _process_pair(
    inventory_factory_fn_path: str,
    inventory_factory_kwargs: dict[str, Any],
    campaign: str,
    channel: str,
    categories: list[str],
    variables: list[str],
    variable_names: list[str],
    histograms_dir: Path,
    output_file: Path,
    systematics_cfg: SystematicsConfig | None = None,
    systematics_fn_path: str | None = None,
) -> int:
    """Merge the histograms of one campaign and channel into the output file.

    The histogram keys are taken from the module global `_histogram_keys`.

    Parameters
    ----------
    inventory_factory_fn_path
        Path of the inventory factory function.
    inventory_factory_kwargs
        Keyword arguments of the inventory factory function.
    campaign, channel
        Campaign and channel to process.
    categories
        Category names or patterns to merge.
    variables
        Variable arguments, optionally restricted to channels.
    variable_names
        Variable names without channel restrictions, used to select inputs.
    histograms_dir
        Directory with the per-dataset input histograms.
    output_file
        Existing output file, opened for update.
    systematics_cfg, systematics_fn_path
        The systematics settings and the path of the function returning the
        systematics, see `merge_histograms`.

    Returns
    -------
    int
        Number of written histograms.
    """
    # Load the input histograms of this pair and index them
    histograms = load_all(
        histograms_dir,
        campaigns=[campaign],
        channels=[channel],
        variables=variable_names,
        histogram_keys=_histogram_keys,
    )
    histograms_index = index_histograms_by_key(histograms)

    # Merge the histograms of this pair
    histograms_output = _merge_pair(
        inventory_factory_fn_path=inventory_factory_fn_path,
        inventory_factory_kwargs=inventory_factory_kwargs,
        campaign=campaign,
        channel=channel,
        categories=categories,
        variables=variables,
        histograms_index=histograms_index,
        systematics_cfg=systematics_cfg,
        systematics_fn_path=systematics_fn_path,
    )

    # Dump the histograms of this pair to the output file
    root_file = ROOT.TFile.Open(str(output_file), "UPDATE")
    try:
        _write_histograms(root_file, histograms_output)
    finally:
        root_file.Close()

    return len(histograms_output)


def _write_histograms(root_file: Any, histograms_output: dict[str, Any]):
    """Write the output histograms into their directories of the file."""
    for key, hist in histograms_output.items():
        # Split key into parts
        key_parts = key.split("/")

        # Set the histogram directory and move to this directory
        dir_name = "/".join(key_parts[:-1])
        directory = root_file.GetDirectory(dir_name)
        if not directory:
            directory = root_file.mkdir(dir_name)
        directory.cd()

        # Set the histogram name and title
        hist_name = key_parts[-1]
        hist.SetName(hist_name)
        hist.SetTitle(hist_name)

        # Write the histogram
        hist.Write()


def _merge_pair(
    inventory_factory_fn_path: str,
    inventory_factory_kwargs: dict[str, Any],
    campaign: str,
    channel: str,
    categories: list[str],
    variables: list[str],
    histograms_index: dict[tuple[str, str, str, str, str, str, str], Any],
    systematics_cfg: SystematicsConfig | None = None,
    systematics_fn_path: str | None = None,
) -> dict[str, Any]:
    """
    Merge the histograms of one campaign and channel.

    The variations of every process are given by `gen_variations`. The output
    contains `nominal`, the default variations (e.g. `fake_factors`) and, if
    systematics are enabled, `<syst>Up/Down`. Shifted variations that are
    composed with a default variation (`fake_factors-<syst>Up/Down`) only
    serve the estimation of the jet fakes and are not part of the output.

    A shifted histogram that is missing for a dataset is replaced by the
    nominal histogram of this dataset. Shifted histograms are only merged for
    the variables of `systematics_cfg.variables` (all if `None`). For the jet
    fakes the shifted histograms of the fake factor histogram stage are used,
    falling back to the nominal jet fakes with a warning.
    """
    # Store for the output histograms
    histograms_output = {}

    # Load the analysis inventory for this campaign and channel
    inventory = load_inventory(
        inventory_factory_fn_path,
        campaign,
        channel,
        **inventory_factory_kwargs,
    )

    # Get analysis config objects
    campaign_inst = inventory.campaign
    channel_inst = inventory.channel

    # Get the systematics of this campaign and channel
    systematics: list[Any] = []
    if systematics_cfg is not None and systematics_cfg.enabled:
        if not systematics_fn_path:
            raise ValueError(
                "Systematics are enabled, but the inventory does not define "
                "'systematics_fn'."
            )
        systematics = list(
            load_fn(systematics_fn_path)(campaign_inst, channel_inst)
        )

    # Processes and their datasets only depend on campaign and channel
    process_insts = list(gen_process_insts(inventory))
    dataset_insts = {
        process_inst.name: list(
            gen_dataset_insts(inventory, process=process_inst)
        )
        for process_inst in process_insts
        if process_inst.name != "jetfakes"  # TODO more generic
    }

    # Jet fakes shifts without a histogram, to warn once per shift
    warned_jetfakes_shifts: set[str] = set()

    for category_inst in gen_category_insts(channel_inst, categories):
        category = category_inst.name
        for variable_arg in variables:
            # Parse the variable name to extract the 'pure' name and the
            # channels the variable is restricted to (if any)
            variable, variable_channels = _parse_variable_name(variable_arg)
            if (
                variable_channels is not None
                and channel_inst.name not in variable_channels
            ):
                logger.debug(
                    f"Skipping variable {variable} in channel "
                    + channel_inst.name
                )
                continue

            # Get the variable instance
            variable_inst = inventory.variables.get(variable)

            # Shifted histograms only exist for the configured variables
            variable_is_shifted = (
                systematics_cfg is None
                or systematics_cfg.variables is None
                or variable in systematics_cfg.variables
            )

            logger.debug(
                "\n".join(
                    [
                        "Process histograms for",
                        f"    campaign:  {campaign_inst.name}",
                        f"    channel:   {channel_inst.name}",
                        f"    category:  {category_inst.name}",
                        f"    variable:  {variable_inst.name}",
                    ],
                ),
            )

            for process_inst in process_insts:
                # Skip processes that are not relevant for this category,
                # e.g. signals of other mass points in classifier categories
                if skip_process_in_category(category_inst, process_inst):
                    continue

                # Handle jetfakes histograms
                # TODO needs to be done more generic
                is_jetfakes = process_inst.name == "jetfakes"
                datasets = (
                    ["jetfakes"]
                    if is_jetfakes
                    else [d.name for d in dataset_insts[process_inst.name]]
                )

                # The variation names do not depend on the dataset of a
                # process (data and MC are never mixed within a process), so
                # the first dataset represents the process. The jet fakes
                # have no datasets.
                representative = (
                    dataset_insts[process_inst.name][0]
                    if not is_jetfakes and dataset_insts[process_inst.name]
                    else None
                )

                for variation_name, variation in gen_variations(
                    campaign_inst,
                    channel_inst,
                    category_inst,
                    process_inst,
                    representative,
                    systematics_cfg,
                    systematics,
                ):
                    is_shift = isinstance(variation, ShiftVariation)

                    # Shifts composed with a default variation, i.e.
                    # `fake_factors-<syst>Up`, only enter the jet fakes
                    if is_shift and variation.base is not None:
                        continue

                    # Shifted histograms exist for the configured variables
                    if is_shift and not variable_is_shifted:
                        continue

                    # Shifts that do not affect the process are not written,
                    # so that the fit gets no shape entry for them
                    if is_shift and not _shift_exists(
                        histograms_index,
                        campaign,
                        channel,
                        category,
                        process_inst.name,
                        datasets,
                        variable,
                        variation_name,
                    ):
                        continue

                    # Get the histogram of the process
                    if is_jetfakes:
                        hist = _get_jetfakes_histogram(
                            histograms_index,
                            campaign,
                            channel,
                            category,
                            process_inst.name,
                            variable,
                            variation_name,
                            is_shift,
                            warned_jetfakes_shifts,
                        )
                    else:
                        hist = _sum_datasets(
                            histograms_index,
                            campaign,
                            channel,
                            category,
                            process_inst.name,
                            datasets,
                            variable,
                            variation_name,
                            is_shift,
                        )

                    # Set canonical histogram name and put output
                    # histogram into the dictionary for later use
                    key = "/".join(
                        (
                            campaign,
                            channel,
                            category,
                            process_inst.name,
                            f"{variable_inst.name}__{variation_name}",
                        )
                    )
                    histograms_output[key] = hist

    return histograms_output


def _sum_datasets(
    index: dict[tuple[str, str, str, str, str, str, str], Any],
    campaign: str,
    channel: str,
    category: str,
    process: str,
    datasets: list[str],
    variable: str,
    variation: str,
    is_shift: bool,
):
    """
    Sum the histograms of the datasets of a process.

    For a shifted variation, the nominal histogram replaces the shifted
    histogram of the datasets that do not have it.
    """
    get = _get_shifted_input_histogram if is_shift else _get_input_histogram
    to_sum = [
        get(
            index,
            campaign=campaign,
            channel=channel,
            category=category,
            process=process,
            dataset=dataset,
            variable=variable,
            variation=variation,
        )
        for dataset in datasets
    ]
    return add_histograms([h.histogram for h in to_sum])


def _get_jetfakes_histogram(
    index: dict[tuple[str, str, str, str, str, str, str], Any],
    campaign: str,
    channel: str,
    category: str,
    process: str,
    variable: str,
    variation: str,
    is_shift: bool,
    warned: set[str],
):
    """
    Get the jet fakes histogram of a variation.

    The jet fakes are used as they are, without a copy, except for a shift
    that is missing. Then a copy of the nominal jet fakes is returned and a
    warning is logged once per shift (tracked in `warned`).
    """
    hist = _find_input_histogram(
        index,
        campaign,
        channel,
        category,
        process,
        process,
        variable,
        variation,
    )
    if hist is not None:
        return hist.histogram

    # A missing nominal histogram raises as for every other process
    if not is_shift:
        return _get_input_histogram(
            index,
            campaign,
            channel,
            category,
            process,
            process,
            variable,
            variation,
        ).histogram

    if variation not in warned:
        warned.add(variation)
        logger.warning(
            f"No jet fakes histogram for shift {variation} in campaign "
            + f"{campaign}, channel {channel}, the nominal jet fakes are "
            + "used instead. Run the fake factor histograms with the "
            + "systematics enabled."
        )
    nominal = _get_input_histogram(
        index,
        campaign,
        channel,
        category,
        process,
        process,
        variable,
        "nominal",
    )
    return nominal.histogram.Clone()
