"""Tests for the end-to-end slice. No Docker, no network, no Locust (D31):

* ``FakeDocker``  replaces the docker CLI and simulates iptables rules;
* ``fake_fetch``  replaces HTTP: vote answers normally, or with the real
                  (trimmed) Werkzeug debugger page while redis is blocked;
* ``FakeLocust``  replaces Locust and its CSV output.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path

import pytest

from chaos_tool.experiments.docker_ops import HELPER_IMAGE, TAG, DockerError, DockerOps
from chaos_tool.experiments.inject import cleanup, network_block, tagged_rules
from chaos_tool.experiments.judge import (
    FAILS_CLOSED,
    FAILS_OPEN,
    NO_EFFECT,
    JudgeInput,
    judge,
)
from chaos_tool.experiments.model import (
    Experiment,
    ExperimentError,
    LoadConfig,
    LoadStats,
    Phase,
    ProbeConfig,
    ProbeRequest,
    Response,
)
from chaos_tool.experiments.runner import Runner
from chaos_tool.experiments.traffic import locust_command, read_locust_csv, run_probe
from chaos_tool.model import Severity

ROOT = Path(__file__).parent.parent
HTTP = Path(__file__).parent / "fixtures" / "http"
DEBUGGER_PAGE = (HTTP / "werkzeug_debugger.html").read_text()
OK_PAGE = (HTTP / "vote_ok.html").read_text()

GET = "GET /"
POST = "POST / (vote)"


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class FakeDocker:
    """Pretends to be the docker CLI for the voting app; keeps iptables rules per container."""

    CONTAINERS = {"vote": "vote111", "redis": "redis222", "worker": "worker333"}
    NETWORKS = {
        "vote111": {"app_back-tier": {"IPAddress": "172.18.0.6"}, "app_front-tier": {}},
        "redis222": {"app_back-tier": {"IPAddress": "172.18.0.3"}},
        "worker333": {"app_back-tier": {"IPAddress": "172.18.0.4"}},
    }

    def __init__(self, running=CONTAINERS, fail_on: str | None = None) -> None:
        self.running = dict(running)
        self.rules: dict[str, list[str]] = {cid: [] for cid in self.running.values()}
        self.helpers: list[str] = []
        self.fail_on = fail_on
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        text = shlex.join(argv)
        if self.fail_on and self.fail_on in text:
            return self._done(1, err="simulated failure")
        if argv[:2] == ["docker", "ps"]:
            if "-aq" in argv:
                return self._done(0, "\n".join(self.helpers))
            label = argv[argv.index("--filter") + 1]
            if "service=" in label:
                name = label.split("=")[-1]
                cid = self.running.get(name)
                return self._done(0, cid or "")
            return self._done(0, "\n".join(self.running.values()))
        if argv[:2] == ["docker", "inspect"]:
            return self._done(0, json.dumps(self.NETWORKS[argv[-1]]))
        if argv[:3] == ["docker", "rm", "-f"]:
            self.helpers = [h for h in self.helpers if h not in argv[3:]]
            return self._done(0)
        if argv[:3] == ["docker", "run", "--rm"]:
            assert HELPER_IMAGE in argv and "NET_ADMIN" in argv
            cid = argv[argv.index("--network") + 1].removeprefix("container:")
            return self._iptables(cid, argv[argv.index(HELPER_IMAGE) + 1 :])
        raise AssertionError(f"unexpected command: {text}")

    def _iptables(self, cid: str, cmd: list[str]) -> subprocess.CompletedProcess:
        assert cmd[0] == "iptables"
        op, rule = cmd[1], " ".join(cmd[2:])
        rules = self.rules.setdefault(cid, [])
        if op == "-S":
            return self._done(0, "-P OUTPUT ACCEPT\n" + "\n".join(f"-A {r}" for r in rules))
        if op == "-I":
            rules.insert(0, rule)
            return self._done(0)
        if op == "-D":
            if rule in rules:
                rules.remove(rule)
                return self._done(0)
            return self._done(1, err="Bad rule (does a matching rule exist in that chain?)")
        raise AssertionError(cmd)

    def blocked(self, cid: str = "vote111") -> bool:
        return any(TAG in r for r in self.rules.get(cid, []))

    @staticmethod
    def _done(code: int, out: str = "", err: str = "") -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], code, out, err)


def make_fetch(docker: FakeDocker):
    """vote: GET always works; POST fails with the debugger page while redis is blocked."""

    def fetch(base_url: str, req: ProbeRequest, timeout: float) -> Response:
        if req.method == "POST" and docker.blocked():
            return Response(req.name, 500, 60.0, body=DEBUGGER_PAGE)
        return Response(req.name, 200, 0.01, body=OK_PAGE)

    return fetch


class FakeLocust:
    instances: list[FakeLocust] = []

    def __init__(self, load, base_url, run_time_s, out_dir) -> None:
        self.run_time_s, self.started, self.stopped = run_time_s, False, False
        FakeLocust.instances.append(self)

    def start(self) -> None:
        self.started = True

    def finish(self) -> list[LoadStats]:
        return [LoadStats(POST, 100, 0, 15.0, 30.0)]

    def stop(self) -> None:
        self.stopped = True


def experiment(**overrides) -> Experiment:
    data = json.loads((ROOT / "experiments" / "block-redis-from-vote.json").read_text())
    data.update(overrides)
    return Experiment.from_dict(data)


def phase(name: str, *responses: Response, load: list[LoadStats] | None = None) -> Phase:
    return Phase(name, list(responses), load or [])


# ---------------------------------------------------------------------------
# experiment file
# ---------------------------------------------------------------------------


def test_experiment_file_loads():
    exp = experiment()
    assert (exp.fault.client, exp.fault.server, exp.fault.mode) == ("vote", "redis", "drop")
    assert [r.name for r in exp.probe.requests] == [GET, POST]
    assert exp.load is not None and exp.load.users == 30


@pytest.mark.parametrize(
    "change",
    [
        {"fault": {"client": "vote", "server": "vote"}},
        {"fault": {"client": "vote", "server": "redis", "type": "kill"}},
        {"fault": {"client": "vote", "server": "redis", "mode": "explode"}},
        {"probe": {"requests": []}},
        {"max_fault_s": 0},
    ],
)
def test_invalid_experiments(change):
    with pytest.raises(ExperimentError):
        experiment(**change)


def test_missing_field():
    with pytest.raises(ExperimentError, match="invalid experiment"):
        Experiment.from_dict({"id": "x"})


# ---------------------------------------------------------------------------
# docker_ops + inject
# ---------------------------------------------------------------------------


def test_find_service_and_shared_ip():
    ops = DockerOps(FakeDocker())
    assert ops.find_service("vote") == "vote111"
    assert ops.shared_ip("vote111", "redis222") == "172.18.0.3"
    assert ops.commands[0].startswith("docker ps -q --filter label=com.docker.compose.service=vote")


def test_find_service_not_running():
    ops = DockerOps(FakeDocker(running={"redis": "redis222"}))
    with pytest.raises(DockerError, match="docker compose up"):
        ops.find_service("vote")


def test_block_is_tagged_and_removed():
    docker = FakeDocker()
    ops = DockerOps(docker)
    with network_block(ops, "vote111", "172.18.0.3") as block:
        assert docker.blocked()
        assert docker.rules["vote111"] == [
            "OUTPUT -d 172.18.0.3 -m comment --comment chaos-tool -j DROP"
        ]
        assert not docker.blocked("worker333")  # only vote is cut off
    assert not docker.blocked()
    assert block.clean


def test_block_is_removed_on_error_and_ctrl_c():
    for error in (RuntimeError("boom"), KeyboardInterrupt()):
        docker = FakeDocker()
        with pytest.raises(type(error)):
            with network_block(DockerOps(docker), "vote111", "172.18.0.3"):
                raise error
        assert not docker.blocked()


def test_reject_mode():
    docker = FakeDocker()
    with network_block(DockerOps(docker), "vote111", "172.18.0.3", mode="reject"):
        assert docker.rules["vote111"][0].endswith("-j REJECT")


def test_leftover_tagged_rule_is_removed_and_verified():
    docker = FakeDocker()
    docker.rules["vote111"].append("OUTPUT -d 10.0.0.9/32 -m comment --comment chaos-tool -j DROP")
    with network_block(DockerOps(docker), "vote111", "172.18.0.3") as block:
        pass
    assert docker.rules["vote111"] == []
    assert block.clean


def test_rollback_reports_unclean_when_it_cannot_verify():
    docker = FakeDocker()
    ops = DockerOps(docker)
    with network_block(ops, "vote111", "172.18.0.3") as block:
        docker.fail_on = "-S OUTPUT"  # listing rules fails during rollback
    assert block.clean is False


def test_cleanup_removes_tagged_rules_and_helpers():
    docker = FakeDocker()
    docker.rules["vote111"].append(
        "OUTPUT -d 172.18.0.3/32 -m comment --comment chaos-tool -j DROP"
    )
    docker.rules["worker333"].append("OUTPUT -d 172.18.0.5/32 -j DROP")  # not ours
    docker.helpers = ["helper999"]
    report = cleanup(DockerOps(docker))
    assert (report.rules_removed, report.helpers_removed, report.containers_checked) == (1, 1, 3)
    assert docker.rules["vote111"] == []
    assert docker.rules["worker333"] == ["OUTPUT -d 172.18.0.5/32 -j DROP"]  # untouched
    assert tagged_rules(DockerOps(docker), "vote111") == []


# ---------------------------------------------------------------------------
# traffic
# ---------------------------------------------------------------------------


def test_probe_sends_every_request_repeat_times():
    probe = ProbeConfig([ProbeRequest(GET), ProbeRequest(POST, "POST", form={"vote": "a"})], 3)
    seen = []

    def fetch(base, req, timeout):
        seen.append(req.name)
        return Response(req.name, 200, 0.01)

    responses = run_probe("http://x", probe, fetch=fetch)
    assert len(responses) == 6 and sorted(seen) == sorted([GET, POST] * 3)


def test_probe_deadline_records_unfinished_requests():
    import threading

    release = threading.Event()

    def fetch(base, req, timeout):
        release.wait(2)
        return Response(req.name, 200, 0.01)

    probe = ProbeConfig([ProbeRequest(GET)], repeat=2, timeout_s=5)
    import time

    responses = run_probe("http://x", probe, fetch=fetch, deadline=time.monotonic() + 0.05)
    release.set()
    assert [r.error for r in responses] == ["not finished before the time limit"] * 2


def test_locust_command():
    load = LoadConfig("~/app/locustfile.py", users=30, spawn_rate=5)
    cmd = locust_command(load, "http://localhost:8080", 75, Path("out/locust"))
    assert cmd[1:3] == ["-m", "locust"]
    joined = " ".join(cmd)
    assert "--headless -u 30 -r 5 --host http://localhost:8080 --run-time 75s" in joined
    assert "~" not in joined


def test_read_locust_csv(tmp_path):
    csv_path = tmp_path / "locust_stats.csv"
    csv_path.write_text(
        "Type,Name,Request Count,Failure Count,Median Response Time,"
        "Average Response Time,95%\n"
        "GET,GET /,120,0,4,5.25,9\n"
        "POST,POST / (vote),118,40,5000,31000.5,60000\n"
        ",Aggregated,238,40,6,15000,60000\n"
    )
    stats = read_locust_csv(csv_path)
    assert stats[1] == LoadStats(POST, 118, 40, 31000.5, 60000.0)
    assert [s.name for s in stats] == [GET, POST, "Aggregated"]
    assert read_locust_csv(tmp_path / "missing.csv") == []


# ---------------------------------------------------------------------------
# judge
# ---------------------------------------------------------------------------


def ok(name: str, t: float = 0.01) -> Response:
    return Response(name, 200, t, body=OK_PAGE)


def test_judge_debugger_page_fails_open():
    baseline = phase("baseline", ok(GET), ok(POST))
    fault = phase("fault", ok(GET), Response(POST, 500, 60.0, body=DEBUGGER_PAGE))
    findings, verdicts = judge(JudgeInput(baseline, fault, phase("recovery", ok(GET), ok(POST))))
    assert verdicts == {GET: NO_EFFECT, POST: FAILS_OPEN}
    checks = {(f.check, f.severity) for f in findings}
    assert checks == {
        ("info_leak", Severity.HIGH),
        ("debug_console", Severity.HIGH),
        ("availability", Severity.MEDIUM),
    }
    leak = next(f for f in findings if f.check == "info_leak")
    for label in ("stack trace", "source file path", "exception name"):
        assert label in leak.title
    assert "/usr/local/app/app.py" in " ".join(leak.evidence) or "site-packages" in " ".join(
        leak.evidence
    )
    console = next(f for f in findings if f.check == "debug_console")
    assert "console enabled" in console.title


def test_judge_clean_error_fails_closed():
    baseline = phase("baseline", ok(POST))
    fault = phase("fault", Response(POST, 503, 0.02, body="<h1>Service unavailable</h1>"))
    findings, verdicts = judge(JudgeInput(baseline, fault))
    assert verdicts == {POST: FAILS_CLOSED}
    assert [f.check for f in findings] == ["availability"]


def test_judge_slow_but_ok_is_availability():
    findings, verdicts = judge(JudgeInput(phase("b", ok(GET, 0.02)), phase("f", ok(GET, 3.0))))
    assert verdicts == {GET: FAILS_CLOSED}
    assert "slows down" in findings[0].title


def test_judge_ignores_patterns_already_in_baseline():
    page = "Traceback (most recent call last) shown in docs"
    findings, verdicts = judge(
        JudgeInput(
            phase("b", Response(GET, 200, 0.01, body=page)),
            phase("f", Response(GET, 200, 0.01, body=page)),
        )
    )
    assert findings == [] and verdicts == {GET: NO_EFFECT}


def test_judge_recovery_failure():
    baseline = phase("b", ok(POST))
    fault = phase("f", Response(POST, 503, 0.02))
    recovery = phase("r", Response(POST, 503, 0.02))
    findings, _ = judge(JudgeInput(baseline, fault, recovery))
    assert "recovery" in {f.check for f in findings}


def test_judge_uses_locust_stats_in_evidence():
    baseline = phase("b", ok(POST), load=[LoadStats(POST, 100, 0, 12.0, 20.0)])
    fault = phase("f", Response(POST, 500, 60.0), load=[LoadStats(POST, 40, 40, 60000.0, 60000.0)])
    findings, _ = judge(JudgeInput(baseline, fault))
    assert any("Locust: failures 0/100 -> 40/40" in e for e in findings[0].evidence)


def test_more_checks_can_be_added():
    def always(inp):
        from chaos_tool.experiments.model import JudgeFinding

        return [JudgeFinding("custom", Severity.LOW, GET, "custom check")]

    findings, _ = judge(JudgeInput(phase("b", ok(GET)), phase("f", ok(GET))), checks=[always])
    assert [f.check for f in findings] == ["custom"]


# ---------------------------------------------------------------------------
# runner: the whole flow with fakes
# ---------------------------------------------------------------------------


def make_runner(docker: FakeDocker, **kwargs) -> Runner:
    kwargs.setdefault("locust_factory", FakeLocust)
    return Runner(
        experiment(**kwargs.pop("overrides", {})),
        ops=DockerOps(docker),
        fetch=make_fetch(docker),
        sleep=lambda s: None,
        **kwargs,
    )


def test_full_run_finds_the_debugger_and_rolls_back(tmp_path):
    FakeLocust.instances.clear()
    docker = FakeDocker()
    result = make_runner(docker, out_dir=tmp_path).run()

    assert result.verdicts == {GET: NO_EFFECT, POST: FAILS_OPEN}
    assert result.rollback_clean and not docker.blocked()
    assert [p.name for p in result.phases] == ["baseline", "fault", "recovery"]
    recovery = result.phases[2].summary()
    assert recovery[POST]["ok"] == recovery[POST]["count"]  # vote recovered
    # Locust ran during baseline (20 s) and fault (75 s), and was stopped
    assert [(i.run_time_s, i.started, i.stopped) for i in FakeLocust.instances] == [
        (20, True, True),
        (75, True, True),
    ]
    # the result file is valid JSON without response bodies
    data = json.loads(result.write(tmp_path / "result.json").read_text())
    assert data["verdicts"][POST] == FAILS_OPEN
    assert data["findings"][0]["severity"] == "high"
    assert "Werkzeug" not in json.dumps(data["phases"])
    assert any("iptables -I OUTPUT" in c for c in data["commands"])


def test_run_rolls_back_when_the_fault_phase_crashes(tmp_path):
    docker = FakeDocker()
    runner = make_runner(docker, out_dir=tmp_path)

    def broken_fetch(base, req, timeout):
        if docker.blocked():
            raise KeyboardInterrupt
        return Response(req.name, 200, 0.01)

    # KeyboardInterrupt inside a probe thread surfaces as a probe error, so
    # simulate Ctrl-C in the main thread via the phase method instead.
    runner.fetch = broken_fetch
    original = runner.phase

    def phase_with_ctrl_c(name, run_time_s, deadline=None):
        if name == "fault":
            raise KeyboardInterrupt
        return original(name, run_time_s, deadline)

    runner.phase = phase_with_ctrl_c
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    assert not docker.blocked()


def test_run_refuses_when_leftover_rules_exist(tmp_path):
    docker = FakeDocker()
    docker.rules["vote111"].append("OUTPUT -d 1.2.3.4/32 -m comment --comment chaos-tool -j DROP")
    with pytest.raises(ExperimentError, match="chaos-tool cleanup"):
        make_runner(docker, out_dir=tmp_path).run()


def test_run_without_load(tmp_path):
    FakeLocust.instances.clear()
    result = make_runner(FakeDocker(), out_dir=tmp_path, use_load=False).run()
    assert FakeLocust.instances == [] and result.verdicts[POST] == FAILS_OPEN


# ---------------------------------------------------------------------------
# the real thing (manual): pytest -m docker
# ---------------------------------------------------------------------------


@pytest.mark.docker
def test_real_experiment_against_running_voting_app(tmp_path):
    """Needs Docker and `docker compose up -d` in ~/example-voting-app. Takes ~2 minutes."""
    result = Runner(experiment(), use_load=False, out_dir=tmp_path).run()
    assert result.rollback_clean
    assert result.verdicts[GET] == NO_EFFECT
    assert result.verdicts[POST] == FAILS_OPEN
