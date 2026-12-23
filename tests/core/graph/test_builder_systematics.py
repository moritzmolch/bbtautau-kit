"""Tests of the graph builder for contexts of systematic shifts."""

from unittest.mock import create_autospec

import pytest

from xyh.core.graph import builder
from xyh.core.specs.specs import Context
from xyh.core.specs.storage import SpecsStorage


def _context(variation):
    return Context(
        campaign="c",
        channel="ch",
        category="cat",
        dataset="ds",
        process="p",
        variation=variation,
    )


@pytest.fixture
def storage(make_dataset, make_filter, make_weight, make_histogram):
    filters = {
        "nominal": [make_filter(name="f1"), make_filter(name="f2")],
    }
    filters["puUp"] = filters["nominal"]
    filters["jesUp"] = [
        make_filter(name="f1", expression="pt__jesUp > 0"),
        filters["nominal"][1],
    ]
    weights = {
        "nominal": [make_weight(name="w1", expression="puweight")],
        "puUp": [make_weight(name="w1", expression="puweight__puUp")],
        "jesUp": [make_weight(name="w1", expression="puweight")],
    }
    s = create_autospec(SpecsStorage, instance=True)
    s.get_dataset_spec.return_value = make_dataset()
    s.get_filters_specs.side_effect = lambda c: filters[c.variation]
    s.get_weights_specs.side_effect = lambda c: weights[c.variation]
    s.get_histogram_spec.side_effect = lambda c, v: make_histogram(
        variable=v, dataset=c.dataset, process=c.process, variation=c.variation
    )
    s.get_variables.return_value = ["pt", "eta"]
    return s


def _chains(storage, variations):
    registry = builder._NodeRegistry()
    chains = builder._build_dataset_chains(
        [_context(v) for v in variations], storage, registry, True
    )
    return {c.context.variation: c for c in chains}


def test_weight_only_shift_shares_the_nominal_filter_chain(storage):
    chains = _chains(storage, ["nominal", "puUp"])
    assert chains["puUp"].node is chains["nominal"].node
    assert chains["puUp"].node.hash == chains["nominal"].node.hash


def test_weight_only_shift_has_own_weight_column(storage):
    chains = _chains(storage, ["nominal", "puUp"])
    assert (
        chains["puUp"].weights.total_weight_column
        != chains["nominal"].weights.total_weight_column
    )


def test_shift_of_selection_shares_only_the_unchanged_prefix(storage):
    chains = _chains(storage, ["nominal", "jesUp"])
    nominal, shifted = chains["nominal"].node, chains["jesUp"].node
    assert shifted.hash != nominal.hash
    # The first filter differs, so the chains are disjoint behind the inputs
    assert shifted.parents[0].parents[0] is nominal.parents[0].parents[0]


def _leaves(storage, variation, shifted_variables):
    registry = builder._NodeRegistry()
    (chain,) = builder._build_dataset_chains(
        [_context(variation)], storage, registry, True
    )
    return builder._build_context_nodes_for_histograms(
        chain, storage, None, registry, shifted_variables=shifted_variables
    )


@pytest.mark.parametrize(
    ("variation", "expected"),
    [
        ("nominal", ["pt", "eta"]),
        ("puUp", ["eta"]),
    ],
)
def test_shifted_variables_restrict_only_shifted_contexts(
    storage, variation, expected
):
    leaves = _leaves(storage, variation, ["eta"])
    assert [n.data.binning.variable for n in leaves] == expected


def test_fake_factors_context_is_not_restricted(storage, make_filter):
    storage.get_filters_specs.side_effect = lambda c: [make_filter(name="f1")]
    storage.get_weights_specs.side_effect = lambda c: []
    leaves = _leaves(storage, "fake_factors", ["eta"])
    assert [n.data.binning.variable for n in leaves] == ["pt", "eta"]


def test_no_shifted_variables_keeps_all_variables(storage):
    leaves = _leaves(storage, "puUp", None)
    assert [n.data.binning.variable for n in leaves] == ["pt", "eta"]
