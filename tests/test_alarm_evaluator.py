"""Tests for the scheduled offline sweep Lambda."""

from __future__ import annotations

import importlib.util
import pathlib
import time

import pytest

HANDLER = pathlib.Path(__file__).parent.parent / "cloud/lambda/alarm_evaluator/handler.py"


class FakeTable:
    """Mimics DynamoDB Scan: Limit caps the items READ, and the filter runs
    after that. LastEvaluatedKey is returned while more items remain."""

    def __init__(self, items):
        self.items = items
        self.calls = 0

    def scan(self, FilterExpression=None, Limit=None, ExclusiveStartKey=None):
        self.calls += 1
        start = ExclusiveStartKey["pos"] if ExclusiveStartKey else 0
        end = len(self.items) if Limit is None else min(start + Limit, len(self.items))
        page = [i for i in self.items[start:end] if i["sk"] == "LATEST"]
        resp = {"Items": page}
        if end < len(self.items):
            resp["LastEvaluatedKey"] = {"pos": end}
        return resp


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
    spec = importlib.util.spec_from_file_location("alarm_evaluator_handler", HANDLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _latest(device_id, age_s):
    return {"device_id": device_id, "sk": "LATEST", "ts": int((time.time() - age_s) * 1000)}


def _history(device_id, n):
    return [{"device_id": device_id, "sk": f"TS#{i}", "ts": i} for i in range(n)]


def test_flags_stale_robot_and_marks_critical(mod):
    mod._table = FakeTable([_latest("fresh", 1), _latest("quiet", 60), _latest("dead", 600)])
    out = mod.handler({}, None)
    flagged = {o["device_id"]: o["critical"] for o in out["offline"]}
    assert flagged == {"quiet": False, "dead": True}
    assert out["offline_count"] == 2


def test_no_alert_when_everyone_reported_recently(mod):
    mod._table = FakeTable([_latest("a", 1), _latest("b", 5)])
    mod._sns = FakeSns()
    out = mod.handler({}, None)
    assert out["offline_count"] == 0
    assert mod._sns.published == []


def test_publishes_one_alert_listing_offline_robots(mod):
    mod._table = FakeTable([_latest("a", 1), _latest("b", 300)])
    mod._sns = FakeSns()
    mod.ALERT_TOPIC_ARN = "arn:aws:sns:us-east-1:111111111111:alerts"
    mod.handler({}, None)
    assert len(mod._sns.published) == 1
    assert "b" in mod._sns.published[0]["Message"]


def test_finds_offline_robot_stored_after_a_lot_of_history(mod):
    # Each robot has many TS# history rows next to its single LATEST row.
    # DynamoDB applies Limit before the filter, so a sweep that reads only
    # one page never reaches the LATEST rows stored after the history.
    items = _history("robot-1", 100) + _history("robot-2", 100)
    items += [_latest("robot-1", 1), _latest("robot-2", 900)]
    mod._table = FakeTable(items)
    mod.MAX_SCAN_ITEMS = 20
    out = mod.handler({}, None)
    assert [o["device_id"] for o in out["offline"]] == ["robot-2"]
    assert out["offline"][0]["critical"] is True
