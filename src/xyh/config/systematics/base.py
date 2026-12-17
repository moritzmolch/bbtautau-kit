from collections.abc import Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatch
from typing import Any

# Separators that must not occur in names of systematics: `__` separates the
# variable from the variation in histogram keys and `-` separates the fake
# factor variation from the shift in composed variation names
_FORBIDDEN_IN_NAMES = ("__", "-")


def _check_name(name: str, what: str) -> None:
    """
    Check that a systematic name can be used in histogram keys.

    Parameters
    ----------
    name : str
        The name, possibly a template.

    what : str
        Description of the name for the error message.

    Raises
    ------
    ValueError
        If the name is empty or contains `__` or `-`.
    """

    if not name:
        raise ValueError(f"The {what} must not be empty.")
    for forbidden in _FORBIDDEN_IN_NAMES:
        if forbidden in name:
            raise ValueError(
                f"The {what} '{name}' must not contain '{forbidden}'."
            )


def resolve_template(template: str, campaign_inst) -> str:
    """
    Resolve the `{year}` and `{postfix}` placeholders of a template.

    Parameters
    ----------
    template : str
        The template, e.g. `"CMS_pileup_{year}"`.

    campaign_inst : order.Campaign
        The campaign providing the auxiliary entries `year` and `postfix`.

    Returns
    -------
    str
        The template with the placeholders replaced. A missing postfix is
        replaced by the empty string.
    """

    return template.format(
        year=campaign_inst.x.year,
        postfix=campaign_inst.x("postfix", None) or "",
    )


def matches_any(value: str, patterns: tuple[str, ...]) -> bool:
    """
    Check whether a value matches at least one `fnmatch` pattern.

    Parameters
    ----------
    value : str
        The value to check.

    patterns : tuple[str, ...]
        The `fnmatch` patterns.

    Returns
    -------
    bool
        `True` if any pattern matches.
    """

    return any(fnmatch(value, p) for p in patterns)


@dataclass(frozen=True)
class NtupleShift:
    """
    Shape systematic from shifted ntuple branches.

    The ntuples contain the shifted quantities as branches
    `<quantity>__<shift>Up` and `<quantity>__<shift>Down`. The variations
    `<name>Up` and `<name>Down` replace the nominal columns in filters,
    weights, and variables by the shifted ones.

    Attributes
    ----------
    name : str
        The name in the datacard. May contain the placeholders `{year}` and
        `{postfix}`, see `resolve_template`.

    shift : str
        The branch suffix without the trailing `Up`/`Down`, with the same
        placeholders as `name`.

    processes : tuple[str, ...]
        `fnmatch` patterns of the process names the shift applies to. Data is
        never shifted. Default: all processes.

    channels : tuple[str, ...] | None
        Names of the channels the shift applies to. `None` means all channels.

    campaigns : tuple[str, ...] | None
        Names of the campaigns the shift applies to. `None` means all
        campaigns.

    weight : str | None
        Nominal weight column that is multiplied in the shifted variations
        only, e.g. `pdf_weight` for the theory shifts. Such weights are one
        in the nominal case and therefore not part of the nominal weights,
        so the shift would otherwise not find any column to replace. The
        weight is only added for datasets whose files contain the shift.
        Default: `None`.
    """

    name: str
    shift: str
    processes: tuple[str, ...] = ("*",)
    channels: tuple[str, ...] | None = None
    campaigns: tuple[str, ...] | None = None
    weight: str | None = None

    def __post_init__(self):
        _check_name(self.name, "name of a shift")
        if not self.shift:
            raise ValueError(f"The shift of '{self.name}' must not be empty.")
        if "__" in self.shift:
            raise ValueError(f"The shift '{self.shift}' must not contain '__'.")

    def resolve(self, campaign_inst) -> "NtupleShift":
        """
        Resolve the templates of the name and the shift for a campaign.

        Parameters
        ----------
        campaign_inst : order.Campaign
            The campaign.

        Returns
        -------
        NtupleShift
            A copy with resolved `name` and `shift`.
        """

        return NtupleShift(
            name=resolve_template(self.name, campaign_inst),
            shift=resolve_template(self.shift, campaign_inst),
            processes=self.processes,
            channels=self.channels,
            campaigns=self.campaigns,
            weight=self.weight,
        )

    def applies_to(self, campaign_inst, channel_inst, process_inst) -> bool:
        """
        Check whether the shift applies to a campaign, channel, and process.

        Parameters
        ----------
        campaign_inst : order.Campaign
            The campaign.

        channel_inst : order.Channel
            The channel.

        process_inst : order.Process
            The process.

        Returns
        -------
        bool
            `True` if campaign, channel, and process are selected.
        """

        return (
            (self.campaigns is None or campaign_inst.name in self.campaigns)
            and (self.channels is None or channel_inst.name in self.channels)
            and matches_any(process_inst.name, self.processes)
        )


@dataclass(frozen=True)
class Normalization:
    """
    Normalization uncertainty (`lnN`) that is only used by the fit stage.

    Attributes
    ----------
    name : str
        The name in the datacard.

    value : float | tuple[float, float] | Mapping[str, float] | None
        The relative size of the uncertainty as symmetric value, as
        `(down, up)` tuple, or as mapping from campaign names to values.
        `None` marks a placeholder whose value still has to be provided.

    processes : tuple[str, ...]
        `fnmatch` patterns of the process names. Default: all processes.

    channels : tuple[str, ...] | None
        Names of the channels. `None` means all channels.

    campaigns : tuple[str, ...] | None
        Names of the campaigns. `None` means all campaigns.
    """

    name: str
    value: float | tuple[float, float] | Mapping[str, float] | None
    processes: tuple[str, ...] = ("*",)
    channels: tuple[str, ...] | None = None
    campaigns: tuple[str, ...] | None = None

    def __post_init__(self):
        _check_name(self.name, "name of a normalization")


@dataclass(frozen=True)
class SystematicsConfig:
    """
    Settings of the systematics, corresponding to the Hydra group
    `systematics`.

    Attributes
    ----------
    enabled : bool
        Whether systematic variations are produced. If `False`, the
        productions are identical to productions without systematics support.

    include : tuple[str, ...]
        `fnmatch` patterns of the datacard names that are used.

    exclude : tuple[str, ...]
        `fnmatch` patterns of the datacard names that are dropped.

    variables : tuple[str, ...] | None
        Variables that are filled in shifted contexts. `None` means all
        variables. Nominal and fake factor contexts always get all variables.
    """

    enabled: bool = False
    include: tuple[str, ...] = ("*",)
    exclude: tuple[str, ...] = field(default_factory=tuple)
    variables: tuple[str, ...] | None = None

    @classmethod
    def from_cfg(cls, cfg: Any) -> "SystematicsConfig":
        """
        Create the settings from a Hydra configuration section.

        Parameters
        ----------
        cfg : Any
            The `systematics` section (`DictConfig`, mapping, or `None`).

        Returns
        -------
        SystematicsConfig
            The settings. `None` yields the defaults (disabled).
        """

        if cfg is None:
            return cls()
        variables = cfg.get("variables", None)
        return cls(
            enabled=bool(cfg.get("enabled", False)),
            include=tuple(cfg.get("include", ("*",))),
            exclude=tuple(cfg.get("exclude", ())),
            variables=None if variables is None else tuple(variables),
        )

    def selects(self, name: str) -> bool:
        """
        Check whether a datacard name passes the include and exclude filters.

        Parameters
        ----------
        name : str
            The datacard name.

        Returns
        -------
        bool
            `True` if the name matches an include and no exclude pattern.
        """

        return matches_any(name, self.include) and not matches_any(
            name, self.exclude
        )
