import logging
import re
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from functools import lru_cache
from typing import cast

from xyh.config.systematics import NtupleShift, SystematicsConfig
from xyh.core.variations import BaseVariation
from xyh.variations import default_variations

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------------
# Expression rewriting
# ------------------------------------------------------------------------------

# Tokens of C++ expressions that matter for the column substitution. The
# alternatives are tried in order at every position, so string and character
# literals and numbers are consumed as a whole and never contain identifiers.
_TOKEN_PATTERN = re.compile(
    r"""
    (?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
    |(?P<number>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?[A-Za-z]*)
    |(?P<identifier>[A-Za-z_]\w*)
    """,
    re.VERBOSE,
)

# Operators after which an identifier is a member or a scoped name, which is
# never a column
_MEMBER_ACCESS = (".", "::", "->")


def _iter_identifiers(expression: str) -> Iterator[re.Match[str]]:
    """
    Iterate over the identifiers of an expression that can be columns.

    Identifiers inside string and character literals are skipped (e.g. the
    `"nominal"` argument of a correctionlib call). So are identifiers that
    follow a member access (`.`, `->`) or a scope operator (`::`), since they
    name members or scoped entities and not columns. Function names are
    identifiers like any other and are only replaced if they are keys of the
    column mapping.

    Parameters
    ----------
    expression : str
        The C++ expression.

    Yields
    ------
    re.Match[str]
        The match of every candidate identifier.
    """

    for match in _TOKEN_PATTERN.finditer(expression):
        if match.lastgroup != "identifier":
            continue

        # Skip members and scoped names
        preceding = expression[: match.start()].rstrip()
        if preceding.endswith(_MEMBER_ACCESS):
            continue

        yield match


@lru_cache(maxsize=2**16)
def _substitute(expression: str, items: frozenset[tuple[str, str]]) -> str:
    """Memoized implementation of `substitute_columns`."""

    mapping = dict(items)
    parts = []
    position = 0
    for match in _iter_identifiers(expression):
        replacement = mapping.get(match.group())
        if replacement is None:
            continue
        parts.append(expression[position : match.start()])
        parts.append(replacement)
        position = match.end()
    parts.append(expression[position:])
    return "".join(parts)


def substitute_columns(expression: str, mapping: Mapping[str, str]) -> str:
    """
    Replace column names in an expression.

    Only whole identifiers are replaced: `pt_1` is not touched by a mapping
    for `pt`. Identifiers in string literals, in numbers, and after member
    access or scope operators (`obj.pt`, `ns::pt`) are left alone. The result
    is memoized on the expression and the mapping.

    Parameters
    ----------
    expression : str
        The C++ expression.

    mapping : Mapping[str, str]
        Mapping of column names to their replacement.

    Returns
    -------
    str
        The expression with the replacements applied.
    """

    return _substitute(expression, frozenset(mapping.items()))


def used_columns(
    expressions: Iterable[str],
    mapping: Mapping[str, str],
) -> dict[str, str]:
    """
    Get the entries of a column mapping that are used in expressions.

    Parameters
    ----------
    expressions : Iterable[str]
        The C++ expressions.

    mapping : Mapping[str, str]
        Mapping of column names to their replacement.

    Returns
    -------
    dict[str, str]
        The entries of `mapping` whose key is an identifier of any expression,
        in order of first use.
    """

    used: dict[str, str] = {}
    for expression in expressions:
        for match in _iter_identifiers(expression):
            name = match.group()
            if name in mapping:
                used.setdefault(name, mapping[name])
    return used


# ------------------------------------------------------------------------------
# Variations
# ------------------------------------------------------------------------------


class ShiftVariation(BaseVariation):
    """
    Variation of a systematic shift of the ntuple branches.

    The variation replaces the nominal columns in the filter and weight
    expressions by their shifted counterparts. Filter and weight names are
    unchanged. A variation can be composed with another variation (e.g. the
    fake factor variation), which is applied first.

    Attributes
    ----------
    name : str
        The name of the variation, e.g. `"CMS_pileup_2024Up"` or
        `"fake_factors-CMS_pileup_2024Up"`.

    column_map : dict[str, str]
        Mapping of nominal column names to the shifted columns.

    base : BaseVariation | None
        Variation that is applied before the shift.

    extra_weights : dict[str, str]
        Weights (name to nominal expression) that are appended before the
        shift is applied, e.g. `{"pdf_weight": "pdf_weight"}` for weights
        that are one in the nominal case and not part of the nominal
        weights. Weights whose name is already present are not added.
    """

    column_map: dict[str, str]
    base: BaseVariation | None
    extra_weights: dict[str, str]

    def __init__(
        self,
        name: str,
        column_map: Mapping[str, str],
        base: BaseVariation | None = None,
        extra_weights: Mapping[str, str] | None = None,
    ):
        super().__init__(
            name=name,
            column_map=dict(column_map),
            base=base,
            extra_weights=dict(extra_weights or {}),
        )

    def skip(self) -> bool:
        return self.base.skip() if self.base is not None else False

    def apply_base(
        self,
        filters: OrderedDict[str, str],
        weights: OrderedDict[str, str],
    ) -> tuple[OrderedDict[str, str], OrderedDict[str, str]]:
        """
        Apply only the base variation, without the shift.

        Parameters
        ----------
        filters : OrderedDict[str, str]
            The nominal filter expressions.

        weights : OrderedDict[str, str]
            The nominal weight expressions.

        Returns
        -------
        tuple[OrderedDict[str, str], OrderedDict[str, str]]
            The expressions of the base context.
        """

        if self.base is not None:
            filters, weights = self.base.apply(filters, weights)

        # Append the weights that only enter the shifted variation
        if self.extra_weights:
            weights = OrderedDict(weights)
            for name, expression in self.extra_weights.items():
                weights.setdefault(name, expression)
        return filters, weights

    def used_column_map(
        self,
        filters: OrderedDict[str, str],
        weights: OrderedDict[str, str],
        variable_expressions: Iterable[str] = (),
    ) -> dict[str, str]:
        """
        Get the entries of the column map that a context uses.

        Parameters
        ----------
        filters : OrderedDict[str, str]
            The nominal filter expressions.

        weights : OrderedDict[str, str]
            The nominal weight expressions.

        variable_expressions : Iterable[str]
            The expressions of the variables that are filled in the context.

        Returns
        -------
        dict[str, str]
            The used entries. An empty mapping means that the shift changes
            nothing in the context.
        """

        base_filters, base_weights = self.apply_base(filters, weights)
        return used_columns(
            [
                *base_filters.values(),
                *base_weights.values(),
                *variable_expressions,
            ],
            self.column_map,
        )

    def apply(
        self,
        filters: OrderedDict[str, str],
        weights: OrderedDict[str, str],
    ) -> tuple[OrderedDict[str, str], OrderedDict[str, str]]:
        filters, weights = self.apply_base(filters, weights)
        return (
            OrderedDict(
                (k, substitute_columns(v, self.column_map))
                for k, v in filters.items()
            ),
            OrderedDict(
                (k, substitute_columns(v, self.column_map))
                for k, v in weights.items()
            ),
        )


def column_map_of_shift(
    shift: str,
    direction: str,
    shift_columns: Mapping[str, frozenset[str]] | None,
) -> dict[str, str]:
    """
    Build the mapping of nominal to shifted columns of a shift.

    Parameters
    ----------
    shift : str
        The branch suffix without direction.

    direction : str
        `"Up"` or `"Down"`.

    shift_columns : Mapping[str, frozenset[str]] | None
        For every shift with direction the nominal quantities that have a
        shifted branch, see `xyh.core.specs.ntuple_index.discover_ntuples`.
        `None` or a missing shift gives an empty mapping.

    Returns
    -------
    dict[str, str]
        Mapping of nominal quantity names to `<quantity>__<shift><direction>`.
    """

    quantities = (shift_columns or {}).get(f"{shift}{direction}", frozenset())
    return {q: f"{q}__{shift}{direction}" for q in sorted(quantities)}


_DIRECTIONS = ("Up", "Down")


def _extra_weights(
    shift: NtupleShift,
    column_map: Mapping[str, str],
) -> dict[str, str]:
    """
    Get the weights that a shift adds to its variations.

    The weight of the shift is only added if the files of the dataset contain
    a shifted branch of it, so that datasets without the branch (e.g.
    without LHE weights) never read the nominal column.

    Parameters
    ----------
    shift : NtupleShift
        The shift.

    column_map : Mapping[str, str]
        The column map of the shift for the dataset.

    Returns
    -------
    dict[str, str]
        Mapping of the weight name to its nominal expression, empty if the
        shift has no weight or the dataset does not contain it.
    """

    if shift.weight is None or shift.weight not in column_map:
        return {}
    return {shift.weight: shift.weight}


def gen_variations(
    campaign_inst,
    channel_inst,
    category_inst,
    process_inst,
    dataset_inst,
    cfg: SystematicsConfig | None = None,
    systematics: Sequence[object] = (),
    shift_columns: Mapping[str, frozenset[str]] | None = None,
) -> Iterator[tuple[str, BaseVariation | None]]:
    """
    Generate the variations of an analysis context.

    This is the single source of the variation names, used by the creation of
    the specs and by the merging of the histograms. The order is: `nominal`,
    the default variations (e.g. `fake_factors`), `<name>Up/Down` for every
    applicable shift in the order of `systematics`, and
    `fake_factors-<name>Up/Down` for the shifts of the contexts that have the
    `fake_factors` variation. Shifts are never applied to data.

    The generator does not check whether a shift changes anything or whether
    the files contain it, since this needs the expressions. Without
    `shift_columns` (e.g. when merging) the shift variations have an empty
    column map and only the names are meaningful.

    Parameters
    ----------
    campaign_inst : order.Campaign
        The campaign.

    channel_inst : order.Channel
        The channel.

    category_inst : order.Category
        The category.

    process_inst : order.Process
        The process.

    dataset_inst : order.Dataset
        The dataset.

    cfg : SystematicsConfig | None
        The systematics settings. `None` or disabled yields only `nominal`
        and the default variations.

    systematics : Sequence[object]
        The systematics of the campaign and channel (the result of the
        configured `systematics_fn`). Entries that are not `NtupleShift` are
        ignored.

    shift_columns : Mapping[str, frozenset[str]] | None
        The shifted quantities of the dataset by shift with direction.
        Default: `None`.

    Yields
    ------
    tuple[str, BaseVariation | None]
        The variation name and the variation object, `None` for `nominal`.
    """

    # Nominal and default variations are always present
    yield "nominal", None
    context = {
        "campaign_inst": campaign_inst,
        "channel_inst": channel_inst,
        "category_inst": category_inst,
        "dataset_inst": dataset_inst,
        "process_inst": process_inst,
    }
    default: list[BaseVariation] = []
    for variation_class in cast(
        Sequence[type[BaseVariation]], default_variations
    ):
        variation = variation_class(**context)
        if variation.skip():
            logger.debug(
                f"Skipping variation {variation.name} for this context"
            )
            continue
        default.append(variation)
        yield variation.name, variation

    # Shifts are only generated if enabled and never for data
    if cfg is None or not cfg.enabled:
        return
    is_data = bool(
        getattr(dataset_inst, "is_data", False)
        or getattr(process_inst, "is_data", False)
    )
    if is_data:
        return

    # Select the shifts of this context
    shifts = [
        s
        for s in systematics
        if isinstance(s, NtupleShift)
        and s.applies_to(campaign_inst, channel_inst, process_inst)
        and cfg.selects(s.name)
    ]

    # Plain shifts of the nominal context
    for shift in shifts:
        for direction in _DIRECTIONS:
            column_map = column_map_of_shift(
                shift.shift, direction, shift_columns
            )
            yield (
                f"{shift.name}{direction}",
                ShiftVariation(
                    name=f"{shift.name}{direction}",
                    column_map=column_map,
                    extra_weights=_extra_weights(shift, column_map),
                ),
            )

    # Shifts composed with the other default variations, i.e. the fake factor
    # variation, which is what the jetfakes estimate subtracts the MC from
    for base in default:
        for shift in shifts:
            for direction in _DIRECTIONS:
                name = f"{base.name}-{shift.name}{direction}"
                column_map = column_map_of_shift(
                    shift.shift, direction, shift_columns
                )
                yield (
                    name,
                    ShiftVariation(
                        name=name,
                        column_map=column_map,
                        base=base,
                        extra_weights=_extra_weights(shift, column_map),
                    ),
                )
