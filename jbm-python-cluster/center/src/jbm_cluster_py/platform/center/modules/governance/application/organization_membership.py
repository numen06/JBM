from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import re
import secrets
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text

from jbm_cluster_py.common.result import ok
from .access import is_platform, tenant_id


INVITED_ROLE = "iot_viewer"


def _time() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _caller(request: Request) -> tuple[int, int]:
    identity = request.state.identity
    app = int(identity.get("appId") or 0)
    user = int(identity.get("userId") or 0)
    if app <= 0 or user <= 0 or identity.get("credentialType") == "api_key":
        raise HTTPException(403, "请使用个人账号登录")
    return app, user


def _digest(raw: Any) -> str:
    if not isinstance(raw, str) or not 40 <= len(raw) <= 50:
        raise HTTPException(404, "邀请链接无效")
    return hashlib.sha256(raw.encode()).hexdigest()


def _mobile_digest(code: str, mobile: str) -> str:
    # The random link code salts the phone digest and is never stored with it.
    return hashlib.sha256(f"{code}:{mobile}".encode()).hexdigest()


class OrganizationMembership:
    def __init__(self, engine) -> None:
        self.engine = engine

    @asynccontextmanager
    async def transaction(self):
        async with self.engine.begin() as conn:
            if conn.dialect.name == "sqlite":
                await conn.execute(text("BEGIN IMMEDIATE"))
            yield conn

    @staticmethod
    async def row(conn, sql, params):
        return (await conn.execute(text(sql), params)).mappings().first()

    async def organization(self, conn, tenant: int, app: int, *, lock: bool = False):
        locking = " FOR UPDATE" if lock and conn.dialect.name != "sqlite" else ""
        row = await self.row(conn, """
            SELECT o.id, o.org_name, o.manager_id FROM base_org o
            JOIN base_tenant_app a ON a.tenant_id=o.id AND a.app_id=:app AND a.status=1
            WHERE o.id=:tenant AND o.status=1 AND o.org_type IN ('enterprise','company')
              AND (o.parent_id IS NULL OR o.parent_id=0)
        """ + locking, {"tenant": tenant, "app": app})
        if row is None:
            raise HTTPException(404, "企业组织不存在或未开通当前应用")
        return row

    async def member(self, conn, tenant: int, user: int, *, lock: bool = False):
        locking = " FOR UPDATE" if lock and conn.dialect.name != "sqlite" else ""
        return await self.row(conn, """
            SELECT m.id, m.code, m.expire_time, u.company_id FROM base_user_org m
            JOIN base_user u ON u.user_id=m.user_id AND u.status=1
            WHERE m.org_id=:tenant AND m.user_id=:user
              AND (m.expire_time IS NULL OR m.expire_time>CURRENT_TIMESTAMP)
        """ + locking, {"tenant": tenant, "user": user})

    async def admin(self, conn, organization, app: int, user: int) -> bool:
        tenant = organization["id"]
        if not await self.member(conn, tenant, user):
            return False
        if organization["manager_id"] == user:
            return True
        return bool(await self.row(conn, """
            SELECT 1 AS allowed FROM base_role_user ru
            JOIN base_role r ON r.role_id=ru.role_id AND r.status=1
            WHERE ru.user_id=:user AND ru.tenant_id=:tenant AND ru.app_id=:app
              AND r.role_code IN ('tenant_admin','iot_admin')
        """, {"tenant": tenant, "app": app, "user": user}))

    async def role(self, conn, tenant: int, app: int, user: int, code: str):
        role = await self.row(conn, """
            SELECT role_id FROM base_role WHERE role_code=:code AND status=1
              AND (app_id=:app OR app_id IS NULL)
            ORDER BY CASE WHEN app_id=:app THEN 0 ELSE 1 END,role_id LIMIT 1
        """, {"app": app, "code": code})
        if not role:
            raise HTTPException(409, "当前应用未配置相应角色")
        params = {"tenant": tenant, "app": app, "user": user, "role": role["role_id"]}
        await conn.execute(text("""
            DELETE FROM base_role_user WHERE user_id=:user AND tenant_id=:tenant AND app_id=:app
              AND role_id IN (SELECT role_id FROM base_role WHERE role_code IN ('iot_viewer','iot_admin'))
        """), params)
        await conn.execute(text("""
            INSERT INTO base_role_user (id,user_id,role_id,app_id,tenant_id,create_time,update_time)
            VALUES (:id,:user,:role,:app,:tenant,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
        """), {**params, "id": secrets.randbits(62)})

    async def require_admin(self, conn, org, app, caller, platform):
        if not platform and not await self.admin(conn, org, app, caller):
            raise HTTPException(403, "只有当前组织的管理员可以管理成员")

    async def invite(self, tenant, app, issuer, *, username: str, mobile: str):
        code = secrets.token_urlsafe(32)
        expiry = _time() + timedelta(hours=24)
        async with self.transaction() as conn:
            org = await self.organization(conn, tenant, app, lock=True)
            await self.require_admin(conn, org, app, issuer, False)
            if mobile:
                accounts = (await conn.execute(text("""
                    SELECT DISTINCT u.user_id FROM base_user u
                    JOIN base_account a ON a.user_id=u.user_id AND a.account=u.mobile
                    WHERE a.account=:mobile AND a.account_type='mobile' AND a.status=1
                      AND u.status=1 AND u.close_time IS NULL
                    ORDER BY u.user_id LIMIT 2
                """), {"mobile": mobile})).mappings().all()
            else:
                accounts = (await conn.execute(text("""
                    SELECT user_id FROM base_user WHERE user_name=:username AND status=1
                    ORDER BY user_id LIMIT 2
                """), {"username": username})).mappings().all()
            if len(accounts) > 1 or (not accounts and not mobile):
                raise HTTPException(409, "账号不可邀请或已加入组织")
            invitee = accounts[0]["user_id"] if accounts else 0
            if invitee and await self.member(conn, tenant, invitee):
                raise HTTPException(409, "账号不可邀请或已加入组织")
            await conn.execute(text("""
                INSERT INTO base_organization_invite
                  (digest,tenant_id,app_id,invitee_id,issuer_id,expires_at,invitee_mobile_digest)
                VALUES (:digest,:tenant,:app,:invitee,:issuer,:expires,:mobile_digest)
            """), {"digest": _digest(code), "tenant": tenant, "app": app,
                   "invitee": invitee, "issuer": issuer, "expires": expiry,
                   "mobile_digest": _mobile_digest(code, mobile) if not invitee else None})
        return {"code": code, "expiresAt": expiry.isoformat() + "Z"}

    async def invitation(self, conn, digest, code, app, user, *, lock=False):
        locking = " FOR UPDATE" if lock and conn.dialect.name != "sqlite" else ""
        invite = await self.row(
            conn, "SELECT * FROM base_organization_invite WHERE digest=:digest" + locking, {"digest": digest}
        )
        mismatch = "邀请无效或与你当前登录的账号不匹配"
        if not invite or invite["app_id"] != app:
            raise HTTPException(404, mismatch)
        if invite["invitee_id"] != user:
            if invite["invitee_id"] != 0 or not invite["invitee_mobile_digest"]:
                raise HTTPException(404, mismatch)
            verified = await self.row(conn, """
                SELECT u.mobile FROM base_user u
                JOIN base_account a ON a.user_id=u.user_id AND a.account=u.mobile
                WHERE u.user_id=:user AND u.status=1 AND u.close_time IS NULL
                  AND a.account_type='mobile' AND a.status=1
                LIMIT 1
            """, {"user": user})
            if not verified or not hmac.compare_digest(
                invite["invitee_mobile_digest"], _mobile_digest(code, verified["mobile"])
            ):
                raise HTTPException(404, mismatch)
        if invite["accepted_at"] is None and datetime.fromisoformat(str(invite["expires_at"])) <= _time():
            raise HTTPException(410, "邀请已过期")
        return invite

    async def answer(self, code, app, user, *, accept=False):
        digest = _digest(code)
        async with self.transaction() as conn:
            invite = await self.invitation(conn, digest, code, app, user)
            tenant = invite["tenant_id"]
            org = await self.organization(conn, tenant, app, lock=accept)
            if accept:
                invite = await self.invitation(conn, digest, code, app, user, lock=True)
            current = await self.member(conn, tenant, user, lock=accept)
            if invite["accepted_at"] is not None and not current:
                raise HTTPException(410, "已退出或被移出，请使用新的邀请")
            if invite["accepted_at"] is None and not await self.admin(conn, org, app, invite["issuer_id"]):
                raise HTTPException(410, "邀请人已失去组织管理权限")
            if accept and invite["accepted_at"] is None:
                if not current:
                    params = {"id": secrets.randbits(62), "tenant": tenant, "user": user}
                    await conn.execute(text("""
                        DELETE FROM base_user_org WHERE user_id=:user AND org_id=:tenant
                          AND expire_time<=CURRENT_TIMESTAMP
                    """), params)
                    await conn.execute(text("""
                        INSERT INTO base_user_org (id,user_id,org_id,code,create_time,update_time)
                        VALUES (:id,:user,:tenant,'enterprise-invite',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
                    """), params)
                    await self.role(conn, tenant, app, user, INVITED_ROLE)
                await conn.execute(text("""
                    UPDATE base_organization_invite
                    SET accepted_at=:now, invitee_id=:user, invitee_mobile_digest=NULL
                    WHERE digest=:digest
                """), {"now": _time(), "user": user, "digest": digest})
            issuer = await self.row(conn, """
                SELECT nick_name, mobile, email FROM base_user WHERE user_id=:user
            """, {"user": invite["issuer_id"]})
            inviter_name = (issuer["nick_name"] or "").strip() if issuer else ""
            if issuer and inviter_name in (issuer["mobile"], issuer["email"]):
                inviter_name = ""
            return {
                "organizationId": str(tenant),
                "organizationName": org["org_name"],
                "joined": accept or bool(current),
                "inviterName": inviter_name,
                "invitedRole": INVITED_ROLE,
                "expiresAt": datetime.fromisoformat(str(invite["expires_at"])).isoformat() + "Z",
            }

    async def personal_workspace(self, conn, user, app):
        personal = await self.row(conn, """
            SELECT id FROM base_org WHERE manager_id=:user AND status=1
              AND org_type IN ('account','personal') AND (parent_id IS NULL OR parent_id=0)
            ORDER BY id LIMIT 1
        """, {"user": user})
        tenant = personal["id"] if personal else secrets.randbits(62)
        params = {"user": user, "tenant": tenant, "app": app}
        if not personal:
            await conn.execute(text("""
                INSERT INTO base_org (id,org_name,org_type,manager_id,org_code,status,level,create_time,update_time)
                VALUES (:tenant,'个人空间','account',:user,:code,1,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            """), {**params, "code": f"tenant-{tenant}"})
        existing = await self.row(conn, "SELECT id FROM base_user_org WHERE user_id=:user AND org_id=:tenant", params)
        if existing:
            await conn.execute(text("UPDATE base_user_org SET expire_time=NULL WHERE id=:id"), existing)
        else:
            await conn.execute(text("""
                INSERT INTO base_user_org (id,user_id,org_id,create_time,update_time)
                VALUES (:id,:user,:tenant,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            """), {**params, "id": secrets.randbits(62)})
        existing_app = await self.row(conn, "SELECT id,status FROM base_tenant_app WHERE tenant_id=:tenant AND app_id=:app", params)
        if existing_app is None:
            await conn.execute(text("""
                INSERT INTO base_tenant_app (id,tenant_id,app_id,status,create_time,update_time)
                VALUES (:id,:tenant,:app,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            """), {**params, "id": secrets.randbits(62)})
            await self.role(conn, tenant, app, user, "iot_admin")
        elif existing_app["status"] != 1:
            raise HTTPException(409, "个人空间已停用，请联系管理员恢复后退出")
        await conn.execute(text("""
            UPDATE base_user SET company_id=:tenant,department_id=NULL,update_time=CURRENT_TIMESTAMP WHERE user_id=:user
        """), params)

    async def change_member(self, tenant, app, caller, user, platform, *, role=None, leave=False):
        async with self.transaction() as conn:
            org = await self.organization(conn, tenant, app, lock=True)
            if not leave:
                await self.require_admin(conn, org, app, caller, platform)
            if org["manager_id"] == user:
                raise HTTPException(409, "组织拥有者不能退出、被移除或通过成员管理变更角色")
            current = await self.member(conn, tenant, user)
            if not current:
                raise HTTPException(404, "当前账号不是该组织的成员")
            if role is not None:
                if current["code"] != "enterprise-invite":
                    raise HTTPException(409, "此成员的角色请从现有账号管理修改")
                await self.role(conn, tenant, app, user, role)
                return False
            reauthenticate = current["company_id"] == tenant
            if reauthenticate:
                await self.personal_workspace(conn, user, app)
            params = {"tenant": tenant, "user": user}
            await conn.execute(text("""
                DELETE FROM base_organization_invite WHERE invitee_id=:user AND tenant_id=:tenant
            """), params)
            await conn.execute(text("DELETE FROM base_role_user WHERE user_id=:user AND tenant_id=:tenant"), params)
            await conn.execute(text("DELETE FROM base_user_org WHERE user_id=:user AND org_id=:tenant"), params)
            return reauthenticate

    async def current(self, tenant, app, user):
        async with self.engine.connect() as conn:
            org = await self.organization(conn, tenant, app)
            if not await self.member(conn, tenant, user):
                raise HTTPException(404, "当前账号不是该组织的成员")
            return {"owner": org["manager_id"] == user, "canLeave": org["manager_id"] != user,
                    "canManage": await self.admin(conn, org, app, user)}

    async def people(self, tenant, app, user, platform):
        async with self.engine.connect() as conn:
            org = await self.organization(conn, tenant, app)
            await self.require_admin(conn, org, app, user, platform)
            rows = (await conn.execute(text("""
                SELECT u.user_id,u.user_name,u.nick_name,m.code FROM base_user_org m
                JOIN base_user u ON u.user_id=m.user_id AND u.status=1
                WHERE m.org_id=:tenant AND (m.expire_time IS NULL OR m.expire_time>CURRENT_TIMESTAMP)
                ORDER BY u.user_name,u.user_id
            """), {"tenant": tenant})).mappings().all()
            return [{"id": str(row["user_id"]), "username": row["user_name"], "name": row["nick_name"],
                     "owner": org["manager_id"] == row["user_id"],
                     "administrator": await self.admin(conn, org, app, row["user_id"]),
                     "canChangeRole": row["code"] == "enterprise-invite"} for row in rows]


def build_organization_membership_router(engine, auth) -> APIRouter:
    router = APIRouter(prefix="/organization-memberships")
    membership = OrganizationMembership(engine)

    def manage(request, org):
        identity = request.state.identity
        if tenant_id(identity) != org:
            raise HTTPException(403, "请先切换到要管理的组织")
        return (*_caller(request), is_platform(identity))

    @router.post("/{org}/invites")
    async def create(org: int, request: Request, body: dict):
        app, caller, _ = manage(request, org)
        # The creator must be a member and still hold an organization role at acceptance.
        username = str(body.get("username") or "").strip()
        mobile = str(body.get("mobile") or "").strip()
        if (
            bool(username) == bool(mobile)
            or len(username) > 128
            or (mobile and not re.fullmatch(r"1[0-9]{10}", mobile))
        ):
            raise HTTPException(422, "请填写受邀账号或有效手机号")
        return ok(await membership.invite(org, app, caller, username=username, mobile=mobile))

    @router.get("/{org}/members")
    async def members(org: int, request: Request):
        return ok(await membership.people(org, *manage(request, org)))

    @router.get("/{org}/self")
    async def current(org: int, request: Request):
        return ok(await membership.current(org, *_caller(request)))

    @router.post("/preview")
    async def preview(request: Request, body: dict):
        return ok(await membership.answer(body.get("code"), *_caller(request)))

    @router.post("/accept")
    async def accept(request: Request, body: dict):
        return ok(await membership.answer(body.get("code"), *_caller(request), accept=True))

    @router.put("/{org}/members/{user}")
    async def update(org: int, user: int, request: Request, body: dict):
        app, caller, platform = manage(request, org)
        role = body.get("role")
        if role not in ("iot_viewer", "iot_admin"):
            raise HTTPException(422, "请选择组织成员或组织管理员")
        await membership.change_member(org, app, caller, user, platform, role=role)
        return ok()

    @router.delete("/{org}/members/{user}")
    async def remove(org: int, user: int, request: Request):
        app, caller, platform = manage(request, org)
        leave = caller == user
        await auth.consume_password_proof(
            request, "organization.leave" if leave else "organization.remove",
            str(org) if leave else f"{org}:{user}",
        )
        await membership.change_member(org, app, caller, user, platform, leave=leave)
        return ok()

    @router.delete("/{org}/self")
    async def leave(org: int, request: Request):
        app, user = _caller(request)
        await auth.consume_password_proof(request, "organization.leave", str(org))
        reauthenticate = await membership.change_member(org, app, user, user, False, leave=True)
        return ok({"reauthenticate": reauthenticate})

    return router
