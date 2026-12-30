"""Traffic during an experiment (D28): the probe and the Locust load.

* **Probe** - our own fixed list of requests, sent with the standard library.
  It keeps every response body, which the judge needs to spot leaks. The
  requests are sent **in parallel**: with the network blocked, one vote POST
  takes about 60 s (vote's redis client retries), so sending them one by one
  would make the fault phase several minutes long.
* **Load** - Locust in headless mode in the background, for realistic traffic
  and statistics (failure rate, latency). It is optional: install it with
  ``pip install -e ".[load]"``; without it the experiment runs probe-only.
"""

from __future__ import annotations

import csv
import importlib.util
import logging
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

from chaos_tool.experiments.model import LoadConfig, LoadStats, ProbeConfig, ProbeRequest, Response

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 256 * 1024
KEPT_HEADERS = ("server", "content-type")

Fetch = Callable[[str, ProbeRequest, float], Response]


# ---------------------------------------------------------------------------
# Probe
# ---------------------------------------------------------------------------


def http_fetch(base_url: str, req: ProbeRequest, timeout: float) -> Response:
    """Send one request and record what came back (never raises)."""
    data = urllib.parse.urlencode(req.form).encode() if req.form else None
    request = urllib.request.Request(base_url + req.path, data=data, method=req.method)
    start = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = resp.read(MAX_BODY_BYTES)
            status, headers = resp.status, resp.headers
    except urllib.error.HTTPError as exc:  # 4xx / 5xx still have a body
        body = exc.read(MAX_BODY_BYTES)
        status, headers = exc.code, exc.headers
    except (urllib.error.URLError, OSError) as exc:  # timeouts, refused, ...
        reason = getattr(exc, "reason", exc)
        return Response(req.name, None, time.monotonic() - start, error=str(reason))
    kept = {k.lower(): v for k, v in headers.items() if k.lower() in KEPT_HEADERS}
    return Response(
        req.name,
        status,
        time.monotonic() - start,
        body=body.decode("utf-8", errors="replace"),
        headers=kept,
    )


def run_probe(
    base_url: str,
    probe: ProbeConfig,
    *,
    fetch: Fetch = http_fetch,
    deadline: float | None = None,
    repeat: int | None = None,
) -> list[Response]:
    """Send every probe request ``repeat`` times, all in parallel.

    Requests that have not finished by ``deadline`` (a ``time.monotonic``
    value) are recorded as errors, so the caller can roll back on time.
    """
    requests = [r for _ in range(repeat or probe.repeat) for r in probe.requests]
    pool = ThreadPoolExecutor(max_workers=len(requests), thread_name_prefix="probe")
    try:
        futures = [pool.submit(fetch, base_url, r, probe.timeout_s) for r in requests]
        timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
        wait(futures, timeout=timeout)
        results = []
        for req, future in zip(requests, futures, strict=True):
            if future.done() and future.exception() is None:
                results.append(future.result())
            else:
                error = (
                    "not finished before the time limit"
                    if not future.done()
                    else (f"probe error: {future.exception()}")
                )
                results.append(Response(req.name, None, probe.timeout_s, error=error))
        return results
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------------
# Load (Locust)
# ---------------------------------------------------------------------------


def locust_available() -> bool:
    return importlib.util.find_spec("locust") is not None


def locust_command(load: LoadConfig, base_url: str, run_time_s: int, csv_prefix: Path) -> list[str]:
    """The headless Locust command for one phase."""
    return [
        sys.executable, "-m", "locust",
        "-f", str(Path(load.locustfile).expanduser()),
        "--headless",
        "-u", str(load.users),
        "-r", str(load.spawn_rate),
        "--host", base_url,
        "--run-time", f"{run_time_s}s",
        "--csv", str(csv_prefix),
        "--only-summary",
    ]  # fmt: skip


def read_locust_csv(path: Path) -> list[LoadStats]:
    """Rows of Locust's ``<prefix>_stats.csv`` (including the "Aggregated" row)."""
    if not path.is_file():
        return []
    stats = []
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            p95 = row.get("95%", "")
            stats.append(
                LoadStats(
                    name=row["Name"],
                    requests=int(row["Request Count"]),
                    failures=int(row["Failure Count"]),
                    avg_ms=round(float(row["Average Response Time"]), 1),
                    p95_ms=float(p95) if p95 not in ("", "N/A") else None,
                )
            )
    return stats


class LocustRun:
    """Locust running in the background for one phase."""

    def __init__(self, load: LoadConfig, base_url: str, run_time_s: int, out_dir: Path) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        self.csv_prefix = out_dir / "locust"
        self.command = locust_command(load, base_url, run_time_s, self.csv_prefix)
        self.run_time_s = run_time_s
        self.log_path = out_dir / "locust.log"
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        log.info("starting Locust for %ss", self.run_time_s)
        log_file = self.log_path.open("w", encoding="utf-8")
        self.process = subprocess.Popen(self.command, stdout=log_file, stderr=subprocess.STDOUT)
        log_file.close()

    def finish(self) -> list[LoadStats]:
        """Wait for Locust to end (stop it if it overruns) and read its statistics."""
        if self.process is not None:
            try:
                self.process.wait(timeout=self.run_time_s + 30)
            except subprocess.TimeoutExpired:
                self.stop()
        return read_locust_csv(Path(f"{self.csv_prefix}_stats.csv"))

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
