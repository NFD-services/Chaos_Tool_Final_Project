"""Tests for the source hints (Stage 3)."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from chaos_tool.hints.source_hints import MAX_FILE_BYTES, add_source_hints
from chaos_tool.model import EdgeKind, EvidenceSource, Node, NodeKind, SystemMap
from chaos_tool.parsers.compose import parse_compose

FIXTURE = Path(__file__).parent / "fixtures" / "voting"


def refs(system: SystemMap) -> dict[tuple[str, str], str]:
    """{(source name, target name): confidence} of all code_reference edges."""
    return {
        (e.source.split(":", 1)[1], e.target.split(":", 1)[1]): e.attrs["confidence"]
        for e in system.edges_of(EdgeKind.CODE_REFERENCE)
    }


def make_system(tmp_path: Path, code: str, filename: str = "main.py") -> SystemMap:
    """Service `app` (build ./app) with one source file, plus services db and cache."""
    (tmp_path / "app").mkdir(exist_ok=True)
    (tmp_path / "app" / filename).write_text(textwrap.dedent(code))
    system = SystemMap(target="t")
    system.add_node(Node(NodeKind.SERVICE, "app", attrs={"build_context": "./app"}))
    system.add_node(Node(NodeKind.SERVICE, "db", attrs={"image": "postgres"}))
    system.add_node(Node(NodeKind.SERVICE, "cache", attrs={"image": "redis"}))
    return system


# -- voting fixture -----------------------------------------------------------


@pytest.fixture
def voting() -> SystemMap:
    system = parse_compose(FIXTURE / "docker-compose.yml", target="voting", env={})
    add_source_hints(system, FIXTURE)
    return system


def test_voting_code_references(voting):
    assert refs(voting) == {
        ("vote", "redis"): "high",
        ("result", "db"): "high",
        ("worker", "db"): "high",
        ("worker", "redis"): "low",
        ("seed", "vote"): "high",
    }


def test_voting_evidence_points_to_file_and_line(voting):
    (edge,) = voting.edges_of(EdgeKind.CODE_REFERENCE, source="service:result")
    (ev,) = edge.evidence
    assert ev.source == EvidenceSource.SOURCE_CODE
    assert (ev.file, ev.line) == ("result/server.js", 4)
    assert "postgres://postgres:postgres@db/postgres" in ev.detail


def test_voting_skips_tests_minified_and_sql(voting):
    # result/tests/tests.sh and result/views/angular.min.js both mention vote,
    # and the SQL in result / worker contains "vote": none of it is an edge.
    assert ("result", "vote") not in refs(voting)
    assert ("result", "redis") not in refs(voting)
    assert ("worker", "vote") not in refs(voting)


# -- patterns -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('url = "postgres://user:pw@db:5432/app"', "high"),
        ("fetch('http://db/health')", "high"),
        ('Redis(host="db", port=6379)', "high"),
        ('conn = "Server=db;Username=postgres;"', "high"),
        ("{ host: 'db' }", "high"),
        ('addr = "db:5432"', "high"),
        ('connect("db")', "low"),
        ("connect('DB')", "low"),
        ('print("Waiting for db")', None),
        ('sql = "SELECT db, name FROM t"', None),
        ("db = connect()", None),
        ('url = "http://mongodb/"', None),
        ('host = "db2"', None),
        ('url = "http://db.example.com/"', None),
    ],
)
def test_patterns(tmp_path, line, expected):
    system = make_system(tmp_path, line + "\n")
    add_source_hints(system, tmp_path)
    assert refs(system).get(("app", "db")) == expected


def test_high_wins_and_all_hits_kept(tmp_path):
    system = make_system(
        tmp_path,
        """
        a = "db"
        b = "postgres://db/x"
        c = "db"
        """,
    )
    add_source_hints(system, tmp_path)
    (edge,) = system.edges_of(EdgeKind.CODE_REFERENCE)
    assert edge.attrs == {"confidence": "high"}
    assert [ev.line for ev in edge.evidence] == [2, 3, 4]


def test_no_self_reference(tmp_path):
    system = make_system(tmp_path, 'me = "http://app/"\n')
    add_source_hints(system, tmp_path)
    assert refs(system) == {}


# -- what gets scanned --------------------------------------------------------


@pytest.mark.parametrize(
    "relpath",
    [
        "node_modules/lib/index.js",
        ".venv/lib/x.py",
        "tests/run.sh",
        "test_app.py",
        "app_test.py",
        "client.spec.js",
        "vendor.min.js",
        "notes.txt",
    ],
)
def test_skipped_files(tmp_path, relpath):
    system = make_system(tmp_path, "")
    path = tmp_path / "app" / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('url = "http://db/"\n')
    add_source_hints(system, tmp_path)
    assert refs(system) == {}


@pytest.mark.parametrize("filename", ["main.py", "server.js", "Program.cs", "run.sh"])
def test_scanned_file_types(tmp_path, filename):
    system = make_system(tmp_path, 'url = "http://db/"\n', filename=filename)
    add_source_hints(system, tmp_path)
    assert refs(system) == {("app", "db"): "high"}


def test_large_files_and_long_lines_are_skipped(tmp_path):
    system = make_system(tmp_path, 'x = "' + "a" * 2000 + '"; y = "http://db/"\n')
    big = tmp_path / "app" / "big.py"
    big.write_text('url = "http://cache/"\n' + "#" * MAX_FILE_BYTES)
    add_source_hints(system, tmp_path)
    assert refs(system) == {}


def test_services_without_build_context_or_missing_folder(tmp_path, caplog):
    system = SystemMap(target="t")
    system.add_node(Node(NodeKind.SERVICE, "img", attrs={"image": "x"}))
    system.add_node(Node(NodeKind.SERVICE, "gone", attrs={"build_context": "./gone"}))
    system.add_node(Node(NodeKind.SERVICE, "git", attrs={"build_context": "https://x/y.git"}))
    add_source_hints(system, tmp_path)
    assert refs(system) == {}
    assert "build context" in caplog.text
