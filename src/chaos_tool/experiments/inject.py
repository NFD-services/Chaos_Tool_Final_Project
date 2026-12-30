"""Fault injection: block traffic from a client container to a server IP.

How (D26): a short-lived helper container joins the *client's* network
namespace and adds an iptables rule there::

    iptables -I OUTPUT -d <server ip> -m comment --comment chaos-tool -j DROP

Only client -> server is cut (e.g. vote -> redis); every other service can
still reach the server, and the client image is not changed.

Guaranteed rollback (D30) - the rule lives in the client's namespace, so
removing the helper container does NOT remove it. Layers of safety:

1. every rule carries the comment ``chaos-tool``, so we only touch our rules;
2. ``network_block`` removes the rule in ``finally`` (success, error, Ctrl-C);
3. the runner enforces a time limit on the fault phase;
4. after removal we list the rules again and remove any tagged leftover;
5. ``cleanup`` (``chaos-tool cleanup``) removes tagged rules from every
   compose container after a hard kill. Last resort: restart the container.
"""

from __future__ import annotations

import logging
import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from chaos_tool.experiments.docker_ops import TAG, DockerError, DockerOps

log = logging.getLogger(__name__)


def tagged_rules(ops: DockerOps, container: str) -> list[str]:
    """Our (``chaos-tool``) rules in the container's OUTPUT chain, as ``-A ...`` lines."""
    out = ops.in_netns(container, "iptables", "-S", "OUTPUT").stdout
    return [line for line in out.splitlines() if line.startswith("-A ") and TAG in line]


def remove_tagged(ops: DockerOps, container: str) -> int:
    """Delete every tagged rule in the container. Returns how many were removed."""
    rules = tagged_rules(ops, container)
    for line in rules:
        args = shlex.split(line)
        args[0] = "-D"  # "-A OUTPUT ..." -> "-D OUTPUT ..."
        ops.in_netns(container, "iptables", *args)
    return len(rules)


@dataclass
class NetworkBlock:
    """One iptables rule: drop (or reject) packets from ``client`` to ``server_ip``."""

    ops: DockerOps
    client: str
    server_ip: str
    mode: str = "drop"
    applied: bool = False
    clean: bool = False

    def rule(self) -> list[str]:
        target = "DROP" if self.mode == "drop" else "REJECT"
        return ["OUTPUT", "-d", self.server_ip, "-m", "comment", "--comment", TAG, "-j", target]

    def apply(self) -> None:
        log.info("blocking %s -> %s (%s)", self.client[:12], self.server_ip, self.mode)
        self.ops.in_netns(self.client, "iptables", "-I", *self.rule())
        self.applied = True

    def remove(self) -> bool:
        """Remove the rule and verify nothing tagged is left. Returns True if clean."""
        self.ops.in_netns(self.client, "iptables", "-D", *self.rule(), check=False)
        try:
            left = tagged_rules(self.ops, self.client)
            if left:
                log.warning("tagged rules still present, removing: %s", left)
                remove_tagged(self.ops, self.client)
                left = tagged_rules(self.ops, self.client)
        except DockerError as exc:
            log.error("could not verify the rollback: %s", exc)
            left = ["<unknown>"]
        self.clean = not left
        if self.clean:
            log.info("block removed, no chaos-tool rules left")
        else:
            log.error(
                "ROLLBACK INCOMPLETE: chaos-tool rules may remain in %s - run "
                "'chaos-tool cleanup' (or restart that container)",
                self.client[:12],
            )
        return self.clean


@contextmanager
def network_block(
    ops: DockerOps, client: str, server_ip: str, mode: str = "drop"
) -> Iterator[NetworkBlock]:
    """Apply the block for the duration of the ``with`` body; always remove it."""
    block = NetworkBlock(ops, client, server_ip, mode)
    try:
        block.apply()
        yield block
    finally:
        block.remove()


@dataclass
class CleanupReport:
    rules_removed: int = 0
    helpers_removed: int = 0
    containers_checked: int = 0


def cleanup(ops: DockerOps, project: str | None = None) -> CleanupReport:
    """Remove leftover chaos-tool rules and helper containers (after a hard kill)."""
    report = CleanupReport()
    helpers = ops.leftover_helpers()
    ops.remove_containers(helpers)
    report.helpers_removed = len(helpers)
    for container in ops.project_containers(project):
        report.containers_checked += 1
        report.rules_removed += remove_tagged(ops, container)
    return report
