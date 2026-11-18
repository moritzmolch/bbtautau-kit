from dataclasses import dataclass

from xyh.core.specs.specs import (
    Binning,
    Dataset,
    Filter,
    Histogram,
    Spec,
    Weight,
)


@dataclass(frozen=True, eq=False, kw_only=True)
class _Group(Spec):
    weights: list[Weight]


def _binning(edges=(0.0, 1.0)):
    return Binning(
        campaign="c",
        channel="ch",
        category="cat",
        variable="pt",
        bin_edges=list(edges),
    )


def test_digest_equal_content_gives_equal_digest():
    a = Filter(name="f", expression="x > 0")
    b = Filter(name="f", expression="x > 0")
    assert a is not b
    assert a.digest == b.digest


def test_digest_different_content_gives_different_digest():
    a = Filter(name="f", expression="x > 0")
    b = Filter(name="f", expression="x > 1")
    assert a.digest != b.digest


def test_digest_class_name_is_part_of_digest():
    f = Filter(name="n", expression="x")
    w = Weight(name="n", expression="x")
    assert f.digest != w.digest


def test_digest_is_sha256_hex_and_cached():
    f = Filter(name="f", expression="x")
    assert len(f.digest) == 64
    assert f.digest is f.digest


def test_digest_dict_of_lists_field_is_content_based():
    a = Dataset(campaign="c", channel="ch", dataset="d", files={"main": ["a"]})
    b = Dataset(campaign="c", channel="ch", dataset="d", files={"main": ["a"]})
    c = Dataset(campaign="c", channel="ch", dataset="d", files={"main": ["b"]})
    assert a.digest == b.digest
    assert a.digest != c.digest


def test_digest_list_of_nested_specs_is_order_sensitive():
    w1, w2 = Weight(name="a", expression="1"), Weight(name="b", expression="2")
    assert _Group(weights=[w1, w2]).digest != _Group(weights=[w2, w1]).digest


def test_digest_nested_spec_enters_through_its_own_digest():
    w = Weight(name="a", expression="1")
    product = _Group(weights=[w])

    # Replace the cached digest of the nested spec: the parent digest must
    # follow it, which shows that the nested digest is used
    before = product.digest
    fresh = _Group(weights=[w])
    w.__dict__["digest"] = "forced"
    assert fresh.digest != before


def test_digest_nested_spec_content_change_changes_parent_digest():
    a = Histogram(
        binning=_binning((0.0, 1.0)),
        dataset="d",
        process="p",
        variation="nominal",
    )
    b = Histogram(
        binning=_binning((0.0, 2.0)),
        dataset="d",
        process="p",
        variation="nominal",
    )
    assert a.digest != b.digest


def test_digest_empty_spec_is_stable():
    assert Spec().digest == Spec().digest
