import gzip
import json

import pytest
from networkx import DiGraph
from networkx.readwrite import json_graph

from xyh.core.graph import fragments


def _load(path):
    with gzip.open(path, "rt") as f:
        return json.load(f)


class TestWriteFragment:
    def test_items_are_written_without_brackets(self, tmp_path):
        path = fragments.write_fragment(tmp_path / "f.gz", [{"a": 1}, 2])
        with gzip.open(path, "rt") as f:
            assert f.read() == '{"a": 1}, 2'

    def test_no_items_write_nothing(self, tmp_path):
        assert fragments.write_fragment(tmp_path / "f.gz", []) is None
        assert not (tmp_path / "f.gz").exists()

    def test_text_is_written_unchanged(self, tmp_path):
        path = fragments.write_fragment_text(tmp_path / "f.gz", '"a": [1]')
        with gzip.open(path, "rt") as f:
            assert f.read() == '"a": [1]'


class TestJoinList:
    def test_joined_list_equals_the_concatenation(self, tmp_path):
        parts = [[{"a": 1}], [{"b": 2}, {"c": 3}], [{"d": 4}]]
        paths = [
            fragments.write_fragment(tmp_path / f"{i}.gz", items)
            for i, items in enumerate(parts)
        ]
        out = tmp_path / "out" / "list.json.gz"
        fragments.join_list(out, paths)
        assert _load(out) == [x for items in parts for x in items]

    def test_no_fragments_give_an_empty_list(self, tmp_path):
        fragments.join_list(tmp_path / "list.json.gz", [])
        assert _load(tmp_path / "list.json.gz") == []

    def test_existing_file_is_replaced_and_no_temporary_file_remains(
        self, tmp_path
    ):
        out = tmp_path / "list.json.gz"
        out.write_bytes(b"old")
        path = fragments.write_fragment(tmp_path / "f.gz", [1])
        fragments.join_list(out, [path])
        assert _load(out) == [1]
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            "f.gz",
            "list.json.gz",
        ]

    def test_failure_keeps_the_old_file_and_removes_the_temporary_file(
        self, tmp_path
    ):
        out = tmp_path / "list.json.gz"
        out.write_bytes(b"old")
        with pytest.raises(FileNotFoundError):
            fragments.join_list(out, [tmp_path / "missing.gz"])
        assert out.read_bytes() == b"old"
        assert [p.name for p in tmp_path.iterdir()] == ["list.json.gz"]

    def test_joined_file_is_read_by_the_plain_gzip_reader(self, tmp_path):
        paths = [
            fragments.write_fragment(tmp_path / f"{i}.gz", [i])
            for i in range(3)
        ]
        fragments.join_list(tmp_path / "list.json.gz", paths)
        with gzip.open(tmp_path / "list.json.gz", "rb") as f:
            assert json.loads(f.read()) == [0, 1, 2]


class TestJoinMapping:
    def test_members_of_the_fragments_form_one_object(self, tmp_path):
        paths = [
            fragments.write_fragment_text(tmp_path / "a.gz", '"a": [1, 2]'),
            fragments.write_fragment_text(tmp_path / "b.gz", '"b": []'),
        ]
        fragments.join_mapping(tmp_path / "m.json.gz", paths)
        loaded = _load(tmp_path / "m.json.gz")
        assert loaded == {"a": [1, 2], "b": []}
        assert list(loaded) == ["a", "b"]

    def test_no_fragments_give_an_empty_object(self, tmp_path):
        fragments.join_mapping(tmp_path / "m.json.gz", [])
        assert _load(tmp_path / "m.json.gz") == {}


class TestJoinGraph:
    @staticmethod
    def _graph(names):
        graph = DiGraph()
        for name in names:
            graph.add_node(name, type="T", spec={"name": name})
        graph.add_edges_from(zip(names, names[1:], strict=False))
        return graph

    def test_joined_graph_has_the_layout_of_node_link_data(self, tmp_path):
        specs = [
            json_graph.node_link_data(self._graph(["a", "b", "c"])),
            json_graph.node_link_data(self._graph(["d", "e"])),
        ]
        nodes = [
            fragments.write_fragment(tmp_path / f"n{i}.gz", s["nodes"])
            for i, s in enumerate(specs)
        ]
        edges = [
            fragments.write_fragment(tmp_path / f"e{i}.gz", s["edges"])
            for i, s in enumerate(specs)
        ]
        out = tmp_path / "graph.json.gz"
        fragments.join_graph(out, nodes, edges)

        loaded = _load(out)
        combined = self._graph(["a", "b", "c"])
        combined.update(self._graph(["d", "e"]))
        expected = json_graph.node_link_data(combined)
        assert loaded == expected
        assert list(loaded) == list(expected)

    def test_empty_graph_equals_the_empty_node_link_data(self, tmp_path):
        fragments.join_graph(tmp_path / "graph.json.gz", [], [])
        assert _load(tmp_path / "graph.json.gz") == json_graph.node_link_data(
            DiGraph()
        )

    def test_nodes_without_edges(self, tmp_path):
        nodes = [fragments.write_fragment(tmp_path / "n.gz", [{"id": "a"}])]
        fragments.join_graph(tmp_path / "graph.json.gz", nodes, [])
        loaded = _load(tmp_path / "graph.json.gz")
        assert loaded["nodes"] == [{"id": "a"}]
        assert loaded["edges"] == []
