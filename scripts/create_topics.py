"""Create / reconcile Kafka topics from config/kafka/topics.yaml.

python -m scripts.create_topics            # apply
python -m scripts.create_topics --dry-run  # show what would change
"""

from __future__ import annotations

import argparse
import json
import sys
import time

from confluent_kafka.admin import AdminClient

from src.common.config import get_settings
from src.streaming.topics import DEFAULT_TOPICS_FILE, load_topic_specs, sync_topics


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--file", default=str(DEFAULT_TOPICS_FILE))
    p.add_argument("--bootstrap", default=get_settings().kafka_bootstrap_servers)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--wait", type=int, default=60, help="seconds to wait for the cluster")
    args = p.parse_args(argv)

    admin = AdminClient({"bootstrap.servers": args.bootstrap})
    deadline = time.time() + args.wait
    while True:  # brokers may still be electing a controller right after `up`
        try:
            admin.list_topics(timeout=5)
            break
        except Exception as exc:  # noqa: BLE001
            if time.time() > deadline:
                print(f"cluster not reachable at {args.bootstrap}: {exc}", file=sys.stderr)
                return 2
            time.sleep(2)

    summary = sync_topics(admin, load_topic_specs(args.file), dry_run=args.dry_run)
    print(json.dumps(summary, indent=2))
    return 1 if summary["needs_manual"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
