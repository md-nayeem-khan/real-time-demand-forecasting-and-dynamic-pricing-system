"""Chaos tooling (issue #21): faults, probes, recovery detection, verdicts, manifests."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from src.chaos import faults, probes, runner
from src.chaos.docker import Docker, DockerError
from src.chaos.report import render_markdown

ROOT = Path(__file__).resolve().parents[2]


class FakeDocker(Docker):
    """Records argv; answers `ps` / `inspect` from a tiny state table."""

    def __init__(self, running=True, restarts=0, heal=True):
        super().__init__()
        self.calls: list[tuple[str, ...]] = []
        self.running, self.restarts, self.heal = running, restarts, heal

    def run(self, *args, check=True, timeout=None):
        self.calls.append(args)
        if args[0] == "ps":
            if any(a.endswith("service=missing") for a in args):
                return ""
            return "dead000 exited\nabc123 running"
        if args[0] == "inspect":
            return f"{'running' if self.running else 'exited'}|{str(self.running).lower()}|{self.restarts}|t"
        if args[0] == "kill":
            self.running = False
            if self.heal:  # restart policy acts immediately
                self.running, self.restarts = True, self.restarts + 1
        if args[0] == "start":
            self.running = True
        return ""


# ------------------------------------------------------------------------------ faults
def test_container_kill_reports_self_healing():
    d = FakeDocker()
    f = faults.ContainerKill("pricing-api", d, self_heal_wait_s=1)
    f.inject()
    info = f.revert()
    assert ("kill", "-s", "KILL", "abc123") in d.calls
    assert info == {"auto_restarted": True, "restarts": 1}


def test_container_kill_runner_restarts_when_policy_does_not():
    d = FakeDocker(heal=False)
    f = faults.ContainerKill("redpanda-1", d, self_heal_wait_s=0)
    f.inject()
    assert f.revert() == {"auto_restarted": False, "restarted_by": "runner"}
    assert ("start", "abc123") in d.calls


def test_missing_container_is_a_clear_error():
    with pytest.raises(DockerError, match="missing"):
        FakeDocker().container("missing")


def test_pause_and_hogs_use_docker():
    d = FakeDocker()
    p = faults.ContainerPause("redis", d)
    p.inject()
    p.revert()
    cpu = faults.CpuHog("pricing-api", workers=3, seconds=5, docker=d)
    cpu.inject()
    cpu.revert()
    mem = faults.MemoryHog("pricing-api", megabytes=64, seconds=5, docker=d)
    mem.inject()
    mem.revert()
    verbs = [c[0] for c in d.calls if c[0] != "ps"]
    assert verbs == ["pause", "unpause", "exec", "exec", "exec", "exec"]
    hog_calls = [c for c in d.calls if c[0] == "exec" and "-d" in c]
    assert all(c[-1] == faults.HOG_MARKER for c in hog_calls)
    assert hog_calls[0][-2:] == ("3", faults.HOG_MARKER)  # workers passed through


def _toxi(log):
    def handler(req: httpx.Request):
        log.append((req.method, req.url.path, json.loads(req.content or b"null")))
        if req.method == "POST" and req.url.path.endswith("/toxics") and len(log) == 1:
            return httpx.Response(409)  # stale toxic from an aborted run
        return httpx.Response(204 if req.method == "DELETE" else 200, json={})

    return faults.Toxiproxy(transport=httpx.MockTransport(handler))


def test_latency_toxic_replaces_a_stale_one_and_reverts():
    log = []
    f = faults.NetworkLatency("redis", 200, 50, _toxi(log))
    f.inject()
    f.revert()
    methods = [(m, p) for m, p, _ in log]
    assert methods == [
        ("POST", "/proxies/redis/toxics"),
        ("DELETE", "/proxies/redis/toxics/chaos_latency_redis"),
        ("POST", "/proxies/redis/toxics"),
        ("DELETE", "/proxies/redis/toxics/chaos_latency_redis"),
    ]
    assert log[0][2]["attributes"] == {"latency": 200, "jitter": 50}


def test_dependency_down_toggles_the_proxy():
    log = []
    f = faults.DependencyDown("postgres", _toxi(log))
    f.inject()
    f.revert()
    assert [b for *_, b in log] == [{"enabled": False}, {"enabled": True}]


@pytest.mark.parametrize(
    "spec,cls",
    [
        ({"kind": "container_kill", "service": "x"}, faults.ContainerKill),
        ({"kind": "dependency_hang", "service": "x"}, faults.ContainerPause),
        ({"kind": "network_latency", "proxy": "redis", "latency_ms": 5}, faults.NetworkLatency),
        ({"kind": "dependency_down", "proxy": "redis"}, faults.DependencyDown),
        ({"kind": "cpu_hog", "service": "x"}, faults.CpuHog),
        ({"kind": "memory_hog", "service": "x"}, faults.MemoryHog),
    ],
)
def test_build_fault(spec, cls):
    f = faults.build_fault(spec, FakeDocker(), faults.Toxiproxy())
    assert isinstance(f, cls) and f.describe()


def test_build_fault_rejects_unknown_kind():
    with pytest.raises(ValueError):
        faults.build_fault({"kind": "meteor"})


# ------------------------------------------------------------------------------ probes
def test_stats_percentiles_errors_and_tiers():
    samples = [
        probes.Sample(i, 200, float(i), i % 2 == 0, "static_base_price") for i in range(1, 101)
    ]
    samples += [
        probes.Sample(200, 503, 1.0),
        probes.Sample(201, 0, 5000.0),
        probes.Sample(202, 429, 1),
    ]
    s = probes.Stats.of(samples)
    assert s.n == 103 and s.errors == 2 and s.rate_limited == 1
    assert s.p50_ms == 50 and s.p99_ms == 99
    assert s.degraded_share == 0.5 and s.tiers == {"static_base_price": 100}
    assert probes.Stats.of([]).to_dict()["p99_ms"] is None


def _api(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


class StaticTokens:
    def get(self, force=False):
        return "t"


def test_pricing_load_records_samples():
    def handler(req):
        return httpx.Response(200, json={"degraded": True, "fallback_tier": "last_known_good"})

    load = probes.PricingLoad("http://api", StaticTokens(), rate=50, client=_api(handler))
    for _ in range(3):
        load.tick()
    assert len(load.window(0)) == 3
    assert load.samples[0].tier == "last_known_good" and load.samples[0].degraded


def test_pricing_load_counts_transport_errors():
    def handler(req):
        raise httpx.ConnectError("refused")

    load = probes.PricingLoad("http://api", StaticTokens(), client=_api(handler))
    load.tick()
    assert load.samples[0].status == 0


def test_pricing_load_thread_runs_at_rate():
    load = probes.PricingLoad(
        "http://api", StaticTokens(), rate=40, client=_api(lambda r: httpx.Response(200, json={}))
    )
    load.start()
    import time

    time.sleep(0.5)
    load.stop()
    assert 5 <= len(load.samples) <= 40


def test_token_source_caches_and_refreshes(monkeypatch):
    calls = []

    def fake_post(url, data, timeout):
        calls.append(data["client_id"])
        return httpx.Response(
            200, json={"access_token": f"tok{len(calls)}", "expires_in": 900},
            request=httpx.Request("POST", url),
        )  # fmt: skip

    monkeypatch.setattr(probes.httpx, "post", fake_post)
    ts = probes.TokenSource("http://api", "oncall-ops")
    assert ts.get() == "tok1" and ts.get() == "tok1"
    assert ts.get(force=True) == "tok2"
    assert ts.secret == "oncall-ops-dev-secret"


def test_ledger_records_only_acknowledged_events():
    statuses = iter([202, 503, 202])

    def handler(req):
        code = next(statuses)
        return httpx.Response(code, json={"event_id": f"e{code}-{id(req)}"})

    ledger = probes.EventLedger("http://ing", client=_api(handler))
    for _ in range(3):
        ledger.tick()
    assert len(ledger.acked) == 2 and ledger.rejected == 1

    loss = probes.verify_ledger(ledger.acked, lambda n: set(list(ledger.acked)[:1]))
    assert loss["acknowledged"] == 2 and loss["lost"] == 1


# ------------------------------------------------------------------------------ recovery / verdict
class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeLoad:
    def __init__(self, bad_until: float, clock: FakeClock):
        self.bad_until, self.clock = bad_until, clock

    def window(self, start, end=None):
        now = self.clock()
        return [probes.Sample(now, 503 if now < self.bad_until else 200, 1.0)]


def test_recovery_time_is_start_of_stable_window():
    clock = FakeClock()
    load = FakeLoad(bad_until=30, clock=clock)
    r = runner.wait_for_recovery(
        lambda: clock() >= 12, load, since=0.0, stable_seconds=10, timeout=600,
        clock=clock, sleep=clock.sleep,
    )  # fmt: skip
    assert r == 30.0  # health was fine at 12 s, but the load kept failing until 30 s


def test_recovery_flapping_restarts_the_window_and_times_out():
    clock = FakeClock()
    load = FakeLoad(bad_until=0, clock=clock)
    r = runner.wait_for_recovery(
        lambda: int(clock()) % 5 != 0, load, since=0.0, stable_seconds=10, timeout=60,
        clock=clock, sleep=clock.sleep,
    )  # fmt: skip
    assert r is None


def test_evaluate_checks():
    during = probes.Stats.of([probes.Sample(0, 200, 10.0)] * 99 + [probes.Sample(0, 503, 1.0)])
    h = runner.Hypothesis(max_error_rate=0.005, max_p99_ms=50, zero_data_loss=True)
    checks = runner.evaluate(h, during, 42.0, {"lost": 0})
    assert checks == {
        "recovered_in_time": True,
        "error_rate_during_fault": False,
        "p99_during_fault": True,
        "zero_data_loss": True,
    }
    assert runner.evaluate(runner.Hypothesis(), during, None, None) == {"recovered_in_time": False}


def test_report_renders_every_result():
    r = runner.Result(
        name="redis-down", fault="redis refuses", started_at="t", baseline=probes.Stats.of([]).to_dict(),
        during=probes.Stats.of([probes.Sample(0, 200, 3.0, True, "static_base_price")]).to_dict(),
        after=probes.Stats.of([]).to_dict(), recovery_seconds=12.0, revert_info={"auto_restarted": True},
        data_loss={"lost": 0, "acknowledged": 50}, checks={"recovered_in_time": True},
    )  # fmt: skip
    md = render_markdown({"generated_at": "now", "results": [r.to_dict()]})
    assert "**1/1 experiments passed.**" in md and "0 of 50 acked" in md and "PASS" in md


# ------------------------------------------------------------------------------ catalogue + manifests
def test_experiment_catalogue_is_valid_and_covers_the_issue():
    defaults, exps = runner.load_experiments()
    kinds = {e.fault["kind"] for e in exps}
    assert {
        "container_kill",
        "network_latency",
        "dependency_down",
        "cpu_hog",
        "memory_hog",
    } <= kinds
    for e in exps:
        assert e.hypothesis.max_recovery_seconds <= 600, e.name  # < 10 min recovery target
        faults.build_fault(e.fault, FakeDocker(), faults.Toxiproxy())
    assert any(e.ledger and e.hypothesis.zero_data_loss for e in exps)
    assert defaults["rate_per_second"] * 60 < 1000  # stays under the per-client rate limit


def test_runner_cli_lists_and_filters(capsys):
    assert runner.main(["--list", "--profiles", "core,pricing,chaos"]) == 0
    out = capsys.readouterr().out
    assert "redis-latency" in out and "kafka-broker-kill" not in out
    with pytest.raises(SystemExit):
        runner.main(["--only", "nope"])


def test_toxiproxy_proxies_match_the_catalogue():
    proxies = {
        p["name"]
        for p in json.loads((ROOT / "deployments/docker/chaos/toxiproxy.json").read_text())
    }
    _, exps = runner.load_experiments()
    assert {e.fault["proxy"] for e in exps if "proxy" in e.fault} <= proxies


def test_litmus_engines_are_well_formed():
    d = ROOT / "deployments/kubernetes/chaos"
    kust = yaml.safe_load((d / "kustomization.yaml").read_text())
    engines = [f for f in kust["resources"] if f != "rbac.yaml"]
    assert len(engines) >= 6
    seen = set()
    for f in engines:
        doc = yaml.safe_load((d / f).read_text())
        assert doc["kind"] == "ChaosEngine"
        assert doc["spec"]["appinfo"]["appns"] == doc["metadata"]["namespace"]
        exp = doc["spec"]["experiments"][0]
        seen.add(exp["name"])
        probe_types = {p["type"] for p in exp["spec"]["probe"]}
        assert {"httpProbe", "promProbe"} <= probe_types, f
        env = {e["name"]: e["value"] for e in exp["spec"]["components"]["env"]}
        assert int(env["TOTAL_CHAOS_DURATION"]) <= 600
    assert {
        "pod-delete",
        "pod-network-latency",
        "pod-network-loss",
        "pod-cpu-hog",
        "pod-memory-hog",
    } <= seen


def test_health_ignores_breakers_open_before_the_fault():
    import httpx

    from src.chaos.runner import Health

    state = {"ready": 200, "open": {"audit_log"}}

    def handler(req):
        if req.url.path == "/ready":
            return httpx.Response(state["ready"])
        assert req.headers["Authorization"] == "Bearer ops"
        names = ["audit_log", "feature_store", "pricing_db"]
        return httpx.Response(
            200,
            json={
                "breakers": [
                    {"name": n, "state": "open" if n in state["open"] else "closed"} for n in names
                ]
            },
        )

    class Tokens:
        forced = 0

        def get(self, force=False):
            Tokens.forced += force
            return "ops"

    h = Health("http://api", Tokens(), transport=httpx.MockTransport(handler))
    assert h.snapshot() == {"audit_log"}
    assert h.ok()  # Kafka was already down: not the experiment's problem
    state["open"] = {"audit_log", "pricing_db"}
    assert not h.ok()  # a breaker the fault opened is still open
    state["open"] = set()
    state["ready"] = 503
    assert not h.ok()
    # a 401 (API restarted with a new signing key) refreshes the token once and retries
    state["ready"], calls = 200, []
    real = handler

    def handler401(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/resilience") and calls.count(req.url.path) == 1:
            return httpx.Response(401)
        return real(req)

    h2 = Health("http://api", Tokens(), transport=httpx.MockTransport(handler401))
    assert h2.ok() and Tokens.forced == 1
