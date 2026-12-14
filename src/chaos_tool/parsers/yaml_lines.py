"""Load YAML and remember the line number of every key and list item.

``yaml.safe_load`` returns plain Python data but throws away positions. We
need positions for ``Evidence`` (file + line), so this module loads the file
twice from the same node tree:

* the plain data, built by PyYAML's normal safe constructor (anchors, merge
  keys ``<<`` and type conversion work as usual);
* a ``Lines`` table that maps a *key path* to a 1-based line number, e.g.
  ``("services", "worker", "depends_on", "redis") -> 44``. List items use
  their index: ``("services", "vote", "ports", 0) -> 21``.

Nothing here knows about Docker Compose, so other YAML-based parsers can reuse it.
"""

from __future__ import annotations

from typing import Any

import yaml

KeyPath = tuple[Any, ...]


class Lines:
    """Line numbers of a loaded YAML document, looked up by key path."""

    def __init__(self, table: dict[KeyPath, int]) -> None:
        self._table = table

    def get(self, *path: Any) -> int | None:
        """Line of ``path``; falls back to the closest parent that has one."""
        for end in range(len(path), 0, -1):
            line = self._table.get(tuple(path[:end]))
            if line is not None:
                return line
        return None

    def __len__(self) -> int:
        return len(self._table)


def load_with_lines(text: str) -> tuple[Any, Lines]:
    """Parse one YAML document. Returns ``(data, lines)``.

    Raises ``yaml.YAMLError`` if the text is not valid YAML.
    """
    loader = yaml.SafeLoader(text)
    try:
        root = loader.get_single_node()
        if root is None:
            return None, Lines({})
        data = loader.construct_document(root)
        table: dict[KeyPath, int] = {}
        _walk(loader, root, (), table)
        return data, Lines(table)
    finally:
        loader.dispose()


def _walk(loader: yaml.SafeLoader, node: yaml.Node, path: KeyPath, table: dict) -> None:
    """Record the line of every mapping key and sequence item under ``node``."""
    if isinstance(node, yaml.MappingNode):
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue  # "<<: *anchor" - the merged keys keep their anchor's lines
            try:
                key = loader.construct_object(key_node, deep=True)
                hash(key)
            except (yaml.YAMLError, TypeError):
                continue  # unhashable / odd keys: no line info, data is still fine
            table.setdefault((*path, key), key_node.start_mark.line + 1)
            _walk(loader, value_node, (*path, key), table)
    elif isinstance(node, yaml.SequenceNode):
        for index, item in enumerate(node.value):
            table.setdefault((*path, index), item.start_mark.line + 1)
            _walk(loader, item, (*path, index), table)
