from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
from typing import Any
import os
import time
import logging

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from jbm_cluster_py.common.auth import install_bearer_openapi, request_authorization, request_source_ip, denied_audit_actor
from jbm_cluster_py.common.shared_session import session_request_id, valid_session_request_id
from jbm_cluster_py.common.admin_security import AdminAccessPolicy, source_ip, attach_audit_actor, UNSET_AUDIT_TENANT
from jbm_cluster_py.common.config import AppConfig
from jbm_cluster_py.common.errors import install_exception_handlers
from jbm_cluster_py.common.logging import configure_logging
from jbm_cluster_py.common.result import fail
from jbm_cluster_py.integrations.kafka import KafkaClient
from jbm_cluster_py.integrations.nacos import NacosRegistrar
from jbm_cluster_py.integrations.nacos import NacosDiscoveryClient
from jbm_cluster_py.integrations.telemetry import init_telemetry
from jbm_cluster_py.integrations.redis import RedisClient
from jbm_cluster_py.platform.center.modules.governance.application.request_access import RequestAccessService
from jbm_cluster_py.platform.center.modules.governance.application.organization_membership import build_organization_membership_router
from jbm_cluster_py.platform.center.modules.governance.api.router import build_governance_router
from jbm_cluster_py.platform.center.modules.governance.api.compatibility_router import build_compatibility_router
from jbm_cluster_py.platform.center.modules.governance.application.compatibility_service import CompatibilityService
from jbm_cluster_py.platform.center.modules.governance.application.service import GovernanceService
from jbm_cluster_py.platform.center.modules.governance.infrastructure.auth_client import CenterAuthClient
from jbm_cluster_py.platform.center.modules.governance.infrastructure.repository import (
    SqlGovernanceRepository,
)
from jbm_cluster_py.platform.center.modules.governance.infrastructure.crud_store import CrudStore
from jbm_cluster_py.platform.center.modules.governance.infrastructure.openapi_catalog import OpenApiCatalog
from jbm_cluster_py.platform.center.modules.governance.application.organization_notices import OrganizationNoticePublisher
from jbm_cluster_py.platform.center.feedback import build_feedback_router


def create_app(config: AppConfig | None = None) -> FastAPI:
    app_config = config or AppConfig.load(app="center")
    configure_logging()
    init_telemetry(app_config.telemetry)
    repository = SqlGovernanceRepository(app_config.database)
    nonce_redis = RedisClient(app_config.redis)
    notice_kafka = KafkaClient(app_config.kafka)
    notice_since = os.getenv("JBM_ORGANIZATION_NOTICE_SINCE")
    service = GovernanceService(repository, redis=nonce_redis)
    store = CrudStore(repository.engine)
    admin_policy = AdminAccessPolicy(app_config.get("jbm.admin-access", {}) or {})
    client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0), trust_env=False)
    discovery = NacosDiscoveryClient(app_config.nacos_discovery)
    compatibility = CompatibilityService(
        store,
        service,
        OpenApiCatalog(store, discovery, client),
        app_config.get("jbm.security.password-policy", {}) or {},
    )
    auth = CenterAuthClient(dict(app_config.get("jbm.center.security", {}) or {}), client)
    shared_session_config = dict(app_config.get("jbm.shared-session", {}) or {})
    read_url = os.getenv("JBM_SHARED_SESSION_READ_URL") or shared_session_config.get("read-url")
    session_reader = RedisClient({"enabled": True, "url": read_url}) if read_url else nonce_redis
    auth.configure_shared_session(session_reader, shared_session_config, repository.engine)
    access = RequestAccessService(repository, nonce_redis, auth)
    auth.access_checker = access.check
    registrar = NacosRegistrar(app_config.service_name, app_config.port, app_config.nacos_discovery)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> Any:
        app.state.config = app_config
        app.state.repository = repository
        app.state.service = service
        await repository.start()
        await nonce_redis.start()
        if session_reader is not nonce_redis:
            try:
                async with asyncio.timeout(2):
                    await session_reader.start()
            except (TimeoutError, OSError, RedisError) as exc:
                await session_reader.stop()
                logging.getLogger(__name__).warning("Shared session reader unavailable: %s", type(exc).__name__)
        await discovery.start()
        await registrar.start()
        publisher_task = None
        try:
            if notice_since and notice_kafka.enabled:
                publisher = OrganizationNoticePublisher(repository.engine, nonce_redis, notice_kafka, notice_since)
                publisher_task = asyncio.create_task(publisher.run())
            yield
        finally:
            if publisher_task:
                publisher_task.cancel()
                await asyncio.gather(publisher_task, return_exceptions=True)
            await notice_kafka.stop()
            await registrar.stop()
            await discovery.stop()
            await repository.stop()
            if session_reader is not nonce_redis:
                await session_reader.stop()
            await nonce_redis.stop()
            await client.aclose()

    openapi = app_config.openapi
    app = FastAPI(
        title=str(openapi.get("title") or "JBM Python Center"),
        description=str(openapi.get("description") or "Incremental Python replacement for JBM Center."),
        version=str(openapi.get("version") or "0.1.0"),
        docs_url=str(openapi.get("docs-url") or "/docs"),
        redoc_url=str(openapi.get("redoc-url") or "/redoc"),
        openapi_url=str(openapi.get("openapi-url") or "/openapi.json"),
        lifespan=lifespan,
    )
    auth.bind_app(app, profile=app_config.profile)
    from jbm_cluster_py.common.operation_audit import install_operation_audit
    install_operation_audit(app, app_config)
    @app.middleware("http")
    async def authenticate(request: Request, call_next: Any):
        if auth.is_public(request.url.path):
            request.state.identity = {}
            return await call_next(request)
        try:
            request.state.identity = await auth.authenticate_request(request, app_config.service_name)
            request.state.source_ip = source_ip(request.client.host if request.client else "", request.headers, admin_policy.proxies)
            admin_policy.require(request.state.identity, request.state.source_ip)
        except HTTPException as exc:
            response = JSONResponse(status_code=exc.status_code, content=fail(None, exc.detail, exc.status_code))
            if exc.status_code == 403:
                identity = await denied_audit_actor(auth,request)
                from jbm_cluster_py.common.operation_audit import record_denied_operation
                await record_denied_operation(app,request,identity,exc.status_code)
                return attach_audit_actor(response,identity)
            return response
        except PermissionError as exc:
            return JSONResponse(status_code=401, content=fail(None, str(exc), 401))
        except ConnectionError:
            return JSONResponse(
                status_code=503,
                content=fail(None, "认证服务不可用", 503),
            )
        marker = request_authorization.set(request.headers.get("Authorization", ""))
        source_marker = request_source_ip.set(request.state.source_ip)
        try:
            response = await call_next(request)
            return attach_audit_actor(response, request.state.identity, getattr(request.state, "audit_tenant_id", UNSET_AUDIT_TENANT))
        finally:
            request_authorization.reset(marker)
            request_source_ip.reset(source_marker)

    install_exception_handlers(app)

    @app.post("/security/authorize", include_in_schema=False)
    async def authorize_request(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(400, "非法请求")
        from ..modules.governance.application.control_grants import control_request_id
        trace = None
        request_id = valid_session_request_id(request.headers.get("X-Request-ID", ""))
        session_trace = session_request_id.set(request_id if os.getenv("JBM_SESSION_TIMING") == "1" else "")
        if (os.getenv("JBM_CONTROL_TIMING") == "1" and body.get("buildingControlAdmission") is True
                and request_id):
            trace = control_request_id.set(request_id)
            started = time.perf_counter()
        try:
            return {"success": True, "code": 200, "result": await access.check(body, request.headers.get("Authorization", ""))}
        except PermissionError as exc:
            raise HTTPException(401, str(exc)) from None
        except ConnectionError:
            raise HTTPException(503, "认证服务不可用") from None
        finally:
            session_request_id.reset(session_trace)
            if trace is not None:
                logging.getLogger(__name__).info("Control authorize request_id=%s total_ms=%.2f",
                    request_id, (time.perf_counter()-started)*1000)
                control_request_id.reset(trace)

    @app.get("/actuator/health")
    async def health() -> dict[str, Any]:
        database = await repository.health()
        return {
            "status": "UP" if database.get("ok") else "DOWN",
            "components": {"service": app_config.service_name, "database": database},
        }

    app.include_router(build_governance_router(service))
    app.include_router(build_organization_membership_router(repository.engine, auth))
    app.include_router(build_feedback_router(repository.engine, app_config.get("jbm.feedback", {}) or {}))
    app.include_router(build_compatibility_router(compatibility))
    install_bearer_openapi(app, auth.public_paths)
    return app
