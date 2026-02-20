from prometheus_client import generate_latest

from src.common import metrics
from src.streaming.lag_exporter import NO_OFFSET, collect, compute_lag, publish

WM = {("t", 0): (0, 100), ("t", 1): (50, 200), ("u", 0): (0, 10)}


def wm(topic, partition):
    return WM[(topic, partition)]


def test_lag_sums_partitions_per_group_and_topic():
    committed = {"g": [("t", 0, 90), ("t", 1, 150), ("u", 0, 10)]}
    assert compute_lag(committed, wm) == {("g", "t"): 10 + 50, ("g", "u"): 0}


def test_uncommitted_partitions_are_not_lag():
    """A new group (or one that never read a partition) must not look 100% behind."""
    assert compute_lag({"g": [("t", 0, NO_OFFSET)]}, wm) == {}


def test_offset_below_log_start_counts_from_log_start():
    """Retention deleted what the group never read: lag is what is *still* unread, not the gap."""
    assert compute_lag({"g": [("t", 1, 10)]}, wm) == {("g", "t"): 150}


def test_internal_topics_and_negative_lag_ignored():
    committed = {"g": [("__consumer_offsets", 0, 5), ("t", 0, 120)]}  # 120 > high watermark
    assert compute_lag(committed, wm) == {("g", "t"): 0}


def test_publish_sets_gauges_and_drops_vanished_series():
    seen = publish({("pub-g", "t"): 7, ("pub-old", "t"): 3}, set())
    text = generate_latest(metrics.REGISTRY).decode()
    assert 'kafka_consumer_group_lag{group="pub-g",topic="t"} 7.0' in text
    seen = publish({("pub-g", "t"): 9}, seen)
    text = generate_latest(metrics.REGISTRY).decode()
    assert (
        'group="pub-old"' not in text
        and 'kafka_consumer_group_lag{group="pub-g",topic="t"} 9.0' in text
    )
    assert "kafka_lag_exporter_last_run_timestamp_seconds" in text
    publish({}, seen)


class _Done:
    def __init__(self, value):
        self._v = value

    def result(self, timeout=None):
        return self._v


class _FakeAdmin:
    """Mimics the AdminClient surface `collect` uses (futures resolved immediately)."""

    def __init__(self, offsets: dict[str, list[tuple[str, int, int]]]):
        self.offsets = offsets

    def list_consumer_groups(self):
        from types import SimpleNamespace

        groups = [SimpleNamespace(group_id=g) for g in self.offsets]
        return _Done(SimpleNamespace(valid=groups))

    def list_consumer_group_offsets(self, requests):
        from types import SimpleNamespace

        from confluent_kafka import TopicPartition

        out = {}
        for req in requests:
            tps = [TopicPartition(t, p, o) for t, p, o in self.offsets[req.group_id]]
            out[req.group_id] = _Done(SimpleNamespace(topic_partitions=tps))
        return out


class _FakeConsumer:
    def get_watermark_offsets(self, tp, timeout=None, cached=False):
        return WM[(tp.topic, tp.partition)]


def test_collect_wires_admin_offsets_to_watermarks():
    admin = _FakeAdmin({"g1": [("t", 0, 90), ("t", 1, NO_OFFSET)], "g2": [("u", 0, 4)]})
    assert collect(admin, _FakeConsumer()) == {("g1", "t"): 10, ("g2", "u"): 6}
