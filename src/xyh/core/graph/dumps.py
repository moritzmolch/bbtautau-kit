"""
Dumps of the specs and graphs of a graph processing, joined from the
fragments of the jobs.
"""

import logging
from collections.abc import Iterable, Sequence
from pathlib import Path

from xyh.core.graph.fragments import join_graph, join_list, join_mapping
from xyh.core.graph.job import GraphJob, JobResult

logger = logging.getLogger(__name__)


def channel_file_name(campaign: str, channel: str) -> str:
    """
    Return the name of the dump files of a campaign and channel.

    Parameters
    ----------
    campaign, channel : str
        The campaign and channel.

    Returns
    -------
    str
        The file name `<campaign>__<channel>.json.gz`.
    """

    return f"{campaign}__{channel}.json.gz"


def _paths(fragments: Iterable[str | None]) -> list[Path]:
    """Return the paths of the fragments that exist."""
    return [Path(f) for f in fragments if f is not None]


class ChannelDumper:
    """
    Join the dumps of each campaign and channel once all their jobs are done.

    The graphs and the filters and weights specs of a campaign and channel are
    written to `<graphs_dir>/<campaign>__<channel>.json.gz` and
    `<specs_dir>/<campaign>__<channel>.json.gz`. The fragments are joined in
    the order of the jobs, independent of the order they finish. Existing
    files are replaced.

    Parameters
    ----------
    jobs : Sequence[GraphJob]
        All jobs of the processing.

    graphs_dir : Path
        The directory of the graph dumps.

    specs_dir : Path
        The directory of the filters and weights dumps.
    """

    def __init__(
        self, jobs: Sequence[GraphJob], graphs_dir: Path, specs_dir: Path
    ):
        self._graphs_dir = graphs_dir
        self._specs_dir = specs_dir
        self._pending: dict[tuple[str, str], set[int]] = {}
        for job in jobs:
            self._pending.setdefault((job.campaign, job.channel), set()).add(
                job.index
            )
        self._results: dict[tuple[str, str], list[JobResult]] = {}

    def add(self, job: GraphJob, result: JobResult) -> None:
        """
        Register a finished job, and join the dumps of its campaign and
        channel if it was the last one.

        Parameters
        ----------
        job : GraphJob
            The finished job.

        result : JobResult
            The result of the job.
        """

        key = (job.campaign, job.channel)
        self._results.setdefault(key, []).append(result)
        self._pending[key].remove(job.index)
        if self._pending[key]:
            return

        # All jobs of the channel are done: join the fragments in job order
        results = sorted(self._results.pop(key), key=lambda r: r.index)
        name = channel_file_name(*key)
        join_graph(
            self._graphs_dir / name,
            _paths(r.nodes_fragment for r in results),
            _paths(r.edges_fragment for r in results),
        )
        join_list(
            self._specs_dir / name,
            _paths(r.specs_fragment for r in results),
        )
        logger.info(f"Dumped the graphs and specs of {key[0]} {key[1]}")

    @property
    def incomplete(self) -> list[tuple[str, str]]:
        """The campaigns and channels with unfinished jobs."""
        return sorted(k for k, pending in self._pending.items() if pending)


def join_histogram_keys(
    output_file: Path, results: Iterable[JobResult]
) -> None:
    """
    Join the histogram keys of all jobs into one file.

    The file maps each histogram output file to its sorted histogram keys.
    The output files are sorted by name.

    Parameters
    ----------
    output_file : Path
        The path of the joined file.

    results : Iterable[JobResult]
        The results of all jobs.
    """

    fragments = sorted(
        (name, Path(path))
        for result in results
        for name, path in result.keys_fragments
    )
    join_mapping(output_file, [path for _, path in fragments])
