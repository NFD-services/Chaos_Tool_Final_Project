"""The judge: compare the baseline, fault and recovery phases (D29).

Static rules (Stage 5) say what *looks* risky; the judge says what *actually
happened* when we broke something. It only reports changes against the
baseline, so content that is always there is not flagged.

Checks (one small function each, listed in ``CHECKS`` - to add a check, write
a function ``(JudgeInput) -> list[JudgeFinding]`` and append it):

* A ``info_leak``     - error responses reveal internals (stack trace,
                        file paths, exception names, private IPs, passwords)
* B ``debug_console`` - an interactive debugger page is served
* C ``availability``  - fewer successful responses, or much slower ones
* E ``recovery``      - after rollback, the service does not work again

Then a verdict per request (D): ``fails_open`` (broke and leaked internals),
``fails_closed`` (broke cleanly) or ``no_effect``. Every finding has a
severity (I) on the same low / medium / high scale as the static rules.

Later checks (not yet): silent data loss, secrets in container logs,
version headers.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from chaos_tool.experiments.model import JudgeFinding, LoadStats, Phase, Response
from chaos_tool.model import Severity

FAILS_OPEN = "fails_open"
FAILS_CLOSED = "fails_closed"
NO_EFFECT = "no_effect"

SNIPPET_CHARS = 60
MAX_EVIDENCE = 5

#: (label, pattern) - signs that a response reveals internals.
LEAK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # plain text or HTML (Werkzeug writes "Traceback <em>(most recent call last)</em>")
    ("stack trace", re.compile(r"Traceback\s*(?:<[^>]+>\s*)?\(most recent call last\)")),
    ("source file path", re.compile(r"File (?:\"|&#34;|&quot;)(/[^\"&]+\.\w+)")),
    ("exception name", re.compile(r"\b(?:[a-z_]\w*\.)+(?:exceptions?|errors?)\.[A-Z]\w+")),
    (
        "private IP address",
        re.compile(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}\b"),
    ),
    ("password", re.compile(r"(?i)\bpass(?:word|wd)?\s*[=:]\s*[^\s;\"'<]+")),
]

#: Markers of an interactive debugger page (Werkzeug / Flask debug mode).
DEBUGGER_MARKERS: list[re.Pattern[str]] = [
    re.compile(r"Werkzeug Debugger"),
    re.compile(r"__debugger__"),
]
CONSOLE_ENABLED = re.compile(r"EVALEX\s*=\s*true")

SLOW_FACTOR = 5.0  # "much slower" = 5x the baseline average ...
SLOW_MIN_S = 1.0  # ... and at least 1 s


@dataclass
class JudgeInput:
    baseline: Phase
    fault: Phase
    recovery: Phase | None = None


Check = Callable[[JudgeInput], list[JudgeFinding]]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _snippet(text: str, match: re.Match[str]) -> str:
    start = max(0, match.start() - SNIPPET_CHARS // 2)
    end = min(len(text), match.end() + SNIPPET_CHARS // 2)
    return " ".join(text[start:end].split())


def _ok_rate(responses: list[Response]) -> tuple[int, int]:
    return sum(r.ok for r in responses), len(responses)


def _avg(responses: list[Response]) -> float:
    return sum(r.elapsed_s for r in responses) / len(responses) if responses else 0.0


def _status_text(responses: list[Response]) -> str:
    counts: dict[str, int] = {}
    for r in responses:
        key = str(r.status) if r.status is not None else "no response"
        counts[key] = counts.get(key, 0) + 1
    return ", ".join(f"{k} x{v}" for k, v in sorted(counts.items()))


def _load_row(phase: Phase, name: str) -> LoadStats | None:
    return next((s for s in phase.load if s.name == name), None)


# ---------------------------------------------------------------------------
# checks
# ---------------------------------------------------------------------------


def check_info_leak(inp: JudgeInput) -> list[JudgeFinding]:
    """A: patterns in fault responses that never appeared in the baseline."""
    findings = []
    for name in inp.fault.request_names():
        baseline_text = "\n".join(r.body for r in inp.baseline.of(name))
        fault = [r for r in inp.fault.of(name) if r.body]
        evidence, labels = [], []
        for label, pattern in LEAK_PATTERNS:
            if pattern.search(baseline_text):
                continue  # always there: not caused by the fault
            hits = [(r, m) for r in fault if (m := pattern.search(r.body))]
            if hits:
                labels.append(label)
                r, m = hits[0]
                evidence.append(
                    f"{label} in {len(hits)}/{len(fault)} responses: {_snippet(r.body, m)}"
                )
        if labels:
            findings.append(
                JudgeFinding(
                    "info_leak",
                    Severity.HIGH,
                    name,
                    f"{name}: error responses leak internals ({', '.join(labels)})",
                    evidence[:MAX_EVIDENCE],
                )
            )
    return findings


def check_debug_console(inp: JudgeInput) -> list[JudgeFinding]:
    """B: an interactive debugger page was served during the fault."""
    findings = []
    for name in inp.fault.request_names():
        pages = [r for r in inp.fault.of(name) if any(m.search(r.body) for m in DEBUGGER_MARKERS)]
        if not pages:
            continue
        console = any(CONSOLE_ENABLED.search(r.body) for r in pages)
        title = f"{name}: interactive debugger page served to users"
        if console:
            title += " (code console enabled, PIN-protected)"
        evidence = [f"debugger page in {len(pages)}/{len(inp.fault.of(name))} responses"]
        if console:
            evidence.append("EVALEX = true: the page offers a Python console on the server")
        findings.append(JudgeFinding("debug_console", Severity.HIGH, name, title, evidence))
    return findings


def check_availability(inp: JudgeInput) -> list[JudgeFinding]:
    """C: fewer successes or much slower responses than in the baseline."""
    findings = []
    for name in inp.fault.request_names():
        base, fault = inp.baseline.of(name), inp.fault.of(name)
        if not base:
            continue
        b_ok, b_n = _ok_rate(base)
        f_ok, f_n = _ok_rate(fault)
        b_avg, f_avg = _avg(base), _avg(fault)
        failed_more = f_ok / f_n < b_ok / b_n
        slower = f_avg > max(SLOW_MIN_S, SLOW_FACTOR * b_avg)
        if not (failed_more or slower):
            continue
        evidence = [
            f"probe: {b_ok}/{b_n} OK -> {f_ok}/{f_n} OK ({_status_text(fault)})",
            f"probe latency: avg {b_avg:.2f}s -> {f_avg:.2f}s",
        ]
        b_load, f_load = _load_row(inp.baseline, name), _load_row(inp.fault, name)
        if b_load and f_load and f_load.requests:
            evidence.append(
                f"Locust: failures {b_load.failures}/{b_load.requests} -> "
                f"{f_load.failures}/{f_load.requests}, avg {b_load.avg_ms:.0f}ms -> "
                f"{f_load.avg_ms:.0f}ms"
            )
        what = "fails" if failed_more else "slows down"
        findings.append(
            JudgeFinding(
                "availability",
                Severity.MEDIUM,
                name,
                f"{name} {what} during the fault",
                evidence,
            )
        )
    return findings


def check_recovery(inp: JudgeInput) -> list[JudgeFinding]:
    """E: after rollback, requests should succeed as often as in the baseline."""
    if inp.recovery is None:
        return []
    findings = []
    for name in inp.recovery.request_names():
        base = inp.baseline.of(name)
        rec = inp.recovery.of(name)
        if not base:
            continue
        b_ok, b_n = _ok_rate(base)
        r_ok, r_n = _ok_rate(rec)
        if r_ok / r_n < b_ok / b_n:
            findings.append(
                JudgeFinding(
                    "recovery",
                    Severity.MEDIUM,
                    name,
                    f"{name} did not recover after the fault was removed",
                    [f"after rollback: {r_ok}/{r_n} OK ({_status_text(rec)})"],
                )
            )
    return findings


CHECKS: list[Check] = [check_info_leak, check_debug_console, check_availability, check_recovery]

#: Checks whose findings mean the failure exposed something (-> fails_open).
EXPOSING_CHECKS = frozenset({"info_leak", "debug_console"})


def judge(
    inp: JudgeInput, checks: list[Check] | None = None
) -> tuple[list[JudgeFinding], dict[str, str]]:
    """Run the checks. Returns ``(findings, {request name: verdict})``."""
    findings = [f for check in (CHECKS if checks is None else checks) for f in check(inp)]
    verdicts = {}
    for name in inp.fault.request_names():
        kinds = {f.check for f in findings if f.request == name}
        if kinds & EXPOSING_CHECKS:
            verdicts[name] = FAILS_OPEN
        elif "availability" in kinds:
            verdicts[name] = FAILS_CLOSED
        else:
            verdicts[name] = NO_EFFECT
    return findings, verdicts
