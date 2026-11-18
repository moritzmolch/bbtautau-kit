import json
import re
import string
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from functools import cache
from math import isclose
from pathlib import Path

from order import Campaign, Dataset

from xyh.config.profiles import get_profile
from xyh.settings import Settings


@dataclass
class Sample:
    """
    Dataclass representing a sample in the sample database.
    """

    nick: str
    era: str
    nevents: int
    nfiles: int
    sample_type: str
    dbs: str | None = field(default=None)
    filelist: list[str] | None = field(default=None)
    instance: str | None = field(default=None)
    xsec: float | None = field(default=None)
    generator_weight: float | None = field(default=None)


@cache
def load_database(
    sample_database_dir: Path,
    nano_version: str,
) -> dict[str, Sample]:
    """
    Load the sample database from a JSON file.

    The sample database is cached to avoid reloading the same file multiple
    times during the same execution.

    Parameters
    ----------
    sample_database_dir : Path
        Directory containing the sample database JSON file.

    nano_version : str
        Version of the NanoAOD samples to load.

    Returns
    -------
    dict[str, Sample]
        Dictionary mapping sample nicks to Sample instances.
    """
    # Construct the path to the sample database JSON file
    sample_database_file = (
        sample_database_dir / f"nanoAOD_{nano_version}" / "datasets.json"
    )

    # Load the JSON data from the file
    with sample_database_file.open("r") as f:
        samples = {nick: Sample(**data) for nick, data in json.load(f).items()}

    return samples


def get_format_string_parameters(format_string: str) -> set[str]:
    """
    Get parameter of a format string.

    The function extracts the names of parameters in curly braces inside a
    string. The parameter names are returned as a set of strings.

    Parameters
    ----------

    format_string : str
        The format string to extract parameters from.

    Returns
    -------
    set[str]
        A set of parameter names found in the format string.
    """

    return {
        field_name
        for _, field_name, _, _ in string.Formatter().parse(format_string)
        if field_name is not None
    }


def add_dataset(
    campaign_inst: Campaign,
    name: str,
    nicks: list[str] | str,
    files_per_chunk: int | None = None,
) -> Dataset:
    """
    Add a dataset to a campaign instance.

    For unique `name` strings, a `Dataset` is created directly with information
    from the sample database.

    If `name` can be interpreted as a format string with named parameters, a
    `ProxyDataset` is created instead of a `Dataset` for lazy evaluation with
    parameters of the analysis.

    Parameters
    ----------
    campaign_inst : Campaign
        The campaign instance to which the dataset will be added.

    name : str
        The short name of the dataset to be added.

    nicks : list[str] | str
        The nicks of the dataset to be added. Can be provided as single string
        or as a list of strings if the dataset is composed of multiple nicks.

    files_per_chunk : int | None
        Maximum number of main files per chunk. Large datasets are split into
        chunks that are processed as independent subgraphs. If `None`, the
        dataset is not split. Default: `None`.

    Returns
    -------
    Dataset
        The created `Dataset` object.
    """

    # If 'nicks' is a string, convert it to a list of strings
    if isinstance(nicks, str):
        nicks = [nicks]

    # Get the sample database directory and the nanoAOD version
    sample_database_dir = Path(Settings().get("sample_database_dir"))
    nano_version = campaign_inst.x.nano_version

    # Merge cross section and generator weight information from all nicks in the
    # list
    sample_info = {}
    for nick in nicks:
        # Load the sample database information
        sample = load_database(sample_database_dir, nano_version).get(nick)

        # Add the sample information to the sample_info dictionary
        for f in fields(Sample):
            # Ignore fields which are not expected to be equal across all nicks
            # in the list and do not need to be merged
            if f in ["nick", "dbs", "filelist", "instance"]:
                continue

            # Add value of this sample to merging list in sample_info
            sample_info.setdefault(f.name, []).append(getattr(sample, f.name))

    # Check if all generator weights and cross sections are equal within a
    # relative tolerance of 1e-3
    for f in ["generator_weight", "xsec"]:
        if any(value is None for value in sample_info[f]) and not all(
            value is None for value in sample_info[f]
        ):
            raise TypeError(f"Types of '{f}' not equal for nicks: {nicks}")

        if all(value is None for value in sample_info[f]):
            # Check if all values are 'None'
            sample_info[f] = None

        elif all(
            isclose(sample_info[f][0], value, rel_tol=1e-3)
            for value in sample_info[f]
        ):
            # Check if all values are numerically close (relative tolerance of
            # 1e-3)
            sample_info[f] = sample_info[f][0]

        else:
            # Other formats are not supported, raise an error
            raise ValueError(f"Values of '{f}' not equal for nicks: {nicks}")

    # Check if eras and sample types are the same for all nicks in the list
    for f in ["era", "sample_type"]:
        if not all(sample_info[f][0] == value for value in sample_info[f]):
            raise ValueError(f"Values of '{f}' not equal for nicks: {nicks}")

        # Reduce list of values to a single value (the first one) since they are
        # all equal
        sample_info[f] = sample_info[f][0]

    # Reduce 'nevents' and 'nfiles' to the sum of all values in the list
    for f in ["nevents", "nfiles"]:
        sample_info[f] = sum(sample_info[f])

    # Only set the chunking aux entry if it is requested
    aux: dict = {
        "nicks": nicks,
        "xsec": sample_info["xsec"],
        "generator_weight": sample_info["generator_weight"],
    }
    if files_per_chunk is not None:
        aux["files_per_chunk"] = files_per_chunk

    # Create the new dataset
    dataset_inst = campaign_inst.add_dataset(
        name=name,
        id="+",
        is_data=(sample_info["sample_type"] == "data"),
        n_events=sample_info["nevents"],
        n_files=sample_info["nfiles"],
        aux=aux,
    )

    return dataset_inst


# Decay modes of the kit-private NMSSM signal samples and the corresponding
# Y/H decay modes used in the names of the signal datasets
KIT_PRIVATE_DECAY_MODES = {
    "2B2Tau": ("y2b", "h2tau"),
    "2Tau2B": ("y2tau", "h2b"),
}


def get_kit_private_signal_nicks(
    campaign_inst: Campaign,
) -> dict[str, list[str]]:
    """
    Get the nicks of the kit-private NMSSM signal samples for the campaign.

    The kit-private samples are private nanoAOD productions of the NMSSM
    X -> Y H -> b b tau tau signal samples. They are provided in the sample
    database with the `-kit-private` suffix and are discovered here for the
    year of the given campaign. The returned nicks are mapped to the names of
    the corresponding official signal datasets, so that they can be added to
    the datasets of the campaign.

    Parameters
    ----------
    campaign_inst : Campaign
        The campaign instance for which the kit-private signal samples should
        be resolved.

    Returns
    -------
    dict[str, list[str]]
        A mapping of the names of the official signal datasets to the nicks of
        the corresponding kit-private signal samples.
    """

    # Get the sample database directory and the nanoAOD version
    sample_database_dir = Path(Settings().get("sample_database_dir"))
    nano_version = campaign_inst.x.nano_version

    # Compile a pattern that matches the nicks of the kit-private NMSSM signal
    # samples for the year of the campaign. Multiple productions of the same
    # sample are marked with a '_1' suffix in the nick.
    nick_pattern = re.compile(
        r"^NMSSM-XtoYHto(?P<decay_mode>2B2Tau|2Tau2B)_"
        r"Par-MX-(?P<m_x>\d+)-MY-(?P<m_y>\d+)_"
        r"TuneCP5_13p6TeV_madgraph-pythia8(?:_1)?_"
        + rf"RunIII{campaign_inst.x.year}Summer24NanoAODv15-150X-kit-private$"
    )

    # Map the names of the official signal datasets to the nicks of the
    # corresponding kit-private samples. Nicks of multiple productions of the
    # same sample are grouped together.
    dataset_nicks = {}
    for nick in load_database(sample_database_dir, nano_version):
        match = nick_pattern.match(nick)
        if match is None:
            continue

        # Get the decay modes of the signal point from the nick
        y_decay_mode, h_decay_mode = KIT_PRIVATE_DECAY_MODES[
            match.group("decay_mode")
        ]
        m_x = int(match.group("m_x"))
        m_y = int(match.group("m_y"))

        # Group the nicks of the same signal point
        name = f"xyh_{y_decay_mode}_{h_decay_mode}_mx{m_x}_my{m_y}_madgraph"
        dataset_nicks.setdefault(name, []).append(nick)

    return dataset_nicks


def get_signal_nicks(
    campaign_inst: Campaign,
    official_nick_of: Callable[[str, str, int, int], str],
) -> dict[str, list[str]]:
    """
    Resolve the nicks of the signal samples of the profile for the campaign.

    For every signal point of the analysis profile, the nick of the official
    production is used if it exists in the sample database. Kit-private
    productions are added to the dataset if available. Signal points that are
    not covered by an official production (e.g. the MX-2500-MY-800 sample in
    the y2b channel and the MX-2500-MY-90 sample in the y2tau channel) use
    only the kit-private productions.

    Parameters
    ----------
    campaign_inst : Campaign
        The campaign instance for which the signal samples should be resolved.

    official_nick_of : Callable[[str, str, int, int], str]
        Function that derives the name of the official production of a signal
        sample from its decay modes and masses.

    Returns
    -------
    dict[str, list[str]]
        A mapping of the signal dataset names to the nicks of the
        corresponding productions.
    """

    # Get the sample database directory and the nanoAOD version
    sample_database_dir = Path(Settings().get("sample_database_dir"))
    nano_version = campaign_inst.x.nano_version

    # Load the sample database and resolve the kit-private productions
    samples = load_database(sample_database_dir, nano_version)
    kit_private_nicks = get_kit_private_signal_nicks(campaign_inst)

    # Resolve the nicks of all signal points of the profile
    signal_nicks = {}
    for (y_decay_mode, h_decay_mode), (
        m_x,
        m_y,
    ) in get_profile().iterate_signal_parameters(campaign=campaign_inst.name):
        name = f"xyh_{y_decay_mode}_{h_decay_mode}_mx{m_x}_my{m_y}_madgraph"
        nicks = []

        # Use the official production if it exists in the sample database
        official_nick = official_nick_of(y_decay_mode, h_decay_mode, m_x, m_y)
        if official_nick in samples:
            nicks.append(official_nick)

        # Append the kit-private productions of the signal sample
        nicks.extend(kit_private_nicks.get(name, []))

        # A signal dataset requires at least one production
        if nicks:
            signal_nicks[name] = nicks

    return signal_nicks
