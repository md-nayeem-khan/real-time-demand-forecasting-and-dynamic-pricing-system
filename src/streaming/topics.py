"""Topic specs loaded from config/kafka/topics.yaml + idempotent admin sync."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_TOPICS_FILE = Path(__file__).resolve().parents[2] / "config" / "kafka" / "topics.yaml"

USER_EVENTS = "user-events"
SUPPLY_EVENTS = "supply-events"
EXTERNAL_EVENTS = "external-events"
DEMAND_SIGNALS = "demand-signals"
PRICING_DECISIONS = "pricing-decisions"
SYSTEM_EVENTS = "system-events"


@dataclass(frozen=True)
class TopicSpec:
    name: str
    partitions: int
    replication_factor: int
    config: dict[str, str] = field(default_factory=dict)
    description: str = ""
    dead_letter: bool = False


def dlq_name(topic: str, suffix: str = ".dlq") -> str:
    return f"{topic}{suffix}"


def load_topic_specs(path: Path | str = DEFAULT_TOPICS_FILE) -> list[TopicSpec]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    d = raw["defaults"]
    specs: list[TopicSpec] = []
    for t in raw["topics"]:
        cfg = {**d.get("config", {}), **t.get("config", {})}
        specs.append(
            TopicSpec(
                name=t["name"],
                partitions=int(t.get("partitions", d["partitions"])),
                replication_factor=int(t.get("replication_factor", d["replication_factor"])),
                config={k: str(v) for k, v in cfg.items()},
                description=t.get("description", ""),
            )
        )
    dl = raw.get("dead_letter")
    if dl:
        for s in list(specs):
            specs.append(
                TopicSpec(
                    name=dlq_name(s.name, dl.get("suffix", ".dlq")),
                    partitions=s.partitions,
                    replication_factor=s.replication_factor,
                    config={**s.config, **{k: str(v) for k, v in dl.get("config", {}).items()}},
                    description=f"dead letters for {s.name}",
                    dead_letter=True,
                )
            )
    return specs


def sync_topics(
    admin, specs: list[TopicSpec], dry_run: bool = False, timeout: float = 60.0
) -> dict:
    """Create missing topics; alter configs that drifted. Returns a summary.

    Partition counts and replication factors are *reported* when they differ but
    never changed automatically: shrinking is impossible and growing breaks key
    ordering, so that is a deliberate human decision.
    """
    from confluent_kafka.admin import ConfigResource, NewTopic

    existing = admin.list_topics(timeout=timeout).topics
    to_create = [s for s in specs if s.name not in existing]
    summary: dict = {"created": [], "reconfigured": [], "unchanged": [], "needs_manual": []}

    if to_create and not dry_run:
        futures = admin.create_topics(
            [
                NewTopic(s.name, s.partitions, s.replication_factor, config=s.config)
                for s in to_create
            ]
        )
        for name, fut in futures.items():
            fut.result(timeout)
            summary["created"].append(name)
    elif to_create:
        summary["created"] = [s.name for s in to_create]

    for s in specs:
        if s.name not in existing:
            continue
        meta = existing[s.name]
        if len(meta.partitions) != s.partitions:
            summary["needs_manual"].append(
                f"{s.name}: partitions {len(meta.partitions)} != desired {s.partitions}"
            )
        res = ConfigResource(ConfigResource.Type.TOPIC, s.name)
        current = admin.describe_configs([res])[res].result(timeout)
        drift = {k: v for k, v in s.config.items() if k in current and current[k].value != v}
        if not drift:
            summary["unchanged"].append(s.name)
            continue
        if not dry_run:
            # incremental_alter_configs touches only the keys we manage.
            from confluent_kafka.admin import AlterConfigOpType, ConfigEntry

            new = ConfigResource(
                ConfigResource.Type.TOPIC,
                s.name,
                incremental_configs=[
                    ConfigEntry(k, v, incremental_operation=AlterConfigOpType.SET)
                    for k, v in drift.items()
                ],
            )
            admin.incremental_alter_configs([new])[new].result(timeout)
        summary["reconfigured"].append(f"{s.name}: {sorted(drift)}")
    return summary
