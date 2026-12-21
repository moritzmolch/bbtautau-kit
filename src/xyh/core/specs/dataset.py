import itertools
import logging
import os
import re
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any

from omegaconf import DictConfig
from XRootD.client import FileSystem

from xyh.core.config import load_inventory
from xyh.core.config.util import gen_dataset_insts
from xyh.core.specs.specs import Dataset

# Get the logger for this module
logger = logging.getLogger(__name__)


def _get_files_per_chunk(dataset_inst) -> int | None:
    """
    Read the optional `files_per_chunk` aux entry of a dataset instance.

    Parameters
    ----------
    dataset_inst : order.Dataset
        The dataset instance.

    Returns
    -------
    int | None
        The number of main files per chunk, `None` if not set.

    Raises
    ------
    ValueError
        If the value is neither `None` nor a positive integer.
    """

    value = dataset_inst.x("files_per_chunk", None)
    if value is None:
        return None

    if not _is_valid_files_per_chunk(value):
        raise ValueError(
            f"Aux entry 'files_per_chunk' of dataset {dataset_inst.name} "
            f"must be a positive integer or None, got {value!r}."
        )
    return value


def _is_valid_files_per_chunk(value) -> bool:
    """Check that `value` is a positive integer number of files per chunk."""

    # Booleans are integers in Python, but no sensible chunk sizes
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def apply_default_files_per_chunk(
    dataset_specs: list[Dataset], files_per_chunk: int | None
) -> list[Dataset]:
    """
    Set a default `files_per_chunk` on dataset specs that do not define one.

    A `files_per_chunk` that a dataset defines itself (aux entry of the
    dataset) takes precedence over the default.

    Parameters
    ----------
    dataset_specs : list[Dataset]
        The dataset specs.

    files_per_chunk : int | None
        The default maximum number of main files per chunk. `None` leaves the
        specs unchanged.

    Returns
    -------
    list[Dataset]
        The dataset specs with the default applied.

    Raises
    ------
    ValueError
        If the default is neither `None` nor a positive integer.
    """

    if files_per_chunk is None:
        return list(dataset_specs)

    if not _is_valid_files_per_chunk(files_per_chunk):
        raise ValueError(
            "graph_processing.files_per_chunk must be a positive integer or "
            f"null, got {files_per_chunk!r}."
        )

    return [
        replace(spec, files_per_chunk=files_per_chunk)
        if spec.files_per_chunk is None
        else spec
        for spec in dataset_specs
    ]


def _check_friend_alignment(files: dict[str, list[str]], name: str) -> None:
    """
    Check that all friend file lists are aligned with the main file list.

    Friend trees are matched to the main tree by entry order, so each friend
    list must have the same length and the same file basenames in the same
    order as the main list. Empty friend lists are allowed, since friends
    without files are ignored when the input files are loaded.

    Parameters
    ----------
    files : dict[str, list[str]]
        The file lists of the dataset.

    name : str
        The dataset name for error messages.

    Raises
    ------
    ValueError
        If a non-empty friend list is not aligned with the main list.
    """

    main_names = [os.path.basename(f) for f in files["main"]]
    for key, friend_files in files.items():
        if key == "main" or len(friend_files) == 0:
            continue
        if len(friend_files) != len(main_names):
            raise ValueError(
                f"Cannot split dataset {name} into chunks: friend '{key}' "
                f"has {len(friend_files)} files, but the main tree has "
                f"{len(main_names)}."
            )
        friend_names = [os.path.basename(f) for f in friend_files]
        for i, (m, f) in enumerate(zip(main_names, friend_names, strict=True)):
            if m != f:
                raise ValueError(
                    f"Cannot split dataset {name} into chunks: file {i} of "
                    f"friend '{key}' is '{f}', but the main file is '{m}'."
                )


def split_dataset_spec(dataset_spec: Dataset) -> list[Dataset]:
    """
    Split a dataset spec into chunks of at most `files_per_chunk` main files.

    All file lists (main and friends) are sliced with the same indices. Empty
    friend lists stay empty in all chunks. If `files_per_chunk` is `None` or
    not smaller than the number of main files, the spec is returned unchanged.

    Parameters
    ----------
    dataset_spec : Dataset
        The dataset spec to split.

    Returns
    -------
    list[Dataset]
        The chunk specs, or `[dataset_spec]` if the dataset is not split.

    Raises
    ------
    ValueError
        If the dataset is split and a friend list is not aligned with the main
        list.
    """

    size = dataset_spec.files_per_chunk
    n_files = len(dataset_spec.files["main"])
    if size is None or size >= n_files:
        return [dataset_spec]

    _check_friend_alignment(dataset_spec.files, dataset_spec.dataset)

    # Slice all lists with the same indices
    starts = range(0, n_files, size)
    return [
        replace(
            dataset_spec,
            files={
                key: files[start : start + size] if files else []
                for key, files in dataset_spec.files.items()
            },
            chunk=(index, len(starts)),
        )
        for index, start in enumerate(starts)
    ]


@dataclass
class DatasetListing:
    """
    Result of listing the ntuple files of a dataset.

    Attributes
    ----------
    files : dict[str, list[str]]
        The file lists of the trees found, `main` first and then the friends.
        A tree is present as soon as one nick could be listed.

    complete : dict[str, bool]
        For each queried tree whether the listing of all nicks succeeded.
    """

    files: dict[str, list[str]]
    complete: dict[str, bool]


def select_friends(
    ntuple_friends: Iterable[str | dict[str, Any]],
    campaign_inst,
    channel_inst,
    dataset_inst,
) -> list[str]:
    """
    Select the friends that apply to a dataset.

    Friends given as dictionaries can be restricted to campaigns and channels
    and can exclude datasets by regular expressions that must match the
    beginning of the dataset name.

    Parameters
    ----------
    ntuple_friends : Iterable[str | dict[str, Any]]
        The friends of the configuration.

    campaign_inst : order.Campaign
        The campaign instance.

    channel_inst : order.Channel
        The channel instance.

    dataset_inst : order.Dataset
        The dataset instance.

    Returns
    -------
    list[str]
        The names of the selected friends in the order of the configuration.
    """

    selected = []
    for friend in ntuple_friends:
        # Plain names have no restrictions
        if not isinstance(friend, (dict, DictConfig)):
            selected.append(friend)
            continue

        name = friend.get("name")
        channels = friend.get("channels", None)
        campaigns = friend.get("campaigns", None)
        exclude_datasets = friend.get("exclude_datasets", [])
        if channels is not None and channel_inst.name not in channels:
            logger.debug(
                f"Skipping friend {name} for channel {channel_inst.name}"
            )
            continue
        if campaigns is not None and campaign_inst.name not in campaigns:
            logger.debug(
                f"Skipping friend {name} for campaign {campaign_inst.name}"
            )
            continue
        if any(re.match(p, dataset_inst.name) for p in exclude_datasets):
            logger.debug(
                f"Skipping friend {name} for dataset {dataset_inst.name}"
            )
            continue
        selected.append(name)
    return selected


def _list_root_files(fs, directory, xrootd_server: str):
    """
    List the ROOT files of a directory as XRootD URLs.

    Returns the status and the URLs, which are `None` if the listing failed.
    """

    status, listing = fs.dirlist(str(directory), timeout=30)
    if not status.ok:
        return status, None
    return status, [
        xrootd_server.rstrip("/")
        + "//"
        + str(directory / item.name).lstrip("/")
        for item in listing or []
        if item.name.endswith(".root")
    ]


def list_dataset_files(
    fs,
    campaign_inst,
    channel_inst,
    dataset_inst,
    xrootd_server,
    ntuple_base_dir,
    ntuple_tag,
    friends: list[str],
    trees: Collection[str] | None = None,
) -> DatasetListing:
    """
    List the main and friend files of a dataset, nick by nick.

    The file lists of all nicks are concatenated in the order of the nicks.
    The main files keep the order of the server, the files of a friend are
    sorted per nick. A nick whose main listing fails is skipped together with
    its friends. Failures are logged as warnings.

    Parameters
    ----------
    fs : XRootD.client.FileSystem
        The file system of the server.

    campaign_inst : order.Campaign
        The campaign instance.

    channel_inst : order.Channel
        The channel instance.

    dataset_inst : order.Dataset
        The dataset instance.

    xrootd_server : str
        The XRootD server URL.

    ntuple_base_dir : Path
        The base directory of the ntuples on the server.

    ntuple_tag : str
        The ntuple tag.

    friends : list[str]
        The names of the friends that apply to the dataset, see
        `select_friends`.

    trees : Collection[str] | None
        The trees to list (`main` or friend names). `None` lists all. If
        `main` is not listed, its listing is assumed to be complete for all
        nicks.

    Returns
    -------
    DatasetListing
        The file lists and whether the listing of each tree is complete.
    """

    campaign_short = f"{campaign_inst.x.year}{campaign_inst.x.postfix or ''}"
    query_main = trees is None or "main" in trees
    query_friends = [f for f in friends if trees is None or f in trees]

    files: dict[str, list[str]] = {}
    complete = dict.fromkeys(query_friends, True)
    if query_main:
        complete["main"] = True

    for nick in dataset_inst.x.nicks:
        logger.debug(f"Query files for nick {nick}")

        # Query main files
        main_dir = (
            ntuple_base_dir
            / ntuple_tag
            / "CROWNRun"
            / campaign_short
            / nick
            / channel_inst.name
        )
        if query_main:
            logger.debug(f"Query main files in directory {main_dir}")
            status, main_files = _list_root_files(fs, main_dir, xrootd_server)
            if main_files is None:
                logger.warning(
                    f"Failed to query main files for nick {nick} in dataset "
                    f"{dataset_inst.name} of channel {channel_inst.name} and "
                    f"campaign {campaign_inst.name}: {status}"
                )
                # The friends of this nick are skipped as well
                complete = dict.fromkeys(complete, False)
                continue
            files.setdefault("main", []).extend(main_files)

        # Query friend files
        for friend in query_friends:
            friend_dir = (
                ntuple_base_dir
                / ntuple_tag
                / "CROWNFriend"
                / friend
                / campaign_short
                / nick
                / channel_inst.name
            )
            status, friend_files = _list_root_files(
                fs, friend_dir, xrootd_server
            )
            if friend_files is None:
                logger.warning(
                    f"Failed to query friend files for nick {nick}, friend "
                    f"tag {friend} in dataset {dataset_inst.name} of channel "
                    f"{channel_inst.name} and campaign {campaign_inst.name}: "
                    f"{status}"
                )
                complete[friend] = False
                continue

            # Add friend to list of friends
            files.setdefault(friend, []).extend(sorted(friend_files))

    return DatasetListing(files=files, complete=complete)


def create_dataset_spec(
    campaign_inst,
    channel_inst,
    dataset_inst,
    xrootd_server,
    ntuple_base_dir,
    ntuple_tag,
    ntuple_friends: list[str | dict[str, Any]],
) -> Dataset:
    logger.debug(f"Create dataset spec {dataset_inst.name}")

    # Map tree types ('main' for main ntuple, friend key for friends) to the
    # corresponding lists of files
    listing = list_dataset_files(
        FileSystem(xrootd_server),
        campaign_inst,
        channel_inst,
        dataset_inst,
        xrootd_server,
        ntuple_base_dir,
        ntuple_tag,
        select_friends(
            ntuple_friends, campaign_inst, channel_inst, dataset_inst
        ),
    )

    return make_dataset_spec(
        campaign_inst, channel_inst, dataset_inst, listing.files
    )


def make_dataset_spec(
    campaign_inst, channel_inst, dataset_inst, files: dict[str, list[str]]
) -> Dataset:
    """Create the dataset spec of a dataset instance from its file lists."""

    dataset_spec = Dataset(
        campaign=campaign_inst.name,
        channel=channel_inst.name,
        dataset=dataset_inst.name,
        files=files,
        files_per_chunk=_get_files_per_chunk(dataset_inst),
    )
    logger.debug(f"Created ntuple spec {dataset_spec}")

    return dataset_spec


def iter_inventories(
    inventory_factory_fn_path: str,
    inventory_factory_kwargs: dict[str, Any],
    campaigns: list[str],
    channels: list[str],
) -> Iterator[Any]:
    """Load the inventory of each campaign and channel combination."""

    for campaign, channel in itertools.product(campaigns, channels):
        yield load_inventory(
            inventory_factory_fn_path,
            campaign,
            channel,
            **inventory_factory_kwargs,
        )


def create_dataset_specs(
    inventory_factory_fn_path: str,
    inventory_factory_kwargs: dict[str, Any],
    campaigns: list[str],
    channels: list[str],
    xrootd_server,
    ntuple_base_dir,
    ntuple_tag,
    ntuple_friends,
) -> list[Dataset]:
    # List of dataset specs
    dataset_specs = []

    for inventory in iter_inventories(
        inventory_factory_fn_path,
        inventory_factory_kwargs,
        campaigns,
        channels,
    ):
        # Get the campaign and channel instances
        campaign_inst = inventory.campaign
        channel_inst = inventory.channel

        logger.info(
            "\n".join(
                [
                    "Creating dataset specs",
                    f"    campaign:        {campaign_inst.name}",
                    f"    channel:         {channel_inst.name}",
                    f"    XRootD server:   {xrootd_server}",
                    f"    ntuple base dir: {ntuple_base_dir}",
                    f"    ntuple tag:      {ntuple_tag}",
                    f"    ntuple friends:  {ntuple_friends}",
                ],
            ),
        )

        # Create a dataset specification for each dataset
        dataset_specs_campaign_channel = []
        for dataset_inst in gen_dataset_insts(inventory):
            dataset_specs_campaign_channel.append(
                create_dataset_spec(
                    campaign_inst,
                    channel_inst,
                    dataset_inst,
                    xrootd_server,
                    ntuple_base_dir,
                    ntuple_tag,
                    ntuple_friends,
                )
            )
        dataset_specs.extend(dataset_specs_campaign_channel)

        logger.info(
            f"Created {len(dataset_specs_campaign_channel)} dataset specs"
        )

    return dataset_specs
