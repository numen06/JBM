from __future__ import annotations

import base64
import asyncio
import hashlib
import hmac
import json
import logging
import smtplib
import time
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Dict, Iterable, List, Mapping, Optional
from urllib.parse import quote

import httpx
from jbm_cluster_py.integrations.rabbitmq import RetryPublicationError
from jbm_cluster_py.platform.push import ntfy
from jbm_cluster_py.common.masterdata import model_dump_compat
from jbm_cluster_py.common.result import page_result
from jbm_cluster_py.platform.push.push_events import PushMessageEvent
from jbm_cluster_py.platform.push.push_message_repository import PushMessageRepository

logger = logging.getLogger(__name__)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def current_millis() -> int:
    return int(time.time() * 1000)


def parse_user_id(identity: Mapping[str, Any]) -> int:
    from jbm_cluster_py.common.auth import identity_user_id

    return identity_user_id(identity)


class PushService:
    def __init__(
        self,
        rabbitmq: Any = None,
        rabbitmq_config: Optional[Mapping[str, Any]] = None,
        message_repository: Optional[PushMessageRepository] = None,
        config_repository: Any = None,
        sms_config: Optional[Mapping[str, Any]] = None,
        email_config: Optional[Mapping[str, Any]] = None,
        push_config: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.rabbitmq = rabbitmq
        self._retry_channel = None
        self._retry_queues: set[str] = set()
        self._retry_lock = asyncio.Lock()
        self.rabbitmq_config = dict(rabbitmq_config or {})
        self.message_repository = message_repository
        self.config_repository = config_repository
        self.sms_config = dict(sms_config or {})
        self.email_config = dict(email_config or {})
        self.push_config = dict(push_config or {})
        routes = self.push_config.get("app-routes", {})
        prefixes = set()
        for app, route in routes.items():
            prefix = route.get("topic-prefix")
            if not str(app).isdigit() or not prefix or prefix in prefixes:
                raise ValueError("消息应用路由缺少应用编号或主题前缀重复")
            ntfy.validate_config({"serverUrl": "https://localhost", "topicPrefix": prefix})
            if route.get("reader") and route["reader"].get("topic-prefix") != prefix:
                raise ValueError("消息应用发布和订阅前缀不一致")
            prefixes.add(prefix)
        self.messages: List[Dict[str, Any]] = []
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.push_configs: List[Dict[str, Any]] = []
        self.email_configs: List[Dict[str, Any]] = []
        self._next_body_id = 1
        self._next_config_id = 1
        self._subscribers: Dict[Any, Dict[str, Any]] = {}
        self._pnvs_sms_client: Any = None

    def app_scope(self, identity: Mapping[str, Any]) -> str:
        if not self.push_config.get("app-routes"):
            return ""
        app = str(identity.get("appId") or identity.get("app_id") or "")
        if not app.isdigit() or len(app) > 20:
            raise PermissionError("消息服务缺少已认证应用")
        return app

    def scoped_payload(self, payload, identity):
        extra = dict(payload.get("extend") or {})
        extra.pop("deliveryApp", None)
        if app := self.app_scope(identity):
            extra["deliveryApp"] = app
        return {**payload, "extend": extra}

    def subscription_settings(self, app: str):
        routes = self.push_config.get("app-routes")
        if not routes:
            return self.push_config
        return {"ntfy-reader": routes.get(app, {}).get("reader")}

    @staticmethod
    def visible(row, app):
        # Historical messages without application metadata retain their original audience.
        return not app or str((row.get("extend") or {}).get("deliveryApp") or app) == app

    def add_subscriber(self, websocket: Any, subscription_id: str = "messages", user_id: Optional[int] = None, app: str = "") -> None:
        if user_id is None:
            raise PermissionError("消息订阅需要先认证")
        self._subscribers[websocket] = {"subscription_id": subscription_id, "user_id": user_id, "app": app}

    def remove_subscriber(self, websocket: Any) -> None:
        self._subscribers.pop(websocket, None)

    async def broadcast(self, message: Dict[str, Any]) -> None:
        if not self._subscribers:
            return
        rec_user_id = self._int_or_none(message.get("recUserId"))
        if rec_user_id is None:
            return
        stale = []
        for websocket, subscriber in list(self._subscribers.items()):
            if not self.visible(message, subscriber.get("app")):
                continue
            subscriber_user_id = self._int_or_none(subscriber.get("user_id"))
            if subscriber_user_id is None or rec_user_id != subscriber_user_id:
                continue
            try:
                subscription_id = str(subscriber.get("subscription_id") or "messages")
                frame = self._message_frame("/user/queue/messages", message, subscription_id)
                await websocket.send_text(frame)
            except Exception:
                stale.append(websocket)
        for websocket in stale:
            self.remove_subscriber(websocket)

    async def page_messages(self, body: Optional[Dict[str, Any]], current_user_id: Optional[int] = None, app: str = "") -> Dict[str, Any]:
        if self.message_repository is not None:
            return await self.message_repository.page_messages(body, current_user_id, app=app)
        payload = body or {}
        page_form = payload.get("pageForm") or {}
        rows = [row for row in self.messages if self.visible(row, app)]
        if current_user_id is not None:
            rows = [
                row
                for row in rows
                if self._int_or_none(row.get("recUserId")) == current_user_id
            ]
        for key in ("recUserId", "readFlag", "type", "pushWay", "pushStatus"):
            if key in payload and payload.get(key) is not None and payload.get(key) != "":
                rows = [row for row in rows if row.get(key) == payload.get(key)]
        source_type = payload.get("sourceType")
        if source_type == "system":
            rows = [row for row in rows if row.get("sysMsg") is True or not row.get("sendUserId")]
        if source_type == "user":
            rows = [row for row in rows if row.get("sysMsg") is False and row.get("sendUserId")]
        keyword = str(payload.get("keyword") or page_form.get("keyword") or "").strip().lower()
        if keyword:
            rows = [row for row in rows if keyword in json.dumps(row, ensure_ascii=False).lower()]
        rows.sort(key=lambda row: str(row.get("createTime") or ""), reverse=True)
        curr_page = max(int(page_form.get("currPage") or 1), 1)
        page_size = max(int(page_form.get("pageSize") or 20), 1)
        start = (curr_page - 1) * page_size
        return page_result(rows[start : start + page_size], len(rows), curr_page, page_size)

    async def unread_count(self, user_id: int, app: str = "") -> int:
        if self.message_repository is not None:
            return await self.message_repository.count_unread(user_id, app=app)
        return sum(
            1
            for row in self.messages
            if self._int_or_none(row.get("recUserId")) == user_id and self.visible(row, app) and not row.get("readFlag")
        )

    async def mark_read(self, ids: Iterable[str], user_id: int, read_flag: bool = True, app: str = "") -> None:
        if self.message_repository is not None:
            await self.message_repository.update_read_flag(
                [str(item) for item in ids], read_flag, user_id, app=app
            )
            return
        id_set = {str(item) for item in ids}
        for row in self.messages:
            if str(row.get("msgId")) in id_set and int(row.get("recUserId") or 0) == user_id and self.visible(row, app):
                row["readFlag"] = read_flag

    async def mark_all_read(self, user_id: int, app: str = "") -> None:
        if self.message_repository is not None:
            await self.message_repository.mark_all_read(user_id, app=app)
            return
        for row in self.messages:
            if int(row.get("recUserId") or 0) == user_id and self.visible(row, app):
                row["readFlag"] = True

    async def delete_messages(self, ids: Iterable[str], user_id: int, app: str = "") -> None:
        if self.message_repository is not None:
            await self.message_repository.delete_by_ids([str(item) for item in ids], user_id, app=app)
            return
        id_set = {str(item) for item in ids}
        self.messages = [
            row
            for row in self.messages
            if str(row.get("msgId")) not in id_set
            or int(row.get("recUserId") or 0) != user_id
            or not self.visible(row, app)
        ]

    def push_queue_name(self) -> str:
        return str(
            self.rabbitmq_config.get("push-message-queue") or "pushMessage-in-0.jbm-cluster-platform-push"
        )

    def _rabbitmq_ready(self) -> bool:
        return self.rabbitmq is not None and bool(getattr(self.rabbitmq, "enabled", False))

    async def publish_message(self, request: Dict[str, Any], current_user_id: int) -> Dict[str, Any]:
        users = self._resolve_users(request, current_user_id)
        sync_delivery = bool(request.get("syncDelivery") or request.get("sync_delivery"))
        sent = 0
        deliveries: list[Dict[str, Any]] = []
        for rec_user_id in users:
            event = self._build_event(request, rec_user_id, current_user_id)
            delivery = await self._publish_or_deliver(event, sync_delivery)
            if delivery:
                deliveries.append(delivery)
            sent += 1
        result: Dict[str, Any] = {"sent": sent}
        if deliveries:
            result["deliveries"] = deliveries
            result["deliveryStatus"] = "failed" if any(d.get("deliveryStatus") == "failed" for d in deliveries) else deliveries[0].get("deliveryStatus")
        return result

    async def _publish_or_deliver(self, event: Dict[str, Any], sync_delivery: bool = False) -> Optional[Dict[str, Any]]:
        if self._rabbitmq_ready() and not sync_delivery:
            await self.rabbitmq.publish_json(self.push_queue_name(), event)
            return {"deliveryStatus": "queued", "message": "rabbitmq queued"}
        return await self.handle_push_event(event)

    async def handle_push_event(self, payload: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        if payload.get('recipientType') == 'tenant_admin':
            return await self._deliver_tenant_admins(payload)
        push_way = str(payload.get("pushWay") or payload.get("push_way") or "internal").lower()
        if push_way == "internal":
            await self._deliver_websocket(payload)
            return {"deliveryStatus": "sent", "deliveryChannel": "internal"}
        elif push_way == "sms":
            return await self._deliver_sms(payload)
        elif push_way == "ntfy":
            if payload.get("recUserId") is None and (payload.get("recUserIds") or payload.get("rec_user_ids")):
                users = self._resolve_users(dict(payload), -1)
                deliveries = [await self._deliver_ntfy({**payload, "recUserId": user_id}) for user_id in users]
                return {"deliveryStatus": "failed" if any(d["deliveryStatus"] == "failed" for d in deliveries) else "sent", "deliveries": deliveries}
            return await self._deliver_ntfy(payload)
        elif push_way == "email":
            await self._deliver_email(payload)
            return {"deliveryStatus": "sent", "deliveryChannel": "email"}
        elif push_way == "mqtt":
            await self._deliver_mqtt(payload)
            return {"deliveryStatus": "sent", "deliveryChannel": "mqtt"}
        elif push_way in {"wechat", "miniapp", "app"}:
            await self._record_external_delivery(
                payload,
                push_way,
                error_message="%s真实发送器未接入" % push_way,
            )
            return {
                "deliveryStatus": "failed",
                "deliveryChannel": push_way,
                "errorMessage": "%s真实发送器未接入" % push_way,
            }
        else:
            logger.warning("Unknown pushWay: %s", push_way)
            return {"deliveryStatus": "failed", "deliveryChannel": push_way, "errorMessage": "Unknown pushWay"}

    async def _deliver_tenant_admins(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        scope = payload.get('extend') or {}
        tenant = str(scope.get('tenantId') or '')
        client = str(payload.get('recipientAppClient') or '')
        try:
            if self.message_repository is None:
                raise ValueError('Tenant directory is unavailable')
            users = await self.message_repository.tenant_admin_recipients(tenant, client)
        except Exception as exc:
            logger.warning('Tenant directory lookup failed: %s', type(exc).__name__)
            return await self._defer_tenant_message(payload, reason='directory_unavailable')
        if not users:
            return await self._defer_tenant_message(payload)
        deliveries = []
        completed = {int(user) for user in payload.get('deliveredRecipientIds', [])}
        for user in users:
            if user in completed:
                continue
            event = {**payload, 'recUserId': user}
            for app, route in (self.push_config.get("app-routes") or {}).items():
                if client and client == route.get("client"):
                    event["extend"] = {**scope, "deliveryApp": str(app)}
                    break
            event.pop('recipientType', None)
            event.pop('_tenantRetry', None)
            event.pop('deliveredRecipientIds', None)
            try:
                deliveries.append(await self.handle_push_event(event))
            except Exception:
                return await self._defer_tenant_message(
                    {**payload, 'deliveredRecipientIds': sorted(completed)},
                    reason='recipient_delivery_unavailable',
                )
            completed.add(user)
        return {'deliveryStatus': 'failed' if any(d and d.get('deliveryStatus') == 'failed' for d in deliveries) else 'sent',
                'recipientCount': len(users), 'deliveries': deliveries}

    async def _defer_tenant_message(
        self, payload: Mapping[str, Any], *, reason: str = 'tenant_admin_unavailable'
    ) -> Dict[str, Any]:
        """One membership refresh or up to three transient retries. Never widen scope."""
        import aio_pika

        attempt = payload.get('_tenantRetry', 0)
        limit = 1 if reason == 'tenant_admin_unavailable' else 3
        park = type(attempt) is not int or not 0 <= attempt < limit
        queue = self.push_queue_name() + ('.tenant-admin.parked' if park else '.tenant-admin.retry')
        arguments = {} if park else {
            'x-message-ttl': 300_000, 'x-dead-letter-exchange': '',
            'x-dead-letter-routing-key': self.push_queue_name(),
        }
        body = dict(payload) if park else {**payload, '_tenantRetry': attempt + 1}
        channel = getattr(self.rabbitmq, 'channel', None)
        try:
            if channel is None:
                raise RuntimeError('Tenant notification broker is unavailable')
            # RobustChannel retains each declared queue for reconnect. Declare once per channel.
            async with self._retry_lock:
                if self._retry_channel is not channel:
                    self._retry_queues.clear()
                    self._retry_channel = channel
                if queue not in self._retry_queues:
                    await channel.declare_queue(queue, durable=True, arguments=arguments)
                    self._retry_queues.add(queue)
            await channel.default_exchange.publish(aio_pika.Message(
                body=json.dumps(body, ensure_ascii=False).encode('utf-8'),
                headers={'tenant-defer-reason': reason},
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            ), routing_key=queue, mandatory=True, timeout=10)
        except Exception as exc:
            self._retry_queues.discard(queue)
            raise RetryPublicationError('Tenant notification was not confirmed') from exc
        return {'deliveryStatus': 'parked' if park else 'pending', 'reason': reason}

    async def _deliver_websocket(self, payload: Mapping[str, Any]) -> None:
        rec_user_id = self._event_rec_user_id(payload)
        if rec_user_id is None:
            logger.warning("Push event missing recUserId: %s", payload)
            return
        send_user_id = self._int_or_none(payload.get("sendUserId")) or rec_user_id
        task_id = str(payload.get("testRunId") or payload.get("taskId") or uuid.uuid4().hex)
        index = max(int(payload.get("messageIndex") or payload.get("index") or 1), 1)
        show_in_center = self._show_in_message_center(dict(payload), True)
        request = dict(payload)
        message = self._build_message(request, rec_user_id, send_user_id, task_id, index, show_in_center)
        push_way = str(payload.get("pushWay") or payload.get("push_way") or "internal")
        message["pushWay"] = push_way
        if show_in_center:
            await self._persist_message(message)
        await self.broadcast(message)

    async def _deliver_sms(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        try:
            sms_config = await self._effective_sms_config()
            if not sms_config:
                raise ValueError("短信通知通道未启用")
            if self._sms_dry_run(sms_config):
                await self._record_external_delivery(
                    payload,
                    "sms",
                    status="issued",
                    delivery_status="dry-run",
                    detail={"message": "jaja7 dry-run: SMS not sent"},
                )
                return {
                    "deliveryStatus": "dry-run",
                    "deliveryChannel": "sms",
                    "message": "jaja7 dry-run: SMS not sent",
                }
            result = await self._send_aliyun_sms(payload, sms_config)
            await self._record_external_delivery(
                payload,
                "sms",
                status="issued",
                delivery_status="sent",
                detail={"provider": "aliyun", "requestId": result.get("RequestId")},
            )
            return {"deliveryStatus": "sent", "deliveryChannel": "sms", "provider": "aliyun", "requestId": result.get("RequestId")}
        except Exception as exc:
            logger.warning("SMS delivery failed: %s", exc)
            await self._record_external_delivery(payload, "sms", error_message=str(exc))
            return {"deliveryStatus": "failed", "deliveryChannel": "sms", "errorMessage": str(exc)}

    async def _raw_ntfy_configs(self) -> list[Dict[str, Any]]:
        if self.config_repository is not None:
            return await self.config_repository.list_push_configs({"type": ntfy.CHANNEL_TYPE})
        return [row for row in self.push_configs if row.get("type") == ntfy.CHANNEL_TYPE]

    async def _deliver_ntfy(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        try:
            rows = await self._raw_ntfy_configs()
            routes = self.push_config.get("app-routes")
            app = str((payload.get("extend") or {}).get("deliveryApp") or "")
            if routes and not app:
                # Keep legacy jobs on the original channel even after new channels are added.
                reserved = {route["topic-prefix"] for route in routes.values()}
                rows = [r for r in rows if ntfy.validate_config(r.get("releaseContent"))["topicPrefix"] not in reserved]
            if routes and app:
                prefix = routes.get(app, {}).get("topic-prefix")
                if not prefix:
                    raise ValueError("ntfy 当前应用未配置渠道")
                rows = [r for r in rows if ntfy.validate_config(r.get("releaseContent"))["topicPrefix"] == prefix]
            config_id = payload.get("ntfyConfigId") or (payload.get("extend") or {}).get("ntfyConfigId")
            if config_id is not None:
                rows = [row for row in rows if str(row.get("id")) == str(config_id)]
            row = next((row for row in rows if row.get("enable") is not False), None)
            if row is None:
                raise ValueError("ntfy 通知渠道未配置或已停用")
            config = ntfy.validate_config(row.get("releaseContent"))
            result = await ntfy.send(config, payload)
        except Exception as exc:
            error = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("ntfy ") else "ntfy 发送失败，请检查服务连接与配置"
            await self._record_external_delivery(payload, "ntfy", error_message=error)
            return {"deliveryStatus": "failed", "deliveryChannel": "ntfy", "errorMessage": error}
        await self._record_external_delivery(payload, "ntfy", status="issued", delivery_status="sent", detail=result)
        return {"deliveryStatus": "sent", "deliveryChannel": "ntfy", **result}

    async def _deliver_email(self, payload: Mapping[str, Any]) -> None:
        try:
            email_config = await self._effective_email_config()
            if not email_config:
                raise ValueError("邮件通知通道未启用")
            result = await self._send_smtp_email(payload, email_config)
            await self._record_external_delivery(
                payload,
                "email",
                status="issued",
                delivery_status="sent",
                detail=result,
            )
        except Exception as exc:
            logger.warning("Email delivery failed: %s", exc)
            await self._record_external_delivery(payload, "email", error_message=str(exc))

    async def _deliver_mqtt(self, payload: Mapping[str, Any]) -> None:
        await self._record_external_delivery(payload, "mqtt")

    async def _record_external_delivery(
        self,
        payload: Mapping[str, Any],
        channel: str,
        status: str = "fail",
        delivery_status: str = "failed",
        error_message: Optional[str] = None,
        detail: Optional[Mapping[str, Any]] = None,
    ) -> None:
        rec_user_id = self._event_rec_user_id(payload)
        if rec_user_id is None:
            rec_user_id = self._int_or_none(payload.get("sendUserId")) or 0
        send_user_id = self._int_or_none(payload.get("sendUserId")) or rec_user_id
        task_id = str(payload.get("testRunId") or payload.get("taskId") or uuid.uuid4().hex)
        show_in_center = self._show_in_message_center(dict(payload), True)
        message = self._build_message(dict(payload), rec_user_id, send_user_id, task_id, 1, show_in_center)
        message["pushWay"] = channel
        message["pushStatus"] = status
        safe_extend = {
            **dict(message.get("extend") or {}),
            **dict(detail or {}),
            "deliveryStatus": delivery_status,
            "deliveryChannel": channel,
        }
        phone = self._sms_value(payload, "phoneNumber", "phone_number", "phone")
        if phone:
            safe_extend["phoneNumber"] = _mask_phone(phone)
        if error_message:
            safe_extend["errorMessage"] = error_message
        elif status == "fail":
            safe_extend["errorMessage"] = "%s真实发送器未接入" % channel
        message["extend"] = safe_extend
        if show_in_center:
            await self._persist_message(message)
        await self.broadcast(message)

    def _sms_dry_run(self, config: Optional[Mapping[str, Any]] = None) -> bool:
        source = dict(config or {})
        value = source.get("jaja7-dry-run")
        if value is None:
            value = source.get("jaja7DryRun")
        if value is None:
            value = self.push_config.get("jaja7-dry-run")
        if value is None:
            value = self.push_config.get("jaja7DryRun")
        if isinstance(value, str):
            return value.lower() in ("1", "true", "yes", "y")
        return bool(value)

    async def send_pin_code(
        self,
        phone_number: str,
        code: Optional[str] = None,
        template_code: Optional[str] = None,
        sign_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        sms_config = await self._effective_sms_config()
        if not sms_config:
            raise ValueError("短信通知通道未启用")
        provider = self._verification_provider(sms_config)
        debug_code = self._sms_config_value(sms_config, "debugCode", "debug-code") or "99999"
        code_length = max(4, min(int(self._sms_config_value(sms_config, "codeLength", "code-length") or 6), 8))
        pin = str(code or "").strip() or (
            debug_code if self._sms_dry_run(sms_config) else str(uuid.uuid4().int % (10**code_length)).zfill(code_length)
        )
        payload = {
            "pushWay": "sms",
            "recUserId": 0,
            "sendUserId": 0,
            "sysMsg": True,
            "title": "短信验证码",
            "content": "短信验证码",
            "phoneNumber": phone_number,
            "params": {"code": pin},
            "templateCode": template_code,
            "signName": sign_name,
            "showInMessageCenter": False,
        }
        if self._sms_dry_run(sms_config):
            await self._record_external_delivery(
                payload,
                "sms",
                status="issued",
                delivery_status="dry-run",
                detail={"message": "jaja7 dry-run: SMS not sent"},
            )
            return {
                "Code": "OK",
                "Message": "jaja7 dry-run: SMS not sent",
                "provider": "dev",
                "pin": pin,
            }
        if provider in {"aliyun-pnvs", "aliyun-dypns"}:
            result = await self._send_aliyun_verify_code(
                phone_number,
                sms_config,
                sign_name=sign_name,
                template_code=template_code,
            )
            await self._record_external_delivery(
                payload,
                "sms",
                status="issued",
                delivery_status="sent",
                detail={"provider": "aliyun-pnvs", "requestId": result.get("RequestId")},
            )
            return result
        result = await self._send_aliyun_sms(payload, sms_config)
        await self._record_external_delivery(
            payload,
            "sms",
            status="issued",
            delivery_status="sent",
            detail={"provider": "aliyun", "requestId": result.get("RequestId")},
        )
        return {**result, "pin": pin}

    async def check_pin_code(self, phone_number: str, code: str) -> Dict[str, Any]:
        sms_config = await self._effective_sms_config()
        if not sms_config:
            raise ValueError("短信通知通道未启用")
        if self._sms_dry_run(sms_config):
            expected = self._sms_config_value(sms_config, "debugCode", "debug-code") or "99999"
            return {
                "Code": "OK",
                "VerifyResult": "PASS" if hmac.compare_digest(str(code), expected) else "FAIL",
                "provider": "dev",
            }
        provider = self._verification_provider(sms_config)
        if provider not in {"aliyun-pnvs", "aliyun-dypns"}:
            raise NotImplementedError("短信验证码校验通道未启用")
        return await self._check_aliyun_verify_code(phone_number, code, sms_config)

    def _verification_provider(self, config: Mapping[str, Any]) -> str:
        return str(
            self._sms_config_value(
                config,
                "verificationProvider",
                "verification-provider",
                "provider",
            )
            or "legacy"
        ).strip().lower()

    def _pnvs_client(self, config: Mapping[str, Any]) -> Any:
        if self._pnvs_sms_client is not None:
            return self._pnvs_sms_client
        access_key_id = self._sms_config_value(config, "accessKeyId", "access-key-id", "access_key_id")
        access_key_secret = self._sms_config_value(
            config, "accessKeySecret", "access-key-secret", "access_key_secret"
        )
        if not access_key_id or not access_key_secret:
            raise ValueError("短信通道缺少 aliyun.sms.accessKeyId/accessKeySecret 配置")
        from alibabacloud_dypnsapi20170525.client import Client
        from alibabacloud_tea_openapi import models as open_api_models

        self._pnvs_sms_client = Client(
            open_api_models.Config(
                access_key_id=access_key_id,
                access_key_secret=access_key_secret,
                security_token=self._sms_config_value(
                    config, "securityToken", "security-token", "security_token"
                ),
                endpoint="dypnsapi.aliyuncs.com",
                connect_timeout=3000,
                read_timeout=10000,
            )
        )
        return self._pnvs_sms_client

    async def _send_aliyun_verify_code(
        self,
        phone_number: str,
        config: Mapping[str, Any],
        *,
        sign_name: Optional[str] = None,
        template_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        from alibabacloud_dypnsapi20170525 import models
        from alibabacloud_tea_util import models as util_models

        sign = sign_name or self._sms_config_value(config, "verificationSignName", "signName", "sign-name")
        template = template_code or self._sms_config_value(
            config, "verificationTemplateCode", "pinTemplateCode", "templateCode", "template-code"
        )
        if not sign or not template:
            raise ValueError("短信认证通道缺少 signName/templateCode 配置")
        valid_time = max(int(self._sms_config_value(config, "validTime", "valid-time") or 300), 60)
        request = models.SendSmsVerifyCodeRequest(
            phone_number=phone_number,
            country_code=self._sms_config_value(config, "countryCode", "country-code") or "86",
            sign_name=sign,
            template_code=template,
            template_param=json.dumps(
                {"code": "##code##", "min": str(max(valid_time // 60, 1))},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            scheme_name=self._sms_config_value(config, "schemeName", "scheme-name"),
            code_length=max(4, min(int(self._sms_config_value(config, "codeLength", "code-length") or 6), 8)),
            valid_time=valid_time,
            interval=max(int(self._sms_config_value(config, "interval") or 60), 1),
            duplicate_policy=1,
            code_type=1,
            return_verify_code=False,
            auto_retry=1,
        )
        response = await self._pnvs_client(config).send_sms_verify_code_with_options_async(
            request, util_models.RuntimeOptions()
        )
        body = response.body
        result = {
            "Code": str(getattr(body, "code", "") or ""),
            "Message": str(getattr(body, "message", "") or ""),
            "RequestId": str(getattr(body, "request_id", "") or ""),
            "provider": "aliyun-pnvs",
        }
        if result["Code"].upper() != "OK" or getattr(body, "success", True) is False:
            raise ValueError(result["Message"] or result["Code"] or "短信验证码发送失败")
        return result

    async def _check_aliyun_verify_code(
        self,
        phone_number: str,
        code: str,
        config: Mapping[str, Any],
    ) -> Dict[str, Any]:
        from alibabacloud_dypnsapi20170525 import models
        from alibabacloud_tea_util import models as util_models

        try:
            response = await self._pnvs_client(config).check_sms_verify_code_with_options_async(
                models.CheckSmsVerifyCodeRequest(
                    phone_number=phone_number,
                    verify_code=code,
                    country_code=self._sms_config_value(config, "countryCode", "country-code") or "86",
                    scheme_name=self._sms_config_value(config, "schemeName", "scheme-name"),
                    case_auth_policy=1,
                ),
                util_models.RuntimeOptions(),
            )
        except Exception as exc:
            error_code = str(getattr(exc, "code", "") or "")
            error_data = getattr(exc, "data", None)
            if not error_code and isinstance(error_data, Mapping):
                error_code = str(error_data.get("Code") or error_data.get("code") or "")
            if error_code.lower() == "isv.validatefail":
                return {
                    "Code": "OK",
                    "Message": "短信验证码错误",
                    "RequestId": "",
                    "VerifyResult": "FAIL",
                    "provider": "aliyun-pnvs",
                }
            raise
        body = response.body
        verify_result = str(getattr(getattr(body, "model", None), "verify_result", "") or "").upper()
        result = {
            "Code": str(getattr(body, "code", "") or ""),
            "Message": str(getattr(body, "message", "") or ""),
            "RequestId": str(getattr(body, "request_id", "") or ""),
            "VerifyResult": verify_result,
            "provider": "aliyun-pnvs",
        }
        if result["Code"].upper() != "OK" or getattr(body, "success", True) is False:
            raise ValueError(result["Message"] or result["Code"] or "短信验证码校验失败")
        return result

    async def _send_aliyun_sms(self, payload: Mapping[str, Any], config: Mapping[str, Any]) -> Dict[str, Any]:
        access_key_id = self._sms_config_value(config, "accessKeyId", "access-key-id", "access_key_id")
        access_key_secret = self._sms_config_value(config, "accessKeySecret", "access-key-secret", "access_key_secret")
        phone_number = self._sms_value(payload, "phoneNumber", "phone_number", "phone")
        template_code = self._sms_value(payload, "templateCode", "template_code") or self._sms_config_value(
            config,
            "pinTemplateCode",
            "pin-template-code",
            "templateCode",
            "template-code",
        )
        sign_name = self._sms_value(payload, "signName", "sign_name") or self._sms_config_value(
            config,
            "signName",
            "sign-name",
        )
        if not access_key_id or not access_key_secret:
            raise ValueError("短信通道缺少 aliyun.sms.accessKeyId/accessKeySecret 配置")
        if not phone_number:
            raise ValueError("短信通知缺少 phoneNumber")
        if not template_code:
            raise ValueError("短信通知缺少 templateCode")
        if not sign_name:
            raise ValueError("短信通道缺少 signName")
        template_param = payload.get("params") or payload.get("templateParam") or payload.get("template_param") or {}
        if not isinstance(template_param, Mapping):
            template_param = {}
        params = {
            "AccessKeyId": access_key_id,
            "Action": "SendSms",
            "Format": "JSON",
            "PhoneNumbers": str(phone_number),
            "RegionId": str(self._sms_config_value(config, "regionId", "region-id") or "cn-hangzhou"),
            "SignName": str(sign_name),
            "SignatureMethod": "HMAC-SHA1",
            "SignatureNonce": uuid.uuid4().hex,
            "SignatureVersion": "1.0",
            "TemplateCode": str(template_code),
            "TemplateParam": json.dumps(dict(template_param), ensure_ascii=False, separators=(",", ":")),
            "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "Version": "2017-05-25",
        }
        params["Signature"] = _aliyun_signature(params, str(access_key_secret))
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), trust_env=False) as client:
            response = await client.post("https://dysmsapi.aliyuncs.com/", data=params)
        response.raise_for_status()
        result = response.json()
        if str(result.get("Code") or "").upper() != "OK":
            raise ValueError(str(result.get("Message") or result.get("Code") or "发送短信错误"))
        return dict(result)

    async def _effective_sms_config(self) -> Dict[str, Any]:
        fallback = {
            **dict(self.sms_config or {}),
            **{key: value for key, value in self.push_config.items() if key in {"jaja7-dry-run", "jaja7DryRun"}},
        }
        if self.config_repository is None:
            return fallback
        try:
            rows = await self.config_repository.list_push_configs({"type": 3})
        except Exception as exc:
            logger.warning("Failed to read sms channel config: %s", exc)
            return fallback
        if not rows:
            return fallback
        enabled_rows = [row for row in rows if row.get("enable") is not False]
        if not enabled_rows:
            return {}
        row = enabled_rows[0]
        content = row.get("releaseContent") or row.get("release_content") or ""
        parsed: Dict[str, Any] = {}
        if isinstance(content, Mapping):
            parsed = dict(content)
        elif str(content).strip():
            try:
                loaded = json.loads(str(content))
                if isinstance(loaded, Mapping):
                    parsed = dict(loaded)
            except json.JSONDecodeError:
                logger.warning("SMS channel releaseContent is not valid JSON")
        # Nacos is the deployment source of truth; the database row is only a UI-managed fallback.
        merged = {**parsed, **fallback}
        for key in ("jaja7-dry-run", "jaja7DryRun"):
            if key in fallback:
                merged[key] = fallback[key]
        return merged

    def _sms_config_value(self, config: Mapping[str, Any], *keys: str) -> Optional[str]:
        for key in keys:
            value = config.get(key)
            if value not in (None, ""):
                return str(value)
        return None

    async def _effective_email_config(self) -> Dict[str, Any]:
        fallback = dict(self.email_config or {})
        if self.config_repository is None:
            return fallback
        channel_config: Dict[str, Any] = {}
        try:
            rows = await self.config_repository.list_push_configs({"type": 2})
        except Exception as exc:
            logger.warning("Failed to read email channel config: %s", exc)
            rows = []
        if rows:
            enabled_rows = [row for row in rows if row.get("enable") is not False]
            if not enabled_rows:
                return {}
            channel_config = self._parse_release_content(enabled_rows[0].get("releaseContent") or "")
        try:
            email_rows = await self.config_repository.list_email_configs({})
        except Exception as exc:
            logger.warning("Failed to read smtp email config: %s", exc)
            email_rows = []
        email_row = next((row for row in email_rows if row.get("host")), {})
        return {**fallback, **channel_config, **dict(email_row or {})}

    async def _send_smtp_email(self, payload: Mapping[str, Any], config: Mapping[str, Any]) -> Dict[str, Any]:
        recipient = self._email_value(payload, "receiver", "mailTo", "to", "email")
        subject = str(payload.get("title") or "JBM 通知")
        content = str(payload.get("content") or "")
        if not recipient:
            raise ValueError("邮件通知缺少 receiver/mailTo")
        await asyncio.to_thread(self._send_smtp_email_sync, recipient, subject, content, dict(config), dict(payload))
        return {"provider": "smtp", "host": str(config.get("host") or "")}

    def _send_smtp_email_sync(
        self,
        recipient: str,
        subject: str,
        content: str,
        config: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> None:
        host = self._email_config_value(config, "host")
        port = int(self._email_config_value(config, "port") or 465)
        username = self._email_config_value(config, "username", "user")
        password = self._email_config_value(config, "password")
        sender = self._email_config_value(config, "from", "fromAddress", "from-address") or username
        if not host:
            raise ValueError("邮件通道缺少 spring.mail.host 配置")
        if not sender:
            raise ValueError("邮件通道缺少发件人配置")
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = sender
        message["To"] = recipient
        content_type = str(payload.get("contentType") or payload.get("content_type") or "").lower()
        if content_type == "html":
            message.set_content(content, subtype="html")
        else:
            message.set_content(content)
        use_ssl = self._email_bool(config, "ssl", "sslEnable", "ssl-enable", "properties.mail.smtp.ssl.enable")
        use_starttls = self._email_bool(
            config,
            "starttls",
            "starttlsEnable",
            "starttls-enable",
            "properties.mail.smtp.starttls.enable",
        )
        if use_ssl or (not use_starttls and port == 465):
            with smtplib.SMTP_SSL(host, port, timeout=10) as smtp:
                if username and password:
                    smtp.login(username, password)
                smtp.send_message(message)
            return
        with smtplib.SMTP(host, port, timeout=10) as smtp:
            if use_starttls or port == 587:
                smtp.starttls()
            if username and password:
                smtp.login(username, password)
            smtp.send_message(message)

    def _parse_release_content(self, value: Any) -> Dict[str, Any]:
        if isinstance(value, Mapping):
            return dict(value)
        if not str(value or "").strip():
            return {}
        try:
            loaded = json.loads(str(value))
        except json.JSONDecodeError:
            logger.warning("Push channel releaseContent is not valid JSON")
            return {}
        return dict(loaded) if isinstance(loaded, Mapping) else {}

    def _email_config_value(self, config: Mapping[str, Any], *keys: str) -> Optional[str]:
        for key in keys:
            value = config.get(key)
            if value not in (None, ""):
                return str(value)
        return None

    def _email_value(self, payload: Mapping[str, Any], *keys: str) -> Optional[str]:
        for key in keys:
            value = payload.get(key)
            if value not in (None, ""):
                return str(value)
        extend = payload.get("extend")
        if isinstance(extend, Mapping):
            for key in keys:
                value = extend.get(key)
                if value not in (None, ""):
                    return str(value)
        return None

    def _email_bool(self, config: Mapping[str, Any], *keys: str) -> bool:
        value: Any = None
        for key in keys:
            if key in config:
                value = config.get(key)
                break
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}

    def _sms_value(self, payload: Mapping[str, Any], *keys: str) -> Optional[str]:
        for key in keys:
            value = payload.get(key)
            if value not in (None, ""):
                return str(value)
        extend = payload.get("extend")
        if isinstance(extend, Mapping):
            for key in keys:
                value = extend.get(key)
                if value not in (None, ""):
                    return str(value)
        return None

    async def _channel_configured(self, channel: str) -> bool:
        if channel == "ntfy":
            return any(row.get("enable") is not False for row in await self._raw_ntfy_configs())
        if channel == "sms":
            sms_config = await self._effective_sms_config()
            return bool(
                sms_config
                and (
                    self._sms_dry_run(sms_config)
                    or (
                        self._sms_config_value(sms_config, "accessKeyId", "access-key-id", "access_key_id")
                        and self._sms_config_value(sms_config, "accessKeySecret", "access-key-secret", "access_key_secret")
                    )
                )
            )
        if self.config_repository is None:
            return False
        try:
            if channel == "email":
                rows = await self.config_repository.list_email_configs({})
                return any(row.get("host") for row in rows)
            rows = await self.config_repository.list_push_configs({"enable": True})
            return bool(rows)
        except Exception as exc:
            logger.warning("Failed to read %s push channel config: %s", channel, exc)
            return False

    def _event_rec_user_id(self, payload: Mapping[str, Any]) -> Optional[int]:
        rec_user_id = self._int_or_none(payload.get("recUserId"))
        if rec_user_id is not None:
            return rec_user_id
        raw_ids = payload.get("recUserIds") or payload.get("rec_user_ids") or []
        if isinstance(raw_ids, list) and raw_ids:
            return self._int_or_none(raw_ids[0])
        return None

    def _build_event(self, request: Dict[str, Any], rec_user_id: int, current_user_id: int) -> Dict[str, Any]:
        event = PushMessageEvent(
            eventType=str(request.get("eventType") or "PUSH_MESSAGE"),
            pushWay=str(request.get("pushWay") or "internal"),
            recUserId=rec_user_id,
            sendUserId=self._int_or_none(request.get("sendUserId")) or current_user_id,
            sysMsg=bool(request.get("sysMsg", False)),
            title=request.get("title"),
            content=request.get("content"),
            level=int(request.get("level") or 0),
            pushMsgType=str(request.get("pushMsgType") or "notification"),
            url=request.get("url"),
            extend=dict(request.get("extend") or {}),
            showInMessageCenter=self._show_in_message_center(request, True),
            testRunId=request.get("testRunId"),
            messageIndex=int(request.get("messageIndex") or request.get("index") or 1),
        )
        event_data = model_dump_compat(event)
        for key in (
            "phoneNumber",
            "templateCode",
            "params",
            "signName",
            "templateParam",
            "receiver",
            "mailTo",
            "topic",
            "body",
            "qos",
            "ntfyConfigId",
            "priority",
        ):
            if key in request:
                event_data[key] = request[key]
        return event_data

    async def send_test(self, request: Dict[str, Any], current_user_id: int) -> Dict[str, Any]:
        task_id = uuid.uuid4().hex
        users = self._resolve_users(request, current_user_id)
        requested = max(int(request.get("messageCount") or 1), 1)
        status = self._new_task(task_id, requested, len(users))
        show_in_center = self._show_in_message_center(request, True)
        count = requested if requested > 1 else len(users)
        targets = users if requested <= len(users) else [users[index % len(users)] for index in range(count)]
        publish_request = dict(request)
        publish_request["testRunId"] = task_id
        for index, rec_user_id in enumerate(targets, start=1):
            single_request = dict(publish_request)
            single_request["recUserId"] = rec_user_id
            single_request["messageIndex"] = index
            if not show_in_center:
                single_request["showInMessageCenter"] = False
            event = self._build_event(single_request, rec_user_id, current_user_id)
            await self._publish_or_deliver(event)
            status["sentCount"] += 1
        status["status"] = "FINISHED"
        status["finishedAt"] = current_millis()
        return dict(status)

    async def start_perf(self, request: Dict[str, Any], current_user_id: int) -> Dict[str, Any]:
        request = dict(request)
        request["showInMessageCenter"] = bool(request.get("showInMessageCenter", False))
        task_id = uuid.uuid4().hex
        users = self._resolve_users(request, current_user_id)
        requested = max(int(request.get("messageCount") or 1), 1)
        status = self._new_task(task_id, requested, len(users))
        asyncio.create_task(self._run_perf_task(task_id, request, current_user_id, users))
        return self.get_task(task_id) or dict(status)

    async def _run_perf_task(
        self,
        task_id: str,
        request: Dict[str, Any],
        current_user_id: int,
        users: List[int],
    ) -> None:
        status = self.tasks[task_id]
        requested = int(status.get("requestedMessages") or 0)
        batch_size = max(int(request.get("batchSize") or 20), 1)
        interval_ms = max(int(request.get("intervalMillis") or 0), 0)
        show_in_center = self._show_in_message_center(request, False)
        try:
            targets = [users[index % len(users)] for index in range(requested)]
            for index, rec_user_id in enumerate(targets, start=1):
                message = self._build_message(request, rec_user_id, current_user_id, task_id, index, show_in_center)
                if show_in_center:
                    await self._persist_message(message)
                status["sentCount"] += 1
                await self.broadcast(message)
                if index < requested and index % batch_size == 0 and interval_ms > 0:
                    await asyncio.sleep(interval_ms / 1000)
            status["status"] = "FINISHED"
            status["finishedAt"] = current_millis()
        except Exception as exc:
            status["status"] = "FAILED"
            status["failedCount"] = max(requested - int(status.get("sentCount") or 0), 0)
            status["finishedAt"] = current_millis()
            status["errorMessage"] = str(exc)

    def ack(self, ack: Dict[str, Any]) -> Dict[str, Any]:
        task_id = str(ack.get("testRunId") or "")
        status = self.tasks.get(task_id)
        if status is None:
            status = self._new_task(task_id or uuid.uuid4().hex, 0, 0)
            status["status"] = "FINISHED"
        msg_id = str(ack.get("msgId") or "")
        acked_ids = status.setdefault("_acked_ids", set())
        if msg_id and msg_id in acked_ids:
            return self._public_status(status)
        if msg_id:
            acked_ids.add(msg_id)
        status["ackCount"] = int(status.get("ackCount") or 0) + 1
        latency = ack.get("latencyMs")
        if latency is not None:
            values = list(status.get("_latencies") or [])
            values.append(int(latency))
            status["_latencies"] = values
            status["avgLatencyMs"] = sum(values) / len(values)
            status["maxLatencyMs"] = max(values)
        return self._public_status(status)

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        status = self.tasks.get(task_id)
        if status is None:
            return None
        return self._public_status(status)

    def list_configs(self, rows: List[Dict[str, Any]], body: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        payload = body or {}
        entity = payload.get("entity") or payload
        page_form = payload.get("pageForm") or {}
        filtered = list(rows)
        for key, value in entity.items():
            if key == "pageForm" or value in (None, ""):
                continue
            filtered = [row for row in filtered if row.get(key) == value]
        curr_page = max(int(page_form.get("currPage") or 1), 1)
        page_size = max(int(page_form.get("pageSize") or 20), 1)
        start = (curr_page - 1) * page_size
        return page_result(filtered[start : start + page_size], len(filtered), curr_page, page_size)

    def save_config(self, rows: List[Dict[str, Any]], entity: Dict[str, Any]) -> Dict[str, Any]:
        row = dict(entity or {})
        now = utc_now_iso()
        if not row.get("id"):
            row["id"] = self._next_config_id
            self._next_config_id += 1
            row["createTime"] = now
            rows.append(row)
        else:
            for index, existing in enumerate(rows):
                if existing.get("id") == row.get("id"):
                    row = {**existing, **row}
                    rows[index] = row
                    break
            else:
                rows.append(row)
        row["updateTime"] = now
        return row

    def delete_configs(self, rows: List[Dict[str, Any]], ids: Iterable[Any]) -> bool:
        id_set = {int(item) for item in ids if str(item).isdigit()}
        before = len(rows)
        rows[:] = [row for row in rows if int(row.get("id") or 0) not in id_set]
        return len(rows) != before

    async def list_push_configs(self, body: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if self.config_repository is not None:
            page = await self.config_repository.page_push_configs(body)
        else:
            page = self.list_configs(self.push_configs, body)
        return {**page, "contents": [ntfy.public_config(row) for row in page["contents"]]}

    async def list_push_config_rows(self, body: Optional[Dict[str, Any]]) -> list[Dict[str, Any]]:
        if self.config_repository is not None:
            rows = await self.config_repository.list_push_configs(body)
        else:
            rows = self.list_configs(self.push_configs, body)["contents"]
        return [ntfy.public_config(row) for row in rows]

    async def save_push_config(self, body: Dict[str, Any]) -> Dict[str, Any]:
        body = dict(body)
        if body.get("type") == ntfy.CHANNEL_TYPE:
            config = ntfy.validate_config(body.get("releaseContent"))
            if config["token"] == ntfy.MASKED_TOKEN:
                old = next((row for row in await self._raw_ntfy_configs() if str(row.get("id")) == str(body.get("id"))), None)
                if old is None:
                    raise ValueError("ntfy 新渠道需要填写真实 Token 或留空")
                config["token"] = ntfy.validate_config(old.get("releaseContent"))["token"]
            body["releaseContent"] = json.dumps(config, ensure_ascii=False)
        if self.config_repository is not None:
            result = await self.config_repository.save_push_config(body)
        else:
            result = self.save_config(self.push_configs, body)
        return ntfy.public_config(result)

    async def delete_push_configs(self, ids: Iterable[Any]) -> bool:
        if self.config_repository is not None:
            return await self.config_repository.delete_push_configs(ids)
        return self.delete_configs(self.push_configs, ids)

    async def list_email_configs(self, body: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if self.config_repository is not None:
            return await self.config_repository.page_email_configs(body)
        return self.list_configs(self.email_configs, body)

    async def list_email_config_rows(self, body: Optional[Dict[str, Any]]) -> list[Dict[str, Any]]:
        if self.config_repository is not None:
            return await self.config_repository.list_email_configs(body)
        return self.list_configs(self.email_configs, body)["contents"]

    async def save_email_config(self, body: Dict[str, Any]) -> Dict[str, Any]:
        if self.config_repository is not None:
            return await self.config_repository.save_email_config(body)
        return self.save_config(self.email_configs, body)

    async def delete_email_configs(self, ids: Iterable[Any]) -> bool:
        if self.config_repository is not None:
            return await self.config_repository.delete_email_configs(ids)
        return self.delete_configs(self.email_configs, ids)

    def _resolve_users(self, request: Dict[str, Any], current_user_id: int) -> List[int]:
        raw = request.get("recUserIds") or request.get("rec_user_ids")
        if not raw:
            raw = request.get("recUserId")
        if raw is None:
            raw = []
        if isinstance(raw, str) and "," in raw:
            raw = [item.strip() for item in raw.split(",")]
        elif not isinstance(raw, list):
            raw = [raw]
        users = []
        for value in raw:
            try:
                users.append(int(value))
            except (TypeError, ValueError):
                continue
        return list(dict.fromkeys(users)) or [current_user_id]

    def _int_or_none(self, value: Any) -> Optional[int]:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _build_message(
        self,
        request: Dict[str, Any],
        rec_user_id: int,
        send_user_id: int,
        task_id: str,
        index: int,
        show_in_center: bool,
    ) -> Dict[str, Any]:
        msg_id = uuid.uuid4().hex
        body_id = self._next_body_id
        self._next_body_id += 1
        title = str(request.get("title") or "测试消息")
        content = request.get("content") or "这是一条测试消息"
        if index > 1:
            title = "%s #%s" % (title, index)
        push_way = str(request.get("pushWay") or "internal")
        return {
            "msgId": msg_id,
            "msgBodyId": body_id,
            "recUserId": rec_user_id,
            "sendUserId": request.get("sendUserId") or send_user_id,
            "sysMsg": bool(request.get("sysMsg", False)),
            "pushStatus": "issued",
            "pushWay": push_way,
            "readFlag": False,
            "content": content,
            "title": title,
            "level": request.get("level") or 0,
            "type": request.get("pushMsgType") or "notification",
            "createTime": utc_now_iso(),
            "url": request.get("url"),
            "extend": {**dict(request.get("extend") or {}), "showInMessageCenter": show_in_center},
            "testRunId": task_id,
            "clientSentAt": current_millis(),
        }

    async def _persist_message(self, message: Dict[str, Any]) -> Dict[str, Any]:
        if self.message_repository is not None:
            return await self.message_repository.save_message(message)
        self.messages.insert(0, message)
        return message

    def _show_in_message_center(self, request: Dict[str, Any], default: bool) -> bool:
        if "showInMessageCenter" in request:
            value = request.get("showInMessageCenter")
        else:
            value = dict(request.get("extend") or {}).get("showInMessageCenter", default)
        if isinstance(value, str):
            return value.lower() in ("1", "true", "yes", "y")
        return bool(value)

    def _new_task(self, task_id: str, requested: int, users: int) -> Dict[str, Any]:
        status = {
            "taskId": task_id,
            "status": "RUNNING",
            "requestedMessages": requested,
            "resolvedUsers": users,
            "startedAt": current_millis(),
            "finishedAt": None,
            "sentCount": 0,
            "failedCount": 0,
            "ackCount": 0,
            "avgLatencyMs": 0,
            "maxLatencyMs": 0,
            "errorMessage": None,
        }
        self.tasks[task_id] = status
        return status

    def _public_status(self, status: Dict[str, Any]) -> Dict[str, Any]:
        public = dict(status)
        public.pop("_latencies", None)
        public.pop("_acked_ids", None)
        return public

    def _message_frame(self, destination: str, payload: Dict[str, Any], subscription_id: str) -> str:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        headers = {
            "destination": destination,
            "content-type": "application/json;charset=UTF-8",
            "subscription": subscription_id,
            "message-id": uuid.uuid4().hex,
            "content-length": str(len(body.encode("utf-8"))),
        }
        header_text = "\n".join("%s:%s" % (key, value) for key, value in headers.items())
        return "MESSAGE\n%s\n\n%s\x00" % (header_text, body)


def _percent_encode(value: Any) -> str:
    return quote(str(value), safe="~")


def _aliyun_signature(params: Mapping[str, Any], access_key_secret: str) -> str:
    canonicalized = "&".join(
        "%s=%s" % (_percent_encode(key), _percent_encode(params[key]))
        for key in sorted(params)
    )
    string_to_sign = "POST&%2F&" + _percent_encode(canonicalized)
    digest = hmac.new(
        (access_key_secret + "&").encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def _mask_phone(phone: str) -> str:
    value = str(phone or "")
    if len(value) < 7:
        return value
    return value[:3] + "****" + value[-4:]
