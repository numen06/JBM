from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import asyncio
import hashlib
import logging
import os
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from jbm_cluster_py.common.api_access import metadata_path, normalized_path
from jbm_cluster_py.common.admin_security import AdminAccessPolicy, source_ip, attach_audit_actor, UNSET_AUDIT_TENANT
from jbm_cluster_py.common.shared_session import (
    SharedControlSession, control_revision, session_request_id, shared_session_mode, valid_session_request_id,
)

logger = logging.getLogger(__name__)
request_authorization: ContextVar[str] = ContextVar("jbm_request_authorization", default="")
request_source_ip: ContextVar[str] = ContextVar("jbm_request_source_ip", default="")


async def denied_audit_actor(auth, request):
    identity = getattr(request.state, "identity", None)
    if identity:
        return identity
    # Authorization can fail after a valid login. Verify the credential rather
    # than trusting caller-supplied actor headers or decoding an unsigned JWT.
    try:
        return await auth.authenticate(request.headers.get("authorization"))
    except (PermissionError, ConnectionError):
        return {}


class UserInfoAuthClient:
    def __init__(
        self,
        config: Mapping[str, Any],
        client: httpx.AsyncClient,
        *,
        default_public_paths: tuple[str, ...] = (),
    ) -> None:
        self.config = dict(config)
        self.client = client
        self.enabled = bool(self.config.get("enabled", True))
        self.userinfo_url = str(
            self.config.get("userinfo-url")
            or "http://jbm-cluster-platform-auth:5555/oauth2/userinfo"
        )
        paths = self.config.get("public-paths", default_public_paths)
        if not isinstance(paths, (tuple, list)) or any(
            not isinstance(p, str) or not p.startswith("/") or p == "/" or "*" in p
            for p in paths
        ):
            raise ValueError("匿名路径必须逐项声明，不能使用根路径或通配符")
        self.public_paths = tuple(p for p in paths if not metadata_path(p))
        self.document_paths: dict[str, str] = {}
        self.access_url = str(
            self.config.get("access-url")
            or os.getenv("JBM_API_ACCESS_URL")
            or "http://jbm-cluster-platform-center:7777/security/authorize"
        )
        self.access_checker = None
        self.shared_session_mode = "authority"
        self.shared_control_session = None
        self.shared_identity_engine = None
        self._managed_session = None

    def configure_shared_session(self, redis, config: Mapping[str, Any], engine=None) -> None:
        self.shared_session_mode = shared_session_mode(config)
        if self.shared_session_mode != "authority":
            self.shared_control_session = SharedControlSession(
                redis, self.client, self.userinfo_url.rsplit("/", 2)[0],
                prefix=str(os.getenv("JBM_SHARED_SESSION_PREFIX") or config.get("prefix") or "jbm:auth"),
            )
            self.shared_identity_engine = engine

    def configure_shared_reader(self, config: Mapping[str, Any] | None = None) -> bool:
        """Use a least-privilege reader for services that resolve identity directly."""
        settings = dict(config or {})
        if shared_session_mode(settings) == "authority":
            return False
        redis_file = os.getenv("JBM_SHARED_SESSION_READ_URL_FILE") or settings.get("read-url-file")
        revision_file = os.getenv("JBM_SHARED_SESSION_REVISION_URL_FILE") or settings.get("revision-url-file")
        redis_url = Path(redis_file).read_text().strip() if redis_file else (
            os.getenv("JBM_SHARED_SESSION_READ_URL") or settings.get("read-url")
        )
        revision_url = Path(revision_file).read_text().strip() if revision_file else (
            os.getenv("JBM_SHARED_SESSION_REVISION_URL") or settings.get("revision-url")
        )
        if not redis_url or not revision_url:
            # The normal HTTP resource authorization path already uses Center's shared reader.
            return False
        from redis.asyncio import Redis
        redis = Redis.from_url(redis_url, socket_connect_timeout=.10, socket_timeout=.12, max_connections=32)
        pool = {} if revision_url.startswith("sqlite") else {"pool_size": 4, "max_overflow": 4, "pool_timeout": .12}
        engine = create_async_engine(revision_url, pool_pre_ping=True, **pool)
        self._managed_session = redis, engine
        self.configure_shared_session(SimpleNamespace(client=redis), settings, engine)
        return True

    async def close_shared_reader(self) -> None:
        if self._managed_session is not None:
            redis, engine = self._managed_session
            self._managed_session = None
            await redis.aclose()
            await engine.dispose()

    def is_public(self, path: str) -> bool:
        if self.document_path(path) is not None:
            return False
        return any(
            path == item or (item.endswith("/") and path.startswith(item))
            for item in self.public_paths
        )

    def document_path(self, path: str) -> str | None:
        if metadata_path(path):
            return path
        for prefix, canonical in self.document_paths.items():
            if path.rstrip("/") == prefix or path.startswith(prefix + "/"):
                return canonical
        return None

    def bind_app(self, app: FastAPI, *, profile: str) -> None:
        """Keep configured documentation URLs inside the same non-overridable boundary."""
        if profile.lower() in {"prod", "production"} and not self.enabled:
            raise ValueError("生产环境不能关闭统一接口鉴权")
        for attribute, canonical in (
            ("openapi_url", "/openapi.json"), ("docs_url", "/docs"),
            ("redoc_url", "/redoc"), ("swagger_ui_oauth2_redirect_url", "/docs/oauth2-redirect"),
        ):
            path = getattr(app, attribute, None)
            if path:
                self.document_paths[normalized_path(path)] = canonical
        self.public_paths = tuple(p for p in self.public_paths if self.document_path(p) is None)

    async def authenticate(self, authorization: str | None, *, actor_tenant: str = "") -> dict[str, Any]:
        if not self.enabled:
            return {
                "userId": int(self.config.get("dev-user-id") or 1),
                "appId": int(self.config.get("dev-app-id") or 1000),
                "tenantId": int(self.config.get("dev-tenant-id") or 1),
                "admin": bool(self.config.get("dev-admin", True)),
            }
        value = str(authorization or "").strip()
        if not value.lower().startswith("bearer "):
            raise PermissionError("未提供访问令牌")
        candidate = None
        revoked = False
        result = "authority"
        started_at = time.perf_counter()
        if (
            self.shared_session_mode != "authority"
            and self.shared_control_session is not None
            and self.shared_identity_engine is not None
        ):
            try:
                async with asyncio.timeout(.15):
                    status, identity, revision = await self.shared_control_session.identity(value, actor_tenant=actor_tenant)
                    result = status
                    revoked = status == "revoked"
                    if status == "active":
                        if await control_revision(self.shared_identity_engine) == revision:
                            candidate = identity
                        else:
                            result = "policy_changed"
            except (TimeoutError, SQLAlchemyError):
                result = "validation_unavailable"
        shared_ms = (time.perf_counter() - started_at) * 1000
        trace_id = session_request_id.get()
        if candidate is not None and self.shared_session_mode == "redis":
            if trace_id:
                logger.info("User session request_id=%s source=redis shared_ms=%.2f", trace_id, shared_ms)
            return candidate
        if revoked and self.shared_session_mode == "redis":
            raise PermissionError("登录会话已失效")
        try:
            authority = await self._authenticate_authority(value, actor_tenant=actor_tenant)
        except (PermissionError, HTTPException):
            if candidate is not None:
                logger.warning("Shared user session shadow disagrees with Auth denial")
            raise
        finally:
            if trace_id:
                logger.info("User session request_id=%s source=rest shared_result=%s shared_ms=%.2f rest_ms=%.2f",
                            trace_id, result, shared_ms, (time.perf_counter()-started_at)*1000-shared_ms)
        if revoked or (candidate is not None and candidate != authority):
            logger.warning("Shared user session shadow disagrees with Auth")
        return authority

    async def _authenticate_authority(self, value: str, *, actor_tenant: str) -> dict[str, Any]:
        try:
            headers = {"Authorization": value}
            if actor_tenant:
                headers["X-Actor-Tenant-Id"] = actor_tenant
            if request_id := session_request_id.get():
                headers["X-Request-ID"] = request_id
            response = await self.client.get(self.userinfo_url, headers=headers)
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ConnectionError("认证服务不可用") from exc
        if response.status_code >= 500:
            raise ConnectionError("认证服务不可用")
        identity = body.get("result") or body.get("data")
        if actor_tenant and (response.status_code == 403 or
                isinstance(identity, dict) and str(identity.get("tenantId")) != actor_tenant):
            raise HTTPException(403, "当前账号没有此组织身份")
        if response.status_code >= 400 or not body.get("success") or not isinstance(identity, dict):
            raise PermissionError(str(body.get("message") or "访问令牌无效"))
        return identity

    async def authenticate_request(
        self, request: Request, service: str, *, building_project: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """Same Bearer contract for all terminals; API-key proofs use a separate credential path."""
        if not self.enabled:
            return await self.authenticate(request.headers.get("authorization"))
        cached = getattr(request.state, "jbm_access_identity", None)
        if cached is not None:
            return cached
        headers = request.headers
        tenants = {
            headers.get(k)
            for k in ("tenantId", "X-Tenant-Id", "X-Resource-Tenant-Id")
            if headers.get(k)
        }
        if len(tenants) > 1:
            raise HTTPException(403, "租户请求头不一致")
        authorization = headers.get("authorization", "")
        signed = bool(headers.get("X-Signature") or (headers.get("X-App-Id") and not authorization))
        actor_tenant = headers.get("X-Actor-Tenant-Id", "").strip()
        if actor_tenant and (signed or not headers.get("authorization", "").lower().startswith("bearer ")):
            raise HTTPException(403, "组织身份只能用于用户登录")
        if signed and authorization:
            raise HTTPException(401, "不能混用Bearer与API Key凭据")
        if not signed and not authorization:
            # Internal credentials only acquire service-only permissions, never impersonate a user.
            authorization = headers.get("X-Internal-Authorization", "")
        if not signed and not authorization.lower().startswith("bearer "):
            raise HTTPException(401, "未提供访问令牌")
        body = {
            "service": service,
            "method": request.method,
            "path": normalized_path(self.document_path(request.url.path) or request.url.path),
            "query": request.scope.get("query_string", b"").decode("ascii"),
            "tenant": headers.get("X-Resource-Tenant-Id") or headers.get("tenantId") or headers.get("X-Tenant-Id") or "",
            "project": headers.get("X-Project-Id") or "",
        }
        if actor_tenant:
            body["actorTenant"] = actor_tenant
        if signed:
            if headers.get("X-Signature-Version") != "2":
                raise HTTPException(401, "API Key请求必须使用带nonce的V2签名")
            raw = await request.body()
            body.update(
                key=headers.get("X-App-Id", ""),
                timestamp=headers.get("X-Timestamp", ""),
                nonce=headers.get("X-Nonce", ""),
                signature=headers.get("X-Signature", ""),
                bodyHash=hashlib.sha256(raw).hexdigest(),
            )
        if building_project is not None and not signed:
            body["buildingProject"] = {"tenant": building_project[0], "project": building_project[1]}
        try:
            if self.access_checker:
                result = await self.access_checker(body, authorization)
            else:
                outbound_headers = {"Authorization": authorization} if authorization else {}
                request_id = valid_session_request_id(
                    request.headers.get("X-Request-ID") or getattr(request.state, "request_id", "") or ""
                )
                if request_id:
                    outbound_headers["X-Request-ID"] = request_id
                response = await self.client.post(
                    self.access_url,
                    json=body,
                    headers=outbound_headers,
                )
                payload = response.json()
                if response.status_code in {401, 403}:
                    raise HTTPException(
                        response.status_code,
                        "访问凭据无效"
                        if response.status_code == 401
                        else "未获准访问此接口或执行此操作",
                    )
                if response.status_code >= 400:
                    raise HTTPException(503, "统一鉴权服务不可用")
                result = payload.get("result") or {}
            if result.get("allowed") is not True or not isinstance(result.get("identity"), dict):
                raise HTTPException(403, "未获准访问此接口")
            request.state.jbm_access_identity = result["identity"]
            if building_project is not None:
                request.state.jbm_project_proof = result.get("projectScopeProof")
            return result["identity"]
        except (httpx.HTTPError, ValueError, ConnectionError):
            raise HTTPException(503, "统一鉴权服务不可用") from None


def install_api_protection(
    app: FastAPI,
    config: Any,
    *,
    public_paths: tuple[str, ...] = ("/health", "/actuator/health", "/actuator/live"),
    protected_prefixes: tuple[str, ...] = (),
) -> None:
    """Resource-service middleware; direct service requests receive the same checks as gateway requests."""
    client = httpx.AsyncClient(timeout=10, trust_env=False)
    auth = UserInfoAuthClient(
        dict(config.get("jbm.api-access", {}) or {}), client, default_public_paths=public_paths
    )
    auth.configure_shared_reader(config.get("jbm.shared-session", {}) or {})
    auth.bind_app(app, profile=config.profile)
    admin_policy = AdminAccessPolicy(config.get("jbm.admin-access", {}) or {})
    from .operation_audit import install_operation_audit
    install_operation_audit(app, config)

    previous_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with previous_lifespan(application) as state:
            try:
                yield state
            finally:
                await auth.close_shared_reader()
                await client.aclose()

    app.router.lifespan_context = lifespan

    @app.middleware("http")
    async def protect(request: Request, call_next: Any):
        if auth.is_public(request.url.path) or (
            auth.document_path(request.url.path) is None
            and
            protected_prefixes
            and not any(
                request.url.path == p or request.url.path.startswith(p + "/")
                for p in protected_prefixes
            )
        ):
            return await call_next(request)
        try:
            request.state.identity = await auth.authenticate_request(request, config.service_name)
            request.state.source_ip = source_ip(
                request.client.host if request.client else "", request.headers, admin_policy.proxies
            )
            request.state.admin_source_allowed = admin_policy.require(request.state.identity, request.state.source_ip)
        except HTTPException as exc:
            response = JSONResponse(
                status_code=exc.status_code,
                content={
                    "success": False,
                    "code": exc.status_code,
                    "message": exc.detail,
                    "result": None,
                },
            )
            if exc.status_code == 403:
                identity = await denied_audit_actor(auth,request)
                from .operation_audit import record_denied_operation
                await record_denied_operation(app,request,identity,exc.status_code)
                return attach_audit_actor(response,identity)
            return response
        response = await call_next(request)
        return attach_audit_actor(response, request.state.identity, getattr(request.state, "audit_tenant_id", UNSET_AUDIT_TENANT))


def identity_user_id(identity: Mapping[str, Any]) -> int:
    if not isinstance(identity, Mapping):
        raise PermissionError("无效的登录信息")
    for key in ("userId", "user_id", "sub"):
        value = identity.get(key)
        if value is None:
            continue
        try:
            return int(str(value).split("::", 1)[0])
        except ValueError:
            continue
    raise PermissionError("登录信息缺少 userId")


def install_bearer_openapi(app: FastAPI, public_paths: tuple[str, ...]) -> None:
    original_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        schema = original_openapi()
        components = schema.setdefault("components", {})
        components.setdefault("securitySchemes", {})["bearerAuth"] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
        }
        components.setdefault("schemas", {})["JbmErrorResponse"] = {
            "type": "object",
            "required": ["code", "success", "message"],
            "properties": {
                "code": {"type": "integer"},
                "success": {"type": "boolean"},
                "message": {"type": "string"},
                "result": {},
            },
        }
        for path, path_item in schema.get("paths", {}).items():
            if any(
                path == item or (item.endswith("/") and path.startswith(item))
                for item in public_paths
            ):
                continue
            for method, operation in path_item.items():
                if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                    continue
                operation.setdefault("security", [{"bearerAuth": []}])
                responses = operation.setdefault("responses", {})
                for status, description in (("401", "未认证"), ("403", "无权限")):
                    responses.setdefault(
                        status,
                        {
                            "description": description,
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/JbmErrorResponse"}
                                }
                            },
                        },
                    )
        return schema

    app.openapi = openapi
