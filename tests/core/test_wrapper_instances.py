"""Unit tests for the instance sharing of `Wrapper.get_instance`."""

from collections import OrderedDict

import pytest

from xyh.core.wrapper import Wrapper, WrapperMeta


@pytest.fixture(autouse=True)
def reset_register():
    WrapperMeta._register.clear()
    yield
    WrapperMeta._register.clear()


def _define(counter):
    @Wrapper.wrap
    def base_wrapper(self):
        counter["base"] += 1
        return OrderedDict(a="1")

    @Wrapper.wrap
    def left_wrapper(self):
        out = self.get_instance("base_wrapper").nominal()
        out["left"] = "2"
        return out

    @Wrapper.wrap
    def top_wrapper(self):
        out = self.get_instance("left_wrapper").nominal()
        out.update(self.get_instance("base_wrapper").nominal())
        out["top"] = "3"
        return out

    return top_wrapper


def test_get_instance_shared_subwrapper_is_evaluated_once_per_tree():
    counter = {"base": 0}
    top = _define(counter)(x=1)
    assert counter["base"] == 1
    assert top.get_instance("base_wrapper") is top.get_instance("base_wrapper")


def test_get_instance_new_tree_evaluates_again():
    counter = {"base": 0}
    top = _define(counter)
    top(x=1)
    top(x=2)
    assert counter["base"] == 2


def test_nominal_result_mutation_does_not_affect_shared_instance():
    counter = {"base": 0}
    top = _define(counter)(x=1)
    base = top.get_instance("base_wrapper")
    base.nominal()["a"] = "changed"
    assert base.nominal() == OrderedDict(a="1")
