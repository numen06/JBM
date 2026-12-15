"""Read one authenticated recipient's ntfy stream. Never expose the reader to clients."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .ntfy import recipient_topic, validate_config

logger = logging.getLogger(__name__)


def reader_config(settings: Mapping[str, Any]) -> dict[str, Any] | None:
    # Trust only deployment configuration, never a channel URL supplied by a tenant.
    value = settings.get("ntfy-reader")
    if not isinstance(value, Mapping) or value.get("enabled") is not True:
        return None
    server = str(value.get("server-url", "")).strip()
    url = urlsplit(server)
    if url.scheme != "https" and url.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("ntfy 订阅需要 HTTPS")
    if not str(value.get("topic-prefix") or "").strip():
        raise ValueError("ntfy 订阅须指定独立环境前缀")
    token = Path(value["token-file"]).read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError("ntfy 订阅凭据为空")
    return validate_config({"serverUrl": server, "topicPrefix": value["topic-prefix"], "token": token})


def notification(event: dict[str, Any], topic: str, user_id: int) -> dict[str, Any] | None:
    if event.get("event") != "message" or event.get("topic") != topic:
        return None
    mid = event.get("id")
    if not isinstance(mid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", mid):
        return None
    return {
        "msgId": f"ntfy:{mid}", "recUserId": str(user_id), "pushWay": "ntfy",
        "title": str(event.get("title") or "飞鸽智控")[:160],
        "content": str(event.get("message") or "")[:1024],
        "extend": {"messageId": mid},
    }


async def notifications(
    settings: Mapping[str, Any], user_id: int, gap_seconds: int,
) -> AsyncIterator[dict[str, Any]]:
    """Reconnect from a bounded cursor. A new login never replays the seven-day cache."""
    delay = 1
    last_seen = time.monotonic() - max(0, min(120, gap_seconds))
    while True:
        try:
            config = await asyncio.to_thread(reader_config, settings)
            if config is None:
                return
            topic = recipient_topic(config, user_id)
            gap = min(120, int(time.monotonic() - last_seen) + (1 if delay > 1 else 0))
            params = {"since": f"{gap}s"} if gap else {}
            headers = {"Authorization": "Bearer " + config["token"]}
            async with httpx.AsyncClient(timeout=httpx.Timeout(100, connect=8), trust_env=False) as client:
                async with client.stream(
                    "GET", config["serverUrl"] + "/" + topic + "/json",
                    params=params, headers=headers, follow_redirects=False,
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line or len(line) > 65536:
                            continue
                        event = json.loads(line)
                        if not isinstance(event, dict) or event.get("topic") != topic:
                            continue
                        last_seen = time.monotonic()
                        if event.get("event") == "keepalive":
                            delay = 1
                        if message := notification(event, topic, user_id):
                            yield message
        except (httpx.HTTPError, OSError, KeyError, ValueError) as exc:
            # Do not log URLs, headers or server responses.
            logger.warning("ntfy reader unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(delay + random.random())
        delay = min(60, delay * 2)
