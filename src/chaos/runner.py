"""Chaos drill runner (issue #21).

    make chaos-up                                    # core + pricing via Toxiproxy (+ streaming, apps)
    python -m src.chaos.runner                       # every experiment in config/chaos/experiments.yaml
    python -m src.chaos.runner --only redis-latency,postgres-down --report-dir reports/chaos

Each experiment follows the same script:

    baseline (steady state)  ->  inject fault  ->  hold  ->  revert  ->  wait for recovery

and is judged against its hypothesis: error rate and P99 while the fault is active, recovery time
after it is reverted (target < 10 min) and, for experiments with a ledger, zero acknowledged
events lost. "Recovered" means: ``/ready`` answers 200, every circuit breaker is closed again and
the synthetic load has seen no error for ``stable_seconds`` in a row. The recovery time is
measured from the revert to the start of that stable window.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
import yaml

from src.chaos import probes
from src.chaos.docker import Docker
from src.chaos.faults import Toxiproxy, build_fault
from src.chaos.report import render_markdown

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config/chaos/experiments.yaml"


@dataclass
class Hypothesis:
    max_error_rate: float | None = None  # while the fault is active; None = not asserted
    max_p99_ms: float | None = None
    max_recovery_seconds: float = 600.0
    zero_data_loss: bool = False

    @classmethod
    def from_dict(cls, d: dict | None) -> Hypothesis:
        return cls(**(d or {}))


@dataclass
class Experiment:
    name: str
    description: str
    fault: dict
    hypothesis: Hypothesis
    requires: list[str] = field(default_factory=list)
    hold_seconds: float = 60.0
    ledger: bool = False

    @classmethod
    def from_dict(cls, d: dict) -> Experiment:
        return cls(
            name=d["name"],
            description=d.get("description", ""),
            fault=d["fault"],
            hypothesis=Hypothesis.from_dict(d.get("hypothesis")),
            requires=list(d.get("requires", [])),
            hold_seconds=float(d.get("hold_seconds", 60)),
            ledger=bool(d.get("ledger", False)),
        )


def load_experiments(path: Path = DEFAULT_CONFIG) -> tuple[dict, list[Experiment]]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return doc.get("defaults", {}), [Experiment.from_dict(e) for e in doc["experiments"]]


@dataclass
class Result:
    name: str
    fault: str
    started_at: str
    baseline: dict
    during: dict
    after: dict
    recovery_seconds: float | None
    revert_info: dict
    data_loss: dict | None
    checks: dict[str, bool]
    error: str | None = None

    @property
    def passed(self) -> bool:
        return self.error is None and all(self.checks.values())

    def to_dict(self) -> dict:
        d = dict(vars(self))
        d["passed"] = self.passed
        return d


def evaluate(h: Hypothesis, during: probes.Stats, recovery: float | None, loss: dict | None):
    checks = {"recovered_in_time": recovery is not None and recovery <= h.max_recovery_seconds}
    if h.max_error_rate is not None:
        checks["error_rate_during_fault"] = during.error_rate <= h.max_error_rate
    if h.max_p99_ms is not None:
        checks["p99_during_fault"] = during.n > 0 and during.p99_ms <= h.max_p99_ms
    if h.zero_data_loss:
        checks["zero_data_loss"] = loss is not None and loss["lost"] == 0
    return checks


class Health:
    """Recovery condition: /ready 200 and every circuit breaker that was closed in the steady
    state closed again. Breakers already open before the fault (a dependency that is simply not
    running, e.g. Kafka in a stack started without the streaming profile) are recorded with
    ``snapshot()`` and ignored, otherwise no experiment could ever "recover"."""

    def __init__(self, api: str, ops_tokens: probes.TokenSource, extra_ready: list[str] = (),
                 transport: httpx.BaseTransport | None = None):  # fmt: skip
        self.api, self.ops_tokens = api.rstrip("/"), ops_tokens
        self.extra_ready = list(extra_ready)
        self.transport = transport
        self.preexisting_open: set[str] = set()

    def open_breakers(self, c: httpx.Client) -> set[str] | None:
        url = f"{self.api}/api/v1/admin/resilience"
        r = c.get(url, headers={"Authorization": f"Bearer {self.ops_tokens.get()}"})
        if r.status_code == 401:  # restarted API with a new signing key: the cached token is dead
            r = c.get(url, headers={"Authorization": f"Bearer {self.ops_tokens.get(force=True)}"})
        if r.status_code != 200:
            return None
        return {b["name"] for b in r.json()["breakers"] if b["state"] != "closed"}

    def snapshot(self) -> set[str]:
        """Remember which breakers are open before any fault is injected."""
        try:
            with httpx.Client(timeout=3.0, transport=self.transport) as c:
                self.preexisting_open = self.open_breakers(c) or set()
        except Exception:  # noqa: BLE001
            self.preexisting_open = set()
        return self.preexisting_open

    def ok(self) -> bool:
        try:
            with httpx.Client(timeout=3.0, transport=self.transport) as c:
                if c.get(f"{self.api}/ready").status_code != 200:
                    return False
                for url in self.extra_ready:
                    if c.get(url).status_code != 200:
                        return False
                open_now = self.open_breakers(c)
                return open_now is not None and open_now <= self.preexisting_open
        except Exception:  # noqa: BLE001
            return False


def wait_for_recovery(
    healthy: Callable[[], bool],
    load: probes.PricingLoad,
    since: float,
    stable_seconds: float,
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> float | None:
    """Seconds from ``since`` to the start of the first window of ``stable_seconds`` in which
    health held and the load saw no error. None if that never happened within ``timeout``."""
    stable_from: float | None = None
    while clock() - since <= timeout + stable_seconds:
        now = clock()
        recent = load.window(now - 2.0, now)
        good = healthy() and not any(s.status == 0 or s.status >= 500 for s in recent)
        if good:
            stable_from = stable_from if stable_from is not None else now
            if now - stable_from >= stable_seconds:
                elapsed = stable_from - since
                return round(elapsed, 1) if elapsed <= timeout else None
        else:
            stable_from = None
        sleep(1.0)
    return None


class Runner:
    def __init__(
        self,
        api: str,
        ingestion: str,
        bootstrap: str,
        defaults: dict,
        docker: Docker | None = None,
        toxiproxy: Toxiproxy | None = None,
        log: Callable[[str], None] = print,
    ):
        self.api, self.ingestion, self.bootstrap = api, ingestion, bootstrap
        self.defaults = defaults
        self.docker = docker or Docker()
        self.toxiproxy = toxiproxy or Toxiproxy()
        self.log = log
        self.tokens = probes.TokenSource(api, defaults.get("client_id", "rider-app-backend"))
        self.ops_tokens = probes.TokenSource(api, defaults.get("ops_client_id", "oncall-ops"))

    def run(self, exp: Experiment) -> Result:
        d = self.defaults
        started = datetime.now(UTC).isoformat(timespec="seconds")
        fault = build_fault(exp.fault, self.docker, self.toxiproxy)
        load = probes.PricingLoad(self.api, self.tokens, rate=float(d.get("rate_per_second", 10)))
        ledger = (
            probes.EventLedger(self.ingestion, rate=float(d.get("ledger_rate", 20)))
            if exp.ledger
            else None
        )
        extra = [f"{self.ingestion.rstrip('/')}/ready"] if exp.ledger else []
        health = Health(self.api, self.ops_tokens, extra)
        baseline_s = float(d.get("baseline_seconds", 20))
        revert_info: dict = {}
        error = None
        t_inject = t_revert = None
        self.log(f"[{exp.name}] {fault.describe()}")
        preexisting = sorted(health.snapshot())
        if preexisting:
            self.log(
                f"[{exp.name}] breakers already open before the fault (ignored): {preexisting}"
            )
        load.start()
        if ledger:
            ledger.start()
        try:
            t0 = time.monotonic()
            time.sleep(baseline_s)
            t_inject = time.monotonic()
            fault.inject()
            self.log(f"[{exp.name}] injected; holding {exp.hold_seconds:.0f}s")
            time.sleep(exp.hold_seconds)
        except Exception as exc:  # noqa: BLE001 -- always revert, report the failure
            error = f"inject failed: {exc}"
        finally:
            t_revert = time.monotonic()
            try:
                revert_info = fault.revert() or {}
            except Exception as exc:  # noqa: BLE001
                error = error or f"revert failed: {exc}"
            self.log(f"[{exp.name}] reverted; waiting for recovery")
        recovery = wait_for_recovery(
            health.ok,
            load,
            since=t_revert,
            stable_seconds=float(d.get("stable_seconds", 10)),
            timeout=exp.hypothesis.max_recovery_seconds,
        )
        t_end = time.monotonic()
        load.stop()
        loss = None
        if ledger:
            ledger.stop()
            time.sleep(2.0)  # let in-flight produces settle before reading the topic
            loss = probes.verify_ledger(
                ledger.acked,
                lambda n: probes.kafka_event_ids(self.bootstrap, "user-events", n),
            )
            loss.update(rejected=ledger.rejected, transport_errors=ledger.errors)
        during = probes.Stats.of(load.window(t_inject or t_revert, t_revert))
        result = Result(
            name=exp.name,
            fault=fault.describe(),
            started_at=started,
            baseline=probes.Stats.of(load.window(t0, t_inject or t_revert)).to_dict(),
            during=during.to_dict(),
            after=probes.Stats.of(load.window(t_revert, t_end)).to_dict(),
            recovery_seconds=recovery,
            revert_info={
                **revert_info,
                **({"preexisting_open_breakers": preexisting} if preexisting else {}),
            },
            data_loss=loss,
            checks=evaluate(exp.hypothesis, during, recovery, loss),
            error=error,
        )
        self.log(f"[{exp.name}] {'PASS' if result.passed else 'FAIL'} recovery={recovery}s")
        cooldown = float(d.get("cooldown_seconds", 10))
        time.sleep(cooldown)
        return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--only", help="comma-separated experiment names")
    ap.add_argument("--profiles", help="only experiments whose `requires` are all in this list")
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--ingestion", default="http://127.0.0.1:8001")
    ap.add_argument("--bootstrap", default="localhost:19092,localhost:29092,localhost:39092")
    ap.add_argument("--toxiproxy", default="http://127.0.0.1:8474")
    ap.add_argument("--report-dir", type=Path, default=Path("reports/chaos"))
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args(argv)

    defaults, experiments = load_experiments(args.config)
    if args.only:
        wanted = {n.strip() for n in args.only.split(",")}
        unknown = wanted - {e.name for e in experiments}
        if unknown:
            ap.error(f"unknown experiments: {sorted(unknown)}")
        experiments = [e for e in experiments if e.name in wanted]
    if args.profiles:
        have = {p.strip() for p in args.profiles.split(",")}
        experiments = [e for e in experiments if set(e.requires) <= have]
    if args.list:
        for e in experiments:
            print(f"{e.name:28s} requires={','.join(e.requires):24s} {e.description}")
        return 0

    runner = Runner(
        args.api, args.ingestion, args.bootstrap, defaults, toxiproxy=Toxiproxy(args.toxiproxy)
    )
    results = [runner.run(e) for e in experiments]
    args.report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    payload = {"generated_at": stamp, "results": [r.to_dict() for r in results]}
    (args.report_dir / f"drill-{stamp}.json").write_text(json.dumps(payload, indent=2), "utf-8")
    md = render_markdown(payload)
    (args.report_dir / f"drill-{stamp}.md").write_text(md, "utf-8")
    print(md)
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
