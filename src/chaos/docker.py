"""Thin wrapper over the ``docker`` CLI.

The CLI (not the Docker SDK) keeps the chaos tooling dependency-free and works the same on
Linux CI runners and Docker Desktop. Everything goes through :meth:`Docker.run`, so tests swap
in a fake that records commands.
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 -- fixed argv lists, never a shell
from dataclasses import dataclass, field

# Compose names the project after the directory when run from the repo root (`make up-*`) and
# "pricing-system" when run against deployments/docker/docker-compose.yml directly. Unset = match
# the service in any project, preferring a running container.
PROJECT = os.environ.get("CHAOS_COMPOSE_PROJECT") or None


class DockerError(RuntimeError):
    pass


@dataclass
class Docker:
    project: str | None = field(default=PROJECT)
    binary: str = "docker"
    timeout: float = 60.0

    def run(self, *args: str, check: bool = True, timeout: float | None = None) -> str:
        proc = subprocess.run(  # nosec B603 -- argv list, no shell
            [self.binary, *args],
            capture_output=True,
            text=True,
            timeout=timeout or self.timeout,
            check=False,
        )
        if check and proc.returncode != 0:
            raise DockerError(f"docker {' '.join(args)}: {proc.stderr.strip()[:300]}")
        return proc.stdout.strip()

    def container(self, service: str) -> str:
        """Container id for a Compose service (or a fixed ``container_name``), running or not."""
        filters = ["--filter", f"label=com.docker.compose.service={service}"]
        if self.project:
            filters += ["--filter", f"label=com.docker.compose.project={self.project}"]
        out = self.run("ps", "-a", *filters, "--format", "{{.ID}} {{.State}}")
        rows = [line.split() for line in out.splitlines() if line.strip()]
        if not rows:
            raise DockerError(
                f"no container for service {service!r} (project {self.project or 'any'})"
            )
        running = [r[0] for r in rows if len(r) > 1 and r[1] == "running"]
        return running[0] if running else rows[0][0]

    def state(self, service: str) -> dict:
        cid = self.container(service)
        fmt = "{{.State.Status}}|{{.State.Running}}|{{.RestartCount}}|{{.State.StartedAt}}"
        status, running, restarts, started = self.run("inspect", "-f", fmt, cid).split("|")
        return {
            "status": status,
            "running": running == "true",
            "restarts": int(restarts),
            "started_at": started,
        }

    def kill(self, service: str, signal: str = "KILL") -> None:
        self.run("kill", "-s", signal, self.container(service))

    def start(self, service: str) -> None:
        self.run("start", self.container(service))

    def pause(self, service: str) -> None:
        self.run("pause", self.container(service))

    def unpause(self, service: str) -> None:
        self.run("unpause", self.container(service), check=False)

    def exec_detached(self, service: str, *argv: str) -> None:
        self.run("exec", "-d", self.container(service), *argv)

    def exec(self, service: str, *argv: str, check: bool = True) -> str:
        return self.run("exec", self.container(service), *argv, check=check)
