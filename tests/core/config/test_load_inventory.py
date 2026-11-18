"""Unit tests for the memoization in `load_inventory`."""

import sys
import types

import pytest
from omegaconf import OmegaConf

from xyh.core.config import clear_inventory_cache, load_inventory


@pytest.fixture
def factory(monkeypatch):
    calls = []
    module = types.ModuleType("fake_inventory_module")

    def create(campaign, channel, **kwargs):
        calls.append((campaign, channel, kwargs))
        return object()

    module.create = create
    monkeypatch.setitem(sys.modules, "fake_inventory_module", module)
    clear_inventory_cache()
    yield calls
    clear_inventory_cache()


PATH = "fake_inventory_module.create"


def test_load_inventory_same_arguments_calls_factory_once(factory):
    a = load_inventory(PATH, "c", "ch", process_set="x")
    b = load_inventory(PATH, "c", "ch", process_set="x")
    assert a is b
    assert len(factory) == 1


def test_load_inventory_different_arguments_calls_factory_again(factory):
    a = load_inventory(PATH, "c", "ch")
    b = load_inventory(PATH, "c", "other")
    c = load_inventory(PATH, "c", "ch", process_set="y")
    assert len({id(a), id(b), id(c)}) == 3
    assert len(factory) == 3


def test_load_inventory_dictconfig_kwargs_are_memoized(factory):
    cfg1 = OmegaConf.create({"a": [1, 2], "b": {"c": 3}})
    cfg2 = OmegaConf.create({"b": {"c": 3}, "a": [1, 2]})
    a = load_inventory(PATH, "c", "ch", opts=cfg1)
    b = load_inventory(PATH, "c", "ch", opts=cfg2)
    c = load_inventory(PATH, "c", "ch", opts=OmegaConf.create({"a": [1]}))
    assert a is b
    assert a is not c
    assert len(factory) == 2


def test_load_inventory_unhashable_kwargs_skip_cache(factory):
    class Unhashable:
        __hash__ = None

    a = load_inventory(PATH, "c", "ch", opt=Unhashable())
    b = load_inventory(PATH, "c", "ch", opt=Unhashable())
    assert a is not b
    assert len(factory) == 2
