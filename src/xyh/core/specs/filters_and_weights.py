import itertools
import logging
from fnmatch import fnmatch
from typing import Any

from xyh.core.config import load_fn, load_inventory
from xyh.core.config.util import (
    gen_category_insts,
    gen_process_and_dataset_insts,
    skip_process_in_category,
)
from xyh.core.specs.specs import Filter, FiltersAndWeights, Weight
from xyh.filters import DEFERRED_FILTERS
from xyh.variations import default_variations  # TODO load dynamically

# Set up logger for this module
logger = logging.getLogger(__name__)


def _create_filter(name: str, expression: str) -> Filter:
    """
    Create a filter spec, marking it as deferred if its name matches one of the
    patterns in `DEFERRED_FILTERS`.

    Parameters
    ----------
    name : str
        The name of the filter.

    expression : str
        The expression of the filter.

    Returns
    -------
    Filter
        The filter spec.
    """

    deferred = any(fnmatch(name, p) for p in DEFERRED_FILTERS)
    return Filter(name=name, expression=expression, deferred=deferred)


def create_filters_and_weights_spec(
    campaign_inst,
    channel_inst,
    category_inst,
    dataset_inst,
    process_inst,
    filters_fn,
    weights_fn,
):
    # List of all specs for this context
    filters_and_weights_specs = []

    # Create the filter and weight classes
    filters_class = filters_fn(
        campaign_inst=campaign_inst,
        channel_inst=channel_inst,
        category_inst=category_inst,
        dataset_inst=dataset_inst,
        process_inst=process_inst,
    )
    weights_class = weights_fn(
        campaign_inst=campaign_inst,
        channel_inst=channel_inst,
        category_inst=category_inst,
        dataset_inst=dataset_inst,
        process_inst=process_inst,
    )

    # Get the nominal filter and weight expression dictionaries
    filters = filters_class.nominal()
    weights = weights_class.nominal()

    # Create the selection and weight specs and append them to the
    # global list
    logger.debug(
        "\n".join(
            [
                "Created filters and weights",
                f"    filters:    {filters}",
                f"    weights:    {weights}",
            ],
        ),
    )

    # Shared arguments between all variations
    shared_kwargs = {
        "campaign": campaign_inst.name,
        "channel": channel_inst.name,
        "category": category_inst.name,
        "process": process_inst.name,
        "dataset": dataset_inst.name,
    }

    # Add nominal specs
    filters_and_weights_specs.append(
        FiltersAndWeights(
            **shared_kwargs,
            variation="nominal",
            filters=[_create_filter(k, v) for k, v in filters.items()],
            weights=[Weight(name=k, expression=v) for k, v in weights.items()],
        )
    )

    for variation_class in default_variations:
        # Create the variation object for this context
        variation = variation_class(
            campaign_inst=campaign_inst,
            channel_inst=channel_inst,
            category_inst=category_inst,
            dataset_inst=dataset_inst,
            process_inst=process_inst,
        )

        # Check if this variation is applicable for this context
        if variation.skip():
            logger.debug(
                f"Skipping variation {variation.name} for this context"
            )
            continue

        # Create varied filter and weight expressions
        varied_filters, varied_weights = variation.apply(filters, weights)

        # Add the varied specs to the global list
        filters_and_weights_specs.append(
            FiltersAndWeights(
                **shared_kwargs,
                variation=variation.name,
                filters=[
                    _create_filter(k, v) for k, v in varied_filters.items()
                ],
                weights=[
                    Weight(name=k, expression=v)
                    for k, v in varied_weights.items()
                ],
            )
        )

    return filters_and_weights_specs


def create_filters_and_weights_specs(
    inventory_factory_fn_path: str,
    inventory_factory_kwargs: dict[str, Any],
    filters_fn_path: str,
    weights_fn_path: str,
    campaigns: list[str],
    channels: list[str],
    categories: list[str],
):
    # Load the filter and weight functions dynamically
    filters_fn = load_fn(filters_fn_path)
    weights_fn = load_fn(weights_fn_path)

    # Container of  filters and weights specs for each context
    filters_and_weights_specs = []

    for campaign, channel in itertools.product(campaigns, channels):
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

        # Iterate through categories of this channel
        for category_inst in gen_category_insts(channel_inst, categories):
            # Create the selection and weight specs and append them to the
            # global list
            logger.debug(
                "\n".join(
                    [
                        "Creating selection specs for",
                        f"    campaign: {campaign_inst.name}",
                        f"    channel:  {channel_inst.name}",
                        f"    category: {category_inst.name}",
                    ],
                ),
            )

            # List of all specs for this context
            filters_and_weights_specs_category = []

            # Iterate through all processes and datasets of a process set
            for process_inst, dataset_inst in gen_process_and_dataset_insts(
                inventory
            ):
                # Check if process is going to be skipped
                if skip_process_in_category(category_inst, process_inst):
                    continue

                # Add filters and weights for this configuration
                filters_and_weights_specs_category.extend(
                    create_filters_and_weights_spec(
                        campaign_inst,
                        channel_inst,
                        category_inst,
                        dataset_inst,
                        process_inst,
                        filters_fn,
                        weights_fn,
                    )
                )
            filters_and_weights_specs.extend(filters_and_weights_specs_category)

            logger.info(
                f"Added {len(filters_and_weights_specs_category)} filters and "
                + "weights specs"
            )

    return filters_and_weights_specs
