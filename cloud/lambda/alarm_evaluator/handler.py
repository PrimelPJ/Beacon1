"""Scheduled Lambda that flags robots that have gone silent.

The hot-path Lambda only fires when data arrives. A robot that drops off the
network entirely produces no records, so nothing there would notice. This
function runs on an EventBridge schedule (default every minute), scans the
LATEST items, and raises an alert for any device whose newest ts is older than
OFFLINE_THRESHOLD_S.

This is the "dead man's switch" half of monitoring: absence of data is itself
a signal. A common interview follow-up is "how do you detect a robot that
crashed" and the answer is a scheduled sweep like this, not the stream.
"""

from __future__ import annotations

import json
import os
import time

import boto3
from boto3.dynamodb.conditions import Attr

TABLE_NAME = os.environ.get("TABLE_NAME", "beacon-telemetry")
ALERT_TOPIC_ARN = os.environ.get("ALERT_TOPIC_ARN", "")
OFFLINE_THRESHOLD_S = float(os.environ.get("OFFLINE_THRESHOLD_S", "30"))
CRITICAL_OFFLINE_THRESHOLD_S = float(os.environ.get("CRITICAL_OFFLINE_THRESHOLD_S", "120"))
MAX_SCAN_ITEMS = int(os.environ.get("MAX_SCAN_ITEMS", "10000"))
SCAN_SEGMENT_COUNT = int(os.environ.get("SCAN_SEGMENT_COUNT", "1"))

_table = boto3.resource("dynamodb").Table(TABLE_NAME)
_sns = boto3.client("sns") if ALERT_TOPIC_ARN else None


def _latest_items():
    """Yield every LATEST item, following scan pages until the table is done.

    DynamoDB applies Limit before the filter, and the table also holds many
    history rows per robot. One scan call would only look at the first
    MAX_SCAN_ITEMS rows and silently skip the rest, so we keep going until
    there is no LastEvaluatedKey. MAX_SCAN_ITEMS is the page size.
    For large fleets use a GSI on sk instead of a scan.
    """
    kwargs = {"FilterExpression": Attr("sk").eq("LATEST"), "Limit": MAX_SCAN_ITEMS}
    while True:
        resp = _table.scan(**kwargs)
        yield from resp.get("Items", [])
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            return
        kwargs["ExclusiveStartKey"] = last_key


def handler(event, context):
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - int(OFFLINE_THRESHOLD_S * 1000)

    critical_cutoff = now_ms - int(CRITICAL_OFFLINE_THRESHOLD_S * 1000)
    offline = []
    for item in _latest_items():
        ts = int(item.get("ts", 0))
        if ts < cutoff:
            offline.append({"device_id": item["device_id"],
                            "last_seen_s_ago": round((now_ms - ts) / 1000, 1),
                            "critical": ts < critical_cutoff})

    if offline and _sns:
        _sns.publish(
            TopicArn=ALERT_TOPIC_ARN,
            Subject=f"[Beacon] {len(offline)} robot(s) offline",
            Message=json.dumps(offline, indent=2),
        )
    return {"offline_count": len(offline), "offline": offline}
