"""Faults: each one is injected, held, then reverted, and reverting is always safe to repeat.

| kind               | local (Compose)                                  | Kubernetes (Litmus)           |
|--------------------|--------------------------------------------------|-------------------------------|
| container_kill     | ``docker kill -s KILL``; the restart policy (or  | pod-delete                    |
|                    | the runner, standing in for the scheduler)       |                               |
|                    | brings it back                                   |                               |
| network_latency    | Toxiproxy ``latency`` toxic on a dependency      | pod-network-latency           |
| dependency_down    | Toxiproxy proxy disabled (connection refused)    | pod-network-loss (100 %)      |
| dependency_hang    | ``docker pause`` (accepts nothing, answers       | pod-network-loss / container  |
|                    | nothing: the worst failure mode for timeouts)    | pause                         |
| cpu_hog            | busy-loop processes inside the container         | pod-cpu-hog                   |
| memory_hog         | allocate and touch N MB inside the container     | pod-memory-hog                |
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from src.chaos.docker import Docker

HOG_MARKER = "chaos-hog"
# Kills every process whose command line carries the marker (python:slim has no pkill).
_KILL_HOGS = (
    "import os,signal\n"
    "for p in os.listdir('/proc'):\n"
    "    if p.isdigit() and int(p) != os.getpid():\n"
    "        try:\n"
    f"            if b'{HOG_MARKER}' in open(f'/proc/{{p}}/cmdline','rb').read():\n"
    "                os.kill(int(p), signal.SIGKILL)\n"
    "        except OSError:\n"
    "            pass\n"
)


class Fault(Protocol):
    kind: str

    def inject(self) -> None: ...
    def revert(self) -> dict: ...
    def describe(self) -> str: ...


# ------------------------------------------------------------------------------ toxiproxy
@dataclass
class Toxiproxy:
    url: str = "http://127.0.0.1:8474"
    timeout: float = 5.0
    transport: httpx.BaseTransport | None = None  # tests inject httpx.MockTransport

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self.url, timeout=self.timeout, transport=self.transport)

    def proxies(self) -> dict:
        with self._client() as c:
            r = c.get("/proxies")
            r.raise_for_status()
            return r.json()

    def add_toxic(self, proxy: str, name: str, type_: str, attributes: dict, stream="downstream"):
        body = {"name": name, "type": type_, "stream": stream, "toxicity": 1.0}
        body["attributes"] = attributes
        with self._client() as c:
            r = c.post(f"/proxies/{proxy}/toxics", json=body)
            if r.status_code == 409:  # left over from an aborted drill: replace it
                c.delete(f"/proxies/{proxy}/toxics/{name}")
                r = c.post(f"/proxies/{proxy}/toxics", json=body)
            r.raise_for_status()

    def remove_toxic(self, proxy: str, name: str) -> None:
        with self._client() as c:
            r = c.delete(f"/proxies/{proxy}/toxics/{name}")
            if r.status_code not in (204, 404):
                r.raise_for_status()

    def set_enabled(self, proxy: str, enabled: bool) -> None:
        with self._client() as c:
            r = c.post(f"/proxies/{proxy}", json={"enabled": enabled})
            r.raise_for_status()


# ------------------------------------------------------------------------------ faults
@dataclass
class ContainerKill:
    service: str
    docker: Docker = field(default_factory=Docker)
    self_heal_wait_s: float = 20.0
    kind: str = "container_kill"
    _restarts_before: int = 0

    def describe(self) -> str:
        return f"SIGKILL the {self.service} container"

    def inject(self) -> None:
        self._restarts_before = self.docker.state(self.service)["restarts"]
        self.docker.kill(self.service)

    def revert(self) -> dict:
        """Wait for the restart policy; if it does not act (``restart: "no"`` services, or Docker
        treating the kill as a manual stop), start the container ourselves, standing in for the
        Kubernetes scheduler. The report says which one happened."""
        deadline = time.monotonic() + self.self_heal_wait_s
        while time.monotonic() < deadline:
            st = self.docker.state(self.service)
            if st["running"]:
                return {"auto_restarted": True, "restarts": st["restarts"]}
            time.sleep(1.0)
        self.docker.start(self.service)
        return {"auto_restarted": False, "restarted_by": "runner"}


@dataclass
class ContainerPause:
    service: str
    docker: Docker = field(default_factory=Docker)
    kind: str = "dependency_hang"

    def describe(self) -> str:
        return f"freeze {self.service} (docker pause: connections hang, nothing answers)"

    def inject(self) -> None:
        self.docker.pause(self.service)

    def revert(self) -> dict:
        self.docker.unpause(self.service)
        return {}


@dataclass
class NetworkLatency:
    proxy: str
    latency_ms: int
    jitter_ms: int = 0
    toxiproxy: Toxiproxy = field(default_factory=Toxiproxy)
    kind: str = "network_latency"

    @property
    def toxic_name(self) -> str:
        return f"chaos_latency_{self.proxy}"

    def describe(self) -> str:
        return f"+{self.latency_ms}ms (±{self.jitter_ms}) on every {self.proxy} response"

    def inject(self) -> None:
        self.toxiproxy.add_toxic(
            self.proxy,
            self.toxic_name,
            "latency",
            {"latency": self.latency_ms, "jitter": self.jitter_ms},
        )

    def revert(self) -> dict:
        self.toxiproxy.remove_toxic(self.proxy, self.toxic_name)
        return {}


@dataclass
class DependencyDown:
    proxy: str
    toxiproxy: Toxiproxy = field(default_factory=Toxiproxy)
    kind: str = "dependency_down"

    def describe(self) -> str:
        return f"{self.proxy} refuses connections (proxy disabled)"

    def inject(self) -> None:
        self.toxiproxy.set_enabled(self.proxy, False)

    def revert(self) -> dict:
        self.toxiproxy.set_enabled(self.proxy, True)
        return {}


@dataclass
class CpuHog:
    service: str
    workers: int = 2
    seconds: int = 120
    docker: Docker = field(default_factory=Docker)
    kind: str = "cpu_hog"

    def describe(self) -> str:
        return f"{self.workers} busy-loop processes inside {self.service} for <= {self.seconds}s"

    def inject(self) -> None:
        code = (
            "import multiprocessing as m, time, sys\n"
            "def spin(s):\n"
            "    end = time.time() + s\n"
            "    while time.time() < end: pass\n"
            "ps = [m.Process(target=spin, args=(float(sys.argv[1]),)) for _ in range(int(sys.argv[2]))]\n"
            "[p.start() for p in ps]; [p.join() for p in ps]\n"
        )
        self.docker.exec_detached(
            self.service, "python", "-c", code, str(self.seconds), str(self.workers), HOG_MARKER
        )

    def revert(self) -> dict:
        self.docker.exec(self.service, "python", "-c", _KILL_HOGS, check=False)
        return {}


@dataclass
class MemoryHog:
    service: str
    megabytes: int = 200
    seconds: int = 120
    docker: Docker = field(default_factory=Docker)
    kind: str = "memory_hog"

    def describe(self) -> str:
        return (
            f"allocate and touch {self.megabytes} MB inside {self.service} for <= {self.seconds}s"
        )

    def inject(self) -> None:
        # b"x" * n writes every page, so the memory is really committed (a bytearray(n) would
        # be lazily zero-mapped and never pressure the cgroup).
        code = "import sys, time\nb = b'x' * (int(sys.argv[1]) * 1048576)\ntime.sleep(float(sys.argv[2]))\n"
        self.docker.exec_detached(
            self.service, "python", "-c", code, str(self.megabytes), str(self.seconds), HOG_MARKER
        )

    def revert(self) -> dict:
        self.docker.exec(self.service, "python", "-c", _KILL_HOGS, check=False)
        return {}


def build_fault(spec: dict, docker: Docker | None = None, toxiproxy: Toxiproxy | None = None):
    """Fault from an experiments.yaml ``fault:`` block."""
    docker = docker or Docker()
    toxiproxy = toxiproxy or Toxiproxy()
    kind = spec["kind"]
    if kind == "container_kill":
        return ContainerKill(spec["service"], docker)
    if kind == "dependency_hang":
        return ContainerPause(spec["service"], docker)
    if kind == "network_latency":
        return NetworkLatency(
            spec["proxy"], int(spec["latency_ms"]), int(spec.get("jitter_ms", 0)), toxiproxy
        )
    if kind == "dependency_down":
        return DependencyDown(spec["proxy"], toxiproxy)
    if kind == "cpu_hog":
        return CpuHog(
            spec["service"], int(spec.get("workers", 2)), int(spec.get("seconds", 120)), docker
        )
    if kind == "memory_hog":
        return MemoryHog(
            spec["service"], int(spec.get("megabytes", 200)), int(spec.get("seconds", 120)), docker
        )
    raise ValueError(f"unknown fault kind {kind!r}")
