"""Command-line entry point: ``chaos-tool <command> ...``.

Commands:

* ``static``     - static analysis of a docker-compose system
* ``experiment`` - run one chaos experiment against the running system
* ``cleanup``    - remove leftover chaos-tool rules / helper containers

Later stages add ``dynamic`` and ``hypothesize``.

Examples::

    chaos-tool static --compose ../example-voting-app/docker-compose.yml --out out/
    chaos-tool experiment experiments/block-redis-from-vote.json
    chaos-tool cleanup
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from chaos_tool import __version__
from chaos_tool.experiments.docker_ops import DockerError
from chaos_tool.experiments.model import ExperimentError

log = logging.getLogger("chaos_tool")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chaos-tool", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="show debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    static = sub.add_parser("static", help="static analysis of a docker-compose system")
    static.add_argument("--compose", type=Path, required=True, help="path to docker-compose.yml")
    static.add_argument("--out", type=Path, default=Path("out"), help="output directory")
    static.add_argument(
        "--source-root",
        type=Path,
        default=None,
        help="root of the service source code (default: the compose file's folder)",
    )
    static.add_argument("--target", default=None, help="system name (default: folder name)")
    static.add_argument("--no-hints", action="store_true", help="skip the source-code text search")
    static.add_argument(
        "--use-docker",
        action="store_true",
        help="normalize the compose file with 'docker compose config' instead of our parser",
    )
    static.set_defaults(func=run_static)

    exp = sub.add_parser("experiment", help="run one chaos experiment (needs Docker)")
    exp.add_argument("file", type=Path, help="experiment JSON, e.g. experiments/*.json")
    exp.add_argument("--out", type=Path, default=Path("out"), help="output directory")
    exp.add_argument("--no-load", action="store_true", help="probe only, no Locust load")
    exp.add_argument("--locustfile", default=None, help="override the experiment's locustfile")
    exp.add_argument("--project", default=None, help="docker compose project name")
    exp.set_defaults(func=run_experiment_cmd)

    clean = sub.add_parser("cleanup", help="remove leftover chaos-tool rules and helpers")
    clean.add_argument("--project", default=None, help="docker compose project name")
    clean.set_defaults(func=run_cleanup)
    return parser


def run_static(args: argparse.Namespace) -> int:
    # Imports are local so that `--help` works even before every stage exists.
    from chaos_tool.analyzers.graph_metrics import compute_metrics
    from chaos_tool.analyzers.rules import run_rules
    from chaos_tool.hints.source_hints import add_source_hints
    from chaos_tool.parsers.compose import parse_compose
    from chaos_tool.report.html_report import write_html
    from chaos_tool.report.json_export import write_json

    compose: Path = args.compose
    if not compose.is_file():
        log.error("compose file not found: %s", compose)
        return 1

    system = parse_compose(compose, target=args.target, use_docker=args.use_docker)
    if not args.no_hints:
        add_source_hints(system, args.source_root or compose.parent)
    compute_metrics(system)
    run_rules(system)

    json_path = write_json(system, args.out / "static_map.json")
    html_path = write_html(system, args.out / "static_map.html")

    services = len([n for n in system.nodes.values() if n.kind.value == "service"])
    print(f"{services} services, {len(system.edges)} edges, {len(system.findings)} findings")
    print(f"wrote {json_path}")
    print(f"wrote {html_path}")
    return 0


def run_experiment_cmd(args: argparse.Namespace) -> int:
    from chaos_tool.experiments.model import Experiment
    from chaos_tool.experiments.runner import run_experiment

    experiment = Experiment.load_file(args.file)
    if args.project:
        experiment.project = args.project
    if args.locustfile and experiment.load:
        experiment.load.locustfile = args.locustfile
    run_dir = args.out / f"experiment-{experiment.id}"
    print(f"running {experiment.id}: {experiment.description}")
    result = run_experiment(experiment, use_load=not args.no_load, out_dir=run_dir)
    path = result.write(run_dir / "result.json")

    print("\nverdicts:")
    for name, verdict in sorted(result.verdicts.items()):
        print(f"  {name:<20} {verdict}")
    print("\nfindings:")
    for f in sorted(result.findings, key=lambda f: -f.severity.rank):
        print(f"  [{f.severity.value:<6}] {f.title}")
        for line in f.evidence:
            print(f"             {line}")
    if not result.findings:
        print("  none")
    for note in result.notes:
        print(f"note: {note}")
    print(f"\nrollback clean: {result.rollback_clean}")
    print(f"wrote {path}")
    return 0 if result.rollback_clean else 3


def run_cleanup(args: argparse.Namespace) -> int:
    from chaos_tool.experiments.docker_ops import DockerOps
    from chaos_tool.experiments.inject import cleanup

    report = cleanup(DockerOps(), args.project)
    print(
        f"checked {report.containers_checked} containers: removed {report.rules_removed} "
        f"chaos-tool rules and {report.helpers_removed} helper containers"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    try:
        return args.func(args)
    except NotImplementedError as exc:
        log.error("not implemented yet: %s", exc)
        return 2
    except (DockerError, ExperimentError) as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
