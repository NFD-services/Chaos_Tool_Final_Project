"""Source hints: find references to other services in source code.

For every service that has a build context (e.g. ``./vote``), scan its source
files for the names of the *other* services. A match becomes a
``code_reference`` edge (client -> server) with Evidence pointing to the file
and line, and a ``confidence`` attr (D22):

* high - the name appears in a connection-like pattern:
         a URL host (``postgres://user:pw@db/``, ``http://vote/``),
         ``host`` / ``server`` / ``address`` ``=`` or ``:`` name
         (``host="redis"``, ``Server=db;``), or a quoted ``"db:5432"``
* low  - a string literal that is exactly the name (``"redis"``)

The name inside a longer string (``"SELECT vote, ..."``) is not a match.
One edge per (service, other service); it keeps every hit as evidence and
takes the strongest confidence.

This is plain text matching, not real code parsing (D2): it works the same
way for Python, JavaScript, C# and shell. What gets scanned is listed in D23.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from chaos_tool.model import (
    Edge,
    EdgeKind,
    Evidence,
    EvidenceSource,
    NodeKind,
    SystemMap,
    make_id,
)

log = logging.getLogger(__name__)

DEFAULT_EXTENSIONS: tuple[str, ...] = (".py", ".js", ".cs", ".sh")
SKIP_DIRS: frozenset[str] = frozenset(
    {".git", ".venv", "venv", "__pycache__", "node_modules", "bin", "obj", "dist", "build"}
    | {"test", "tests", "__tests__"}  # test code runs in its own container, not the service
)
SKIP_SUFFIXES: tuple[str, ...] = (".min.js",)
_TEST_FILE = re.compile(r"(^test_.*\.py$)|(_test\.\w+$)|(\.(test|spec)\.js$)")
MAX_FILE_BYTES = 500 * 1024
MAX_LINE_CHARS = 1000
MAX_DETAIL_CHARS = 120

HIGH = "high"
LOW = "low"

# A host name ends where a character that can't be part of it starts.
_END = r"(?![\w.-])"
_START = r"(?<![\w.-])"


@dataclass(frozen=True)
class _Patterns:
    """Compiled regexes for one service name."""

    high: tuple[re.Pattern[str], ...]
    low: re.Pattern[str]

    @classmethod
    def for_name(cls, name: str) -> _Patterns:
        n = re.escape(name)
        flags = re.IGNORECASE
        return cls(
            high=(
                # URL host: scheme://[userinfo@]name
                re.compile(rf"[a-z][a-z0-9+.-]*://(?:[^\s/@'\"`]*@)?{n}{_END}", flags),
                # host=name, Server=db, address: 'name'
                re.compile(
                    rf"\b(?:host|hostname|server|address|addr)\s*[=:]\s*[\"'`]?{_START}{n}{_END}",
                    flags,
                ),
                # "name:5432"
                re.compile(rf"[\"'`]{n}:\d{{2,5}}\b", flags),
            ),
            # a string literal that is exactly the name
            low=re.compile(rf"([\"'`]){n}\1", flags),
        )

    def match(self, line: str) -> str | None:
        if any(p.search(line) for p in self.high):
            return HIGH
        if self.low.search(line):
            return LOW
        return None


def add_source_hints(
    system: SystemMap,
    source_root: Path,
    *,
    extensions: tuple[str, ...] = DEFAULT_EXTENSIONS,
) -> None:
    """Scan source code and add ``code_reference`` edges to ``system`` in place."""
    source_root = Path(source_root)
    services = system.nodes_of(NodeKind.SERVICE)
    patterns = {s.name: _Patterns.for_name(s.name) for s in services}

    for service in services:
        context = service.attrs.get("build_context")
        if not context:
            continue  # image-only service: no code of ours
        if "://" in context:
            log.info("service %s: remote build context %s is not scanned", service.name, context)
            continue
        folder = (source_root / context).resolve()
        if not folder.is_dir():
            log.warning("service %s: build context %s not found", service.name, folder)
            continue

        others = {name: p for name, p in patterns.items() if name != service.name}
        hits: dict[str, list[tuple[str, Evidence]]] = {}
        for path in _source_files(folder, extensions):
            rel = _relative(path, source_root)
            for line_no, line in _lines(path):
                for name, pattern in others.items():
                    confidence = pattern.match(line)
                    if confidence:
                        detail = line.strip()[:MAX_DETAIL_CHARS]
                        evidence = Evidence(EvidenceSource.SOURCE_CODE, detail, rel, line_no)
                        hits.setdefault(name, []).append((confidence, evidence))

        for name in sorted(hits):
            found = hits[name]
            best = HIGH if any(c == HIGH for c, _ in found) else LOW
            system.add_edge(
                Edge(
                    EdgeKind.CODE_REFERENCE,
                    service.id,
                    make_id(NodeKind.SERVICE, name),
                    attrs={"confidence": best},
                    evidence=[ev for _, ev in found],
                )
            )


def _source_files(folder: Path, extensions: tuple[str, ...]) -> Iterator[Path]:
    """Files to scan under ``folder``, in a stable (sorted) order."""
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            if not name.endswith(extensions) or name.endswith(SKIP_SUFFIXES):
                continue
            if _TEST_FILE.search(name):
                continue
            path = Path(root) / name
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    log.debug("skipping large file %s", path)
                    continue
            except OSError:
                continue
            yield path


def _lines(path: Path) -> Iterator[tuple[int, str]]:
    """(line number, text) pairs, skipping very long (minified) lines."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log.warning("cannot read %s: %s", path, exc)
        return
    for number, line in enumerate(text.splitlines(), start=1):
        if len(line) <= MAX_LINE_CHARS:
            yield number, line


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()
