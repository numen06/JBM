"""Framework decision point using current identities and existing API/authority tables."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException
from redis.exceptions import RedisError
from sqlalchemy import text

from jbm_cluster_py.common.api_access import (
    authorize_api,
    is_platform,
    iot_rule,
    BUILDING_FAMILIES,
    BUILDING_READ_DEPENDENCIES,
    menu_codes,
    metadata_path,
    normalized_path,
    permission_codes,
    require_api_boundary,
    signature_payload,
    tenant_administration_api,
    tenant_audit_api,
)
from jbm_cluster_py.common.shared_session import session_request_id

logger = logging.getLogger(__name__)

PROJECT_SCOPE_PATH = "/api/v1/building/project-scope"
PROJECT_PROOF_PREFIX = "jbm-project-scope."

# Only the project views consumed by the IoT clients. Keep catalog policy,
# project membership and write permissions independent of this read grant.
_IOT_BUILDING_READS = {
    "/api/v1/building/master-data/structures": ("iot_resources", "iot_console"),
    "/api/v1/building/master-data/device-bindings": ("iot_resources", "iot_console"),
    "/api/v1/building/master-data/projects": ("iot_resources", "iot_console"),
    "/api/v1/building/operations/weather": ("iot_console",),
    "/api/v1/building/operations/summary": ("iot_console",),
}


def _iot_project_read(body, identity, path):
    menus = _IOT_BUILDING_READS.get(path)
    if not menus or not identity.get("userId") or is_platform(identity):
        return None
    codes = permission_codes(identity)
    if not all(group & codes for group in iot_rule(path, menus).read):
        return None
    # Preserve the full Web view if the actor already has its own building grant.
    family = path.removeprefix("/api/v1/building/")
    if family.startswith("operations/"):
        family = "operations"
    if codes & menu_codes(*BUILDING_FAMILIES[family], *BUILDING_READ_DEPENDENCIES.get(family, ())):
        return None
    tenant = str(body.get("tenant") or "")
    if not tenant.isdecimal() or tenant != str(identity.get("tenantId")) or identity.get("delegationId"):
        return None
    project = str(body.get("project") or "")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", project):
        return None
    query = parse_qs(str(body.get("query") or ""), keep_blank_values=True)
    if query.get("projectId") != [project] or "project_id" in query:
        return None
    if path.endswith("/summary") and query.get("includeCost") != ["false"]:
        return None
    return project


class RequestAccessService:
    def __init__(self, repository: Any, redis: Any, auth: Any):
        self.repository, self.redis, self.auth = repository, redis, auth
        self.fast_control_device = os.getenv("JBM_FAST_CONTROL_DEVICE", "")
        self.control_grants = None
        if self.fast_control_device:
            from .control_grants import ControlGrants
            self.control_grants = ControlGrants(repository.engine, auth, redis)

    async def api(self, service: str, method: str, path: str) -> dict[str, Any] | None:
        path, method = normalized_path(path), method.upper()
        root = "/" + path.lstrip("/").split("/", 1)[0]
        prefix = root.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "/%"
        async with self.repository.engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        # Keep parameterized routes anywhere in the path, including
                        # disabled rules that may override a more general grant.
                        text("""
                            SELECT api_id, path, request_method, status, is_open
                            FROM base_api WHERE service_id=:service
                              AND (path=:root OR path LIKE :prefix ESCAPE '!' OR path LIKE '%{%')
                            """),
                        {"service": service, "root": root, "prefix": prefix},
                    )
                )
                .mappings()
                .all()
            )
        matched = []
        for row in rows:
            pattern = str(row.get("path") or "")
            if not pattern.startswith("/"):
                continue
            expression = re.sub(r"\\\{[^}]+\\\}", r"[^/]+", re.escape(pattern.rstrip("/")))
            methods = {x.strip().upper() for x in str(row.get("request_method") or "").split(",")}
            if method in methods and re.fullmatch(expression, path):
                matched.append(dict(row))
        return (
            max(matched, key=lambda row: len(re.sub(r"\{[^}]+\}", "", row["path"])))
            if matched
            else None
        )

    async def check(self, body: dict[str, Any], authorization: str) -> dict[str, Any]:
        if body.get("buildingControlAdmission") is True:
            return await self._control_admission(body, authorization)
        return await self._check_route(body, authorization)

    async def _control_admission(self, body: dict[str, Any], authorization: str) -> dict[str, Any]:
        path, tenant, project = (str(body.get(key) or "") for key in ("path", "tenant", "project"))
        token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        if (
            (body.get("service"), body.get("method")) != ("iot-platform", "POST")
            or not (path == "/devices/properties/set"
                    or re.fullmatch(r"/device/[1-9][0-9]{0,18}/properties/set", path))
            or not all(re.fullmatch(r"[1-9][0-9]{0,18}", value) for value in (tenant, project))
            or body.get("query") or body.get("key") or body.get("actorTenant")
            or not token or token.startswith(PROJECT_PROOF_PREFIX)
        ):
            raise HTTPException(403, "控制准入请求无效")
        async def load():
            return await self._check_control_routes(path, tenant, project, authorization)

        if self.control_grants and path == f"/device/{self.fast_control_device}/properties/set":
            return await self.control_grants.resolve(authorization, (tenant, project, path), load)
        return await load()

    async def _check_control_routes(self, path, tenant, project, authorization):
        control = {"service": "iot-platform", "method": "POST", "path": path, "tenant": tenant, "project": project}
        scope = {"service": "smart-building-app", "method": "GET", "path": PROJECT_SCOPE_PATH,
                 "query": "projectId=" + project, "tenant": tenant}
        catalogs = [asyncio.create_task(self.api(row["service"], row["method"], row["path"]))
                    for row in (control, scope)]
        checks = []
        try:
            identity = await self.auth.authenticate(authorization)
            if tenant != str(identity.get("tenantId") or identity.get("companyId") or ""):
                raise HTTPException(409, "跨组织控制使用完整授权流程")
            checks = [asyncio.create_task(self._check_route(row, authorization, verified_identity=identity,
                                                            catalog_task=catalog))
                      for row, catalog in zip((control, scope), catalogs)]
            control_result, _ = await asyncio.gather(*checks)
            return control_result
        finally:
            for task in checks + catalogs:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*checks, *catalogs, return_exceptions=True)

    async def _check_route(
        self, body: dict[str, Any], authorization: str, *, verified_identity: dict[str, Any] | None = None,
        catalog_task: asyncio.Task | None = None,
    ) -> dict[str, Any]:
        service = str(body.get("service") or "")
        method = str(body.get("method") or "").upper()
        path = normalized_path(str(body.get("path") or ""))
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", service) or method not in {
            "GET",
            "HEAD",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
            "OPTIONS",
        }:
            raise HTTPException(403, "非法接口标识")
        token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        actor_tenant = str(body.get("actorTenant") or "")
        if actor_tenant and (body.get("key") or token.startswith(PROJECT_PROOF_PREFIX)
                or not re.fullmatch(r"[1-9][0-9]{0,18}", actor_tenant)):
            raise HTTPException(403, "组织身份无效")
        actor_context = {"actor_tenant": actor_tenant} if actor_tenant else {}
        project_proof = token.startswith(PROJECT_PROOF_PREFIX)
        if project_proof and (body.get("key") or (service, method, path) != ("smart-building-app", "GET", PROJECT_SCOPE_PATH)):
            raise PermissionError("项目校验凭据仅用于项目归属查询")
        if metadata_path(path):
            if body.get("key"):
                raise HTTPException(403, "API Key不能访问内部接口文档")
            identity = await self.auth.authenticate(authorization, **actor_context)
            authorize_api(service, method, path, identity)
            return {"allowed": True, "identity": identity}
        if body.get("key"):
            return await self.signed(body, await self.api(service, method, path))
        # Check the current route while verifying the credential. Both must pass.
        started = time.perf_counter()
        catalog = catalog_task if catalog_task is not None else asyncio.create_task(self.api(service, method, path))
        try:
            if verified_identity is not None:
                identity = verified_identity
            elif project_proof:
                identity = await self.consume_project_proof(body, service, method, path, token)
            else:
                identity = await self.auth.authenticate(authorization, **actor_context)
            identity_at = time.perf_counter()
            api = await catalog
        finally:
            if not catalog.done():
                catalog.cancel()
            await asyncio.gather(catalog, return_exceptions=True)
        organization_project_read = False
        if actor_tenant and service == "smart-building-app":
            target = str(body.get("tenant") or actor_tenant)
            if target != actor_tenant:
                if method != "GET" or path != PROJECT_SCOPE_PATH or not re.fullmatch(r"[1-9][0-9]{0,18}", target):
                    raise HTTPException(403, "委托身份仅可读取获授权的项目")
                requested = parse_qs(str(body.get("query") or "")).get("projectId", [])
                if requested and (len(requested) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", requested[0])):
                    raise HTTPException(403, "请选择有效项目")
                delegation = await self.repository.find_tenant_delegation(
                    int(target), int(actor_tenant), int(identity["userId"]), int(identity["appId"]),
                    "iot.platform.read", "project",
                    project_id=int(requested[0]) if requested else None, organization_context=True,
                )
                if not delegation:
                    raise HTTPException(403, "当前委托未授权读取此项目")
                identity = {**identity, "resourceTenantId": target,
                            "delegationId": delegation["id"], "dataScope": delegation["dataScope"]}
                organization_project_read = "iot.platform.read" in permission_codes(identity)
            elif method == "GET" and path == PROJECT_SCOPE_PATH:
                organization_project_read = "iot.platform.read" in permission_codes(identity)
        require_api_boundary(service, path, identity)
        self.require_recent_authentication(service, method, path, identity)
        # The building dashboard also has a registered cost-bearing Web API.
        # The separate IoT projection only admits an explicit cost-free GET.
        view = None
        if (service == "smart-building-app" and method == "GET"
                and (api is None or path == "/api/v1/building/operations/summary")):
            view = _iot_project_read(body, identity, path)
        if api is not None:
            if api.get("status") != 1:
                raise HTTPException(403, "接口已停用")
            policy_grants_access = (
                is_platform(identity)
                or organization_project_read
                or view is not None
                or tenant_administration_api(service, method, path, identity)
                or tenant_audit_api(service, method, path, identity)
            )
            if not policy_grants_access:
                async with self.repository.engine.connect() as conn:
                    authorities = await conn.execute(
                        text(
                            """
                            SELECT authority FROM base_authority
                            WHERE api_id=:api AND status=1 AND (app_id IS NULL OR app_id=:app)
                            UNION
                            SELECT aa.authority FROM base_authority_action link
                            JOIN base_authority ap ON ap.authority_id=link.authority_id
                            JOIN base_authority aa ON aa.action_id=link.action_id
                            WHERE ap.api_id=:api AND ap.status=1 AND aa.status=1
                              AND (aa.app_id IS NULL OR aa.app_id=:app)
                              AND (link.expire_time IS NULL OR link.expire_time>CURRENT_TIMESTAMP)
                            """
                        ),
                        {"api": api["api_id"], "app": identity.get("appId")},
                    )
                    if not set(authorities.scalars()) & permission_codes(identity):
                        raise HTTPException(403, "未获准调用此API")
        elif not organization_project_read and view is None:
            authorize_api(service, method, path, identity)
        if view is not None:
            # Request-local only. Never put the selected project into shared identity.
            identity = {**identity, "iotReadProject": view}
        if actor_tenant and service == "iot-platform":
            await self.require_scoped_feature(identity, path, str(body.get("tenant") or actor_tenant))
        result = {"allowed": True, "identity": identity}
        if not token.startswith(PROJECT_PROOF_PREFIX) and service == "iot-platform" and method == "POST":
            proof = await self.issue_project_proof(body.get("buildingProject"), identity)
            if proof:
                result["projectScopeProof"] = proof
        if request_id := session_request_id.get():
            logger.info("API authorization request_id=%s service=%s identity_ms=%.2f total_ms=%.2f reused_identity=%s",
                        request_id, service, (identity_at-started)*1000,
                        (time.perf_counter()-started)*1000, verified_identity is not None)
        return result

    async def require_scoped_feature(self, identity: dict[str, Any], path: str, target: str) -> None:
        if path.startswith("/air-conditioning/"):
            accepted = {"iot.vrf", "vrf_demo"}
        elif path.startswith(("/streetlight/", "/streetlight-areas/")):
            accepted = {"iot.streetlight"}
        else:
            return
        if not re.fullmatch(r"[1-9][0-9]{0,18}", target):
            raise HTTPException(403, "未选择有效模块归属组织")
        app = int(identity["appId"])
        if target != str(identity["tenantId"]):
            rows = await self.repository.list_tenant_features(int(target), app)
            codes = {row["featureCode"] for row in rows}
        else:
            from .access import is_tenant_admin
            codes = set(await self.repository.effective_user_features(
                int(identity["userId"]), int(target), app, is_tenant_admin(identity),
            ))
        if not accepted & codes:
            raise HTTPException(403, "当前组织或账号未开通此模块")

    async def issue_project_proof(self, scope: Any, identity: dict[str, Any]) -> str | None:
        if not isinstance(scope, dict) or self.redis.client is None:
            return None
        tenant, project = str(scope.get("tenant") or ""), str(scope.get("project") or "")
        if not re.fullmatch(r"[0-9]{1,19}", tenant) or not re.fullmatch(r"[0-9]{1,19}", project):
            return None
        if tenant != str(identity.get("tenantId") or identity.get("companyId") or "") and not is_platform(identity):
            # Cross-tenant delegated requests retain their existing delegated credential path.
            return None
        proof = PROJECT_PROOF_PREFIX + secrets.token_urlsafe(32)
        key = "jbm:building-project:" + hashlib.sha256(proof.encode()).hexdigest()
        try:
            stored = await self.redis.client.set(
                key, json.dumps({"tenant": tenant, "project": project, "identity": identity}), ex=10, nx=True,
            )
        except RedisError as exc:
            raise ConnectionError("项目校验凭据服务不可用") from exc
        return proof if stored else None

    async def consume_project_proof(
        self, body: dict[str, Any], service: str, method: str, path: str, token: str,
    ) -> dict[str, Any]:
        if (service, method, path) != ("smart-building-app", "GET", PROJECT_SCOPE_PATH) or body.get("key"):
            raise PermissionError("项目校验凭据仅用于项目归属查询")
        if not re.fullmatch(r"jbm-project-scope\.[A-Za-z0-9_-]{43}", token):
            raise PermissionError("项目校验凭据无效")
        if self.redis.client is None:
            raise ConnectionError("项目校验凭据服务不可用")
        key = "jbm:building-project:" + hashlib.sha256(token.encode()).hexdigest()
        try:
            value = await self.redis.client.getdel(key)
        except RedisError as exc:
            raise ConnectionError("项目校验凭据服务不可用") from exc
        if value is None:
            raise PermissionError("项目校验凭据已使用或已过期")
        scope = json.loads(value)
        if (body.get("tenant") != scope["tenant"] or
                parse_qs(str(body.get("query") or ""), keep_blank_values=True) != {"projectId": [scope["project"]]}):
            raise PermissionError("项目校验凭据与当前请求不一致")
        return scope["identity"]

    @staticmethod
    def require_recent_authentication(service: str, method: str, path: str, identity: dict[str, Any]) -> None:
        if method in {"GET", "HEAD", "OPTIONS"} or path.rsplit("/", 1)[-1].lower() in {"pagelist", "list", "tree", "model", "root", "check", "query"}:
            return
        sensitive = bool(
            ("center" in service and re.search(r"/(user|baseUser|account|baseAccount|role|baseRole|authority|baseAuthority|grant|delegations|baseTenantApp)(/|$)", path))
            or ("center" in service and method in {"POST", "PUT", "PATCH"}
                and re.match(r"/organization-memberships/\d+/(invites|members)(/|$)", path)
                and not (method == "POST" and re.fullmatch(r"/organization-memberships/\d+/invites/?", path)))
            or re.search(r"/(batch[^/]*|bulk[^/]*)(/|$)", path, re.I)
            or re.search(r"/air-conditioning/automation/(scenes|policies)/[^/]+/(execute|run)$", path)
        )
        if sensitive and identity.get("userId") is not None:
            auth_time = int(identity.get("authTime") or 0)
            if not auth_time or time.time() - auth_time >= int(identity.get("recentAuthSeconds") or 600):
                raise HTTPException(401, "此敏感操作需要重新验证身份，请重新登录后再试")

    async def signed(self, body: dict[str, Any], api: dict[str, Any] | None) -> dict[str, Any]:
        if api is None or api.get("status") != 1 or api.get("is_open") != 1:
            raise HTTPException(403, "接口未向API Key开放")
        nonce, stamp = str(body.get("nonce") or ""), str(body.get("timestamp") or "")
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce)
            or not re.fullmatch(r"[0-9]{13}", stamp)
            or abs(time.time() - int(stamp) / 1000) > 300
        ):
            raise HTTPException(401, "签名时间或nonce无效")
        key = str(body["key"])
        async with self.repository.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            "SELECT k.*, u.company_id AS owner_tenant, d.user_id AS owner_user, u.status AS owner_status FROM base_api_key k JOIN base_app a ON a.app_id=COALESCE(k.biz_app_id,k.app_id) JOIN base_developer d ON d.developer_id=k.developer_id JOIN base_user u ON u.user_id=d.user_id WHERE k.api_key=:key"
                        ),
                        {"key": key},
                    )
                )
                .mappings()
                .first()
            )
            if (
                not row
                or row.get("status") != 1
                or row.get("owner_status") != 1
                or row.get("revoke_time")
                or (row.get("expire_time") and row["expire_time"] <= datetime.now())
            ):
                raise HTTPException(401, "API Key无效或已停用")
            granted = (
                await conn.execute(
                    text(
                        "SELECT 1 FROM base_authority_apikey g JOIN base_authority a ON a.authority_id=g.authority_id WHERE g.key_id=:key AND a.api_id=:api AND a.status=1 AND (g.auth_status IS NULL OR g.auth_status=1) AND (g.expire_time IS NULL OR g.expire_time>CURRENT_TIMESTAMP) LIMIT 1"
                    ),
                    {"key": row["key_id"], "api": api["api_id"]},
                )
            ).first()
        if not granted:
            raise HTTPException(403, "API Key未获得此API授权")
        if not row.get("owner_tenant") or int(row["owner_tenant"]) <= 0:
            raise HTTPException(403, "API Key开发者未绑定数据租户")
        tenant = str(body.get("tenant") or "")
        if tenant and tenant != str(row["owner_tenant"]):
            raise HTTPException(403, "API Key不能切换数据租户")
        payload = signature_payload(
            str(body["service"]),
            str(body["method"]),
            str(body["path"]),
            str(body.get("query") or ""),
            str(body.get("bodyHash") or ""),
            key,
            stamp,
            nonce,
            tenant,
            str(body.get("project") or ""),
        )
        try:
            encoded = str(row.get("public_key") or "").encode()
            public = (
                serialization.load_pem_public_key(encoded)
                if b"BEGIN" in encoded
                else serialization.load_der_public_key(base64.b64decode(encoded, validate=True))
            )
            if not isinstance(public, rsa.RSAPublicKey) or public.key_size < 2048:
                raise ValueError("unsafe key")
            public.verify(
                base64.b64decode(str(body.get("signature") or ""), validate=True),
                payload,
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except Exception:
            raise HTTPException(401, "请求签名无效") from None
        if self.redis.client is None:
            raise HTTPException(503, "防重放存储不可用")
        replay = hashlib.sha256((key + ":" + nonce).encode()).hexdigest()
        if not await self.redis.client.set("jbm:request-nonce:" + replay, "1", nx=True, ex=610):
            raise HTTPException(401, "重复的签名请求")
        identity = {
            "userId": row["owner_user"],
            "appId": row.get("biz_app_id") or row.get("app_id"),
            "tenantId": row["owner_tenant"],
            "clientId": key,
            "credentialType": "api_key",
            "permissions": [],
            "roles": [],
        }
        require_api_boundary(str(body.get("service") or ""), str(body.get("path") or ""), identity)
        return {
            "allowed": True,
            "identity": identity,
        }
