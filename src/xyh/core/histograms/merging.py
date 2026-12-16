import logging
import multiprocessing
import traceback
from itertools import product
from pathlib import Path
from time import time
from typing import Any

import ROOT

from xyh.core.config import load_inventory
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

# TODO make this more generic
from xyh.variations import default_variations

# Set up logging
logger = logging.getLogger(__name__)

# Histogram keys shared with the child processes, set by `merge_histograms`
_histogram_keys: dict[str, list[str]] | None = None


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
    key = (campaign, channel, category, variable, variation, process, dataset)
    if key not in index:
        raise ValueError(
            "No matching histogram found for campaign "
            + f"{campaign}, channel {channel}, category {category}, process "
            + f"{process}, dataset {dataset}, variable {variable}, variation "
            + variation
        )
    return index[key]


def merge_histograms(
    inventory_factory_fn_path: str,
    inventory_factory_kwargs: dict[str, Any],
    campaigns: list[str],
    channels: list[str],
    categories: list[str],
    variables: list[str],
    histograms_dir: Path,
    output_file: Path,
):
    global _histogram_keys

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
) -> dict[str, Any]:
    """Merge the histograms of one campaign and channel."""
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

    # Processes and their datasets only depend on campaign and channel
    process_insts = list(gen_process_insts(inventory))
    dataset_names = {
        process_inst.name: [
            d.name for d in gen_dataset_insts(inventory, process=process_inst)
        ]
        for process_inst in process_insts
        if process_inst.name != "jetfakes"  # TODO more generic
    }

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

                for variation_class in ["nominal"] + default_variations:
                    # Get information from the variation
                    variation_name = "nominal"
                    if not isinstance(variation_class, str):
                        variation = variation_class(
                            campaign_inst=campaign_inst,
                            channel_inst=channel_inst,
                            category_inst=category_inst,
                            process_inst=process_inst,
                        )
                        variation_name = variation_class.name

                        # Check if this process is skipped
                        if variation.skip():
                            continue

                    # Handle jetfakes histograms
                    # TODO needs to be done more generic
                    if process_inst.name == "jetfakes":  # TODO more generic
                        to_sum_names = [process_inst.name]
                    else:
                        to_sum_names = dataset_names[process_inst.name]

                    # Get the input histograms of all datasets
                    to_sum = [
                        _get_input_histogram(
                            histograms_index,
                            campaign=campaign,
                            channel=channel,
                            category=category,
                            process=process_inst.name,
                            dataset=dataset,
                            variable=variable,
                            variation=variation_name,
                        )
                        for dataset in to_sum_names
                    ]

                    # Get the summed histogram. Jetfakes are used as they
                    # are, without a copy.
                    if process_inst.name == "jetfakes":
                        hist = to_sum[0].histogram
                    else:
                        hist = add_histograms([h.histogram for h in to_sum])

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
