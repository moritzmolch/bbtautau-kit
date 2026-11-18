import os
from dataclasses import asdict

from networkx import DiGraph
from networkx.readwrite import json_graph

from xyh.core.graph.node import Node
from xyh.core.specs.specs import Histogram

# Node type names written to the graph specs for each operation
_TYPE_NAMES = {
    "input_files": "InputFilesNode",
    "define": "DefineNode",
    "filter": "FilterNode",
    "histogram": "HistogramNode",
    "snapshot": "SnapshotNode",
    "binning": "BinningNode",
    "write_histograms": "WriteHistogramsNode",
    "write_snapshots": "WriteSnapshotsNode",
    "write_binning": "WriteBinningNode",
}


def _histogram_key(data: Histogram) -> str:
    """
    Get the key of a histogram inside its output file.

    Parameters
    ----------
    data : Histogram
        The histogram spec of a `"histogram"` node.

    Returns
    -------
    str
        The path `campaign/channel/category/process/dataset/variable__variation`
        of the histogram, as written by the `write_histograms` operation.
    """

    return "/".join(
        [
            data.binning.campaign,
            data.binning.channel,
            data.binning.category,
            data.process,
            data.dataset,
            f"{data.binning.variable}__{data.variation}",
        ]
    )


def _node_spec(node: Node, graph: DiGraph, cache: dict | None = None) -> dict:
    """
    Create a JSON-serializable description of a node.

    The attributes of the description are the ones the downstream stages (merge
    of histograms, plotting, inspection scripts) rely on. For histogram nodes,
    `output_file` is the path of the file holding the histogram relative to the
    histograms directory and `hist_path` is the path of the histogram inside
    this file.

    Parameters
    ----------
    node : Node
        The node to describe.

    graph : DiGraph
        The graph containing the node.

    cache : dict | None
        Cache of the descriptions of `"input_files"` nodes by spec digest.
        Datasets are shared by many nodes, so their (large) description is
        created once. Descriptions of cached nodes are shared objects and must
        not be modified. Default: `None`, no caching.

    Returns
    -------
    dict
        The description of the node.
    """

    data = node.data
    match node.operation:
        case "input_files":
            if cache is None:
                return asdict(data)
            if data.digest not in cache:
                cache[data.digest] = asdict(data)
            return cache[data.digest]
        case "filter":
            return {
                "name": data.name,
                "expression": data.expression,
                "deferred": data.deferred,
            }
        case "define":
            return {"columns": dict(data.columns)}
        case "histogram" | "binning":
            spec = {
                "campaign": data.binning.campaign,
                "channel": data.binning.channel,
                "category": data.binning.category,
                "dataset": data.dataset,
                "process": data.process,
                "variation": data.variation,
                "variable": data.binning.variable,
                "expression": data.binning.expression,
                "bin_edges": list(data.binning.bin_edges),
            }
            if node.operation == "binning":
                spec["output_file"] = node.outputs["binning_file"].path
                return spec

            # The histograms are written by the write node following this node
            (write_hash,) = graph.successors(node.hash)
            write_node: Node = graph.nodes[write_hash]["node"]
            spec["output_file"] = os.path.relpath(
                write_node.outputs["hists_file"].path,
                write_node.data.output_dir,
            )
            spec["hist_path"] = _histogram_key(data)
            spec["weight_column"] = data.weight_column
            return spec
        case "snapshot":
            spec = asdict(data)
            spec["output_file"] = node.outputs["snapshot_file"].path
            return spec
        case _:
            return {"outputs": {k: v.path for k, v in node.outputs.items()}}


def graphs_to_specs(graphs: list[DiGraph]) -> dict:
    """
    Convert processing graphs into a JSON-serializable node-link dictionary.

    Parameters
    ----------
    graphs : list[DiGraph]
        The disjoint processing graphs created by the graph builders.

    Returns
    -------
    dict
        The node-link data of the combined graph. Each node has the attributes
        `type` and `spec`.
    """

    if len(graphs) == 0:
        return json_graph.node_link_data(DiGraph())

    # The graphs are disjoint or share identical nodes, so they are iterated
    # directly instead of composing a copy. Nodes with the same hash appear
    # only once in the specs graph. Edges to nodes of other graphs cannot
    # occur.
    specs_graph = DiGraph()
    input_files_cache: dict = {}
    for graph in graphs:
        for node_hash, attributes in graph.nodes(data=True):
            if node_hash in specs_graph:
                continue
            node: Node = attributes["node"]
            specs_graph.add_node(
                node_hash,
                type=_TYPE_NAMES[node.operation],
                spec=_node_spec(node, graph, input_files_cache),
            )
        specs_graph.add_edges_from(graph.edges)

    return json_graph.node_link_data(specs_graph)


def histogram_keys(graphs: list[DiGraph]) -> dict[str, list[str]]:
    """
    Map each histogram output file to the histogram keys it contains.

    The keys are derived from the graphs and need no access to the output files.
    All histograms are listed, including the ones of nodes that were pruned
    from the execution because their output file already exists.

    Parameters
    ----------
    graphs : list[DiGraph]
        The disjoint histogram processing graphs created by
        `build_histograms_graph`.

    Returns
    -------
    dict[str, list[str]]
        Dictionary mapping the file name of each histogram output file to the
        sorted list of histogram keys inside this file. The files are located
        in the output directory passed to `build_histograms_graph`.
    """

    files: dict[str, list[str]] = {}
    for graph in graphs:
        for _, attributes in graph.nodes(data=True):
            node: Node = attributes["node"]
            if node.operation != "write_histograms":
                continue
            files[os.path.basename(node.outputs["hists_file"].path)] = sorted(
                _histogram_key(p.data) for p in node.parents
            )

    return dict(sorted(files.items()))
