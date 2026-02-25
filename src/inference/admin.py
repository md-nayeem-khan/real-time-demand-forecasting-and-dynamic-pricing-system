"""Operator CLI for model rollouts (uses the same store as the servers: ROLLOUT_STORE).

python -m src.inference.admin status
python -m src.inference.admin set-champion v1
python -m src.inference.admin start-canary v2 --reason "weekly retrain"
python -m src.inference.admin promote | rollback --reason "..." | rollback-champion --reason "..."
python -m src.inference.admin ab-start --test m-ab-1 --arm control=v1:50 --arm treatment=v2:50
python -m src.inference.admin ab-stop
"""

from __future__ import annotations

import argparse
import getpass
import json
from dataclasses import asdict

from src.common.config import get_settings
from src.inference.rollout import ABArm, ModelABTest
from src.inference.server import build_rollout


def _arm(spec: str) -> ABArm:
    name, _, rest = spec.partition("=")
    version, _, pct = rest.partition(":")
    return ABArm(name, version, float(pct))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    for name in ("set-champion", "start-canary"):
        p = sub.add_parser(name)
        p.add_argument("version")
        p.add_argument("--reason", default="operator action")
    for name in ("promote", "rollback", "rollback-champion", "ab-stop"):
        p = sub.add_parser(name)
        p.add_argument("--reason", default="operator action")
    p = sub.add_parser("ab-start")
    p.add_argument("--test", required=True)
    p.add_argument("--arm", action="append", required=True, help="name=version:percent")
    p.add_argument("--reason", default="model A/B test")
    a = ap.parse_args(argv)

    ctl = build_rollout(get_settings())
    actor = f"cli:{getpass.getuser()}"
    if a.cmd == "set-champion":
        ctl.set_champion(a.version, a.reason, actor)
    elif a.cmd == "start-canary":
        ctl.start_canary(a.version, a.reason, actor)
    elif a.cmd == "promote":
        ctl.promote(a.reason, actor)
    elif a.cmd == "rollback":
        ctl.rollback(a.reason, actor)
    elif a.cmd == "rollback-champion":
        ctl.rollback_champion(a.reason, actor)
    elif a.cmd == "ab-start":
        ctl.set_ab_test(ModelABTest(a.test, [_arm(s) for s in a.arm]), a.reason, actor)
    elif a.cmd == "ab-stop":
        ctl.set_ab_test(None, a.reason, actor)
    st = asdict(ctl.state)
    st["history"] = st["history"][-5:]
    print(json.dumps(st, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
