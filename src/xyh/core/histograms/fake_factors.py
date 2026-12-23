import hashlib
import json
import logging
from itertools import chain, product
from pathlib import Path
from typing import Any

import ROOT

from xyh.config.systematics import SystematicsConfig
from xyh.core.config import load_fn, load_inventory
from xyh.core.config.util import gen_category_insts, gen_dataset_insts
from xyh.core.histograms.util import (
    TH1Wrapper,
    add_histograms,
    filter_histograms,
    index_histograms,
    load_all,
)
from xyh.core.io import dump_json, load_json
from xyh.core.specs.binning import _parse_variable_name
from xyh.core.systematics import gen_variations

logger = logging.getLogger(__name__)

# Name of the variation of the application region with the fake factor weight
_FAKE_FACTORS = "fake_factors"


def _sum_domain(
    histograms_index: dict[tuple[str, str, str, str, str], list[TH1Wrapper]],
    campaign: str,
    channel: str,
    category: str,
    variable: str,
    datasets: list[tuple[str, str]],
    variation: str,
):
    """
    Sum the fake factor histograms of the datasets of one domain.

    Parameters
    ----------
    histograms_index
        The histograms by campaign, channel, category, variable and variation.

    datasets
        The (process, dataset) pairs to sum.

    variation
        The variation to sum, either `fake_factors` or a shifted variation
        `fake_factors-<syst>Up/Down`. A dataset without the shifted histogram
        contributes its `fake_factors` histogram, since the creation of the
        specs skips shifts that change nothing for the dataset. A missing
        `fake_factors` histogram raises a `ValueError`.
    """

    to_sum = []
    for process, dataset in datasets:
        hist = None
        for name in dict.fromkeys((variation, _FAKE_FACTORS)):
            group = histograms_index.get(
                (campaign, channel, category, variable, name), []
            )
            hist = next(
                filter_histograms(group, process=process, dataset=dataset),
                None,
            )
            if hist is not None:
                break
        if hist is None:
            raise ValueError(
                "No matching histogram found for campaign "
                + f"{campaign}, channel {channel}, category {category}, "
                + f"process {process}, dataset {dataset}, variable "
                + f"{variable}, variation {_FAKE_FACTORS}"
            )
        to_sum.append(hist.histogram)
    return add_histograms(to_sum)


def _has_shifted_histograms(
    histograms_index: dict[tuple[str, str, str, str, str], list[TH1Wrapper]],
    campaign: str,
    channel: str,
    category: str,
    variable: str,
    datasets: list[tuple[str, str]],
    shift: str,
) -> bool:
    """
    Check whether any dataset of a domain has a fake factor histogram of a
    shift in either direction.

    Parameters
    ----------
    shift
        The shift name with direction, e.g. `CMS_pileup_2024Up`.
    """

    name = shift.removesuffix("Up").removesuffix("Down")
    for direction in ("Up", "Down"):
        group = histograms_index.get(
            (
                campaign,
                channel,
                category,
                variable,
                f"{_FAKE_FACTORS}-{name}{direction}",
            ),
            [],
        )
        for process, dataset in datasets:
            matches = filter_histograms(group, process=process, dataset=dataset)
            if next(matches, None) is not None:
                return True
    return False


def run_fake_factor_histograms(
    inventory_factory_fn_path: str,
    inventory_factory_kwargs: dict[str, Any],
    campaigns: list[str],
    channels: list[str],
    categories: list[str],
    variables: list[str],
    histograms_dir: Path,
    systematics_cfg: SystematicsConfig | None = None,
    systematics_fn_path: str | None = None,
):
    """
    Create the jet fakes histograms from the fake factor-weighted histograms.

    The nominal jet fakes histogram is the fake factor-weighted data minus the
    fake factor-weighted non-jet fakes backgrounds. If systematics are
    enabled, the jet fakes get a histogram `<variable>__<syst>Up/Down` for
    every shift of the jet fakes process (see `gen_variations`): the nominal
    fake factor-weighted data minus the backgrounds of the shifted variation
    `fake_factors-<syst>Up/Down`. Datasets without the shifted histogram
    contribute their `fake_factors` histogram. Shifted histograms are only
    created for the variables of `systematics_cfg.variables` (all if `None`).

    Parameters
    ----------
    inventory_factory_fn_path, inventory_factory_kwargs
        The inventory factory function and its arguments.

    campaigns, channels, categories, variables
        The campaigns, channels, category patterns and variables.

    histograms_dir : Path
        Directory with the per-dataset histograms, to which the jet fakes
        file is added.

    systematics_cfg : SystematicsConfig | None
        The systematics settings. `None` or disabled creates only the
        nominal jet fakes.

    systematics_fn_path : str | None
        Path of the function returning the systematics of a campaign and
        channel. Required if systematics are enabled.

    Raises
    ------
    ValueError
        If systematics are enabled without `systematics_fn_path`.
    """
    # Systematics function, only needed if the shifts are enabled
    enabled = systematics_cfg is not None and systematics_cfg.enabled
    systematics_fn = None
    if enabled:
        if not systematics_fn_path:
            raise ValueError(
                "Systematics are enabled, but the inventory does not define "
                "'systematics_fn'."
            )
        systematics_fn = load_fn(systematics_fn_path)

    # Load only the fake factor histograms and index them once, since
    # scanning the full list for every category is prohibitively slow
    histograms = load_all(
        histograms_dir,
        variations=None if enabled else [_FAKE_FACTORS],
        variation_patterns=(
            [_FAKE_FACTORS, f"{_FAKE_FACTORS}-*"] if enabled else None
        ),
    )
    histograms_index = index_histograms(histograms)

    # Store for the output histograms
    histograms_output = {}

    for campaign, channel in product(campaigns, channels):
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
        process_set = inventory.process_set

        # Get the jet fakes process
        jetfakes_processes = [
            p
            for s in process_set.backgrounds
            for p in s.processes
            if p == "jetfakes"
        ]
        if len(jetfakes_processes) == 0:
            logger.info(
                f"Skip campaign {campaign}, channel {channel} because no jet "
                + "fakes process is defined"
            )
            continue
        elif len(jetfakes_processes) >= 2:
            raise RuntimeError(
                "More than one jet fakes process is defined in the inventory"
            )
        jetfakes_process_inst = inventory.processes.get(jetfakes_processes[0])

        # Get data and non-jet fake background processes to subtract
        data_processes = list(
            chain.from_iterable(p.processes for p in process_set.data)
        )
        non_jetfakes_processes = list(
            chain.from_iterable(
                p.processes
                for p in process_set.backgrounds
                if p.name != "jetfakes"
            )
        )

        # Log message with the processes used for fake factor histogram
        # production
        logger.debug(
            "\n".join(
                [
                    "Consider process classes for fake factor histogram production:",
                    f"    data:                     {data_processes}",
                    f"    non-jet fakes background: {non_jetfakes_processes}",
                    f"    jet fakes:                {jetfakes_process_inst.name}",
                ],
            ),
        )

        # Systematics of this campaign and channel
        systematics = (
            list(systematics_fn(campaign_inst, channel_inst))
            if systematics_fn is not None
            else []
        )

        for category_inst in gen_category_insts(channel_inst, categories):
            category = category_inst.name

            # Shifts of the jet fakes, which have no datasets. The names do
            # not depend on the variable.
            shift_names = (
                []
                if not enabled
                else [
                    name
                    for name, _ in gen_variations(
                        campaign_inst,
                        channel_inst,
                        category_inst,
                        jetfakes_process_inst,
                        None,
                        systematics_cfg,
                        systematics,
                    )
                    if name != "nominal"
                ]
            )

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
                            "Produce fake factor histogram for",
                            f"    campaign:  {campaign_inst.name}",
                            f"    channel:   {channel_inst.name}",
                            f"    category:  {category_inst.name}",
                            f"    variable:  {variable_inst.name}",
                        ],
                    ),
                )

                # Datasets of the data and the non-jet fakes backgrounds
                domains = {
                    domain: [
                        (process, dataset_inst.name)
                        for process in process_list
                        for dataset_inst in gen_dataset_insts(
                            inventory, process=process
                        )
                    ]
                    for domain, process_list in [
                        ("data", data_processes),
                        ("non_jetfakes", non_jetfakes_processes),
                    ]
                }

                # Sum the histograms for the data and the non-jet fakes
                # backgrounds separately
                hist_data = _sum_domain(
                    histograms_index,
                    campaign,
                    channel,
                    category,
                    variable,
                    domains["data"],
                    _FAKE_FACTORS,
                )

                # Subtract fake factor-weighted backgrounds from fake
                # factor-weighted data in application region and rename the
                # histogram to the jet fakes process name. Shifted
                # backgrounds give the shifted jet fakes, with the same
                # nominal data.
                variations = ["nominal"]
                if variable_is_shifted:
                    variations += shift_names
                for variation in variations:
                    # Shifts that change none of the backgrounds do not
                    # affect the jet fakes and are not written
                    if variation != "nominal" and not _has_shifted_histograms(
                        histograms_index,
                        campaign,
                        channel,
                        category,
                        variable,
                        domains["non_jetfakes"],
                        variation,
                    ):
                        continue
                    hist_non_jetfakes = _sum_domain(
                        histograms_index,
                        campaign,
                        channel,
                        category,
                        variable,
                        domains["non_jetfakes"],
                        (
                            _FAKE_FACTORS
                            if variation == "nominal"
                            else f"{_FAKE_FACTORS}-{variation}"
                        ),
                    )
                    hist_fake_factor = hist_data.Clone()
                    hist_fake_factor.Add(hist_non_jetfakes, -1)

                    # Set canonical histogram name and put output histogram
                    # into global dictionary for later use
                    key = "/".join(
                        (
                            campaign,
                            channel,
                            category,
                            jetfakes_process_inst.name,
                            jetfakes_process_inst.name,
                            f"{variable_inst.name}__{variation}",
                        )
                    )
                    histograms_output[key] = hist_fake_factor

    # Construct output file path with a "pseudo-hash" based on the input
    # parameters
    jetfakes_hash = hashlib.sha256(
        json.dumps(sorted(histograms_output.keys())).encode()
    ).hexdigest()
    output_file = histograms_dir / f"histograms_{jetfakes_hash}.root"

    # Put all histograms into a single output file
    if not output_file.parent.exists():
        output_file.parent.mkdir(parents=True)
        logger.debug(f"Created directory {output_file.parent}")

    # Dump the histogram to the output file
    root_file = ROOT.TFile.Open(str(output_file), "RECREATE")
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

    root_file.Close()
    logger.info(f"Wrote fake factor histograms to {output_file}")

    # Update histogram keys file
    histogram_keys_file = histograms_dir / "histogram_keys.json.gz"
    histogram_keys = load_json(histogram_keys_file)
    histogram_keys.update({output_file.name: sorted(histograms_output.keys())})
    dump_json(histogram_keys, histogram_keys_file)
    logger.info(f"Updated histogram keys file {histogram_keys_file}")
