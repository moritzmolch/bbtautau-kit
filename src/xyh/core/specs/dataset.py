import itertools
import logging
import os
import re
from dataclasses import replace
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

    # Get the campaign's short handle
    campaign_short = f"{campaign_inst.x.year}{campaign_inst.x.postfix or ''}"

    # Create the XRootD file system
    fs = FileSystem(xrootd_server)

    # Map tree types ('main' for main ntuple, friend key for friends) to the
    # corresponding lists of files. The file lists should be sorted
    # alphabetically to ensure that the correct files are linked together when
    # attaching friends to the main tree.
    files: dict[str, list[str]] = {}

    # Iterate through all nicks of the dataset and concatenate file lists
    for nick in dataset_inst.x.nicks:
        logger.debug(f"Query files for nick {nick}")

        # Query main files
        main_files_channel_dir = (
            ntuple_base_dir
            / ntuple_tag
            / "CROWNRun"
            / campaign_short
            / nick
            / channel_inst.name
        )
        logger.debug(f"Query main files in directory {main_files_channel_dir}")
        status, listing = fs.dirlist(str(main_files_channel_dir), timeout=30)
        if not status.ok:
            logger.warning(
                f"Failed to query main files for nick {nick} in dataset "
                f"{dataset_inst.name} of channel {channel_inst.name} and "
                f"campaign {campaign_inst.name}: {status}"
            )
            continue

        # Iterate through the listing
        _files = []
        for item in listing or []:
            if item.name.endswith(".root"):
                _files.append(
                    xrootd_server.rstrip("/")
                    + "//"
                    + str(main_files_channel_dir / item.name).lstrip("/")
                )

        # Extend main file list with files from this nick
        files.setdefault("main", []).extend(_files)

        # Query friend files
        for friend in ntuple_friends:
            # Check if the friend is a dict with a name and channels
            if isinstance(friend, (dict, DictConfig)):
                friend_name = friend.get("name")
                friend_campaigns = friend.get("campaigns", None)
                friend_channels = friend.get("channels", None)
                friend_exclude_datasets = friend.get("exclude_datasets", [])
                skip_friend = False
                if (
                    friend_channels is not None
                    and channel_inst.name not in friend_channels
                ):
                    logger.debug(
                        f"Skipping friend {friend_name} for channel {channel_inst.name}"
                    )
                    skip_friend = True
                if (
                    friend_campaigns is not None
                    and campaign_inst.name not in friend_campaigns
                ):
                    logger.debug(
                        f"Skipping friend {friend_name} for campaign {campaign_inst.name}"
                    )
                    skip_friend = True
                for exclude_dataset in friend_exclude_datasets:
                    if re.match(exclude_dataset, dataset_inst.name):
                        logger.debug(
                            f"Skipping friend {friend_name} for dataset {dataset_inst.name}"
                        )
                        skip_friend = True
                        break
                if skip_friend:
                    continue
                friend = friend_name

            friend_files_channel_dir = (
                ntuple_base_dir
                / ntuple_tag
                / "CROWNFriend"
                / friend
                / campaign_short
                / nick
                / channel_inst.name
            )
            status, listing = fs.dirlist(
                str(friend_files_channel_dir),
                timeout=30,
            )
            if not status.ok:
                logger.warning(
                    f"Failed to query friend files for nick {nick}, friend tag {friend} in dataset "
                    f"{dataset_inst.name} of channel {channel_inst.name} and "
                    f"campaign {campaign_inst.name}: {status}"
                )
                continue

            _files = []
            for item in listing or []:
                if item.name.endswith(".root"):
                    _files.append(
                        xrootd_server.rstrip("/")
                        + "//"
                        + str(friend_files_channel_dir / item.name).lstrip("/")
                    )
            _files.sort()

            # Add friend to list of friends
            files.setdefault(friend, []).extend(_files)

    # Create the dataset specs
    dataset_spec = Dataset(
        campaign=campaign_inst.name,
        channel=channel_inst.name,
        dataset=dataset_inst.name,
        files=files,
        files_per_chunk=_get_files_per_chunk(dataset_inst),
    )
    logger.debug(f"Created ntuple spec {dataset_spec}")

    return dataset_spec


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

    for campaign, channel in itertools.product(campaigns, channels):
        # Load the analysis inventory for this campaign and channel
        inventory = load_inventory(
            inventory_factory_fn_path,
            campaign,
            channel,
            **inventory_factory_kwargs,
        )

        # Get the campaign and channel instances, and load the process-datasets
        # map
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
