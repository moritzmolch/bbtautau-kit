import hashlib
import json
from dataclasses import dataclass, field, fields
from functools import cached_property
from typing import Any


@dataclass(frozen=True, eq=False, kw_only=True)
class Context:
    """
    Analysis context of an operation.

    The context consists of the data-taking campaign, the channel, the category,
    the dataset, the process, and the variation.
    """

    campaign: str
    channel: str
    category: str
    dataset: str
    process: str
    variation: str


@dataclass(frozen=True, eq=False, kw_only=True)
class Spec:
    """
    Base class for specifications serving as auxiliary data for a node in a
    computational graph.
    """

    @cached_property
    def digest(self) -> str:
        """
        Content-based digest of the spec.

        The digest is the SHA-256 hash of a canonical JSON payload consisting
        of the class name and the dataclass fields of the spec. Nested specs
        enter the payload through their own (cached) digest, so every spec
        object is serialized only once. Specs with equal class and content
        have equal digests.

        Returns
        -------
        str
            The hexadecimal SHA-256 digest of the spec.
        """

        # Build the canonical payload from the class name and the fields
        payload = {
            "class": type(self).__name__,
            "fields": {
                f.name: _digest_value(getattr(self, f.name))
                for f in fields(self)
            },
        }

        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode()
        ).hexdigest()


def _digest_value(value: Any) -> Any:
    """
    Replace nested specs by their digests for the digest payload.

    Specs inside lists, tuples, and dictionaries are replaced recursively.
    All other values are returned unchanged.

    Parameters
    ----------
    value : Any
        The field value of a spec.

    Returns
    -------
    Any
        The value with all nested specs replaced by their digest.
    """

    if isinstance(value, Spec):
        return value.digest
    if isinstance(value, (list, tuple)):
        return [_digest_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _digest_value(v) for k, v in value.items()}
    return value


@dataclass(frozen=True, eq=False, kw_only=True)
class Dataset(Spec):
    """
    Specification of a dataset with input `"*.root"` files from a `CROWN`
    ntuple production.

    The dictionary `files` contains the input file lists for each subtree of the
     dataset. The main tree is identified by the key `"main"` and must always be
     present. Optional friend trees are identified by their corresponding name.

    Attributes
    ----------
    campaign : str
        Name of the data-taking campaign.

    channel : str
        Name of the analysis channel.

    dataset : str
        Name of the dataset.

    files: dict[str, list[str]]
        Dictionary containing the input files for each subtree of the dataset.

    files_per_chunk : int | None
        Maximum number of main files per chunk. If set, the graph builder
        splits the dataset into chunks which are processed as independent
        subgraphs. Filled from the dataset aux entry `files_per_chunk`, or from
        the global `graph_processing.files_per_chunk` default. `None` disables
        chunking. Default: `None`.

    chunk : tuple[int, int] | None
        For a chunk of a split dataset, the index of the chunk and the total
        number of chunks. `None` for a dataset that is not split.
        Default: `None`.

    Raises
    ------
    ValueError
        If the main tree is not present in the `files` dictionary.
    """

    campaign: str
    channel: str
    dataset: str
    files: dict[str, list[str]]
    files_per_chunk: int | None = None
    chunk: tuple[int, int] | None = None

    def __post_init__(self):
        # Check if the main tree is present in the filemap
        if "main" not in self.files:
            raise ValueError(
                f"Dataset {self.dataset} must contain a main tree with key "
                + "'main'."
            )

    def __repr__(self) -> str:
        parts = [
            f"campaign={self.campaign}",
            f"channel={self.channel}",
            f"dataset={self.dataset}",
            f"files=<{', '.join(f for f in self.files)}>",
        ]
        if self.chunk is not None:
            parts.append(f"chunk={self.chunk}")
        attributes = ", ".join(parts)
        return f"{self.__class__.__name__}<{attributes}>"


@dataclass(frozen=True, eq=False, kw_only=True)
class Filter(Spec):
    """
    Specification of a filter operation on an `RDataFrame` object.

    The filter is defined by the `expression`. This is a `ROOT` expression which
    yields a boolean value. The `name` is used to identify the filter in the
    `RDataFrame` computation graph.

    Attributes
    ----------
    name : str
        The name of the filter operation.

    expression : str
        The expression defining the filter condition.

    deferred : bool
        Whether the filter is placed at the end of the filter chain, after all
        non-deferred filters, to maximize the sharing of the common filter
        prefix between contexts. Default: `False`.
    """

    name: str
    expression: str
    deferred: bool = False

    def __repr__(self) -> str:
        attributes = ", ".join(
            [
                f"name={self.name}",
                f"expression={self.expression}",
            ]
        )
        return f"{self.__class__.__name__}<{attributes}>"


@dataclass(frozen=True, eq=False, kw_only=True)
class Weight(Spec):
    """
    Specification of a weight operation on an `RDataFrame` object.

    The weight is defined by the `expression`. This is a `ROOT` expression which
    yields a numerical value. The value will be stored in a new column. Together
    with a fixed prefix, `name` is used to define the name of the new column in
    the `RDataFrame` object.

    Attributes
    ----------
    name : str
        The name of the weight.

    expression : str
        The expression defining the weight.
    """

    name: str
    expression: str

    def __repr__(self) -> str:
        attributes = ", ".join(
            [
                f"name={self.name}",
                f"expression={self.expression}",
            ]
        )
        return f"{self.__class__.__name__}<{attributes}>"


@dataclass(frozen=True, eq=False, kw_only=True)
class Defines(Spec):
    """
    Specification of columns that are defined on an `RDataFrame` object.

    The columns are normalized to be sorted by name and free of duplicates, so
    that equal sets of columns result in equal specs.

    Attributes
    ----------
    columns : tuple[tuple[str, str], ...]
        The columns as pairs of name and expression.

    Raises
    ------
    ValueError
        If a column name is defined with different expressions.
    """

    columns: tuple[tuple[str, str], ...]

    def __post_init__(self):
        # Deduplicate and sort the columns by name
        columns = tuple(sorted({(n, e) for n, e in self.columns}))

        # Check that every column name has exactly one expression
        names = [n for n, _ in columns]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(
                "Columns are defined with different expressions: "
                + ", ".join(duplicates)
            )
        object.__setattr__(self, "columns", columns)

    def __repr__(self) -> str:
        names = ", ".join(n for n, _ in self.columns)
        return f"{self.__class__.__name__}<columns=<{names}>>"


@dataclass(frozen=True, eq=False, kw_only=True)
class FiltersAndWeights(Spec):
    """
    Filter and weight setup for a specific context in the analysis.

    Attributes
    ----------
    campaign : str
        Name of the data-taking campaign.

    channel : str
        Name of the analysis channel.

    category : str
        Name of the category.

    process : str
        Name of the physics process.

    dataset : str
        Name of the dataset.

    variation : str
        Name of the variation.

    filters : list[Filter]
        List of filter specifications.

    weights : list[Weight]
        List of weight specifications.

    column_map : tuple[tuple[str, str], ...]
        Pairs of nominal column and shifted column that a systematic shift
        substituted in this context. Only pairs that are used by the filters,
        weights, or variables of the context are included, so the map is empty
        for all other contexts. The variables of the context are rewritten with
        the same map. Default: `()`.
    """

    campaign: str
    channel: str
    category: str
    process: str
    dataset: str
    variation: str
    filters: list[Filter]
    weights: list[Weight]
    column_map: tuple[tuple[str, str], ...] = ()

    def __repr__(self) -> str:
        attributes = ", ".join(
            [
                f"campaign={self.campaign}",
                f"channel={self.channel}",
                f"category={self.category}",
                f"process={self.process}",
                f"dataset={self.dataset}",
                f"variation={self.variation}",
                f"filters=<{', '.join(f.name for f in self.filters)}>",
                f"weights=<{', '.join(w.name for w in self.weights)}>",
            ]
        )
        return f"{self.__class__.__name__}<{attributes}>"


@dataclass(frozen=True, eq=False, kw_only=True)
class Binning(Spec):
    """
    Specification for a binning.

    Attributes
    ----------
    bin_edges : list[int | float]
        List of bin edges for the binning.
    """

    campaign: str
    channel: str
    category: str
    variable: str
    expression: str | None = field(default=None)
    bin_edges: list[int | float]

    def __repr__(self) -> str:
        attributes = ", ".join(
            [
                f"campaign={self.campaign}",
                f"channel={self.channel}",
                f"category={self.category}",
                f"variable={self.variable}",
                f"expression={self.expression}",
                f"bin_edges={self.bin_edges}",
            ]
        )
        return f"{self.__class__.__name__}<{attributes}>"


@dataclass(frozen=True, eq=False, kw_only=True)
class Histogram(Spec):
    """
    Histogram specification for a specific variable given the analysis context.

    A custom `expression` can be provided to calculate the variable to be
    histogrammed. If no expression is provided, the variable name will be
    assumed to be present in the input `RDataFrame`.

    Attributes
    ----------

    campaign : str
        Name of the data-taking campaign.

    channel : str
        Name of the analysis channel.

    category : str
        Name of the category.

    process : str
        Name of the physics process.

    dataset : str
        Name of the dataset.

    variation : str
        Name of the variation.

    variable : str
        Name of the variable to be histogrammed.

    expression : str
        Expression to compute the variable to be histogrammed. Default: `None`.

    bin_edges : list[int | float]
        List of bin edges for the histogram.

    weight_column : str | None
        Name of the column holding the event weight. It is set by the graph
        builder. Default: `None`.
    """

    binning: Binning
    dataset: str
    process: str
    variation: str
    weight_column: str | None = None

    def __repr__(self) -> str:
        attributes = ", ".join(
            [
                f"campaign={self.binning.campaign}",
                f"channel={self.binning.channel}",
                f"category={self.binning.category}",
                f"dataset={self.dataset}",
                f"process={self.process}",
                f"variation={self.variation}",
                f"variable={self.binning.variable}",
                f"expression={self.binning.expression}",
                f"bin_edges={self.binning.bin_edges}",
            ]
        )
        return f"{self.__class__.__name__}<{attributes}>"


@dataclass(frozen=True, eq=False, kw_only=True)
class Snapshot(Spec):
    """
    Snapshot specification for a specific variable given the analysis context.

    Attributes
    ----------

    campaign : str
        Name of the data-taking campaign.

    channel : str
        Name of the analysis channel.

    category : str
        Name of the category.

    process : str
        Name of the physics process.

    dataset : str
        Name of the dataset.

    variation : str
        Name of the variation.

    columns : list[str] | None
        Column patterns to be written to the snapshot. `None` writes all
        columns.

    total_weight_column : str | None
        Name of the column holding the total event weight of the context. It is
        written to the snapshot as `__total_weight`. Default: `None`.

    weight_columns : tuple[tuple[str, str], ...]
        Pairs of weight name and name of the column holding the weight. The
        columns are written to the snapshot as `__weight_<name>`. Default: `()`.
    """

    campaign: str
    channel: str
    category: str
    dataset: str
    process: str
    variation: str
    columns: list[str] | None = None
    total_weight_column: str | None = None
    weight_columns: tuple[tuple[str, str], ...] = ()

    def __repr__(self) -> str:
        attributes = ", ".join(
            [
                f"campaign={self.campaign}",
                f"channel={self.channel}",
                f"category={self.category}",
                f"dataset={self.dataset}",
                f"process={self.process}",
                f"variation={self.variation}",
                f"columns={','.join(self.columns or ['<all>'])}",
            ]
        )
        return f"{self.__class__.__name__}<{attributes}>"


@dataclass(frozen=True, eq=False, kw_only=True)
class HistogramsOutput(Spec):
    """
    Specification for histogram output files.

    Attributes
    ----------
    output_dir : str
        Directory of the output file, to which the histograms will be written.

    subgraph_hash : str
        Hash of the subgraph for which the histograms are being written.
    """

    output_dir: str
    subgraph_hash: str

    def __repr__(self) -> str:
        attributes = ", ".join(
            [
                f"output_dir={self.output_dir}",
                f"subgraph_hash={self.subgraph_hash}",
            ]
        )
        return f"{self.__class__.__name__}<{attributes}>"
