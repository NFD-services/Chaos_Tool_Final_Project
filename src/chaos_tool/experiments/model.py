"""Data classes for experiments: the input (``Experiment``) and the output.

An experiment is plain data, loaded from a JSON file, so that the
Hypothesize stage (the LLM) can later produce the same structure (D25).
The result is written to ``experiment-<id>.json``; its format is described in
``docs/schema.md`` ("Experiment result").
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from chaos_tool.model import Severity

RESULT_VERSION = "0.1.0"

FAULT_TYPES = ("network_block",)
BLOCK_MODES = ("drop", "reject")


class ExperimentError(ValueError):
    """The experiment file is invalid, or the experiment cannot run."""


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


@dataclass
class ProbeRequest:
    """One HTTP request the probe sends, e.g. ``POST /`` with ``vote=a``."""

    name: str
    method: str = "GET"
    path: str = "/"
    form: dict[str, str] | None = None


@dataclass
class ProbeConfig:
    """The fixed requests sent in every phase (sent in parallel)."""

    requests: list[ProbeRequest]
    repeat: int = 5
    timeout_s: float = 90.0


@dataclass
class LoadConfig:
    """Background Locust load (optional, D28)."""

    locustfile: str
    users: int = 30
    spawn_rate: int = 5
    baseline_s: int = 20
    fault_s: int = 75


@dataclass
class FaultConfig:
    """What to break. Only ``network_block`` (client -> server) exists so far."""

    client: str
    server: str
    type: str = "network_block"
    mode: str = "drop"  # drop = packets vanish (timeouts); reject = connection refused


@dataclass
class Experiment:
    id: str
    description: str
    target_url: str
    fault: FaultConfig
    probe: ProbeConfig
    load: LoadConfig | None = None
    project: str | None = None  # docker compose project name; None = any
    max_fault_s: float = 150.0  # hard limit: the block is removed after this
    recovery_wait_s: float = 5.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Experiment:
        try:
            fault = FaultConfig(**data["fault"])
            probe_data = dict(data["probe"])
            probe_data["requests"] = [ProbeRequest(**r) for r in probe_data["requests"]]
            probe = ProbeConfig(**probe_data)
            load = LoadConfig(**data["load"]) if data.get("load") else None
            rest = {k: data[k] for k in ("project", "max_fault_s", "recovery_wait_s") if k in data}
            experiment = cls(
                id=data["id"],
                description=data.get("description", ""),
                target_url=data["target_url"].rstrip("/"),
                fault=fault,
                probe=probe,
                load=load,
                **rest,
            )
        except (KeyError, TypeError) as exc:
            raise ExperimentError(f"invalid experiment: {exc}") from exc
        experiment.validate()
        return experiment

    @classmethod
    def load_file(cls, path: Path) -> Experiment:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ExperimentError(f"cannot read {path}: {exc}") from exc
        return cls.from_dict(data)

    def validate(self) -> None:
        if self.fault.type not in FAULT_TYPES:
            raise ExperimentError(f"unsupported fault type {self.fault.type!r}")
        if self.fault.mode not in BLOCK_MODES:
            raise ExperimentError(f"unsupported block mode {self.fault.mode!r}")
        if self.fault.client == self.fault.server:
            raise ExperimentError("fault client and server must differ")
        if not self.probe.requests or self.probe.repeat < 1:
            raise ExperimentError("the probe needs at least one request")
        if self.max_fault_s <= 0:
            raise ExperimentError("max_fault_s must be positive")


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


@dataclass
class Response:
    """What the probe saw for one request. ``status`` is None on a network error."""

    name: str
    status: int | None
    elapsed_s: float
    body: str = ""
    error: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 400


@dataclass
class LoadStats:
    """One row of Locust's statistics."""

    name: str
    requests: int
    failures: int
    avg_ms: float
    p95_ms: float | None


@dataclass
class Phase:
    """One phase: baseline, fault or recovery."""

    name: str
    responses: list[Response]
    load: list[LoadStats] = field(default_factory=list)

    def of(self, request_name: str) -> list[Response]:
        return [r for r in self.responses if r.name == request_name]

    def request_names(self) -> list[str]:
        return sorted({r.name for r in self.responses})

    def summary(self) -> dict[str, Any]:
        """Per request name: count, ok, status codes, errors, latency (bodies left out)."""
        result: dict[str, Any] = {}
        for name in self.request_names():
            rs = self.of(name)
            statuses: dict[str, int] = {}
            for r in rs:
                key = str(r.status) if r.status is not None else "error"
                statuses[key] = statuses.get(key, 0) + 1
            times = [r.elapsed_s for r in rs]
            result[name] = {
                "count": len(rs),
                "ok": sum(r.ok for r in rs),
                "statuses": dict(sorted(statuses.items())),
                "errors": sorted({r.error for r in rs if r.error}),
                "avg_s": round(sum(times) / len(times), 3),
                "max_s": round(max(times), 3),
            }
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "requests": self.summary(),
            "load": [asdict(s) for s in self.load],
        }


@dataclass
class JudgeFinding:
    """Something the judge concluded from comparing the phases."""

    check: str
    severity: Severity
    request: str
    title: str
    evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "severity": self.severity.value,
            "request": self.request,
            "title": self.title,
            "evidence": self.evidence,
        }


@dataclass
class ExperimentResult:
    experiment: Experiment
    started_at: str
    phases: list[Phase]
    findings: list[JudgeFinding]
    verdicts: dict[str, str]
    rollback_clean: bool
    commands: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        findings = sorted(self.findings, key=lambda f: (-f.severity.rank, f.request, f.check))
        return {
            "result_version": RESULT_VERSION,
            "experiment": asdict(self.experiment),
            "started_at": self.started_at,
            "verdicts": dict(sorted(self.verdicts.items())),
            "findings": [f.to_dict() for f in findings],
            "phases": {p.name: p.to_dict() for p in self.phases},
            "rollback_clean": self.rollback_clean,
            "commands": self.commands,
            "notes": self.notes,
        }

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n")
        return path
