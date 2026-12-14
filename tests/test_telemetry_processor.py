"""Tests for the Kinesis telemetry Lambda."""

from __future__ import annotations

import base64
import importlib.util
import json
import pathlib

import pytest

HANDLER = pathlib.Path(__file__).parent.parent / "cloud/lambda/telemetry_processor/handler.py"


class FakeTable:
    def __init__(self):
        self.items = []

    def put_item(self, Item):
        self.items.append(Item)


class FakeCloudWatch:
    def __init__(self):
        self.calls = []

    def put_metric_data(self, **kwargs):
        self.calls.append(kwargs)


class FakeSns:
    def __init__(self):
        self.published = []

    def publish(self, **kwargs):
        self.published.append(kwargs)


@pytest.fixture
def mod(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    spec = importlib.util.spec_from_file_location("telemetry_processor_handler", HANDLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._table = FakeTable()
    module._cloudwatch = FakeCloudWatch()
    module._sns = FakeSns()
    module.ALERT_TOPIC_ARN = "arn:aws:sns:us-east-1:111111111111:alerts"
    return module


def _event(*payloads):
    records = []
    for p in payloads:
        raw = p if isinstance(p, bytes) else json.dumps(p).encode()
        records.append({"kinesis": {"data": base64.b64encode(raw).decode()}})
    return {"Records": records}


GOOD = {"device_id": "r1", "ts": 1_700_000_000_000, "battery": {"percent": 80.5},
        "velocity": {"linear": 0.4}, "health": {"ok": True}}


def test_stores_latest_and_history_and_metrics(mod):
    out = mod.handler(_event(GOOD), None)
    assert out == {"processed": 1, "alerted": 0}
    assert sorted(i["sk"] for i in mod._table.items) == ["LATEST", "TS#1700000000000"]
    assert len(mod._cloudwatch.calls[0]["MetricData"]) == 2


def test_low_battery_sends_one_alert(mod):
    low = dict(GOOD, battery={"percent": 12})
    out = mod.handler(_event(low), None)
    assert out["alerted"] == 1
    assert "battery low" in mod._sns.published[0]["Message"]


def test_critical_battery_is_not_reported_as_merely_low(mod):
    crit = dict(GOOD, battery={"percent": 3})
    mod.handler(_event(crit), None)
    assert "battery critical" in mod._sns.published[0]["Message"]
    assert "battery low" not in mod._sns.published[0]["Message"]


def test_invalid_json_and_missing_fields_are_skipped(mod):
    out = mod.handler(_event(b"not json", {"device_id": "r1"}, {"ts": 5}, GOOD), None)
    assert out["processed"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        5,
        [1, 2],
        "text",
        None,
        {"device_id": "r1", "ts": "1700000000000"},
        {"device_id": "r1", "ts": 1700000000000.5},
        {"device_id": "r1", "ts": True},
        {"device_id": 7, "ts": 1700000000000},
        {"device_id": "r1", "ts": 1700000000000, "battery": {"percent": "full"}},
        {"device_id": "r1", "ts": 1700000000000, "battery": "low"},
        {"device_id": "r1", "ts": 1700000000000, "health": {"odom_age_s": "old"}},
    ],
)
def test_malformed_record_does_not_break_the_batch(mod, bad):
    # An exception here makes Lambda retry the whole Kinesis batch forever,
    # which blocks every other robot on that shard.
    out = mod.handler(_event(bad, GOOD), None)
    assert out["processed"] >= 1
    assert any(i["device_id"] == "r1" and i["sk"] == "LATEST" and i["ts"] == GOOD["ts"]
               for i in mod._table.items)
