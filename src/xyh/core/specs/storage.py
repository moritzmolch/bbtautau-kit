from dataclasses import replace

from xyh.core.specs.specs import (
    Binning,
    Context,
    Dataset,
    Filter,
    FiltersAndWeights,
    Histogram,
    Weight,
)
from xyh.core.systematics import substitute_columns


class SpecsStorage:
    """
    Storage for specifications related to datasets, filters, weights, and
    histograms.

    This class provides an interface to retrieve specifications based on a given
    analysis context.
    """

    def __init__(
        self,
        dataset_specs: list[Dataset],
        filters_and_weights_specs: list[FiltersAndWeights],
        binning_specs: list[Binning],
    ):
        self._dataset_specs_lookup = {
            (s.campaign, s.channel, s.dataset): s for s in dataset_specs
        }
        self._filters_specs_lookup = {
            (
                s.campaign,
                s.channel,
                s.category,
                s.dataset,
                s.process,
                s.variation,
            ): s.filters
            for s in filters_and_weights_specs
        }
        self._weights_specs_lookup = {
            (
                s.campaign,
                s.channel,
                s.category,
                s.dataset,
                s.process,
                s.variation,
            ): s.weights
            for s in filters_and_weights_specs
        }
        self._column_map_lookup = {
            (
                s.campaign,
                s.channel,
                s.category,
                s.dataset,
                s.process,
                s.variation,
            ): dict(s.column_map)
            for s in filters_and_weights_specs
            if s.column_map
        }
        self._variables_lookup: dict[tuple[str, str, str], list[str]] = {}
        for s in binning_specs:
            self._variables_lookup.setdefault(
                (s.campaign, s.channel, s.category), []
            ).append(s.variable)
        self._binning_specs_lookup = {
            (
                s.campaign,
                s.channel,
                s.category,
                s.variable,
            ): s
            for s in binning_specs
        }

    def get_dataset_spec(self, context: Context) -> Dataset:
        """
        Get dataset specification for a given context.

        The method returns the dataset specification for a given campaign,
        channel, and dataset.

        Parameters
        ----------
        context : Context
            The analysis context.

        Returns
        -------
        Dataset
            The dataset specification corresponding to the given context.
        """

        return self._dataset_specs_lookup[
            (
                context.campaign,
                context.channel,
                context.dataset,
            )
        ]

    def get_filters_specs(self, context: Context) -> list[Filter]:
        """
        Get filter specifications for a given context.

        The method returns the list of filter specifications for a given
        campaign, channel, category, dataset, process, and variation.

        Parameters
        ----------
        context : Context
            The analysis context.

        Returns
        -------
        list[Filter]
            The list of filter specifications corresponding to the given
            context.
        """

        return self._filters_specs_lookup[
            (
                context.campaign,
                context.channel,
                context.category,
                context.dataset,
                context.process,
                context.variation,
            )
        ]

    def get_weights_specs(self, context: Context) -> list[Weight]:
        """
        Get weight specifications for a given context.

        The method returns the list of weight specifications for a given
        campaign, channel, category, dataset, process, and variation.

        Parameters
        ----------
        context : Context
            The analysis context.

        Returns
        -------
        list[Weight]
            The list of weight specifications corresponding to the given
            context.
        """

        return self._weights_specs_lookup[
            (
                context.campaign,
                context.channel,
                context.category,
                context.dataset,
                context.process,
                context.variation,
            )
        ]

    def get_variables(self, context: Context) -> list[str]:
        """
        Get the variables for which a binning exists in a given context.

        Variables can be restricted to a subset of channels, so the list
        depends on the campaign, channel, and category of the context.

        Parameters
        ----------
        context : Context
            The analysis context.

        Returns
        -------
        list[str]
            The names of the variables available in the context.

        Raises
        ------
        ValueError
            If no binning specs exist for the campaign, channel, and category
            of the context.
        """

        key = (context.campaign, context.channel, context.category)
        if key not in self._variables_lookup:
            raise ValueError(
                f"Binning specs for campaign {context.campaign}, channel "
                f"{context.channel}, category {context.category} not found"
            )
        return list(self._variables_lookup[key])

    def get_histogram_spec(self, context: Context, variable: str) -> Histogram:
        """
        Get histogram specification for a given context and variable.

        The method returns the histogram specification for a given campaign,
        channel, category, dataset, process, variation, and variable.

        Parameters
        ----------
        context: Context
            The analysis context.

        variable: str
            The variable for which the histogram specification is requested.

        In a shifted context, the binning expression is rewritten with the
        column map of the context, so that the variable is filled with the
        shifted columns. If the variable does not use any shifted column, the
        binning is unchanged.

        Returns
        -------
        Histogram
            The histogram specification corresponding to the given context and
            variable.
        """

        binning = self._binning_specs_lookup[
            (
                context.campaign,
                context.channel,
                context.category,
                variable,
            )
        ]

        # Rewrite the expression of the variable in shifted contexts
        column_map = self._column_map_lookup.get(
            (
                context.campaign,
                context.channel,
                context.category,
                context.dataset,
                context.process,
                context.variation,
            )
        )
        if column_map:
            expression = binning.expression or binning.variable
            shifted = substitute_columns(expression, column_map)
            if shifted != expression:
                binning = replace(binning, expression=shifted)

        return Histogram(
            binning=binning,
            dataset=context.dataset,
            process=context.process,
            variation=context.variation,
        )
