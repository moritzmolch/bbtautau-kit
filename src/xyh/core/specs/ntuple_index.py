"""
Stored discovery of ntuple files and shifted columns.

Listing the ntuple directories and reading the branches of remote files is slow
and its result only changes when the ntuples change. The results are stored in
one file per ntuple tag, campaign and channel and are reused until they are
refreshed explicitly. Each file holds one entry per dataset and tree (`main` or
the name of a friend) with the nicks, the file list and the shifted columns.
"""

import logging
import os
import time
from collections import defaultdict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xyh.core.config.util import gen_dataset_insts
from xyh.core.io import dump_json, load_json
from xyh.core.parallel import _process_pool
from xyh.core.specs import dataset as dataset_module
from xyh.core.specs.dataset import (
    iter_inventories,
    list_dataset_files,
    make_dataset_spec,
    select_friends,
)
from xyh.core.specs.shifts import (
    DatasetKey,
    ShiftColumns,
    list_branches,
    parse_shifted_branches,
)
from xyh.core.specs.specs import Dataset

logger = logging.getLogger(__name__)

# Version of the layout of the index files
INDEX_VERSION = 1

# Key of the main tree
MAIN_TREE = "main"

# Number of attempts to read a remote file
_FILE_ATTEMPTS = 3

# Pause between the attempts in seconds
_RETRY_PAUSE = 2.0

# Short XRootD timeouts (in seconds) for the workers that open remote files,
# instead of the defaults of several minutes
_XROOTD_ENV = {
    "NetXNG.RequestTimeout": "20",
    "NetXNG.ConnectionWindow": "10",
    "NetXNG.ConnectionRetry": "2",
    "NetXNG.StreamErrorWindow": "10",
}


@dataclass
class TreeEntry:
    """
    Stored discovery result of one tree of a dataset.

    Attributes
    ----------
    nicks : list[str]
        The nicks of the dataset the files were listed for, in order.

    files : list[str]
        The file URLs of all nicks.

    shift_columns : ShiftColumns | None
        The shifted quantities found in the first file, `None` if not queried
        yet.
    """

    nicks: list[str]
    files: list[str]
    shift_columns: ShiftColumns | None = None


# Entries of the trees of the datasets of one campaign and channel
DatasetTrees = dict[str, dict[str, TreeEntry]]


@dataclass
class NtupleDiscovery:
    """
    Result of `discover_ntuples`.

    Attributes
    ----------
    dataset_specs : list[Dataset]
        The dataset specs, one per dataset instance of the inventories.

    shift_columns : dict[DatasetKey, ShiftColumns] | None
        The shifted quantities of each non-data dataset, `None` if they were
        not queried.
    """

    dataset_specs: list[Dataset]
    shift_columns: dict[DatasetKey, ShiftColumns] | None


@dataclass
class _Item:
    """A unique dataset of a campaign and channel that is discovered."""

    campaign_inst: Any
    channel_inst: Any
    dataset_inst: Any
    nicks: list[str]
    friends: list[str]
    is_data: bool
    # Present trees, whether from the index or listed in this run
    trees: dict[str, TreeEntry] = field(default_factory=dict)
    # Trees from the index
    hits: set[str] = field(default_factory=set)
    # Trees listed in this run, and the ones of them that are complete
    listed: set[str] = field(default_factory=set)
    complete: set[str] = field(default_factory=set)


@dataclass
class _Group:
    """The datasets of one campaign and channel with their index file."""

    campaign_inst: Any
    channel_inst: Any
    insts: list[Any]
    items: dict[str, _Item]
    header: dict[str, Any]
    path: Path
    # Entries of the index file, which are all kept when writing
    stored: DatasetTrees


def index_file(
    index_dir: Path, ntuple_tag: str, campaign: str, channel: str
) -> Path:
    """Get the path of the index file of a campaign and channel."""

    return Path(index_dir) / ntuple_tag / f"{campaign}__{channel}.json.gz"


def _header(
    ntuple_tag: str,
    campaign: str,
    channel: str,
    xrootd_server: str,
    ntuple_base_dir: Path,
) -> dict[str, Any]:
    return {
        "version": INDEX_VERSION,
        "ntuple_tag": ntuple_tag,
        "campaign": campaign,
        "channel": channel,
        "xrootd_server": xrootd_server,
        "base_dir": str(ntuple_base_dir),
    }


def _entry_to_json(entry: TreeEntry) -> dict[str, Any]:
    shifts = entry.shift_columns
    return {
        "nicks": entry.nicks,
        "files": entry.files,
        "shift_columns": (
            None
            if shifts is None
            else {s: sorted(q) for s, q in sorted(shifts.items())}
        ),
    }


def _entry_from_json(data: dict[str, Any]) -> TreeEntry:
    shifts = data["shift_columns"]
    return TreeEntry(
        nicks=list(data["nicks"]),
        files=list(data["files"]),
        shift_columns=(
            None
            if shifts is None
            else {s: frozenset(q) for s, q in shifts.items()}
        ),
    )


def load_index(path: Path, header: dict[str, Any]) -> DatasetTrees:
    """
    Load the entries of an index file.

    Parameters
    ----------
    path : Path
        The index file.

    header : dict[str, Any]
        The expected header. If the stored header differs (e.g. another server
        or base directory), the index is treated as empty.

    Returns
    -------
    DatasetTrees
        The entries by dataset and tree, empty if the file does not exist or
        does not match.
    """

    if not path.exists():
        return {}

    data = load_json(path)
    for key, expected in header.items():
        if data.get(key) != expected:
            logger.warning(
                f"Ignoring ntuple index {path}: '{key}' is "
                f"{data.get(key)!r}, but the configuration has {expected!r}"
            )
            return {}

    return {
        dataset: {tree: _entry_from_json(e) for tree, e in trees.items()}
        for dataset, trees in data["datasets"].items()
    }


def save_index(
    path: Path, header: dict[str, Any], datasets: DatasetTrees
) -> None:
    """
    Write an index file atomically.

    The data is written to a temporary file in the same directory, which is
    then moved to the final path, so that readers never see partial files.

    Parameters
    ----------
    path : Path
        The index file.

    header : dict[str, Any]
        The header of the file.

    datasets : DatasetTrees
        The entries by dataset and tree.
    """

    data = {
        **header,
        "datasets": {
            dataset: {t: _entry_to_json(e) for t, e in sorted(trees.items())}
            for dataset, trees in sorted(datasets.items())
        },
    }

    # `dump_json` compresses depending on the suffix, which must be kept
    tmp = path.with_name(
        f"{path.name.removesuffix('.json.gz')}.tmp{os.getpid()}.json.gz"
    )
    try:
        dump_json(data, tmp)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _init_xrootd_worker() -> None:
    """Set short XRootD timeouts in a worker process."""

    import ROOT

    for name, value in _XROOTD_ENV.items():
        ROOT.gEnv.SetValue(name, value)


def _query_file(file: str) -> tuple[dict[str, list[str]] | None, str | None]:
    """
    Read the shifted quantities of a file, with retries.

    Returns the shifted quantities by shift and the error of the last attempt,
    of which one is `None`.
    """

    error = ""
    for attempt in range(_FILE_ATTEMPTS):
        if attempt:
            time.sleep(_RETRY_PAUSE)
        try:
            shifts = parse_shifted_branches(list_branches(file))
        except OSError as e:
            error = str(e)
            continue
        return {s: sorted(q) for s, q in shifts.items()}, None
    return None, error


def _query_files(
    files: list[str], num_workers: int
) -> dict[str, tuple[dict[str, list[str]] | None, str | None]]:
    """Read the shifted quantities of remote files in worker processes."""

    if not files:
        return {}

    logger.info(f"Querying the shifted columns of {len(files)} files")
    with _process_pool(
        min(num_workers, len(files)), initializer=_init_xrootd_worker
    ) as pool:
        futures = {pool.submit(_query_file, f): f for f in files}
        return {futures[f]: f.result() for f in as_completed(futures)}


def _list_item(item: _Item, missing: list[str], xrootd_server, base_dir, tag):
    """List the missing trees of an item with a new file system."""

    return list_dataset_files(
        dataset_module.FileSystem(xrootd_server),
        item.campaign_inst,
        item.channel_inst,
        item.dataset_inst,
        xrootd_server,
        base_dir,
        tag,
        item.friends,
        trees=missing,
    )


def _merge_shifts(trees: Iterable[TreeEntry]) -> ShiftColumns:
    merged: dict[str, set[str]] = defaultdict(set)
    for entry in trees:
        for shift, quantities in (entry.shift_columns or {}).items():
            merged[shift].update(quantities)
    return {shift: frozenset(q) for shift, q in merged.items()}


def discover_ntuples(
    inventory_factory_fn_path: str,
    inventory_factory_kwargs: dict[str, Any],
    campaigns: list[str],
    channels: list[str],
    xrootd_server: str,
    ntuple_base_dir: Path,
    ntuple_tag: str,
    ntuple_friends,
    index_dir: Path,
    query_shifts: bool = False,
    refresh: bool = False,
    num_workers: int = 8,
) -> NtupleDiscovery:
    """
    Discover the ntuple files and shifted columns using the stored index.

    Only entries that are missing from the index are queried: datasets and
    friends that are new, and datasets whose nicks changed. Complete results
    are stored. A listing in which a nick failed is used in this run but not
    stored. The files and shifted columns of the entries are the same as with
    `create_dataset_specs`.

    Parameters
    ----------
    inventory_factory_fn_path : str
        Path of the inventory factory function.

    inventory_factory_kwargs : dict[str, Any]
        Arguments of the inventory factory function.

    campaigns : list[str]
        The campaign names.

    channels : list[str]
        The channel names.

    xrootd_server : str
        The XRootD server URL.

    ntuple_base_dir : Path
        The base directory of the ntuples on the server.

    ntuple_tag : str
        The ntuple tag.

    ntuple_friends : list[str | dict[str, Any]]
        The friends, see `select_friends`.

    index_dir : Path
        The base directory of the index files.

    query_shifts : bool
        Whether to discover the shifted columns of non-data datasets.

    refresh : bool
        Whether to query all entries needed by this run again.

    num_workers : int
        Number of threads for directory listings and of processes for reading
        remote files.

    Returns
    -------
    NtupleDiscovery
        The dataset specs and, with `query_shifts`, the shifted columns.

    Raises
    ------
    RuntimeError
        If remote files could not be read after retries. The successful
        results are stored before.
    """

    ntuple_base_dir = Path(ntuple_base_dir)

    # Collect the unique datasets of each campaign and channel, in order
    groups = []
    for inventory in iter_inventories(
        inventory_factory_fn_path,
        inventory_factory_kwargs,
        campaigns,
        channels,
    ):
        campaign_inst, channel_inst = inventory.campaign, inventory.channel
        insts = list(gen_dataset_insts(inventory))
        items: dict[str, _Item] = {}
        for inst in insts:
            if inst.name not in items:
                items[inst.name] = _Item(
                    campaign_inst,
                    channel_inst,
                    inst,
                    nicks=list(inst.x.nicks),
                    friends=select_friends(
                        ntuple_friends, campaign_inst, channel_inst, inst
                    ),
                    is_data=bool(inst.is_data),
                )
        header = _header(
            ntuple_tag,
            campaign_inst.name,
            channel_inst.name,
            xrootd_server,
            ntuple_base_dir,
        )
        path = index_file(
            index_dir, ntuple_tag, campaign_inst.name, channel_inst.name
        )
        groups.append(
            _Group(
                campaign_inst,
                channel_inst,
                insts,
                items,
                header,
                path,
                load_index(path, header),
            )
        )

    # Use the stored trees and find out what has to be listed
    to_list: list[tuple[_Item, list[str]]] = []
    for group in groups:
        for item in group.items.values():
            # With a refresh, nothing of the index is used
            cached = (
                {} if refresh else group.stored.get(item.dataset_inst.name, {})
            )
            wanted = [MAIN_TREE, *item.friends]
            hits = [
                t
                for t in wanted
                if t in cached and cached[t].nicks == item.nicks
            ]
            # Without the main listing, friends cannot be used safely, since
            # a nick that failed in the main tree skips its friends
            if MAIN_TREE not in hits:
                hits = []
            for tree in hits:
                item.trees[tree] = cached[tree]
                item.hits.add(tree)
            missing = [t for t in wanted if t not in hits]
            if missing and item.nicks:
                to_list.append((item, missing))

    # List the missing trees
    if to_list:
        logger.info(f"Listing the ntuple files of {len(to_list)} datasets")
        with ThreadPoolExecutor(max_workers=num_workers) as pool:
            futures = {
                pool.submit(
                    _list_item,
                    item,
                    missing,
                    xrootd_server,
                    ntuple_base_dir,
                    ntuple_tag,
                ): item
                for item, missing in to_list
            }
            for future in as_completed(futures):
                item = futures[future]
                listing = future.result()
                item.listed.update(listing.complete)
                item.complete.update(
                    t for t, c in listing.complete.items() if c
                )
                for tree, files in listing.files.items():
                    item.trees[tree] = TreeEntry(item.nicks, files)
    else:
        logger.info("All ntuple listings are in the index")

    # Query the shifted columns of the trees that have none
    failures: list[str] = []
    changed_shifts: set[int] = set()
    if query_shifts:
        pending: dict[str, list[tuple[_Item, str]]] = defaultdict(list)
        for group in groups:
            for item in group.items.values():
                if item.is_data:
                    continue
                for tree, entry in item.trees.items():
                    if entry.shift_columns is not None:
                        continue
                    changed_shifts.add(id(item))
                    if entry.files:
                        pending[entry.files[0]].append((item, tree))
                    else:
                        entry.shift_columns = {}
        results = _query_files(list(pending), num_workers)
        for file, users in pending.items():
            shifts, error = results[file]
            for item, tree in users:
                if shifts is None:
                    failures.append(
                        f"{item.campaign_inst.name} {item.channel_inst.name} "
                        f"{item.dataset_inst.name} ({tree}): {file}: {error}"
                    )
                else:
                    item.trees[tree].shift_columns = {
                        s: frozenset(q) for s, q in shifts.items()
                    }

    # Store the complete results
    for group in groups:
        datasets = dict(group.stored)
        changed = False
        for item in group.items.values():
            name = item.dataset_inst.name
            trees = dict(datasets.get(name, {}))
            for tree in item.listed:
                trees.pop(tree, None)
                changed = True
            for tree in item.listed & item.complete:
                if tree in item.trees:
                    trees[tree] = item.trees[tree]
            for tree in item.hits:
                trees[tree] = item.trees[tree]
            if id(item) in changed_shifts:
                changed = True
            if trees:
                datasets[name] = trees
            else:
                datasets.pop(name, None)
        if changed:
            save_index(group.path, group.header, datasets)

    if failures:
        raise RuntimeError(
            "Cannot read the shifted columns of "
            f"{len(failures)} dataset trees after {_FILE_ATTEMPTS} attempts "
            "(the other results are stored):\n" + "\n".join(failures)
        )

    # Create the specs and collect the shifted columns
    dataset_specs: list[Dataset] = []
    shift_columns: dict[DatasetKey, ShiftColumns] | None = (
        {} if query_shifts else None
    )
    for group in groups:
        campaign_inst, channel_inst = group.campaign_inst, group.channel_inst
        for inst in group.insts:
            item = group.items[inst.name]
            order = [MAIN_TREE, *item.friends]
            dataset_specs.append(
                make_dataset_spec(
                    campaign_inst,
                    channel_inst,
                    inst,
                    {
                        t: list(item.trees[t].files)
                        for t in order
                        if t in item.trees
                    },
                )
            )
            if shift_columns is not None and not item.is_data:
                shift_columns[
                    (campaign_inst.name, channel_inst.name, inst.name)
                ] = _merge_shifts(item.trees.values())

    return NtupleDiscovery(dataset_specs, shift_columns)
