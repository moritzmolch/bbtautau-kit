import os
from dataclasses import dataclass
from importlib import import_module
from typing import Any

from omegaconf import DictConfig, ListConfig, OmegaConf
from order import Campaign, Channel, UniqueObjectIndex

from ._process_set import ProcessSet


@dataclass
class Inventory:
    """
    Inventory of analysis objects for a given campaign and channel.
    """

    campaign: Campaign
    channel: Channel
    processes: UniqueObjectIndex  # UniqueObjectIndex[Process]
    variables: UniqueObjectIndex  # UniqueObjectIndex[Variable]
    process_datasets_map: dict[str, list[str]]
    process_set: ProcessSet


# Inventories created by `load_inventory`, keyed by the factory function path,
# the campaign, the channel and the frozen keyword arguments
_inventory_cache: dict[tuple, "Inventory"] = {}


def _freeze(value: Any) -> Any:
    """
    Convert a value into a hashable canonical form.

    Parameters
    ----------
    value : Any
        A (nested) value, possibly containing `DictConfig` and `ListConfig`
        objects, dictionaries, lists, tuples and sets.

    Returns
    -------
    Any
        A hashable representation. Dictionaries become sorted tuples of
        key-value pairs, sequences become tuples and sets become sorted
        tuples. Other values are returned unchanged.
    """

    if isinstance(value, (DictConfig, ListConfig)):
        value = OmegaConf.to_container(value, resolve=True)
    if isinstance(value, dict):
        return tuple(sorted((str(k), _freeze(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted(_freeze(v) for v in value))
    return value


def clear_inventory_cache() -> None:
    """
    Clear the inventories memoized by `load_inventory`.
    """

    _inventory_cache.clear()


def load_inventory(
    factory_fn_path: str,
    campaign: str,
    channel: str,
    **kwargs,
) -> Inventory:
    """
    Load the inventory of analysis objects for a given campaign and channel.

    The factory function specified by `factory_fn_path` is expected to take
    a campaign and a channel name as arguments and to return an `Inventory`
    object.

    Parameters
    ----------
    factory_fn_path : str
        Python module path to the factory function that creates the inventory.

    campaign : str
        The campaign for which to load the inventory.

    channel : str
        The channel for which to load the inventory.

    Returns
    -------
    Inventory
        The inventory of analysis objects. Inventories are memoized by the
        factory function path, campaign, channel and keyword arguments, so
        that repeated calls return the same object, which must not be
        modified by the callers.
    """

    # Look up the inventory, skipping the cache if the arguments cannot be
    # frozen into a hashable key. The environment variables that select the
    # analysis profile and the sample database are part of the key.
    key = (
        factory_fn_path,
        campaign,
        channel,
        _freeze(kwargs),
        os.environ.get("XYH_PROFILE"),
        os.environ.get("XYH_SAMPLE_DATABASE"),
    )
    try:
        cached = _inventory_cache.get(key)
    except TypeError:
        key, cached = None, None
    if cached is not None:
        return cached

    # Import the factory function
    parts = factory_fn_path.split(".")
    module_str, inst_str = ".".join(parts[:-1]), parts[-1]
    module_str = import_module(module_str)
    factory_fn = getattr(module_str, inst_str)

    # Execute the inventory factory function to get the inventory
    inventory = factory_fn(campaign, channel, **kwargs)
    if key is not None:
        _inventory_cache[key] = inventory

    return inventory


def load_fn(
    fn_path: str,
    **kwargs,
) -> Any:
    # Import the factory function
    parts = fn_path.split(".")
    module_str, inst_str = ".".join(parts[:-1]), parts[-1]
    module_str = import_module(module_str)
    fn = getattr(module_str, inst_str)

    return fn
