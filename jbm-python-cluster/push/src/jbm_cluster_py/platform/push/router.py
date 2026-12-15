from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, HTTPException, Request, WebSocket, WebSocketDisconnect

from jbm_cluster_py.common.auth import UserInfoAuthClient
from jbm_cluster_py.common.result import ok
from jbm_cluster_py.platform.push.ntfy_subscription import notifications
from jbm_cluster_py.platform.push.business_events import BusinessEventService
from jbm_cluster_py.platform.push.service import PushService, parse_user_id

logger = logging.getLogger(__name__)
SESSION_RECHECK_SECONDS = 15


def _ids(body: Optional[Dict[str, Any]]) -> list[Any]:
    if not body:
        return []
    value = body.get("ids") or body.get("msgIds") or []
    return value if isinstance(value, list) else [value]


def build_push_router(
    service: PushService,
    business_events: Optional[BusinessEventService] = None,
    auth: UserInfoAuthClient | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        subprotocol = _select_stomp_subprotocol(websocket.headers.get("sec-websocket-protocol"))
        await websocket.accept(subprotocol=subprotocol)
        current_user_id: Optional[int] = None
        app = ""
        authorization = None
        next_session_check = 0.0
        close_code = 1000
        reader: asyncio.Task | None = None

        async def still_valid(uid: int) -> bool:
            identity = await auth.authenticate(authorization)
            return parse_user_id(identity) == uid and service.app_scope(identity) == app

        async def cancel_reader() -> None:
            nonlocal reader
            if reader is not None:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
                reader = None

        async def forward_ntfy(uid: int, sub: str, gap: int) -> None:
            async for item in notifications(service.subscription_settings(app), uid, gap):
                if current_user_id != uid or auth is None:
                    return
                if time.monotonic() >= next_session_check:
                    # A check in progress must complete before forwarding more data.
                    if not await still_valid(uid):
                        return
                await websocket.send_text(service._message_frame("/user/queue/messages", item, sub))

        try:
            while True:
                if authorization is not None and auth is not None:
                    remaining = next_session_check - time.monotonic()
                    if remaining <= 0:
                        if not await still_valid(current_user_id):
                            raise PermissionError("消息订阅账号已变化")
                        next_session_check = time.monotonic() + SESSION_RECHECK_SECONDS
                        continue
                    try:
                        async with asyncio.timeout(remaining):
                            frame = await websocket.receive_text()
                    except TimeoutError:
                        continue
                else:
                    frame = await websocket.receive_text()
                text = frame.replace("\x00", "").strip()
                if not text:
                    continue
                command = text.split("\n", 1)[0].strip().upper()
                if command in {"CONNECT", "STOMP"}:
                    if auth is None:
                        raise PermissionError("Push WebSocket 未配置认证")
                    await cancel_reader()
                    service.remove_subscriber(websocket)
                    authorization = _stomp_headers(text).get("Authorization")
                    identity = await auth.authenticate(authorization)
                    current_user_id = parse_user_id(identity)
                    app = service.app_scope(identity)
                    next_session_check = time.monotonic() + SESSION_RECHECK_SECONDS
                    await websocket.send_text("CONNECTED\nversion:1.2\nheart-beat:0,0\n\n\x00")
                elif command == "SUBSCRIBE":
                    await cancel_reader()
                    headers = _stomp_headers(text)
                    sub = headers.get("id", "messages")
                    service.add_subscriber(websocket, sub, current_user_id, app)
                    if headers.get("x-ntfy") == "1" and current_user_id is not None:
                        gap = headers.get("x-ntfy-gap", "0")
                        seconds = int(gap) if gap.isascii() and gap.isdigit() and len(gap) <= 3 else 0
                        reader = asyncio.create_task(forward_ntfy(current_user_id, sub, min(120, seconds)))
                elif command == "UNSUBSCRIBE":
                    await cancel_reader()
                    service.remove_subscriber(websocket)
                elif command == "DISCONNECT":
                    break
                else:
                    logger.debug("Ignoring unsupported STOMP frame command: %s", command)
        except WebSocketDisconnect:
            pass
        except PermissionError:
            close_code = 1008
        except HTTPException as exc:
            close_code = 1008 if exc.status_code in (401, 403) else 1011
        except Exception as exc:
            close_code = 1011
            logger.warning("Push websocket closed by error: %s", type(exc).__name__)
        finally:
            await cancel_reader()
            service.remove_subscriber(websocket)
            try:
                await websocket.close(code=close_code)
            except Exception:
                pass

    @router.post("/pushMessage/read")
    async def read_messages(
        request: Request, body: Optional[Dict[str, Any]] = Body(default=None)
    ) -> Dict[str, Any]:
        user = parse_user_id(request.state.identity)
        await service.mark_read(_ids(body), user, True, app=service.app_scope(request.state.identity))
        await service.broadcast(service.scoped_payload({"recUserId": user, "kind": "inbox_read_changed"}, request.state.identity))
        return ok("标记已读成功", "标记已读成功")

    @router.post("/pushMessage/readAllCurr")
    async def read_all_curr(request: Request) -> Dict[str, Any]:
        user = parse_user_id(request.state.identity)
        await service.mark_all_read(user, app=service.app_scope(request.state.identity))
        await service.broadcast(service.scoped_payload({"recUserId": user, "kind": "inbox_read_changed"}, request.state.identity))
        return ok("全部标记已读成功", "全部标记已读成功")

    @router.post("/pushMessage/unread")
    async def unread_messages(
        request: Request, body: Optional[Dict[str, Any]] = Body(default=None)
    ) -> Dict[str, Any]:
        await service.mark_read(_ids(body), parse_user_id(request.state.identity), False, app=service.app_scope(request.state.identity))
        return ok("标记未读成功", "标记未读成功")

    @router.post("/pushMessage/pageList")
    async def page_list(
        request: Request, body: Optional[Dict[str, Any]] = Body(default=None)
    ) -> Dict[str, Any]:
        return ok(
            await service.page_messages(body, parse_user_id(request.state.identity), app=service.app_scope(request.state.identity)),
            "查询消息列表成功",
        )

    @router.post("/pushMessage/findCurrMessagePage")
    async def current_page(
        request: Request,
        body: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        return ok(
            await service.page_messages(body, parse_user_id(request.state.identity), app=service.app_scope(request.state.identity)),
            "获取登录人的消息列表成功",
        )

    @router.post("/pushMessage/unreadCount")
    async def unread_count(request: Request) -> Dict[str, Any]:
        return ok(
            await service.unread_count(parse_user_id(request.state.identity), app=service.app_scope(request.state.identity)),
            "获取未读消息数成功",
        )

    @router.post("/pushMessage/deleteByIds")
    async def delete_by_ids(
        request: Request, body: Optional[Dict[str, Any]] = Body(default=None)
    ) -> Dict[str, Any]:
        await service.delete_messages(_ids(body), parse_user_id(request.state.identity), app=service.app_scope(request.state.identity))
        return ok(True, "删除站内信成功")

    @router.post("/pushMessage/sendUserMessage")
    @router.post("/pushMessage/sendSysMessage")
    @router.post("/pushMessage/sendPushMsg")
    async def send_push_msg(
        request: Request,
        body: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        await service.send_test(service.scoped_payload(body or {}, request.state.identity), parse_user_id(request.state.identity))
        return ok("发送推送消息成功", "发送推送消息成功")

    @router.post("/pushMessage/testSend")
    async def test_send(request: Request) -> Dict[str, Any]:
        await service.send_test(
            service.scoped_payload({"title": "管理员测试信息", "content": "Python push test"}, request.state.identity),
            parse_user_id(request.state.identity),
        )
        return ok(True)

    @router.post("/pushTest/send")
    async def push_test_send(
        request: Request,
        body: Dict[str, Any] = Body(default_factory=dict),
    ) -> Dict[str, Any]:
        return ok(
            await service.send_test(service.scoped_payload(body, request.state.identity), parse_user_id(request.state.identity)),
            "测试消息已发送",
        )

    @router.post("/pushTest/perf")
    async def push_test_perf(
        request: Request,
        body: Dict[str, Any] = Body(default_factory=dict),
    ) -> Dict[str, Any]:
        return ok(
            await service.start_perf(service.scoped_payload(body, request.state.identity), parse_user_id(request.state.identity)),
            "轻压测任务已启动",
        )

    @router.get("/pushTest/perf/{task_id}")
    async def push_test_status(task_id: str) -> Dict[str, Any]:
        status = service.get_task(task_id)
        if status is None:
            raise HTTPException(status_code=404, detail="测试任务不存在")
        return ok(status, "查询测试任务成功")

    @router.post("/pushTest/ack")
    async def push_test_ack(body: Dict[str, Any] = Body(default_factory=dict)) -> Dict[str, Any]:
        return ok(service.ack(body), "ACK成功")

    @router.get("/pin/send")
    @router.post("/pin/send")
    async def pin_send(
        phoneNumber: str = "",
        phone: str = "",
        code: str = "",
        templateCode: str = "",
        signName: str = "",
    ) -> Dict[str, Any]:
        phone_number = (phoneNumber or phone or "").strip()
        if not phone_number.startswith("1") or len(phone_number) != 11 or not phone_number.isdigit():
            raise HTTPException(status_code=400, detail="手机号码错误")
        try:
            result = await service.send_pin_code(
                phone_number,
                code=code,
                template_code=templateCode,
                sign_name=signName,
            )
        except Exception as exc:
            logger.warning("Pin SMS delivery failed: %s", exc)
            raise HTTPException(status_code=502, detail="短信发送失败") from exc
        return ok(result, "短信验证码发送成功")

    @router.get("/pin/check")
    @router.post("/pin/check")
    async def pin_check(
        phoneNumber: str = "",
        phone: str = "",
        code: str = "",
    ) -> Dict[str, Any]:
        phone_number = (phoneNumber or phone or "").strip()
        if not phone_number.startswith("1") or len(phone_number) != 11 or not phone_number.isdigit():
            raise HTTPException(status_code=400, detail="手机号码错误")
        if not code.strip():
            raise HTTPException(status_code=400, detail="短信验证码不能为空")
        try:
            result = await service.check_pin_code(phone_number, code.strip())
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except Exception as exc:
            logger.warning("Pin SMS verification failed: %s", exc)
            raise HTTPException(status_code=502, detail="短信验证码校验失败") from exc
        return ok(result, "短信验证码校验完成")

    @router.post("/pushConfigInfo/pageList")
    async def push_config_page(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return ok(await service.list_push_configs(body), "查询分页列表成功")

    @router.post("/pushConfigInfo/list")
    async def push_config_list(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return ok(await service.list_push_config_rows(body), "查询列表成功")

    @router.post("/pushConfigInfo/save")
    async def push_config_save(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        try:
            return ok(await service.save_push_config(body or {}), "保存对象成功")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/pushConfigInfo/deleteByIds")
    async def push_config_delete(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return ok(await service.delete_push_configs(_ids(body)), "批量成功删除")

    @router.post("/emailPushConfig/pageList")
    async def email_config_page(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return ok(await service.list_email_configs(body), "查询分页列表成功")

    @router.post("/emailPushConfig/list")
    async def email_config_list(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return ok(await service.list_email_config_rows(body), "查询列表成功")

    @router.post("/emailPushConfig/model")
    async def email_config_model(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        rows = await service.list_email_config_rows(body)
        return ok(rows[0] if rows else None, "查询对象成功")

    @router.post("/emailPushConfig/save")
    async def email_config_save(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        entity = (body or {}).get("entity") or body or {}
        return ok(await service.save_email_config(entity), "保存对象成功")

    @router.post("/emailPushConfig/deleteByIds")
    async def email_config_delete(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return ok(await service.delete_email_configs(_ids(body)), "批量成功删除")

    @router.post("/notification/send/sms")
    async def notification_send_sms(
        request: Request,
        body: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        payload = dict(body or {})
        payload.setdefault("pushWay", "sms")
        return ok(
            await service.publish_message(service.scoped_payload(payload, request.state.identity), parse_user_id(request.state.identity)),
            "通知请求已提交",
        )

    @router.post("/notification/send/email")
    async def notification_send_email(
        request: Request,
        body: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        payload = dict(body or {})
        payload.setdefault("pushWay", "email")
        return ok(
            await service.publish_message(service.scoped_payload(payload, request.state.identity), parse_user_id(request.state.identity)),
            "通知请求已提交",
        )

    @router.post("/notification/send/ntfy")
    async def notification_send_ntfy(
        request: Request, body: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        payload = {**dict(body or {}), "pushWay": "ntfy"}
        return ok(await service.publish_message(service.scoped_payload(payload, request.state.identity), parse_user_id(request.state.identity)), "通知请求已提交")

    @router.post("/notification/send/mqtt")
    async def notification_send_mqtt(
        request: Request,
        body: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        payload = dict(body or {})
        payload.setdefault("pushWay", "mqtt")
        return ok(
            await service.publish_message(service.scoped_payload(payload, request.state.identity), parse_user_id(request.state.identity)),
            "通知请求已提交",
        )

    @router.post("/notification/send/wechat")
    async def notification_send_wechat(
        request: Request,
        body: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        payload = dict(body or {})
        payload.setdefault("pushWay", "wechat")
        return ok(
            await service.publish_message(service.scoped_payload(payload, request.state.identity), parse_user_id(request.state.identity)),
            "通知请求已提交",
        )

    @router.post("/notification/send/miniapp")
    async def notification_send_miniapp(
        request: Request,
        body: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        payload = dict(body or {})
        payload.setdefault("pushWay", "miniapp")
        return ok(
            await service.publish_message(service.scoped_payload(payload, request.state.identity), parse_user_id(request.state.identity)),
            "通知请求已提交",
        )

    @router.post("/notification/send/app")
    async def notification_send_app(
        request: Request,
        body: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        payload = dict(body or {})
        payload.setdefault("pushWay", "app")
        return ok(
            await service.publish_message(service.scoped_payload(payload, request.state.identity), parse_user_id(request.state.identity)),
            "通知请求已提交",
        )

    @router.post("/webhookTask/businessEventListener")
    async def business_event_listener(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return ok("监听测试-1成功", "监听测试-1成功")

    @router.post("/webhookTask/businessEventListener2")
    async def business_event_listener2(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        return ok("监听测试-2成功", "监听测试-2成功")

    @router.get("/webhookTask/run")
    async def webhook_task_run(eventId: str) -> Dict[str, Any]:
        if business_events is None:
            raise HTTPException(status_code=503, detail="业务事件服务未启用")
        return ok(await business_events.send_business_event_by_event_id(eventId), "触发成功")

    @router.post("/webhookTask/req")
    async def webhook_task_req(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        if business_events is None:
            raise HTTPException(status_code=503, detail="业务事件服务未启用")
        return ok(await business_events.send_task(body or {}), "请求成功")

    @router.get("/webhookTask/retry")
    async def webhook_task_retry(taskId: str) -> Dict[str, Any]:
        if business_events is None:
            raise HTTPException(status_code=503, detail="业务事件服务未启用")
        return ok(await business_events.retry_event_task(taskId), "重试成功")

    @router.get("/webhookTask/clear")
    async def webhook_task_clear() -> Dict[str, Any]:
        return ok(False, "清理成功")

    @router.post("/webhookTask/findTask")
    async def webhook_task_find(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        if business_events is None:
            raise HTTPException(status_code=503, detail="业务事件服务未启用")
        return ok(await business_events.repository.find_task(body or {}), "查询成功")

    @router.post("/webhookTask/selectWebhookTasks")
    async def webhook_task_page(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        if business_events is None:
            raise HTTPException(status_code=503, detail="业务事件服务未启用")
        return ok(await business_events.repository.page_webhook_tasks(body or {}), "查询成功")

    @router.post("/webhookEventConfig/selectWebhookEventConfigs")
    async def webhook_config_page(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        if business_events is None:
            raise HTTPException(status_code=503, detail="业务事件服务未启用")
        return ok(await business_events.repository.page_webhook_event_configs(body or {}), "查询成功")

    @router.post("/webhookEventConfig/saveConfig")
    async def webhook_config_save(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        if business_events is None:
            raise HTTPException(status_code=503, detail="业务事件服务未启用")
        return ok(await business_events.repository.save_config(body or {}), "保存对象成功")

    @router.post("/webhookEventConfig/findConfig")
    async def webhook_config_find(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        if business_events is None:
            raise HTTPException(status_code=503, detail="业务事件服务未启用")
        payload = body or {}
        result = None
        if payload.get("eventId"):
            result = await business_events.repository.select_config_by_event_id(str(payload["eventId"]))
        elif payload.get("businessEventCode") and payload.get("url"):
            result = await business_events.repository.select_config_by_code_url(
                str(payload["businessEventCode"]),
                str(payload["url"]),
            )
        return ok(result, "查询成功")

    return router


def _select_stomp_subprotocol(header: Optional[str]) -> Optional[str]:
    if not header:
        return None
    requested = {item.strip() for item in header.split(",")}
    for protocol in ("v12.stomp", "v11.stomp", "v10.stomp"):
        if protocol in requested:
            return protocol
    return None


def _stomp_headers(frame: str) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for line in frame.split("\n")[1:]:
        if not line:
            break
        key, separator, value = line.partition(":")
        if separator:
            headers[key.strip()] = value.strip()
    return headers
