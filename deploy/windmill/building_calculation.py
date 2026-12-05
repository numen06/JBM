"""Run a named step of the building calculation workflows."""

import hashlib
import hmac
import json
import os
import time
from urllib.request import Request, urlopen


def main(action: str, keys: list[str] | None = None) -> dict:
    api = os.environ["BASE_INTERNAL_URL"].rstrip("/")
    workspace = os.environ["WM_WORKSPACE"]
    key_request = Request(
        f"{api}/api/w/{workspace}/variables/get_value/u/admin/building_scheduler_key",
        headers={"Authorization": f"Bearer {os.environ['WM_TOKEN']}"},
    )
    with urlopen(key_request, timeout=10) as response:
        key = json.load(response)

    def tick() -> dict:
        stamp = str(int(time.time()))
        body = json.dumps({"action": action, "keys": keys or []}, separators=(",", ":")).encode()
        signature = hmac.new(
            key.encode(), b"building-scheduler\n" + stamp.encode() + b"\n" + body, hashlib.sha256
        ).hexdigest()
        request = Request(
            "http://batch:8017/batch/internal/scheduler-tick", body,
            {"Content-Type": "application/json", "X-Scheduler-Time": stamp,
             "X-Scheduler-Signature": signature},
        )
        with urlopen(request, timeout=180) as response:
            envelope = json.load(response)
        if not envelope.get("success"):
            raise RuntimeError("建筑计算服务返回失败")
        return envelope["data"]

    result = tick()
    if action == "status":
        if result["pending"]:
            raise RuntimeError(f"建筑计算仍有 {result['pending']} 个窗口未回读")
        if result["failed"]:
            raise RuntimeError(f"建筑计算失败 {result['failed']} 个窗口")
    return result
