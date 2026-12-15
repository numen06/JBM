"""Convert committed join requests into recipient-scoped Push messages."""
from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError


TOPIC = "jbm.organization-notices.v1"


class OrganizationNotices:
    def __init__(self, service, repository):
        self.service = service
        self.repository = repository

    async def handle(self, event):
        request = int(event["id"])
        tenant = int(event["tenant_id"])
        org = str(event["org_name"])
        applicant = str(event["applicant"])
        requester = int(event["user_id"])
        inviter = int(event["issuer_id"])
        awaiting = event["stage"] == "requested"
        state = str(event["status"])
        scope = {"tenantId": str(tenant), "requestId": str(request)}
        if event.get("app_id"):
            scope["deliveryApp"] = str(event["app_id"])
        recipients = []
        if awaiting:
            async with self.repository.engine.connect() as conn:
                approvers = (await conn.execute(text("""
                    SELECT DISTINCT m.user_id
                    FROM base_user_org m
                    JOIN base_user u ON u.user_id=m.user_id AND u.status=1
                    JOIN base_org o ON o.id=m.org_id AND o.status=1
                    JOIN base_organization_join_request q ON q.id=:request AND q.tenant_id=o.id AND q.status='pending'
                    WHERE m.org_id=:tenant AND (m.expire_time IS NULL OR m.expire_time>CURRENT_TIMESTAMP)
                    AND (m.user_id=o.manager_id OR EXISTS (
                        SELECT 1 FROM base_role_user ru
                        JOIN base_role r ON r.role_id=ru.role_id AND r.status=1
                        WHERE ru.user_id=m.user_id AND ru.tenant_id=m.org_id AND ru.app_id=q.app_id
                        AND r.role_code IN ('tenant_admin','iot_admin')
                    ))
                """), {"request": request, "tenant": tenant})).scalars().all()
            recipients.extend((user, "申请加入组织", f"{applicant}申请加入「{org}」", "organization_join_review") for user in approvers)
        elif state in {"approved", "rejected"}:
            passed = state == "approved"
            if event["join_mode"] == "approval":
                title = "加入申请已通过" if passed else "加入申请未通过"
                recipients.append((requester, title, f"你加入「{org}」的申请结果已更新。", "organization_join_decision"))
            if passed and inviter != requester:
                recipients.append((inviter, "成员已加入", f"{applicant}已加入「{org}」。", "organization_joined"))
        for user, title, content, action in recipients:
            key = uuid.uuid5(uuid.NAMESPACE_OID, f"jbm.org-notice:{request}:{state}:{user}:{action}").hex
            if await self.repository.has_message(key):
                continue
            message = self.service._build_message(
                {"title": title, "content": content, "sysMsg": True,
                 "pushMsgType": "organization", "extend": {**scope, "action": action}},
                user, user, key, 1, True,
            )
            message["msgId"] = key
            try:
                stored = await self.repository.save_message(message)
            except IntegrityError:
                if not await self.repository.has_message(key):
                    raise
            else:
                await self.service.broadcast(stored)
