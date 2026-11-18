import pytest

from xyh.core.graph.node import Node, Output


def test_node_init_invalid_operation_raises_value_error(make_filter):
    with pytest.raises(ValueError, match="Invalid operation: bogus"):
        Node(operation="bogus", data=make_filter())


@pytest.mark.parametrize(
    "operation",
    [
        "input_files",
        "filter",
        "weight",
        "weight_product",
        "histogram",
        "write_histograms",
        "snapshot",
        "write_snapshots",
        "binning",
        "write_binning",
    ],
)
def test_node_init_valid_operation_accepted(operation, make_filter):
    node = Node(operation=operation, data=make_filter())
    assert node.operation == operation
    assert node.parents == ()


def test_node_hash_same_inputs_is_deterministic(make_filter):
    a = Node(operation="filter", data=make_filter())
    b = Node(operation="filter", data=make_filter())
    assert a is not b
    assert a.hash == b.hash
    assert hash(a) == hash(b)


def test_node_hash_is_sha256_hex(make_filter):
    h = Node(operation="filter", data=make_filter()).hash
    assert len(h) == 64
    int(h, 16)


def test_node_hash_different_data_differs(make_filter):
    a = Node(operation="filter", data=make_filter(expression="x > 0"))
    b = Node(operation="filter", data=make_filter(expression="x > 1"))
    assert a.hash != b.hash


def test_node_hash_different_operation_differs(make_filter):
    data = make_filter()
    a = Node(operation="filter", data=data)
    b = Node(operation="weight", data=data)
    assert a.hash != b.hash


def test_node_hash_different_parents_differs(make_filter, make_dataset):
    p1 = Node(operation="input_files", data=make_dataset(dataset="a"))
    p2 = Node(operation="input_files", data=make_dataset(dataset="b"))
    a = Node(operation="filter", data=make_filter(), parents=(p1,))
    b = Node(operation="filter", data=make_filter(), parents=(p2,))
    c = Node(operation="filter", data=make_filter())
    assert len({a.hash, b.hash, c.hash}) == 3


def test_node_hash_parent_order_matters(make_filter, make_dataset):
    p1 = Node(operation="input_files", data=make_dataset(dataset="a"))
    p2 = Node(operation="input_files", data=make_dataset(dataset="b"))
    a = Node(operation="filter", data=make_filter(), parents=(p1, p2))
    b = Node(operation="filter", data=make_filter(), parents=(p2, p1))
    assert a.hash != b.hash


def test_node_hash_is_cached(make_filter):
    node = Node(operation="filter", data=make_filter())
    assert node.hash is node.hash


def test_node_dunder_hash_usable_in_set(make_filter):
    a = Node(operation="filter", data=make_filter())
    b = Node(operation="filter", data=make_filter())
    # eq=False: identity equality, so equal-hash nodes stay distinct entries
    assert len({a, b}) == 2
    assert a in {a}


class TestOutput:
    def test_output_file_exists_isfile_not_isdir(self, tmp_path):
        f = tmp_path / "f.root"
        f.write_text("x")
        out = Output(path=str(f))
        assert out.exists()
        assert out.isfile()
        assert not out.isdir()

    def test_output_directory_exists_isdir_not_isfile(self, tmp_path):
        out = Output(path=str(tmp_path))
        assert out.exists()
        assert out.isdir()
        assert not out.isfile()

    def test_output_missing_path_all_false(self, tmp_path):
        out = Output(path=str(tmp_path / "missing"))
        assert not out.exists()
        assert not out.isfile()
        assert not out.isdir()


class TestNodeOutputs:
    def test_node_outputs_default_is_empty_dict(self, make_filter):
        assert Node(operation="filter", data=make_filter()).outputs == {}

    def test_node_outputs_default_not_shared_between_nodes(self, make_filter):
        a = Node(operation="filter", data=make_filter())
        b = Node(operation="filter", data=make_filter())
        assert a.outputs is not b.outputs

    def test_node_hash_different_output_paths_differ(self, make_filter):
        a = Node(
            operation="filter",
            data=make_filter(),
            outputs={"f": Output(path="/a")},
        )
        b = Node(
            operation="filter",
            data=make_filter(),
            outputs={"f": Output(path="/b")},
        )
        assert a.hash != b.hash

    def test_node_hash_equal_output_paths_equal(self, make_filter):
        a = Node(
            operation="filter",
            data=make_filter(),
            outputs={"f": Output(path="/a")},
        )
        b = Node(
            operation="filter",
            data=make_filter(),
            outputs={"f": Output(path="/a")},
        )
        assert a.hash == b.hash

    def test_node_hash_with_outputs_differs_from_without(self, make_filter):
        a = Node(operation="filter", data=make_filter())
        b = Node(
            operation="filter",
            data=make_filter(),
            outputs={"f": Output(path="/a")},
        )
        assert a.hash != b.hash


def test_node_hash_depends_on_parents(make_filter):
    p1 = Node(operation="filter", data=make_filter(name="p1"))
    p2 = Node(operation="filter", data=make_filter(name="p2"))
    a = Node(operation="filter", data=make_filter(), parents=(p1,))
    b = Node(operation="filter", data=make_filter(), parents=(p2,))
    assert a.hash != b.hash


def test_node_hash_depends_on_outputs(make_filter):
    a = Node(
        operation="filter",
        data=make_filter(),
        outputs={"out": Output(path="a.root")},
    )
    b = Node(
        operation="filter",
        data=make_filter(),
        outputs={"out": Output(path="b.root")},
    )
    c = Node(operation="filter", data=make_filter())
    assert len({a.hash, b.hash, c.hash}) == 3


def test_node_hash_output_order_does_not_matter(make_filter):
    o1, o2 = Output(path="a"), Output(path="b")
    a = Node(operation="filter", data=make_filter(), outputs={"x": o1, "y": o2})
    b = Node(operation="filter", data=make_filter(), outputs={"y": o2, "x": o1})
    assert a.hash == b.hash


def test_node_hash_uses_spec_digest_not_asdict(make_filter, monkeypatch):
    import xyh.core.graph.node as node_module

    def fail(*args, **kwargs):
        raise AssertionError("asdict must not be used")

    monkeypatch.setattr(node_module, "asdict", fail, raising=False)
    assert Node(operation="filter", data=make_filter()).hash
