import logging
from collections import defaultdict
from collections.abc import Iterable

logger = logging.getLogger(__name__)

# Name of the tree of the main ntuples and of the friends
_TREE_NAME = "ntuple"

# Key of a dataset in the result of `discover_ntuples`
DatasetKey = tuple[str, str, str]

# Shifted quantities of a dataset by shift with direction (e.g.
# `"CMS_pileup_2024Up"`)
ShiftColumns = dict[str, frozenset[str]]


def list_branches(file: str, tree_name: str = _TREE_NAME) -> list[str]:
    """
    List the names of the branches of a tree in a ROOT file.

    The branch names are used instead of the stored `shift_quantities_map`
    objects, which crash PyROOT when they are read.

    Parameters
    ----------
    file : str
        The file path or XRootD URL.

    tree_name : str
        The name of the tree.

    Returns
    -------
    list[str]
        The branch names.

    Raises
    ------
    OSError
        If the file cannot be opened or does not contain the tree.
    """

    # Import ROOT lazily, since it is slow and not needed by most callers
    import ROOT

    root_file = ROOT.TFile.Open(file)
    if not root_file or root_file.IsZombie():
        raise OSError(f"Cannot open file {file}")
    try:
        tree = root_file.Get(tree_name)
        if not tree:
            raise OSError(f"File {file} has no tree '{tree_name}'")
        return [b.GetName() for b in tree.GetListOfBranches()]
    finally:
        root_file.Close()


def parse_shifted_branches(branches: Iterable[str]) -> ShiftColumns:
    """
    Map shifts to the nominal quantities for which shifted branches exist.

    A shifted branch is named `<quantity>__<shift>` with a shift ending in
    `Up` or `Down`. Since shift names never contain `__`, the name is split at
    the last occurrence of it. All other branches are ignored.

    Parameters
    ----------
    branches : Iterable[str]
        The branch names.

    Returns
    -------
    ShiftColumns
        For every shift with direction, the set of nominal quantity names.
    """

    shifts: dict[str, set[str]] = defaultdict(set)
    for branch in branches:
        quantity, separator, shift = branch.rpartition("__")
        if not separator or not quantity:
            continue
        if not shift.endswith(("Up", "Down")):
            continue
        shifts[shift].add(quantity)
    return {shift: frozenset(q) for shift, q in shifts.items()}


def shift_columns_to_json(
    shift_columns: dict[DatasetKey, ShiftColumns],
) -> list[dict]:
    """
    Convert the result of `discover_ntuples` to a JSON-serializable list.

    Parameters
    ----------
    shift_columns : dict[DatasetKey, ShiftColumns]
        The result of `discover_ntuples`.

    Returns
    -------
    list[dict]
        One entry per dataset with the keys `campaign`, `channel`, `dataset`
        and `shifts` (shift to sorted list of quantities).
    """

    return [
        {
            "campaign": campaign,
            "channel": channel,
            "dataset": dataset,
            "shifts": {s: sorted(q) for s, q in sorted(shifts.items())},
        }
        for (campaign, channel, dataset), shifts in shift_columns.items()
    ]
