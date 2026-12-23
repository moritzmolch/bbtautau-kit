"""Datacard specification and the launcher of the CombineHarvester script.

`DatacardSpec` is a pure description of the datacard. It is dumped to JSON
and read by `ch_scripts/write_datacard.py`, which runs in the CMSSW
environment and does not import `xyh`.
"""

import json
import logging
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from xyh.fit.combine_config import COMBINE_M_H
from xyh.fit.mass_points import MassPoint
from xyh.fit.scope import FitBin
from xyh.fit.shapes import BinShapes
from xyh.fit.systematics import (
    FitSystematics,
    normalization_applies,
    normalization_value,
)

logger = logging.getLogger(__name__)

CH_SCRIPT = Path(__file__).parent / "ch_scripts" / "write_datacard.py"


@dataclass(frozen=True)
class BinSpec:
    """One datacard bin; era is the campaign, channel the channel."""

    name: str
    era: str
    channel: str
    signals: tuple[str, ...]
    backgrounds: tuple[str, ...]


@dataclass(frozen=True)
class DatacardSpec:
    """Everything needed to write a datacard with CombineHarvester.

    All file names are relative to the directory the script runs in.
    """

    analysis: str
    mass: int
    bins: tuple[BinSpec, ...]
    shapes_in_file: str = "shapes_in.root"
    datacard_file: str = "datacard.txt"
    shapes_out_file: str = "shapes.root"
    # Threshold of autoMCStats, `None` disables it
    auto_mc_stats: float | None = None
    # Systematics passed to the script: dicts with name, type, value,
    # processes and (optionally) bins
    systematics: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DatacardSpec":
        data = dict(data)
        data["bins"] = tuple(
            BinSpec(
                **{
                    **b,
                    "signals": tuple(b["signals"]),
                    "backgrounds": tuple(b["backgrounds"]),
                }
            )
            for b in data["bins"]
        )
        data["systematics"] = tuple(data.get("systematics", ()))
        return cls(**data)


def _grouped_entries(
    name: str,
    kind: str,
    value: Any,
    per_bin: Mapping[str, tuple[str, ...]],
) -> list[dict[str, Any]]:
    """One entry per set of processes, listing the bins that share it.

    CombineHarvester selects the cross product of bins and processes, so
    bins with different process sets need separate entries.
    """
    groups: dict[tuple[str, ...], list[str]] = {}
    for bin_name, processes in per_bin.items():
        if processes:
            groups.setdefault(processes, []).append(bin_name)
    return [
        {
            "name": name,
            "type": kind,
            "value": value,
            "processes": list(processes),
            "bins": names,
        }
        for processes, names in groups.items()
    ]


def shape_entries(
    point: MassPoint, bins: Mapping[FitBin, BinShapes]
) -> list[dict[str, Any]]:
    """Shape systematics of the bins; only existing shapes are listed."""
    per_syst: dict[str, dict[str, tuple[str, ...]]] = {}
    for fit_bin, shapes in bins.items():
        processes: dict[str, set[str]] = {}
        for process, pairs in shapes.background_systematics.items():
            for syst in pairs:
                processes.setdefault(syst, set()).add(process)
        for syst in shapes.signal_systematics:
            processes.setdefault(syst, set()).add(point.signal_process)
        for syst, names in processes.items():
            per_syst.setdefault(syst, {})[fit_bin.name] = tuple(sorted(names))
    return [
        entry
        for syst in sorted(per_syst)
        for entry in _grouped_entries(syst, "shape", 1.0, per_syst[syst])
    ]


def normalization_entries(
    point: MassPoint,
    bins: Mapping[FitBin, BinShapes],
    systematics: FitSystematics,
) -> list[dict[str, Any]]:
    """The ``lnN`` entries of the normalizations that apply to the bins.

    Placeholders without a value are skipped with one warning each.
    """
    per_norm: dict[str, dict[Any, dict[str, tuple[str, ...]]]] = {}
    skipped: set[str] = set()
    for fit_bin, shapes in bins.items():
        processes = list(shapes.backgrounds)
        if shapes.signal is not None:
            processes.append(point.signal_process)
        for norm in systematics.normalizations_for(
            fit_bin.campaign, fit_bin.channel
        ):
            value = normalization_value(norm, fit_bin.campaign)
            if value is None:
                skipped.add(norm.name)
                continue
            applicable = tuple(
                sorted(
                    p
                    for p in processes
                    if normalization_applies(
                        norm, fit_bin.campaign, fit_bin.channel, p
                    )
                )
            )
            key = value if isinstance(value, tuple) else (value,)
            per_norm.setdefault(norm.name, {}).setdefault(key, {})[
                fit_bin.name
            ] = applicable
    for name in sorted(skipped):
        logger.warning(f"Skip normalization {name} without a value")
    entries = []
    for name in sorted(per_norm):
        for key, per_bin in per_norm[name].items():
            value = key[0] if len(key) == 1 else list(key)
            entries.extend(_grouped_entries(name, "lnN", value, per_bin))
    return entries


def build_datacard_spec(
    point: MassPoint,
    bins: Mapping[FitBin, BinShapes],
    auto_mc_stats: float | None = None,
    analysis: str = "xyh",
    systematics: FitSystematics | None = None,
) -> DatacardSpec:
    """Build the spec from the shapes of a point's bins.

    The systematics list shape variations that exist in the shapes and the
    normalizations of `systematics` that apply to the bins. Each entry names
    the bins it acts on, so that campaign and channel selections are exact.
    """
    bin_specs = tuple(
        BinSpec(
            name=fit_bin.name,
            era=fit_bin.campaign,
            channel=fit_bin.channel,
            signals=(point.signal_process,)
            if shapes.signal is not None
            else (),
            backgrounds=tuple(sorted(shapes.backgrounds)),
        )
        for fit_bin, shapes in bins.items()
    )
    entries: list[dict[str, Any]] = []
    if systematics is not None:
        entries = shape_entries(point, bins)
        entries += normalization_entries(point, bins, systematics)
    return DatacardSpec(
        analysis=analysis,
        mass=COMBINE_M_H,
        bins=bin_specs,
        auto_mc_stats=auto_mc_stats,
        systematics=tuple(entries),
    )


def write_spec(spec: DatacardSpec, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec.to_dict(), indent=2) + "\n")


def read_spec(path: Path) -> DatacardSpec:
    return DatacardSpec.from_dict(json.loads(path.read_text()))


def datacard_script_command(
    prefix: str,
    spec_file: str,
    script: Path = CH_SCRIPT,
) -> list[str]:
    """Shell command running the CH script inside the CMSSW environment."""
    inner = f"python3 {script} {spec_file}"
    return ["bash", "-c", f"{prefix} && {inner}" if prefix else inner]


def run_datacard_script(prefix: str, spec_file: Path, workdir: Path) -> None:
    """Write datacard and shapes with CombineHarvester in `workdir`."""
    command = datacard_script_command(prefix, spec_file.name)
    logger.info(f"Write datacard in {workdir}")
    result = subprocess.run(
        command, cwd=workdir, capture_output=True, text=True, check=False
    )
    (workdir / "write_datacard.log").write_text(result.stdout + result.stderr)
    if result.returncode != 0:
        raise RuntimeError(
            f"Datacard script failed ({result.returncode}), see "
            f"{workdir / 'write_datacard.log'}:\n{result.stderr[-2000:]}"
        )


__all__: Sequence[str] = [
    "BinSpec",
    "DatacardSpec",
    "build_datacard_spec",
    "datacard_script_command",
    "read_spec",
    "run_datacard_script",
    "write_spec",
]
