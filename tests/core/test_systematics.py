"""Unit tests for the expression rewriting and variation generation."""

from collections import OrderedDict
from types import SimpleNamespace

import pytest

from xyh.config.systematics import NtupleShift, SystematicsConfig
from xyh.core import systematics as module
from xyh.core.systematics import (
    ShiftVariation,
    column_map_of_shift,
    gen_variations,
    substitute_columns,
    used_columns,
)


class TestSubstituteColumns:
    def test_whole_identifier_is_replaced(self):
        assert substitute_columns("pt_1 > 20", {"pt_1": "pt_1__up"}) == (
            "pt_1__up > 20"
        )

    def test_partial_identifier_is_not_replaced(self):
        result = substitute_columns("pt_1 + pt_10 + xpt_1", {"pt_1": "A"})
        assert result == "A + pt_10 + xpt_1"

    def test_string_literal_is_not_touched(self):
        expression = 'corr->evaluate({"nominal", pt_1})'
        mapping = {"nominal": "X", "pt_1": "Y"}
        assert substitute_columns(expression, mapping) == (
            'corr->evaluate({"nominal", Y})'
        )

    def test_string_literal_with_escaped_quote_is_skipped_as_a_whole(self):
        expression = r'f("a\"pt_1", pt_1)'
        assert substitute_columns(expression, {"pt_1": "Y"}) == (
            r'f("a\"pt_1", Y)'
        )

    def test_character_literal_is_not_touched(self):
        assert substitute_columns("f('x', x)", {"x": "Y"}) == "f('x', Y)"

    def test_function_name_is_kept_unless_mapped(self):
        expression = "abs(eta_1) < 2.1 && sqrt(pt_1)"
        result = substitute_columns(expression, {"eta_1": "e", "pt_1": "p"})
        assert result == "abs(e) < 2.1 && sqrt(p)"

    def test_function_name_in_mapping_is_replaced(self):
        assert substitute_columns("abs(x)", {"abs": "fabs"}) == "fabs(x)"

    @pytest.mark.parametrize("expression", ["obj.pt", "obj . pt", "p->pt"])
    def test_member_access_is_not_replaced(self, expression):
        result = substitute_columns(expression, {"pt": "X"})
        assert "X" not in result

    def test_scoped_name_is_not_replaced(self):
        assert substitute_columns("ns::pt", {"pt": "X"}) == "ns::pt"

    def test_number_suffix_is_not_replaced(self):
        assert substitute_columns("1e5f + e5f", {"e5f": "X", "f": "Y"}) == (
            "1e5f + X"
        )

    def test_empty_mapping_returns_expression(self):
        assert substitute_columns("a + b", {}) == "a + b"

    def test_multiline_expression_keeps_whitespace(self):
        expression = "(\n    a > 0\n    && b\n)"
        assert substitute_columns(expression, {"b": "c"}) == (
            "(\n    a > 0\n    && c\n)"
        )


class TestUsedColumns:
    def test_only_used_pairs_are_returned(self):
        used = used_columns(["a + b", 'f("c")'], {"a": "A", "c": "C", "d": "D"})
        assert used == {"a": "A"}

    def test_nothing_used_gives_empty_mapping(self):
        assert used_columns(["x"], {"y": "Y"}) == {}


class TestShiftVariation:
    def test_apply_rewrites_filters_and_weights_and_keeps_names(self):
        variation = ShiftVariation("sUp", {"a": "a__sUp", "w": "w__sUp"})
        filters, weights = variation.apply(
            OrderedDict(f1="a > 0", f2="b > 0"), OrderedDict(w1="w * 2")
        )
        assert list(filters.items()) == [("f1", "a__sUp > 0"), ("f2", "b > 0")]
        assert list(weights.items()) == [("w1", "w__sUp * 2")]

    def test_apply_composes_with_base_variation_first(self):
        class Base:
            name = "base"

            def skip(self):
                return False

            def apply(self, filters, weights):
                return filters, OrderedDict(weights, extra="ff")

        variation = ShiftVariation("base-sUp", {"ff": "ff__sUp"}, base=Base())
        _, weights = variation.apply(OrderedDict(), OrderedDict(w="1"))
        assert dict(weights) == {"w": "1", "extra": "ff__sUp"}

    def test_used_column_map_includes_variable_expressions(self):
        variation = ShiftVariation("sUp", {"a": "A", "v": "V", "z": "Z"})
        used = variation.used_column_map(
            OrderedDict(f="a > 0"), OrderedDict(), ["v * 2"]
        )
        assert used == {"a": "A", "v": "V"}

    def test_used_column_map_empty_if_nothing_is_shifted(self):
        variation = ShiftVariation("sUp", {"z": "Z"})
        assert (
            variation.used_column_map(
                OrderedDict(f="a > 0"), OrderedDict(w="1"), ["v"]
            )
            == {}
        )

    def test_skip_follows_base_variation(self):
        base = SimpleNamespace(skip=lambda: True)
        assert ShiftVariation("n", {}, base=base).skip()  # pyright: ignore
        assert not ShiftVariation("n", {}).skip()


def test_column_map_of_shift_builds_shifted_column_names():
    columns = {"sUp": frozenset({"b", "a"}), "sDown": frozenset({"a"})}
    assert column_map_of_shift("s", "Up", columns) == {
        "a": "a__sUp",
        "b": "b__sUp",
    }


@pytest.mark.parametrize("columns", [None, {}, {"otherUp": frozenset("a")}])
def test_column_map_of_shift_unknown_shift_is_empty(columns):
    assert column_map_of_shift("s", "Up", columns) == {}


def _fake_variation(name, skip=False):
    class Variation:
        def __init__(self, **kwargs):
            pass

        def skip(self):
            return skip

        def apply(self, filters, weights):
            return filters, OrderedDict(weights, ff="fake_factor")

    Variation.name = name
    return Variation


@pytest.fixture
def insts():
    return {
        "campaign_inst": SimpleNamespace(name="c24"),
        "channel_inst": SimpleNamespace(name="mt"),
        "category_inst": SimpleNamespace(name="cat"),
        "process_inst": SimpleNamespace(name="dy", is_data=False),
        "dataset_inst": SimpleNamespace(name="ds", is_data=False),
    }


@pytest.fixture
def cfg():
    return SystematicsConfig(enabled=True)


@pytest.fixture
def shifts():
    return [
        NtupleShift(name="jes", shift="jes_stem"),
        NtupleShift(name="pu", shift="pu_stem"),
    ]


@pytest.fixture
def default(monkeypatch):
    monkeypatch.setattr(module, "default_variations", [_fake_variation("ff")])


def _names(insts, **kwargs):
    return [n for n, _ in gen_variations(**insts, **kwargs)]


class TestGenVariations:
    def test_order_is_nominal_default_shifts_then_composed(
        self, insts, cfg, shifts, default
    ):
        assert _names(insts, cfg=cfg, systematics=shifts) == [
            "nominal",
            "ff",
            "jesUp",
            "jesDown",
            "puUp",
            "puDown",
            "ff-jesUp",
            "ff-jesDown",
            "ff-puUp",
            "ff-puDown",
        ]

    def test_nominal_has_no_variation_object(self, insts, default):
        (nominal, _) = list(gen_variations(**insts))[0:2]
        assert nominal == ("nominal", None)

    def test_disabled_config_yields_only_nominal_and_defaults(
        self, insts, shifts, default
    ):
        disabled = SystematicsConfig(enabled=False)
        assert _names(insts, cfg=disabled, systematics=shifts) == [
            "nominal",
            "ff",
        ]
        assert _names(insts, cfg=None, systematics=shifts) == ["nominal", "ff"]

    def test_skipped_default_variation_has_no_composed_shifts(
        self, insts, cfg, shifts, monkeypatch
    ):
        monkeypatch.setattr(
            module, "default_variations", [_fake_variation("ff", skip=True)]
        )
        assert _names(insts, cfg=cfg, systematics=shifts) == [
            "nominal",
            "jesUp",
            "jesDown",
            "puUp",
            "puDown",
        ]

    @pytest.mark.parametrize("attribute", ["dataset_inst", "process_inst"])
    def test_data_gets_no_shifts(self, insts, cfg, shifts, default, attribute):
        insts[attribute] = SimpleNamespace(name="data", is_data=True)
        assert _names(insts, cfg=cfg, systematics=shifts) == ["nominal", "ff"]

    def test_include_and_exclude_filter_by_datacard_name(
        self, insts, shifts, default
    ):
        cfg = SystematicsConfig(
            enabled=True, include=("j*", "pu"), exclude=("pu",)
        )
        assert _names(insts, cfg=cfg, systematics=shifts) == [
            "nominal",
            "ff",
            "jesUp",
            "jesDown",
            "ff-jesUp",
            "ff-jesDown",
        ]

    def test_shift_restricted_to_other_channel_is_dropped(
        self, insts, cfg, default
    ):
        shifts = [NtupleShift(name="x", shift="x", channels=("et",))]
        assert _names(insts, cfg=cfg, systematics=shifts) == ["nominal", "ff"]

    def test_shift_restricted_by_process_pattern(self, insts, cfg, default):
        shifts = [
            NtupleShift(name="a", shift="a", processes=("dy*",)),
            NtupleShift(name="b", shift="b", processes=("tt*",)),
        ]
        names = _names(insts, cfg=cfg, systematics=shifts)
        assert "aUp" in names and "bUp" not in names

    def test_non_shift_systematics_are_ignored(self, insts, cfg, default):
        from xyh.config.systematics import Normalization

        norm = Normalization(name="lumi", value=None)
        assert _names(insts, cfg=cfg, systematics=[norm]) == ["nominal", "ff"]

    def test_names_never_contain_double_underscore(
        self, insts, cfg, shifts, default
    ):
        assert all(
            "__" not in n for n in _names(insts, cfg=cfg, systematics=shifts)
        )

    def test_column_map_is_built_from_shift_columns(self, insts, cfg, default):
        shifts = [NtupleShift(name="jes", shift="stem")]
        columns = {"stemUp": frozenset({"pt"}), "stemDown": frozenset({"pt"})}
        variations = dict(
            gen_variations(
                **insts, cfg=cfg, systematics=shifts, shift_columns=columns
            )
        )
        up = variations["jesUp"]
        assert isinstance(up, ShiftVariation)
        assert up.column_map == {"pt": "pt__stemUp"}
        assert variations["jesDown"].column_map == {"pt": "pt__stemDown"}  # pyright: ignore

    def test_without_shift_columns_only_names_are_generated(
        self, insts, cfg, default
    ):
        shifts = [NtupleShift(name="jes", shift="stem")]
        variations = dict(gen_variations(**insts, cfg=cfg, systematics=shifts))
        assert variations["jesUp"].column_map == {}  # pyright: ignore


class TestShiftWeights:
    @pytest.fixture
    def pdf(self):
        return [NtupleShift(name="pdf", shift="pdf", weight="pdf_weight")]

    def _variations(self, insts, cfg, shifts, columns):
        return dict(
            gen_variations(
                **insts, cfg=cfg, systematics=shifts, shift_columns=columns
            )
        )

    def test_weight_is_added_and_shifted_if_dataset_has_shift(
        self, insts, cfg, default, pdf
    ):
        columns = {
            "pdfUp": frozenset({"pdf_weight"}),
            "pdfDown": frozenset({"pdf_weight"}),
        }
        up = self._variations(insts, cfg, pdf, columns)["pdfUp"]
        nominal = OrderedDict(lumi="lumi_weight")
        _, weights = up.apply(OrderedDict(), nominal)  # pyright: ignore
        assert weights == OrderedDict(
            lumi="lumi_weight", pdf_weight="pdf_weight__pdfUp"
        )
        assert nominal == OrderedDict(lumi="lumi_weight")

    def test_added_weight_makes_shift_used(self, insts, cfg, default, pdf):
        columns = {"pdfUp": frozenset({"pdf_weight"})}
        up = self._variations(insts, cfg, pdf, columns)["pdfUp"]
        used = up.used_column_map(  # pyright: ignore
            OrderedDict(sel="pt_1 > 20"), OrderedDict(lumi="lumi_weight")
        )
        assert used == {"pdf_weight": "pdf_weight__pdfUp"}

    def test_weight_not_added_if_dataset_lacks_shift(
        self, insts, cfg, default, pdf
    ):
        up = self._variations(insts, cfg, pdf, {})["pdfUp"]
        _, weights = up.apply(  # pyright: ignore
            OrderedDict(), OrderedDict(lumi="lumi_weight")
        )
        assert weights == OrderedDict(lumi="lumi_weight")

    def test_weight_already_in_nominal_weights_is_not_duplicated(
        self, insts, cfg, default, pdf
    ):
        columns = {"pdfUp": frozenset({"pdf_weight"})}
        up = self._variations(insts, cfg, pdf, columns)["pdfUp"]
        _, weights = up.apply(  # pyright: ignore
            OrderedDict(), OrderedDict(pdf_weight="pdf_weight")
        )
        assert weights == OrderedDict(pdf_weight="pdf_weight__pdfUp")

    def test_composed_fake_factor_shift_adds_weight(
        self, insts, cfg, default, pdf
    ):
        columns = {"pdfUp": frozenset({"pdf_weight"})}
        up = self._variations(insts, cfg, pdf, columns)["ff-pdfUp"]
        _, weights = up.apply(OrderedDict(), OrderedDict())  # pyright: ignore
        assert weights == OrderedDict(
            ff="fake_factor", pdf_weight="pdf_weight__pdfUp"
        )
