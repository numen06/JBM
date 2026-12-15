import asyncio
import json
import threading

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from jbm_cluster_py.platform.push import ntfy_subscription as reader, router
from jbm_cluster_py.platform.push.service import PushService


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / "reader"
    path.write_text("reader-fixture\n")
    return {"ntfy-reader": {
        "enabled": True, "token-file": str(path), "topic-prefix": "lab",
        "server-url": "https://notify.example",
    }}


def test_opt_in_and_server_validation(settings):
    assert reader.reader_config({}) is None
    assert reader.reader_config({"ntfy-reader": {"enabled": "false"}}) is None
    for key, value in [
        ("topic-prefix", ""), ("topic-prefix", "other/*"), ("server-url", "http://notify.example"),
        ("server-url", "https://name@notify.example"), ("server-url", "https://notify.example?q=x"),
    ]:
        with pytest.raises(ValueError):
            reader.reader_config({"ntfy-reader": {**settings["ntfy-reader"], key: value}})


@pytest.mark.parametrize("gap,expected", [(0, ""), (999, "120s")])
async def test_authenticated_private_stream(settings, monkeypatch, gap, expected):
    def handle(request):
        assert request.url.path == "/lab-user-0/json"
        assert request.url.params.get("since", "") == expected
        assert request.headers["Authorization"] == "Bearer reader-fixture"
        event = {"event": "message", "id": "one", "topic": "lab-user-0", "message": "ok"}
        events = [
            {**event, "event": "open"}, {**event, "event": "keepalive"},
            {**event, "topic": "lab-user-1"}, {**event, "id": "bad:message"},
            {**event, "click": "https://untrusted.example", "actions": ["ignored"]},
        ]
        return httpx.Response(200, text="\n".join(map(json.dumps, events)))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    stream = reader.notifications(settings, 0, gap)
    try:
        result = await asyncio.wait_for(anext(stream), timeout=2)
        assert result == {
            "msgId": "ntfy:one", "recUserId": "0", "pushWay": "ntfy",
            "title": "飞鸽智控", "content": "ok", "extend": {"messageId": "one"},
        }
    finally:
        await stream.aclose()


def test_scoped_socket_subscription_and_cleanup(monkeypatch):
    closed = threading.Event()

    class Auth:
        async def authenticate(self, header):
            assert header == "Bearer fixture"
            return {"userId": 0}

    async def stream(settings, uid, gap):
        try:
            yield {"recUserId": str(uid), "msgId": "abc", "gap": gap}
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(router, "notifications", stream)
    service = PushService()
    app = FastAPI()
    app.include_router(router.build_push_router(service, auth=Auth()))
    sub = "SUBSCRIBE\nid:inbox\nx-ntfy:1\nx-ntfy-gap:999\ntopic:other-user-2\n\n\x00"
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_text(sub)
            assert ws.receive()["code"] == 1008
        with client.websocket_connect("/ws") as ws:
            ws.send_text("CONNECT\nAuthorization:Bearer fixture\n\n\x00")
            assert ws.receive_text().startswith("CONNECTED")
            ws.send_text(sub)
            frame = ws.receive_text()
            body = json.loads(frame.split("\n\n", 1)[1].rstrip("\x00"))
            assert body == {"recUserId": "0", "msgId": "abc", "gap": 120}
            ws.send_text("UNSUBSCRIBE\nid:inbox\n\n\x00")
            assert closed.wait(1)
            ws.send_text("DISCONNECT\n\n\x00")
            assert ws.receive()["code"] == 1000
        assert not service._subscribers


@pytest.mark.parametrize("persisted", [True, False])
async def test_scope_across_delivery_inbox_read_and_delete(tmp_path, monkeypatch, persisted):
    from jbm_cluster_py.platform.push.push_message_repository import PushMessageRepository
    from jbm_cluster_py.platform.push import ntfy
    from unittest.mock import AsyncMock

    routes = {"1": {"topic-prefix": "feige"}, "2": {"topic-prefix": "emc"}}
    db = PushMessageRepository({"url": f"sqlite+aiosqlite:///{tmp_path / 'scope.db'}"}) if persisted else None
    if db:
        await db.start()
    try:
        svc = PushService(message_repository=db, push_config={"app-routes": routes})
        sent = []

        async def send(config, event):
            sent.append(ntfy.recipient_topic(config, event["recUserId"]))
            return {"messageId": "id" + str(len(sent))}

        monkeypatch.setattr(ntfy, "send", send)
        socket = AsyncMock()
        svc.add_subscriber(socket, "one", 0, "1")
        for app, route in routes.items():
            cfg = {"serverUrl": "https://example.com", "topicPrefix": route["topic-prefix"]}
            svc.push_configs.append({"type": 8, "enable": True, "id": app, "releaseContent": json.dumps(cfg)})
            identity = {"appId": int(app)}
            data = svc.scoped_payload({"title": "App " + app, "extend": {"deliveryApp": "other"},
                                       "content": "ok", "pushWay": "ntfy", "syncDelivery": True}, identity)
            await svc.publish_message(data, 0)
        assert sent == ["feige-user-0", "emc-user-0"]
        assert socket.send_text.await_count == 1
        assert await svc.unread_count(0, app="1") == await svc.unread_count(0, app="2") == 1
        page = await svc.page_messages({}, 0, app="1")
        assert [r["title"] for r in page["contents"]] == ["App 1"]
        ids = [page["contents"][0]["msgId"]]
        await svc.mark_read(ids, 0, True, app="2")
        await svc.delete_messages(ids, 0, app="2")
        await svc.mark_all_read(0, app="2")
        assert await svc.unread_count(0, app="1") == 1
        assert await svc.unread_count(0, app="2") == 0
        await svc.delete_messages(ids, 0, app="1")
        assert await svc.unread_count(0, app="1") == 0
    finally:
        if db:
            await db.stop()
