"""Systematic uncertainties of the fit.

`FitSystematics` is a picklable description of the systematics per campaign
and channel: the names of the shape systematics that are read from the merged
histograms and the normalization uncertainties of the datacard. It is created
from the Hydra config by `load_fit_systematics`.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from xyh.config.systematics import (
    Normalization,
    NtupleShift,
    SystematicsConfig,
)
from xyh.config.systematics.base import matches_any
from xyh.fit.scope import FitScope

logger = logging.getLogger(__name__)

# Key of the per-campaign and channel entries
Key = tuple[str, str]


@dataclass(frozen=True)
class FitSystematics:
    """The systematics of the fit per ``(campaign, channel)``.

    Attributes
    ----------
    shifts : Mapping[tuple[str, str], tuple[str, ...]]
        Names of the shape systematics, without ``Up``/``Down``.

    normalizations : Mapping[tuple[str, str], tuple[Normalization, ...]]
        The normalization uncertainties.
    """

    shifts: Mapping[Key, tuple[str, ...]] = field(default_factory=dict)
    normalizations: Mapping[Key, tuple[Normalization, ...]] = field(
        default_factory=dict
    )

    def shape_names(self, campaign: str, channel: str) -> tuple[str, ...]:
        return tuple(self.shifts.get((campaign, channel), ()))

    def normalizations_for(
        self, campaign: str, channel: str
    ) -> tuple[Normalization, ...]:
        return tuple(self.normalizations.get((campaign, channel), ()))


def normalization_applies(
    norm: Normalization, campaign: str, channel: str, process: str
) -> bool:
    """Whether a normalization applies to a campaign, channel and process."""
    return (
        (norm.campaigns is None or campaign in norm.campaigns)
        and (norm.channels is None or channel in norm.channels)
        and matches_any(process, norm.processes)
    )


def normalization_value(
    norm: Normalization, campaign: str
) -> float | tuple[float, float] | None:
    """The value of a normalization in a campaign.

    Returns
    -------
    float | tuple[float, float] | None
        A symmetric value or ``(down, up)``; `None` for a placeholder.

    Raises
    ------
    ValueError
        If a per-campaign mapping lacks the campaign, or a value is not a
        number or a pair.
    """
    value = norm.value
    if isinstance(value, Mapping):
        if campaign not in value:
            raise ValueError(
                f"Normalization {norm.name} has no value for {campaign}"
            )
        value = value[campaign]
    if value is None:
        return None
    if isinstance(value, Sequence) and not isinstance(value, str):
        if len(value) != 2:
            raise ValueError(
                f"Normalization {norm.name} needs (down, up), got {value}"
            )
        return (float(value[0]), float(value[1]))
    return float(value)


def select_systematics(
    entries: Sequence[object], config: SystematicsConfig
) -> tuple[tuple[str, ...], tuple[Normalization, ...]]:
    """Split the systematics of a campaign and channel and apply the filters.

    Returns
    -------
    tuple[tuple[str, ...], tuple[Normalization, ...]]
        The names of the selected shifts and the selected normalizations.
    """
    shifts = tuple(
        dict.fromkeys(
            e.name
            for e in entries
            if isinstance(e, NtupleShift) and config.selects(e.name)
        )
    )
    norms = tuple(
        e
        for e in entries
        if isinstance(e, Normalization) and config.selects(e.name)
    )
    return shifts, norms


def load_fit_systematics(cfg, scope: FitScope) -> FitSystematics:
    """Collect the systematics of all campaigns and channels of a scope.

    Parameters
    ----------
    cfg : DictConfig
        The composed fit config; uses ``systematics`` and
        ``inventory.{factory_fn, factory_fn_kwargs, systematics_fn}``.

    Returns
    -------
    FitSystematics
        Empty if the systematics are disabled.

    Raises
    ------
    ValueError
        If the systematics are enabled but the inventory has no
        ``systematics_fn``.
    """
    from xyh.core.config import load_fn, load_inventory

    config = SystematicsConfig.from_cfg(cfg.get("systematics"))
    if not config.enabled:
        return FitSystematics()
    inventory_cfg = cfg["inventory"]
    fn_path = inventory_cfg.get("systematics_fn")
    if not fn_path:
        raise ValueError(
            "Systematics are enabled, but the inventory has no "
            "'systematics_fn'."
        )
    systematics_fn = load_fn(fn_path)

    shifts: dict[Key, tuple[str, ...]] = {}
    norms: dict[Key, tuple[Normalization, ...]] = {}
    for campaign in scope.campaigns:
        for channel in scope.channels:
            inventory = load_inventory(
                inventory_cfg["factory_fn"],
                campaign,
                channel,
                **inventory_cfg["factory_fn_kwargs"],
            )
            entries = systematics_fn(inventory.campaign, inventory.channel)
            shifts[(campaign, channel)], norms[(campaign, channel)] = (
                select_systematics(entries, config)
            )
    return FitSystematics(shifts, norms)
