"""Run one experiment end to end.

    find containers -> baseline -> inject -> fault run -> rollback (always)
    -> wait -> recovery probe -> judge -> experiment-<id>.json

Each phase runs the probe and, if available, Locust at the same time. The
fault phase has a hard deadline (``max_fault_s``); the block is removed in a
``finally`` block, and SIGTERM is turned into the same path as Ctrl-C.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from chaos_tool.experiments.docker_ops import DockerOps
from chaos_tool.experiments.inject import network_block, tagged_rules
from chaos_tool.experiments.judge import JudgeInput, judge
from chaos_tool.experiments.model import Experiment, ExperimentError, ExperimentResult, Phase
from chaos_tool.experiments.traffic import Fetch, LocustRun, http_fetch, locust_available, run_probe

log = logging.getLogger(__name__)

LocustFactory = Callable[..., LocustRun]


@contextmanager
def _sigterm_as_interrupt() -> Iterator[None]:
    """Make SIGTERM (e.g. ``kill``) take the same rollback path as Ctrl-C."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def handler(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt("SIGTERM")

    previous = signal.signal(signal.SIGTERM, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


class Runner:
    """Holds the collaborators, so tests can swap Docker, HTTP and Locust for fakes."""

    def __init__(
        self,
        experiment: Experiment,
        *,
        ops: DockerOps | None = None,
        fetch: Fetch = http_fetch,
        use_load: bool = True,
        out_dir: Path = Path("out"),
        locust_factory: LocustFactory = LocustRun,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.exp = experiment
        self.ops = ops or DockerOps()
        self.fetch = fetch
        self.out_dir = out_dir
        self.locust_factory = locust_factory
        self.sleep = sleep
        self.notes: list[str] = []
        self.use_load = use_load and experiment.load is not None
        if self.use_load and locust_factory is LocustRun and not locust_available():
            self.note("Locust is not installed (pip install -e '.[load]'): probe only")
            self.use_load = False

    def note(self, text: str) -> None:
        log.warning(text)
        self.notes.append(text)

    def phase(self, name: str, run_time_s: int, deadline: float | None = None) -> Phase:
        log.info("phase %s", name)
        locust = None
        if self.use_load and self.exp.load is not None:
            locust = self.locust_factory(
                self.exp.load, self.exp.target_url, run_time_s, self.out_dir / f"locust-{name}"
            )
            locust.start()
        try:
            responses = run_probe(
                self.exp.target_url, self.exp.probe, fetch=self.fetch, deadline=deadline
            )
            load = locust.finish() if locust else []
        finally:
            if locust:
                locust.stop()
        return Phase(name, responses, load)

    def run(self) -> ExperimentResult:
        exp = self.exp
        started = datetime.now(timezone.utc).isoformat(timespec="seconds")
        client = self.ops.find_service(exp.fault.client, exp.project)
        server = self.ops.find_service(exp.fault.server, exp.project)
        server_ip = self.ops.shared_ip(client, server)
        if tagged_rules(self.ops, client):
            raise ExperimentError(
                f"{exp.fault.client} still has chaos-tool rules from an earlier run - "
                "run 'chaos-tool cleanup' first"
            )

        load = exp.load
        baseline = self.phase("baseline", load.baseline_s if load else 0)
        with _sigterm_as_interrupt():
            with network_block(self.ops, client, server_ip, exp.fault.mode) as block:
                deadline = time.monotonic() + exp.max_fault_s
                fault = self.phase("fault", load.fault_s if load else 0, deadline)
        if not block.clean:
            self.note("rollback could not be verified - run 'chaos-tool cleanup'")

        self.sleep(exp.recovery_wait_s)
        recovery = Phase(
            "recovery",
            run_probe(exp.target_url, exp.probe, fetch=self.fetch, repeat=1),
        )

        findings, verdicts = judge(JudgeInput(baseline, fault, recovery))
        return ExperimentResult(
            experiment=exp,
            started_at=started,
            phases=[baseline, fault, recovery],
            findings=findings,
            verdicts=verdicts,
            rollback_clean=block.clean,
            commands=list(self.ops.commands),
            notes=self.notes,
        )


def run_experiment(experiment: Experiment, **kwargs) -> ExperimentResult:
    return Runner(experiment, **kwargs).run()
