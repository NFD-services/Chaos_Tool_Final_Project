"""The only module that talks to Docker (D27).

We run the ``docker`` command line through ``subprocess`` instead of using the
Docker SDK: no extra dependency, and every command is logged in a form you
can copy into a terminal. All calls go through one ``runner`` function, so
tests replace it with a fake and never need Docker.

Containers are found by the labels Docker Compose puts on them
(``com.docker.compose.service`` / ``com.docker.compose.project``), so the
tool assumes ``docker compose up`` was already run (D25).
"""

from __future__ import annotations

import json
import logging
import shlex
import subprocess
from collections.abc import Callable

log = logging.getLogger(__name__)

#: Helper image with iptables; runs inside the target's network namespace (D26).
HELPER_IMAGE = "nicolaka/netshoot:v0.13"
#: Label / iptables comment that marks everything this tool creates.
TAG = "chaos-tool"

SERVICE_LABEL = "com.docker.compose.service"
PROJECT_LABEL = "com.docker.compose.project"

Runner = Callable[[list[str]], subprocess.CompletedProcess]


class DockerError(RuntimeError):
    """A docker command failed, or the containers are not as expected."""


def run_command(argv: list[str]) -> subprocess.CompletedProcess:
    """Run a command and capture its output (the real runner)."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=180, check=False)
    except FileNotFoundError:
        raise DockerError(
            "the 'docker' command was not found - is Docker Desktop running, "
            "with WSL integration enabled?"
        ) from None
    except subprocess.TimeoutExpired:
        raise DockerError(f"command timed out: {shlex.join(argv)}") from None


class DockerOps:
    """Docker commands used by the experiments. ``commands`` records each one."""

    def __init__(self, runner: Runner = run_command) -> None:
        self.runner = runner
        self.commands: list[str] = []

    # -- running commands ----------------------------------------------------

    def run(self, argv: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
        text = shlex.join(argv)
        log.debug("$ %s", text)
        self.commands.append(text)
        result = self.runner(argv)
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise DockerError(f"command failed ({result.returncode}): {text}\n{detail}")
        return result

    # -- finding containers --------------------------------------------------

    def find_service(self, service: str, project: str | None = None) -> str:
        """Id of the one running container of a compose service."""
        argv = ["docker", "ps", "-q", "--filter", f"label={SERVICE_LABEL}={service}"]
        if project:
            argv += ["--filter", f"label={PROJECT_LABEL}={project}"]
        ids = self.run(argv).stdout.split()
        if not ids:
            raise DockerError(
                f"no running container for service {service!r} - did you run "
                "'docker compose up -d' in the target's folder?"
            )
        if len(ids) > 1:
            raise DockerError(
                f"{len(ids)} running containers for service {service!r} - set 'project' "
                "in the experiment file to pick one compose project"
            )
        return ids[0]

    def project_containers(self, project: str | None = None) -> list[str]:
        """Ids of all running compose containers (of one project, if given)."""
        label = f"{PROJECT_LABEL}={project}" if project else SERVICE_LABEL
        return self.run(["docker", "ps", "-q", "--filter", f"label={label}"]).stdout.split()

    def networks(self, container: str) -> dict[str, str]:
        """``{network name: IP address}`` of a container."""
        out = self.run(
            ["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", container]
        ).stdout
        try:
            data = json.loads(out)
        except json.JSONDecodeError as exc:
            raise DockerError(f"unexpected docker inspect output: {out!r}") from exc
        return {name: cfg.get("IPAddress", "") for name, cfg in (data or {}).items()}

    def shared_ip(self, client: str, server: str) -> str:
        """The server's IP on a network the client also joins (what the client uses)."""
        client_nets = self.networks(client)
        server_nets = self.networks(server)
        shared = sorted(set(client_nets) & set(server_nets))
        if not shared:
            raise DockerError("the client and server containers share no network")
        ip = server_nets[shared[0]]
        if not ip:
            raise DockerError(f"server has no IP address on network {shared[0]!r}")
        return ip

    # -- the helper container ------------------------------------------------

    def in_netns(
        self, container: str, *cmd: str, check: bool = True
    ) -> subprocess.CompletedProcess:
        """Run ``cmd`` in a short-lived helper that shares the container's network."""
        argv = [
            "docker", "run", "--rm",
            "--network", f"container:{container}",
            "--cap-add", "NET_ADMIN",
            "--label", f"{TAG}=1",
            HELPER_IMAGE, *cmd,
        ]  # fmt: skip
        return self.run(argv, check=check)

    def leftover_helpers(self) -> list[str]:
        """Helper containers that are still around (e.g. after a hard kill)."""
        return self.run(["docker", "ps", "-aq", "--filter", f"label={TAG}=1"]).stdout.split()

    def remove_containers(self, ids: list[str]) -> None:
        if ids:
            self.run(["docker", "rm", "-f", *ids])
