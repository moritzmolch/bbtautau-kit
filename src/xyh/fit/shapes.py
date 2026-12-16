"""Read merged histograms and write the input shapes of the datacard.

The pure helpers operate on `Shape` objects (numpy arrays). Only
`read_shape`, `list_keys`, `read_bin_processes` and `write_shapes_file` touch
ROOT.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from xyh.fit.mass_points import SIGNAL_PREFIX, MassPoint
from xyh.fit.scope import FitBin, FitScope
from xyh.fit.systematics import FitSystematics

logger = logging.getLogger(__name__)

DATA_MODES = ("asimov_bkg", "asimov_sb", "observed")

# Names in the merged file and in the datacard
DATA_PROCESS = "data"
DATA_OBS_NAME = "data_obs"


@dataclass(eq=False)
class Shape:
    """A 1D histogram: bin edges, contents and sum of squared weights."""

    edges: np.ndarray
    values: np.ndarray
    sumw2: np.ndarray

    @property
    def integral(self) -> float:
        return float(np.sum(self.values))


# Up and down shape of one systematic
ShapePair = tuple[Shape, Shape]

# Process name -> systematic name -> (up, down)
ProcessSystematics = Mapping[str, Mapping[str, ShapePair]]


@dataclass(eq=False)
class BinShapes:
    """The shapes of one Combine bin.

    The systematic shapes are stored per process (and for the signal under
    its process name) and systematic name. Processes without an entry for a
    systematic are not affected by it.
    """

    signal: Shape | None
    backgrounds: dict[str, Shape]
    data_obs: Shape
    signal_systematics: dict[str, ShapePair] = field(default_factory=dict)
    background_systematics: dict[str, dict[str, ShapePair]] = field(
        default_factory=dict
    )


def is_signal_process(name: str) -> bool:
    return name.startswith(SIGNAL_PREFIX)


def clip_negative(shape: Shape) -> Shape:
    """Set negative bin contents to zero."""
    return Shape(
        shape.edges.copy(),
        np.clip(shape.values, 0.0, None),
        shape.sumw2.copy(),
    )


def add_shapes(shapes: Sequence[Shape]) -> Shape:
    """Sum shapes with identical binning."""
    if not shapes:
        raise ValueError("Cannot add an empty list of shapes")
    first = shapes[0]
    for s in shapes[1:]:
        if s.edges.shape != first.edges.shape or not np.allclose(
            s.edges, first.edges
        ):
            raise ValueError("Cannot add shapes with different binning")
    return Shape(
        first.edges.copy(),
        np.sum([s.values for s in shapes], axis=0),
        np.sum([s.sumw2 for s in shapes], axis=0),
    )


def rebin_shape(shape: Shape, factor: int) -> Shape:
    """Merge groups of `factor` adjacent bins."""
    n = len(shape.values)
    if factor < 1 or n % factor != 0:
        raise ValueError(f"Cannot rebin {n} bins by a factor of {factor}")
    return Shape(
        shape.edges[::factor].copy(),
        shape.values.reshape(-1, factor).sum(axis=1),
        shape.sumw2.reshape(-1, factor).sum(axis=1),
    )


def real_events(values: np.ndarray, sumw2: np.ndarray) -> float:
    """Number of real events, ``sum(w) / sqrt(sum(w^2))``.

    Follows http://cms-analysis.github.io/HiggsAnalysis-CombinedLimit/latest/part2/bin-wise-stats/.

    Returns 0 if the sum of squared weights vanishes.
    """
    n = np.sum(values)
    e = np.sqrt(np.sum(sumw2))
    if e <= 0.0:
        return 0.0
    return float(n / e)


def min_events_groups(
    values: np.ndarray, sumw2: np.ndarray, threshold: float
) -> list[tuple[int, int]]:
    """Group adjacent bins such that each group has enough real events.

    Bins are accumulated starting at the last (highest) bin and moving down
    until `real_events` of the accumulated bins reaches `threshold`. A
    leftover at the low end that does not reach the threshold is merged into
    the neighbouring group. If the threshold is never reached, a single
    group results.

    Returns
    -------
    list[tuple[int, int]]
        Half-open bin ranges ``(start, stop)`` in ascending order that
        cover all bins.
    """
    n = len(values)
    groups: list[tuple[int, int]] = []
    stop = n
    for i in range(n - 1, -1, -1):
        if real_events(values[i:stop], sumw2[i:stop]) >= threshold:
            groups.append((i, stop))
            stop = i
    if stop > 0:
        if groups:
            start, end = groups.pop()
            groups.append((0, end))
        else:
            groups.append((0, n))
    return groups[::-1]


def apply_groups(shape: Shape, groups: Sequence[tuple[int, int]]) -> Shape:
    """Merge the bins of `shape` according to the ranges in `groups`."""
    starts = [start for start, _ in groups]
    stops = [stop for _, stop in groups]
    return Shape(
        shape.edges[[*starts, stops[-1]]].copy(),
        np.array([shape.values[a:b].sum() for a, b in groups]),
        np.array([shape.sumw2[a:b].sum() for a, b in groups]),
    )


def build_bin_shapes(
    processes: Mapping[str, Shape],
    point: MassPoint,
    data_mode: str,
    exclude: Sequence[str] = (),
    rebin: int | None = None,
    min_real_events: float | None = None,
    systematics: ProcessSystematics | None = None,
) -> BinShapes:
    """Assemble signal, backgrounds and data_obs of one bin.

    All processes that are neither data, a signal nor excluded are
    backgrounds. Negative bins are clipped and processes without a positive
    integral are dropped. Asimov data is the sum of the backgrounds (and of
    the signal at its template normalization for ``asimov_sb``).

    The fixed factor `rebin` is applied first. If `min_real_events` is set,
    adjacent bins are then merged (see `min_events_groups`) such that the
    total background has at least that many real events per bin. The same
    binning is applied to all histograms of the bin.

    The up and down shapes in `systematics` (process -> systematic -> pair)
    are clipped, rebinned and grouped exactly like the nominal shapes. The
    grouping is derived from the nominal total background only. Entries of
    processes that are not used are dropped.

    Raises
    ------
    ValueError
        For an unknown `data_mode`, missing signal/observed-data input, or a
        bin without backgrounds.
    """
    if data_mode not in DATA_MODES:
        raise ValueError(f"Unknown data mode {data_mode!r}, use {DATA_MODES}")

    def prepare(shape: Shape) -> Shape:
        shape = clip_negative(shape)
        return rebin_shape(shape, rebin) if rebin and rebin > 1 else shape

    def merge(shape: Shape, groups) -> Shape:
        return shape if groups is None else apply_groups(shape, groups)

    def usable(shape: Shape) -> bool:
        return bool(np.isfinite(shape.integral) and shape.integral > 0.0)

    systematics = systematics or {}

    def prepare_pairs(name: str) -> dict[str, ShapePair]:
        return {
            syst: (prepare(up), prepare(down))
            for syst, (up, down) in systematics.get(name, {}).items()
        }

    def merge_pairs(pairs: dict[str, ShapePair], groups) -> dict:
        return {
            syst: (merge(up, groups), merge(down, groups))
            for syst, (up, down) in pairs.items()
        }

    if point.signal_process not in processes:
        raise ValueError(f"Signal process {point.signal_process} not found")

    backgrounds = {}
    for name, shape in processes.items():
        if name == DATA_PROCESS or is_signal_process(name) or name in exclude:
            continue
        shape = prepare(shape)
        if usable(shape):
            backgrounds[name] = shape
        else:
            logger.debug(f"Drop process {name} with vanishing integral")
    if not backgrounds:
        raise ValueError("No background with positive integral in bin")

    signal = prepare(processes[point.signal_process])
    if not usable(signal):
        signal = None
    background_systematics = {n: prepare_pairs(n) for n in backgrounds}
    signal_systematics = (
        prepare_pairs(point.signal_process) if signal is not None else {}
    )

    observed = None
    if data_mode == "observed":
        if DATA_PROCESS not in processes:
            raise ValueError(f"Process {DATA_PROCESS!r} not found")
        observed = prepare(processes[DATA_PROCESS])

    if min_real_events is not None:
        total_bkg = add_shapes(list(backgrounds.values()))
        groups = min_events_groups(
            total_bkg.values, total_bkg.sumw2, min_real_events
        )
        n_before = len(total_bkg.values)
        if len(groups) == 1 and n_before > 1:
            real = real_events(total_bkg.values, total_bkg.sumw2)
            if real < min_real_events:
                logger.warning(
                    f"Background has only {real:.2f} real events in total, "
                    f"below {min_real_events}: merge to a single bin"
                )
        logger.info(
            f"Merge {n_before} into {len(groups)} bins "
            f"(min {min_real_events} real events)"
        )
        backgrounds = {n: merge(b, groups) for n, b in backgrounds.items()}
        background_systematics = {
            n: merge_pairs(p, groups) for n, p in background_systematics.items()
        }
        if signal is not None:
            signal = merge(signal, groups)
            signal_systematics = merge_pairs(signal_systematics, groups)
        if observed is not None:
            observed = merge(observed, groups)

    if observed is not None:
        data_obs = Shape(
            observed.edges,
            observed.values,
            observed.values.copy(),
        )
    else:
        parts = list(backgrounds.values())
        if data_mode == "asimov_sb" and signal is not None:
            parts.append(signal)
        total = add_shapes(parts)
        data_obs = Shape(total.edges, total.values, total.values.copy())

    return BinShapes(
        signal,
        backgrounds,
        data_obs,
        signal_systematics,
        {n: p for n, p in background_systematics.items() if p},
    )


# ROOT I/O


def read_shape(root_file, path: str) -> Shape:
    """Read a TH1 from an open ROOT file."""
    hist = root_file.Get(path)
    if not hist:
        raise KeyError(f"Histogram {path} not found in {root_file.GetName()}")
    n = hist.GetNbinsX()
    axis = hist.GetXaxis()
    edges = np.array(
        [axis.GetBinLowEdge(i) for i in range(1, n + 1)] + [axis.GetXmax()]
    )
    values = np.array([hist.GetBinContent(i) for i in range(1, n + 1)])
    errors = np.array([hist.GetBinError(i) for i in range(1, n + 1)])
    return Shape(edges, values, errors**2)


def list_keys(root_file, directory: str) -> list[str]:
    """Names of the keys in a directory of an open ROOT file."""
    tdir = root_file.GetDirectory(directory)
    if not tdir:
        raise KeyError(
            f"Directory {directory} not found in {root_file.GetName()}"
        )
    return [key.GetName() for key in tdir.GetListOfKeys()]


def read_bin_processes(
    root_file,
    campaign: str,
    channel: str,
    category: str,
    variable: str,
    variation: str = "nominal",
) -> dict[str, Shape]:
    """Read the nominal shapes of all processes in a category."""
    base = f"{campaign}/{channel}/{category}"
    return {
        process: read_shape(
            root_file, f"{base}/{process}/{variable}__{variation}"
        )
        for process in list_keys(root_file, base)
    }


def read_bin_systematics(
    root_file,
    campaign: str,
    channel: str,
    category: str,
    variable: str,
    systematics: Sequence[str],
) -> dict[str, dict[str, ShapePair]]:
    """Read the up and down shapes of the shape systematics of a category.

    Processes for which a systematic is not available (it does not apply to
    them) get no entry for it.

    Returns
    -------
    dict[str, dict[str, tuple[Shape, Shape]]]
        Process -> systematic -> ``(up, down)``. Processes without any
        shape systematic are missing.

    Raises
    ------
    ValueError
        If only the up or only the down histogram of a systematic exists.
    """
    base = f"{campaign}/{channel}/{category}"
    result: dict[str, dict[str, ShapePair]] = {}
    for process in list_keys(root_file, base):
        keys = set(list_keys(root_file, f"{base}/{process}"))
        pairs = {}
        for syst in systematics:
            up_key = f"{variable}__{syst}Up"
            down_key = f"{variable}__{syst}Down"
            if (up_key in keys) != (down_key in keys):
                raise ValueError(
                    f"Systematic {syst} of {base}/{process} has only the "
                    f"{'up' if up_key in keys else 'down'} variation"
                )
            if up_key in keys:
                pairs[syst] = (
                    read_shape(root_file, f"{base}/{process}/{up_key}"),
                    read_shape(root_file, f"{base}/{process}/{down_key}"),
                )
        if pairs:
            result[process] = pairs
    return result


def list_categories(root_file, campaign: str, channel: str) -> list[str]:
    """Names of the categories of a campaign and channel."""
    return list_keys(root_file, f"{campaign}/{channel}")


def build_point_shapes(
    merged_file: Path,
    point: MassPoint,
    scope: FitScope,
    variable: str,
    data_mode: str,
    exclude: Sequence[str] = (),
    rebin: int | None = None,
    min_real_events: float | None = None,
    systematics: FitSystematics | None = None,
) -> dict[FitBin, BinShapes]:
    """Read the shapes of all bins of `scope` for one mass point.

    The shape systematics of `systematics` are read for each campaign and
    channel (none if `None`).

    Raises
    ------
    KeyError
        If a category of the scope is missing in the merged file.
    ValueError
        If no bin is left after dropping empty ones.
    """
    import ROOT

    result: dict[FitBin, BinShapes] = {}
    root_file = ROOT.TFile.Open(str(merged_file), "READ")
    if not root_file or root_file.IsZombie():
        raise FileNotFoundError(f"Cannot open {merged_file}")
    try:
        for fit_bin in scope.bins():
            processes = read_bin_processes(
                root_file,
                fit_bin.campaign,
                fit_bin.channel,
                fit_bin.category(point),
                variable,
            )
            syst_names = (
                systematics.shape_names(fit_bin.campaign, fit_bin.channel)
                if systematics is not None
                else ()
            )
            process_systematics = (
                read_bin_systematics(
                    root_file,
                    fit_bin.campaign,
                    fit_bin.channel,
                    fit_bin.category(point),
                    variable,
                    syst_names,
                )
                if syst_names
                else None
            )
            try:
                result[fit_bin] = build_bin_shapes(
                    processes,
                    point,
                    data_mode,
                    exclude,
                    rebin,
                    min_real_events,
                    process_systematics,
                )
            except ValueError as err:
                logger.warning(f"Skip bin {fit_bin.name}: {err}")
    finally:
        root_file.Close()
    if not result:
        raise ValueError(f"No usable bins for {point.signal_process}")
    return result


def write_shapes_file(
    path: Path, bins: Mapping[FitBin, BinShapes], signal_name: str
) -> None:
    """Write ``{bin}/{process}`` histograms (and ``data_obs``) to `path`.

    The signal is stored under `signal_name`, i.e. the process name of the
    mass point in the merged file (``xyh_<ydm>_<hdm>_mx<m_x>_my<m_y>``).
    The systematic shapes are stored as ``{process}_{syst}Up`` and
    ``{process}_{syst}Down``, the pattern used by the datacard.
    """
    import ROOT

    path.parent.mkdir(parents=True, exist_ok=True)
    root_file = ROOT.TFile.Open(str(path), "RECREATE")
    try:
        for fit_bin, shapes in bins.items():
            directory = root_file.mkdir(fit_bin.name)
            directory.cd()
            named = dict(shapes.backgrounds)
            if shapes.signal is not None:
                named[signal_name] = shapes.signal
            named[DATA_OBS_NAME] = shapes.data_obs
            systematics = {
                **shapes.background_systematics,
                signal_name: shapes.signal_systematics,
            }
            for process, pairs in systematics.items():
                for syst, (up, down) in pairs.items():
                    named[f"{process}_{syst}Up"] = up
                    named[f"{process}_{syst}Down"] = down
            for name, shape in named.items():
                hist = ROOT.TH1D(
                    name, name, len(shape.values), shape.edges.astype("d")
                )
                hist.SetDirectory(directory)
                for i, (v, w2) in enumerate(
                    zip(shape.values, shape.sumw2, strict=True), start=1
                ):
                    hist.SetBinContent(i, float(v))
                    hist.SetBinError(i, float(np.sqrt(w2)))
                hist.Write()
            root_file.cd()
    finally:
        root_file.Close()
