"""
Dumps of the graph processing that are assembled from gzip fragments.

The workers of the graph processing write the parts of the dumps of their jobs
as gzip files (fragments). The main process concatenates the fragments bytewise
into the final gzip file, which is a multi-member gzip file. Nothing is
decompressed or recompressed, so the memory use is constant. The pieces of the
JSON syntax between the fragments (header, separators, footer) are added as
small gzip members.
"""

import gzip
import json
import os
import shutil
from collections.abc import Iterable, Sequence
from pathlib import Path

from networkx import DiGraph
from networkx.readwrite import json_graph

# JSON text of an empty node-link graph, which defines the layout of the
# graph dumps
_EMPTY_GRAPH = json.dumps(json_graph.node_link_data(DiGraph()))
_NODES_MARK = '"nodes": []'
_EDGES_MARK = '"edges": []'


def write_fragment(path: Path, items: Sequence[object]) -> Path | None:
    """
    Write the items of a JSON list as a fragment.

    The fragment holds the comma-separated JSON items without the enclosing
    brackets.

    Parameters
    ----------
    path : Path
        The path of the fragment.

    items : Sequence[object]
        The JSON-serializable items.

    Returns
    -------
    Path | None
        The path of the fragment, or `None` if there are no items and nothing
        was written.
    """

    if len(items) == 0:
        return None
    return write_fragment_text(path, json.dumps(list(items))[1:-1])


def write_fragment_text(path: Path, text: str) -> Path:
    """
    Write a text as a fragment.

    Parameters
    ----------
    path : Path
        The path of the fragment.

    text : str
        The text, which is written unchanged.

    Returns
    -------
    Path
        The path of the fragment.
    """

    with gzip.open(path, "wb") as f:
        f.write(text.encode("utf-8"))
    return path


def join_fragments(
    output_file: Path,
    head: str,
    sections: Sequence[tuple[Iterable[Path], str]],
    separator: str = ", ",
) -> None:
    """
    Join fragments into a gzip file with JSON content.

    The content is the head, followed by each group of fragments joined by the
    separator and closed by its tail. The file is written to a temporary file
    next to the output file and moved with `os.replace`, so the output is
    complete or unchanged.

    Parameters
    ----------
    output_file : Path
        The path of the joined file.

    head : str
        The JSON text before the first section.

    sections : Sequence[tuple[Iterable[Path], str]]
        The fragments of each section in their final order together with the
        JSON text that closes the section.

    separator : str
        The JSON text between two fragments of a section. Default: `", "`.
    """

    output_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_file.with_name(f".{output_file.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("wb") as out:
            out.write(gzip.compress(head.encode("utf-8")))
            for fragments, tail in sections:
                for index, fragment in enumerate(fragments):
                    if index > 0:
                        out.write(gzip.compress(separator.encode("utf-8")))
                    with fragment.open("rb") as f:
                        shutil.copyfileobj(f, out)
                out.write(gzip.compress(tail.encode("utf-8")))
        os.replace(temporary, output_file)
    finally:
        temporary.unlink(missing_ok=True)


def join_list(output_file: Path, fragments: Iterable[Path]) -> None:
    """
    Join the fragments of a JSON list into a file with the list.

    Parameters
    ----------
    output_file : Path
        The path of the joined file.

    fragments : Iterable[Path]
        The fragments, see `write_fragment`, in their final order.
    """

    join_fragments(output_file, "[", [(fragments, "]")])


def join_mapping(output_file: Path, fragments: Iterable[Path]) -> None:
    """
    Join the fragments of a JSON object into a file with the object.

    Parameters
    ----------
    output_file : Path
        The path of the joined file.

    fragments : Iterable[Path]
        The fragments with the comma-separated members of the object, in their
        final order.
    """

    join_fragments(output_file, "{", [(fragments, "}")])


def join_graph(
    output_file: Path,
    node_fragments: Iterable[Path],
    edge_fragments: Iterable[Path],
) -> None:
    """
    Join the fragments of nodes and edges into a node-link graph file.

    The file has the layout of `networkx.readwrite.json_graph.node_link_data`.

    Parameters
    ----------
    output_file : Path
        The path of the joined file.

    node_fragments, edge_fragments : Iterable[Path]
        The fragments of the nodes and edges, see `write_fragment`, in their
        final order.

    Raises
    ------
    RuntimeError
        If the installed `networkx` writes a different layout of the graph.
    """

    head, rest = _EMPTY_GRAPH.split(_NODES_MARK)
    middle, tail = rest.split(_EDGES_MARK)
    if not head or tail != "}" or not middle.startswith(","):
        raise RuntimeError(
            f"Unexpected layout of the node-link graph: {_EMPTY_GRAPH}"
        )
    join_fragments(
        output_file,
        head + '"nodes": [',
        [
            (node_fragments, "]" + middle + '"edges": ['),
            (edge_fragments, "]" + tail),
        ],
    )
