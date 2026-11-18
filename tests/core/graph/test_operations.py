import logging
import os
from dataclasses import replace
from unittest.mock import MagicMock

import numpy as np
import pytest

from xyh.core.graph import operations
from xyh.core.graph.artifacts import Artifacts
from xyh.core.graph.node import Node, Output
from xyh.core.specs.specs import Defines, HistogramsOutput, Snapshot, Spec


@pytest.fixture
def artifacts():
    return {}


def _with_parent(artifacts, make_dataset, df):
    parent = Node(operation="input_files", data=make_dataset())
    artifacts[parent.hash] = Artifacts(data_frame=df)
    return parent


class TestGetSingleParent:
    def test_get_single_parent_one_parent_returns_it(
        self, make_dataset, make_filter
    ):
        p = Node(operation="input_files", data=make_dataset())
        n = Node(operation="filter", data=make_filter(), parents=(p,))
        assert operations._get_single_parent(n) is p

    def test_get_single_parent_no_parent_raises(self, make_filter):
        n = Node(operation="filter", data=make_filter())
        with pytest.raises(ValueError, match="exactly one parent.*has 0"):
            operations._get_single_parent(n)

    def test_get_single_parent_two_parents_raises(
        self, make_dataset, make_filter
    ):
        p1 = Node(operation="input_files", data=make_dataset(dataset="a"))
        p2 = Node(operation="input_files", data=make_dataset(dataset="b"))
        n = Node(operation="filter", data=make_filter(), parents=(p1, p2))
        with pytest.raises(ValueError, match="exactly one parent.*has 2"):
            operations._get_single_parent(n)


class TestInputFiles:
    @pytest.fixture
    def root(self, monkeypatch):
        mock_root = MagicMock()

        def tchain(name):
            c = MagicMock()
            c.GetListOfFiles.return_value.GetEntries.return_value = 1
            return c

        mock_root.TChain.side_effect = tchain
        monkeypatch.setattr(
            "xyh.core.graph.operations.ROOT", mock_root, raising=False
        )
        return mock_root

    def test_input_files_builds_chains_and_adds_files(
        self, root, make_dataset, artifacts
    ):
        files = {"main": ["a.root", "b.root"], "friend": ["c.root"]}
        node = Node(operation="input_files", data=make_dataset(files=files))
        arts = operations.input_files(node, artifacts)
        chains = {c.args[0] for c in root.TChain.call_args_list}
        assert chains == {"ntuple"}
        assert root.TChain.call_count == 2
        main = arts.main_chain
        assert [c.args[0] for c in main.Add.call_args_list] == [
            "a.root",
            "b.root",
        ]
        assert set(arts.friend_chains) == {"friend"}

    def test_input_files_adds_nonempty_friend_only(
        self, root, make_dataset, artifacts
    ):
        entries = {"main": 1, "full": 1, "empty": 0}
        created = []

        def tchain(name):
            c = MagicMock()
            c.GetListOfFiles.return_value.GetEntries.return_value = entries[
                list(entries)[len(created)]
            ]
            created.append(c)
            return c

        root.TChain.side_effect = tchain
        files = {"main": ["a"], "full": ["b"], "empty": []}
        node = Node(operation="input_files", data=make_dataset(files=files))
        arts = operations.input_files(node, artifacts)
        added = [c.args[0] for c in arts.main_chain.AddFriend.call_args_list]
        assert added == [arts.friend_chains["full"]]

    def test_input_files_creates_dataframe_from_main_chain(
        self, root, make_dataset, artifacts
    ):
        node = Node(operation="input_files", data=make_dataset())
        arts = operations.input_files(node, artifacts)
        root.RDataFrame.assert_called_once_with(arts.main_chain)
        assert arts.data_frame is root.RDataFrame.return_value


class TestFilter:
    def test_filter_applies_expression_and_name(
        self, artifacts, make_dataset, make_filter
    ):
        df = MagicMock()
        parent = _with_parent(artifacts, make_dataset, df)
        node = Node(
            operation="filter",
            data=make_filter(name="cut", expression="pt > 20"),
            parents=(parent,),
        )
        arts = operations.filter(node, artifacts)
        df.Filter.assert_called_once_with("pt > 20", "cut")
        assert arts.data_frame is df.Filter.return_value

    def test_filter_without_parent_raises(self, artifacts, make_filter):
        node = Node(operation="filter", data=make_filter())
        with pytest.raises(ValueError, match="exactly one parent"):
            operations.filter(node, artifacts)


class TestDefine:
    @staticmethod
    def _node(artifacts, make_dataset, columns):
        df = MagicMock()
        parent = _with_parent(artifacts, make_dataset, df)
        node = Node(
            operation="define",
            data=Defines(columns=columns),
            parents=(parent,),
        )
        return node, df

    def test_define_defines_each_column_with_expression(
        self, artifacts, make_dataset
    ):
        node, df = self._node(
            artifacts, make_dataset, (("b", "x * 2"), ("a", "x + 1"))
        )
        arts = operations.define(node, artifacts)
        assert [c.args for c in df.Define.call_args_list] == [("a", "x + 1")]
        assert [
            c.args for c in df.Define.return_value.Define.call_args_list
        ] == [("b", "x * 2")]
        assert arts.data_frame is df.Define.return_value.Define.return_value

    def test_define_declares_helper_functions_of_expressions(
        self, artifacts, make_dataset, monkeypatch
    ):
        ensure_declared = MagicMock()
        monkeypatch.setattr(operations, "ensure_declared", ensure_declared)
        node, _ = self._node(
            artifacts, make_dataset, (("a", "sf(a)"), ("b", "sg(b)"))
        )
        operations.define(node, artifacts)
        assert [c.args for c in ensure_declared.call_args_list] == [
            ("sf(a)",),
            ("sg(b)",),
        ]

    def test_define_without_columns_returns_parent_data_frame(
        self, artifacts, make_dataset
    ):
        node, df = self._node(artifacts, make_dataset, ())
        arts = operations.define(node, artifacts)
        df.Define.assert_not_called()
        assert arts.data_frame is df

    def test_define_orders_dependent_columns_after_their_inputs(
        self, artifacts, make_dataset
    ):
        node, df = self._node(
            artifacts, make_dataset, (("__a", "__z + 1"), ("__z", "x"))
        )
        operations.define(node, artifacts)
        assert df.Define.call_args.args[0] == "__z"

    def test_order_defines_cyclic_dependencies_raise(self):
        with pytest.raises(ValueError, match="Cyclic"):
            operations._order_defines((("a", "b"), ("b", "a")))

    def test_define_without_parent_raises(self, artifacts):
        node = Node(operation="define", data=Defines(columns=()))
        with pytest.raises(ValueError, match="exactly one parent"):
            operations.define(node, artifacts)

    def test_define_on_real_data_frame_defines_columns(
        self, artifacts, make_dataset
    ):
        ROOT = pytest.importorskip("ROOT")
        df = ROOT.RDataFrame(10).Define("x", "(double)rdfentry_")
        parent = _with_parent(artifacts, make_dataset, df)
        node = Node(
            operation="define",
            data=Defines(columns=(("__w", "x * 2.0"), ("__t", "__w + 1.0"))),
            parents=(parent,),
        )
        result = operations.define(node, artifacts).data_frame
        assert result.HasColumn("__w")
        assert result.Sum("__t").GetValue() == pytest.approx(100.0)


class TestHistogram:
    @staticmethod
    def _node(artifacts, make_dataset, spec):
        df = MagicMock()
        parent = _with_parent(artifacts, make_dataset, df)
        spec = replace(spec, weight_column="__total_weight__abc")
        node = Node(operation="histogram", data=spec, parents=(parent,))
        return node, df

    def test_histogram_without_expression_uses_variable_column(
        self, artifacts, make_dataset, make_histogram
    ):
        node, df = self._node(artifacts, make_dataset, make_histogram())
        arts = operations.histogram(node, artifacts)
        df.Define.assert_not_called()
        (model, column, weight), _ = df.Histo1D.call_args
        assert model[0] == model[1] == "pt"
        assert model[2] == 2
        np.testing.assert_array_equal(model[3], [0.0, 1.0, 3.0])
        assert column == "pt"
        assert weight == "__total_weight__abc"
        assert arts.lazy_hist is df.Histo1D.return_value
        assert arts.data_frame is df

    def test_histogram_bin_count_is_edges_minus_one(
        self, artifacts, make_dataset, make_histogram
    ):
        spec = make_histogram(bin_edges=range(11))
        node, df = self._node(artifacts, make_dataset, spec)
        operations.histogram(node, artifacts)
        model = df.Histo1D.call_args.args[0]
        assert model[2] == 10

    def test_histogram_bin_edges_passed_as_numpy_array(
        self, artifacts, make_dataset, make_histogram
    ):
        node, df = self._node(artifacts, make_dataset, make_histogram())
        operations.histogram(node, artifacts)
        assert isinstance(df.Histo1D.call_args.args[0][3], np.ndarray)

    def test_histogram_with_expression_defines_private_column(
        self, artifacts, make_dataset, make_histogram
    ):
        spec = make_histogram(expression="a + b")
        node, df = self._node(artifacts, make_dataset, spec)
        arts = operations.histogram(node, artifacts)
        df.Define.assert_called_once_with("__private__pt", "a + b")
        defined = df.Define.return_value
        assert defined.Histo1D.call_args.args[1] == "__private__pt"
        assert arts.data_frame is df.Define.return_value

    def test_histogram_expression_equal_to_variable_defines_no_column(
        self, artifacts, make_dataset, make_histogram
    ):
        spec = make_histogram(expression="pt")
        node, df = self._node(artifacts, make_dataset, spec)
        operations.histogram(node, artifacts)
        df.Define.assert_not_called()
        assert df.Histo1D.call_args.args[1] == "pt"

    def test_histogram_identifier_expression_of_existing_column_is_used(
        self, artifacts, make_dataset, make_histogram
    ):
        spec = make_histogram(expression="other")
        node, df = self._node(artifacts, make_dataset, spec)
        df.HasColumn.return_value = True
        operations.histogram(node, artifacts)
        df.Define.assert_not_called()
        assert df.Histo1D.call_args.args[1] == "other"

    def test_histogram_identifier_expression_of_missing_column_is_defined(
        self, artifacts, make_dataset, make_histogram
    ):
        spec = make_histogram(expression="other")
        node, df = self._node(artifacts, make_dataset, spec)
        df.HasColumn.return_value = False
        operations.histogram(node, artifacts)
        df.Define.assert_called_once_with("__private__pt", "other")

    def test_histogram_integer_bin_edges_are_converted_to_float(
        self, artifacts, make_dataset, make_histogram
    ):
        spec = make_histogram(bin_edges=[0, 1, 2])
        node, df = self._node(artifacts, make_dataset, spec)
        operations.histogram(node, artifacts)
        edges = df.Histo1D.call_args.args[0][3]
        assert edges.dtype == np.float64

    def test_histogram_without_weight_column_raises(
        self, artifacts, make_dataset, make_histogram
    ):
        parent = _with_parent(artifacts, make_dataset, MagicMock())
        node = Node(
            operation="histogram", data=make_histogram(), parents=(parent,)
        )
        with pytest.raises(ValueError, match="weight column"):
            operations.histogram(node, artifacts)

    def test_histogram_without_parent_raises(self, artifacts, make_histogram):
        node = Node(operation="histogram", data=make_histogram())
        with pytest.raises(ValueError, match="exactly one parent"):
            operations.histogram(node, artifacts)


class TestGetOperationFn:
    @pytest.mark.parametrize(
        "name",
        [
            "input_files",
            "define",
            "filter",
            "histogram",
            "write_histograms",
            "snapshot",
            "write_snapshots",
            "binning",
            "write_binning",
        ],
    )
    def test_get_operation_fn_known_operation_returns_function(self, name):
        node = MagicMock(operation=name)
        assert operations.get_operation_fn(node) is getattr(operations, name)

    def test_get_operation_fn_real_node_returns_function(self, make_dataset):
        node = Node(operation="input_files", data=make_dataset())
        assert operations.get_operation_fn(node) is operations.input_files

    def test_get_operation_fn_unknown_operation_raises(self):
        node = MagicMock(operation="nope")
        with pytest.raises(ValueError, match="nope"):
            operations.get_operation_fn(node)


BUG_OS_IMPORT = "write_histograms: os is not imported (NameError)"
BUG_WRONG_SPEC = (
    "write_histograms pairs lazy hists with node.data (HistogramsOutput) "
    "instead of parent.data (Histogram)"
)
BUG_RUNGRAPHS = (
    "write_histograms calls RunGraphs once per data frame instead of once "
    "with the list of lazy results"
)
BUG_NO_CD = (
    "write_histograms never cd()s into the directory before hist.Write()"
)
BUG_NO_CLOSE = "write_histograms never closes the TFile"


class TestWriteHistograms:
    @pytest.fixture
    def root(self, monkeypatch):
        mock_root = MagicMock()
        monkeypatch.setattr(
            "xyh.core.graph.operations.ROOT", mock_root, raising=False
        )
        return mock_root

    @pytest.fixture
    def setup(self, artifacts, make_histogram, tmp_path):
        """Build a write node with two histogram parents in artifacts."""
        parents = []
        lazies = []
        dfs = []
        for var in ("pt", "eta"):
            parent = Node(
                operation="histogram", data=make_histogram(variable=var)
            )
            df = MagicMock(name=f"df_{var}")
            lazy = MagicMock(name=f"lazy_{var}")
            artifacts[parent.hash] = Artifacts(data_frame=df, lazy_hist=lazy)
            parents.append(parent)
            dfs.append(df)
            lazies.append(lazy)
        out_path = tmp_path / "hists_abc.root"
        node = Node(
            operation="write_histograms",
            data=HistogramsOutput(
                output_dir=str(tmp_path), subgraph_hash="abc"
            ),
            parents=tuple(parents),
            outputs={"hists_file": Output(path=str(out_path))},
        )
        return node, parents, dfs, lazies

    def test_write_histograms_opens_output_path_with_recreate(
        self, root, artifacts, setup, tmp_path
    ):
        node, *_ = setup
        operations.write_histograms(node, artifacts)
        root.TFile.Open.assert_called_once_with(
            os.path.join(str(tmp_path), "hists_abc.root"), "RECREATE"
        )

    def test_write_histograms_directory_is_campaign_to_process_path(
        self, root, artifacts, setup
    ):
        node, *_ = setup
        operations.write_histograms(node, artifacts)
        root_file = root.TFile.Open.return_value
        assert root_file.mkdir.call_args.args[0] == "c/ch/cat/p/ds"

    def test_write_histograms_looks_up_each_directory_once(
        self, root, artifacts, setup
    ):
        node, *_ = setup
        operations.write_histograms(node, artifacts)
        root_file = root.TFile.Open.return_value
        assert root_file.mkdir.call_count == 1
        assert root_file.mkdir.call_args.args[0] == "c/ch/cat/p/ds"

    def test_write_histograms_sets_name_and_title_from_variable_variation(
        self, root, artifacts, setup
    ):
        node, _, _, lazies = setup
        operations.write_histograms(node, artifacts)
        for lazy, var in zip(lazies, ("pt", "eta"), strict=True):
            hist = lazy.GetValue.return_value
            hist.SetName.assert_called_once_with(f"{var}__nominal")
            hist.SetTitle.assert_called_once_with(f"{var}__nominal")

    def test_write_histograms_runs_graphs_once_with_all_lazy_hists(
        self, root, artifacts, setup
    ):
        node, _, _, lazies = setup
        operations.write_histograms(node, artifacts)
        root.RDF.RunGraphs.assert_called_once_with(lazies)

    def test_write_histograms_writes_into_directory_not_top_level(
        self, root, artifacts, setup
    ):
        node, _, _, lazies = setup
        operations.write_histograms(node, artifacts)
        directory = root.TFile.Open.return_value.mkdir.return_value
        wrote_via_dir = directory.WriteObject.called
        assert directory.cd.called or wrote_via_dir

    def test_write_histograms_closes_output_file(self, root, artifacts, setup):
        node, *_ = setup
        operations.write_histograms(node, artifacts)
        root.TFile.Open.return_value.Close.assert_called_once_with()

    def test_write_histograms_returns_no_histograms(
        self, root, artifacts, setup
    ):
        node, *_ = setup
        result = operations.write_histograms(node, artifacts)
        assert result == {}


@pytest.fixture
def root_mock(monkeypatch):
    mock_root = MagicMock()
    monkeypatch.setattr(
        "xyh.core.graph.operations.ROOT", mock_root, raising=False
    )
    return mock_root


class TestSnapshot:
    @staticmethod
    def _node(
        artifacts,
        make_dataset,
        tmp_path,
        columns=None,
        df=None,
        total_weight_column=None,
        weight_columns=(),
    ):
        df = MagicMock() if df is None else df
        parent = _with_parent(artifacts, make_dataset, df)
        out = tmp_path / "sub" / "dir" / "snap.root"
        node = Node(
            operation="snapshot",
            data=Snapshot(
                campaign="c",
                channel="ch",
                category="cat",
                dataset="ds",
                process="p",
                variation="nominal",
                columns=columns,
                total_weight_column=total_weight_column,
                weight_columns=weight_columns,
            ),
            parents=(parent,),
            outputs={"snapshot_file": Output(path=str(out))},
        )
        return node, df, out

    def test_snapshot_creates_output_directory(
        self, root_mock, artifacts, make_dataset, tmp_path
    ):
        node, df, out = self._node(artifacts, make_dataset, tmp_path)
        df.GetColumnNames.return_value = ["a"]
        operations.snapshot(node, artifacts)
        assert out.parent.is_dir()

    def test_snapshot_is_lazy_and_writes_ntuple_tree(
        self, root_mock, artifacts, make_dataset, tmp_path
    ):
        node, df, out = self._node(artifacts, make_dataset, tmp_path)
        df.GetColumnNames.return_value = ["a", "b"]
        arts = operations.snapshot(node, artifacts)
        options = root_mock.RDF.RSnapshotOptions.return_value
        assert options.fLazy is True
        df.Snapshot.assert_called_once_with(
            "ntuple", str(out), ["a", "b"], options
        )
        assert arts.lazy_snapshot is df.Snapshot.return_value
        assert arts.data_frame is df

    def test_snapshot_defines_total_weight_and_weights(
        self, root_mock, artifacts, make_dataset, tmp_path
    ):
        node, df, _ = self._node(
            artifacts,
            make_dataset,
            tmp_path,
            total_weight_column="__total_weight__abc",
            weight_columns=(("w1", "__weight_w1__def"),),
        )
        df.Define.return_value = df
        df.GetColumnNames.return_value = ["a"]
        operations.snapshot(node, artifacts)
        assert [c.args for c in df.Define.call_args_list] == [
            ("__total_weight", "__total_weight__abc"),
            ("__weight_w1", "__weight_w1__def"),
        ]

    def test_snapshot_excludes_hashed_internal_columns(
        self, root_mock, artifacts, make_dataset, tmp_path
    ):
        node, df, _ = self._node(artifacts, make_dataset, tmp_path)
        df.GetColumnNames.return_value = [
            "a",
            "__total_weight",
            "__weight_w1",
            "__weight_w1__0123456789",
            "__weight_a__b__abcdef0123",
            "__total_weight__abcdef0123",
        ]
        operations.snapshot(node, artifacts)
        assert df.Snapshot.call_args.args[2] == [
            "a",
            "__total_weight",
            "__weight_w1",
        ]

    def test_snapshot_columns_none_keeps_all_columns(
        self, root_mock, artifacts, make_dataset, tmp_path
    ):
        node, df, _ = self._node(artifacts, make_dataset, tmp_path)
        df.GetColumnNames.return_value = ["a", "b", "c"]
        operations.snapshot(node, artifacts)
        assert df.Snapshot.call_args.args[2] == ["a", "b", "c"]

    def test_snapshot_columns_patterns_select_matching_columns(
        self, root_mock, artifacts, make_dataset, tmp_path
    ):
        node, df, _ = self._node(
            artifacts, make_dataset, tmp_path, columns=["pt_*", "eta"]
        )
        df.GetColumnNames.return_value = ["pt_1", "pt_2", "eta", "phi"]
        operations.snapshot(node, artifacts)
        assert df.Snapshot.call_args.args[2] == ["pt_1", "pt_2", "eta"]

    def test_snapshot_channel_restricted_column_skipped_in_other_channel(
        self, root_mock, artifacts, make_dataset, tmp_path
    ):
        node, df, _ = self._node(
            artifacts,
            make_dataset,
            tmp_path,
            columns=["a", "b[tt]", "c[ch,mt]"],
        )
        df.GetColumnNames.return_value = ["a", "b", "c"]
        operations.snapshot(node, artifacts)
        assert df.Snapshot.call_args.args[2] == ["a", "c"]

    def test_snapshot_friend_prefix_is_stripped(
        self, root_mock, artifacts, make_dataset, tmp_path
    ):
        node, df, _ = self._node(artifacts, make_dataset, tmp_path)
        df.GetColumnNames.return_value = ["a", "friend.x"]
        operations.snapshot(node, artifacts)
        assert df.Snapshot.call_args.args[2] == ["a", "x"]

    def test_snapshot_friend_prefix_kept_on_name_clash(
        self, root_mock, artifacts, make_dataset, tmp_path
    ):
        node, df, _ = self._node(artifacts, make_dataset, tmp_path)
        df.GetColumnNames.return_value = ["x", "friend.x"]
        operations.snapshot(node, artifacts)
        assert df.Snapshot.call_args.args[2] == ["x", "friend.x"]

    def test_snapshot_unavailable_columns_are_dropped_with_warning(
        self, root_mock, artifacts, make_dataset, tmp_path, caplog
    ):
        node, df, _ = self._node(artifacts, make_dataset, tmp_path)
        df.GetColumnNames.return_value = ["a", "b"]
        df.HasColumn.side_effect = lambda c: c != "b"
        with caplog.at_level(logging.WARNING, logger=operations.__name__):
            operations.snapshot(node, artifacts)
        assert df.Snapshot.call_args.args[2] == ["a"]
        assert "Ignoring column b" in caplog.text

    def test_snapshot_on_real_data_frame_writes_conventional_columns(
        self, artifacts, make_dataset, tmp_path
    ):
        ROOT = pytest.importorskip("ROOT")
        df = ROOT.RDataFrame(5).Define("x", "(double)rdfentry_")
        df = df.Define("__weight_w__0123456789", "2.0")
        df = df.Define("__total_weight__abcdef0123", "__weight_w__0123456789")
        node, _, out = self._node(
            artifacts,
            make_dataset,
            tmp_path,
            df=df,
            total_weight_column="__total_weight__abcdef0123",
            weight_columns=(("w", "__weight_w__0123456789"),),
        )
        arts = operations.snapshot(node, artifacts)
        arts.lazy_snapshot.GetValue()
        written = ROOT.RDataFrame("ntuple", str(out))
        assert sorted(str(c) for c in written.GetColumnNames()) == [
            "__total_weight",
            "__weight_w",
            "x",
        ]
        assert written.Sum("__total_weight").GetValue() == pytest.approx(10.0)

    def test_snapshot_without_parent_raises(self, artifacts, tmp_path):
        node = Node(
            operation="snapshot",
            data=Snapshot(
                campaign="c",
                channel="ch",
                category="cat",
                dataset="ds",
                process="p",
                variation="nominal",
            ),
            outputs={"snapshot_file": Output(path=str(tmp_path / "s.root"))},
        )
        with pytest.raises(ValueError, match="exactly one parent"):
            operations.snapshot(node, artifacts)


class TestWriteSnapshots:
    def test_write_snapshots_runs_all_lazy_snapshots_once(
        self, root_mock, artifacts, make_dataset
    ):
        parents = []
        lazies = []
        for name in ("a", "b"):
            parent = Node(operation="input_files", data=make_dataset(name))
            lazy = MagicMock(name=f"lazy_{name}")
            artifacts[parent.hash] = Artifacts(lazy_snapshot=lazy)
            parents.append(parent)
            lazies.append(lazy)
        node = Node(
            operation="write_snapshots", data=Spec(), parents=tuple(parents)
        )
        result = operations.write_snapshots(node, artifacts)
        root_mock.RDF.RunGraphs.assert_called_once_with(lazies)
        assert result == {}


class TestBinning:
    @staticmethod
    def _node(artifacts, make_dataset, spec):
        df = MagicMock()
        parent = _with_parent(artifacts, make_dataset, df)
        return Node(operation="binning", data=spec, parents=(parent,)), df

    def test_binning_defines_double_column_from_variable(
        self, artifacts, make_dataset, make_histogram
    ):
        node, df = self._node(artifacts, make_dataset, make_histogram())
        operations.binning(node, artifacts)
        df.Define.assert_called_once_with(
            "__binning_pt", "static_cast<double>(pt)"
        )

    def test_binning_uses_expression_when_given(
        self, artifacts, make_dataset, make_histogram
    ):
        spec = make_histogram(expression="a + b")
        node, df = self._node(artifacts, make_dataset, spec)
        operations.binning(node, artifacts)
        df.Define.assert_called_once_with(
            "__binning_pt", "static_cast<double>(a + b)"
        )

    def test_binning_takes_lazy_values_of_defined_column(
        self, artifacts, make_dataset, make_histogram
    ):
        node, df = self._node(artifacts, make_dataset, make_histogram())
        arts = operations.binning(node, artifacts)
        defined = df.Define.return_value
        defined.Take.__getitem__.assert_called_once_with("double")
        defined.Take.__getitem__.return_value.assert_called_once_with(
            "__binning_pt"
        )
        assert arts.lazy_values is (
            defined.Take.__getitem__.return_value.return_value
        )
        assert arts.data_frame is defined

    def test_binning_declares_helpers_of_expression(
        self, artifacts, make_dataset, make_histogram, monkeypatch
    ):
        ensure_declared = MagicMock()
        monkeypatch.setattr(operations, "ensure_declared", ensure_declared)
        node, _ = self._node(
            artifacts, make_dataset, make_histogram(expression="f(a)")
        )
        operations.binning(node, artifacts)
        ensure_declared.assert_called_once_with("f(a)")

    def test_binning_without_parent_raises(self, artifacts, make_histogram):
        node = Node(operation="binning", data=make_histogram())
        with pytest.raises(ValueError, match="exactly one parent"):
            operations.binning(node, artifacts)


class TestWriteBinning:
    @pytest.fixture
    def setup(self, root_mock, artifacts, make_dataset, tmp_path):
        parents = []
        outputs = {}
        for name, values in (("a", [1, 2, 3]), ("b", [])):
            parent = Node(operation="input_files", data=make_dataset(name))
            lazy = MagicMock(name=f"lazy_{name}")
            lazy.GetValue.return_value = values
            artifacts[parent.hash] = Artifacts(lazy_values=lazy)
            parents.append(parent)
            outputs[parent.hash] = Output(
                path=str(tmp_path / "deep" / name / f"{name}.npz")
            )
        node = Node(
            operation="write_binning",
            data=Spec(),
            parents=tuple(parents),
            outputs=outputs,
        )
        return node, parents, outputs

    def test_write_binning_runs_all_lazy_values_once(
        self, root_mock, artifacts, setup
    ):
        node, parents, _ = setup
        operations.write_binning(node, artifacts)
        root_mock.RDF.RunGraphs.assert_called_once_with(
            [artifacts[p.hash].lazy_values for p in parents]
        )

    def test_write_binning_writes_values_to_output_of_each_parent(
        self, root_mock, artifacts, setup
    ):
        node, parents, outputs = setup
        result = operations.write_binning(node, artifacts)
        assert result == {}
        with np.load(outputs[parents[0].hash].path) as f:
            np.testing.assert_array_equal(f["values"], [1.0, 2.0, 3.0])
            assert f["values"].dtype == np.float64
        with np.load(outputs[parents[1].hash].path) as f:
            assert f["values"].shape == (0,)

    def test_write_binning_creates_missing_directories(
        self, root_mock, artifacts, setup
    ):
        node, _, outputs = setup
        operations.write_binning(node, artifacts)
        assert all(os.path.isfile(o.path) for o in outputs.values())

    def test_write_binning_missing_output_for_parent_raises(
        self, root_mock, artifacts, setup
    ):
        node, parents, outputs = setup
        node = Node(
            operation="write_binning",
            data=Spec(),
            parents=node.parents,
            outputs={parents[0].hash: outputs[parents[0].hash]},
        )
        with pytest.raises(KeyError):
            operations.write_binning(node, artifacts)


class TestRealRootHistogram:
    def test_write_histograms_real_root_keeps_directory_layout(self, tmp_path):
        ROOT = pytest.importorskip("ROOT")
        hist = ROOT.TH1D("h", "h", 2, 0.0, 2.0)
        root_file = ROOT.TFile.Open(str(tmp_path / "t.root"), "RECREATE")
        first = root_file.mkdir("a/b/c", "", True)
        second = root_file.mkdir("a/b/c", "", True)
        first.cd()
        hist.Write()
        root_file.Close()
        assert first == second
        check = ROOT.TFile.Open(str(tmp_path / "t.root"))
        assert check.Get("a/b/c/h") is not None
        check.Close()
