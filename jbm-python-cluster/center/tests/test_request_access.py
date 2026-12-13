import asyncio
import base64
import hashlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from jbm_cluster_py.common.api_access import signature_payload
from jbm_cluster_py.common.auth import UserInfoAuthClient
from jbm_cluster_py.platform.center.modules.governance.application.request_access import (
    RequestAccessService,
)


@pytest.mark.asyncio
async def test_bearer_identity_and_live_api_lookup_overlap_and_honor_route_status():
    catalog_started = asyncio.Event()
    auth_started = asyncio.Event()
    identity = {"userId": 42, "tenantId": 1, "username": "admin", "admin": True}
    route = {"api_id": 3, "status": 1}

    async def authenticate(token):
        auth_started.set()
        await catalog_started.wait()
        return identity

    async def api(*args):
        catalog_started.set()
        await auth_started.wait()
        return route

    service = RequestAccessService(None, None, SimpleNamespace(authenticate=authenticate))
    service.api = api
    request = {"service": "iot-platform", "method": "POST", "path": "/device/12/properties/set"}
    assert (await asyncio.wait_for(service.check(request, "Bearer user"), timeout=1))["allowed"]
    route["status"] = 0
    with pytest.raises(HTTPException, match="接口已停用"):
        await service.check(request, "Bearer user")

@pytest.mark.asyncio
async def test_iot_project_proof_checks_both_routes_with_one_identity(monkeypatch):
    cache = {}

    async def store(key, value, *, ex, nx):
        assert ex == 10 and nx
        cache[key] = value
        return True

    async def consume(key):
        return cache.pop(key, None)

    identity = {"userId": 42, "tenantId": 1, "username": "admin", "admin": True}
    authenticate = AsyncMock(return_value=identity)
    redis = SimpleNamespace(client=SimpleNamespace(set=store, getdel=consume))
    service = RequestAccessService(None, redis, SimpleNamespace(authenticate=authenticate))
    service.api = AsyncMock(return_value=None)
    decisions = []
    monkeypatch.setattr(
        "jbm_cluster_py.platform.center.modules.governance.application.request_access.authorize_api",
        lambda *args: decisions.append(args),
    )
    original = {"service": "iot-platform", "method": "POST", "path": "/device/12/properties/set",
                "buildingProject": {"tenant": "1", "project": "12"}}
    target = {"service": "smart-building-app", "method": "GET", "path": "/api/v1/building/project-scope",
              "query": "projectId=12", "tenant": "1"}
    result = await service.check(original, "Bearer user-token")
    proof = "Bearer " + result["projectScopeProof"]
    with pytest.raises(PermissionError):
        await service.check({**target, "path": "/api/v1/building/overview"}, proof)
    assert await service.check(target, proof) == {"allowed": True, "identity": identity}
    with pytest.raises(PermissionError):
        await service.check(target, proof)
    authenticate.assert_awaited_once_with("Bearer user-token")
    assert [args[:3] for args in decisions] == [
        ("iot-platform", "POST", "/device/12/properties/set"),
        ("smart-building-app", "GET", "/api/v1/building/project-scope"),
    ]
    result = await service.check(original, "Bearer user-token")
    with pytest.raises(PermissionError):
        await service.check({**target, "query": "projectId=13"}, "Bearer " + result["projectScopeProof"])


@pytest.mark.asyncio
async def test_control_admission_verifies_both_live_routes_with_one_identity():
    identity = {"userId": 42, "tenantId": 1, "username": "admin", "admin": True}
    authenticate = AsyncMock(return_value=identity)
    access = RequestAccessService(None, None, SimpleNamespace(authenticate=authenticate))
    access.api = AsyncMock(side_effect=[{"status": 1}, {"status": 1}])
    body = {"service": "iot-platform", "method": "POST", "path": "/device/12/properties/set",
            "tenant": "1", "project": "12", "buildingControlAdmission": True}
    assert await access.check(body, "Bearer user-token") == {"allowed": True, "identity": identity}
    authenticate.assert_awaited_once_with("Bearer user-token")
    assert [call.args[0] for call in access.api.await_args_list] == ["iot-platform", "smart-building-app"]

    access.api.side_effect = [{"status": 1}, {"status": 0}]
    with pytest.raises(HTTPException, match="接口已停用"):
        await access.check(body, "Bearer user-token")
    access.api.side_effect = [{"status": 1}]
    with pytest.raises(HTTPException) as delegated:
        await access.check({**body, "tenant": "2"}, "Bearer user-token")
    assert delegated.value.status_code == 409
    access.api.reset_mock(side_effect=True)
    access.api.side_effect = [{"status": 1}, {"status": 1}]
    assert await access.check({**body, "path": "/devices/properties/set"}, "Bearer user-token") == {
        "allowed": True, "identity": identity,
    }
    assert access.api.await_args_list[0].args == ("iot-platform", "POST", "/devices/properties/set")
    with pytest.raises(HTTPException) as unsupported:
        await access.check({**body, "path": "/devices/services/set"}, "Bearer user-token")
    assert unsupported.value.status_code == 403


class Nonces:
    def __init__(self):
        self.used = set()

    async def set(self, key, value, nx, ex):
        if key in self.used:
            return False
        self.used.add(key)
        return True


@pytest.fixture
async def signed_service():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = (
        private.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    statements = [
        "CREATE TABLE base_api(api_id INTEGER,service_id TEXT,path TEXT,request_method TEXT,status INTEGER,is_open INTEGER)",
        "CREATE TABLE base_app(app_id INTEGER,org_id INTEGER)",
        "CREATE TABLE base_developer(developer_id INTEGER,user_id INTEGER)",
        "CREATE TABLE base_user(user_id INTEGER,status INTEGER,company_id INTEGER)",
        "CREATE TABLE base_api_key(key_id INTEGER,api_key TEXT,app_id INTEGER,biz_app_id INTEGER,developer_id INTEGER,status INTEGER,revoke_time DATETIME,expire_time DATETIME,public_key TEXT)",
        "CREATE TABLE base_authority(authority_id TEXT,api_id INTEGER,status INTEGER,authority TEXT,app_id INTEGER,action_id INTEGER)",
        "CREATE TABLE base_authority_apikey(key_id INTEGER,authority_id TEXT,auth_status INTEGER,expire_time DATETIME)",
        "CREATE TABLE base_authority_action(authority_id TEXT,action_id INTEGER,expire_time DATETIME)",
        "INSERT INTO base_api VALUES(1,'iot-platform','/devices/{id}','GET',1,1)",
        "INSERT INTO base_api VALUES(2,'iot-platform','/devices/{id}','DELETE',1,1)",
        "INSERT INTO base_app VALUES(10,99)",
        "INSERT INTO base_developer VALUES(20,42)",
        "INSERT INTO base_user VALUES(42,1,7)",
        "INSERT INTO base_authority VALUES('a1',1,1,'API_read',10,NULL)",
        "INSERT INTO base_authority_apikey VALUES(30,'a1',1,NULL)",
    ]
    async with engine.begin() as conn:
        for sql in statements:
            await conn.execute(text(sql))
        await conn.execute(
            text("INSERT INTO base_api_key VALUES(30,'test-key',10,10,20,1,NULL,NULL,:public)"),
            {"public": public},
        )
    auth = SimpleNamespace(
        authenticate=AsyncMock(
            return_value={"userId": 42, "appId": 10, "tenantId": 7, "permissions": ["API_read"]}
        )
    )
    svc = RequestAccessService(
        SimpleNamespace(engine=engine), SimpleNamespace(client=Nonces()), auth
    )
    yield svc, private
    await engine.dispose()

@pytest.mark.asyncio
async def test_route_filter_preserves_dynamic_roots_and_specific_disabled_routes(signed_service):
    service, _ = signed_service
    async with service.repository.engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO base_api VALUES
              (3,'iot-platform','/{family}/all','GET',1,1),
              (4,'iot-platform','/group_1/all/','GET, POST',0,1),
              (5,'iot-platform','/groupX1/all','GET',1,1)
            """))
    specific = await service.api("iot-platform", "get", "/group_1/all/")
    assert (specific["api_id"], specific["status"]) == (4, 0)
    assert (await service.api("iot-platform", "GET", "/elsewhere/all"))["api_id"] == 3
    assert await service.api("iot-platform", "DELETE", "/group_1/all") is None



def proof(private, **changes):
    body = dict(
        service="iot-platform",
        method="GET",
        path="/devices/123",
        query="",
        bodyHash=hashlib.sha256(b"").hexdigest(),
        key="test-key",
        timestamp=str(int(time.time() * 1000)),
        nonce="0123456789abcdef",
        tenant="7",
        project="one",
    )
    body.update(changes)
    raw = signature_payload(
        body["service"],
        body["method"],
        body["path"],
        body["query"],
        body["bodyHash"],
        body["key"],
        body["timestamp"],
        body["nonce"],
        body["tenant"],
        body["project"],
    )
    body["signature"] = base64.b64encode(
        private.sign(raw, padding.PKCS1v15(), hashes.SHA256())
    ).decode()
    return body


@pytest.mark.asyncio
async def test_valid_signature_has_exact_api_grant_and_replay_is_atomic(signed_service):
    svc, private = signed_service
    body = proof(private)
    results = await asyncio.gather(svc.check(body, ""), svc.check(body, ""), return_exceptions=True)
    assert sum(isinstance(x, dict) and x["allowed"] for x in results) == 1
    assert sum(isinstance(x, HTTPException) and x.status_code == 401 for x in results) == 1
    with pytest.raises(HTTPException) as exc:
        await svc.check(proof(private, method="DELETE", nonce="differentnonce00"), "")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize('service,path', [('center', '/app'), ('job', '/sysJob/run'), ('logs', '/GatewayLogs/findLogs'), ('gateway', '/gateway/discovery/services'), ('center', '/internal/gateway/api')])
async def test_privileged_boundary_precedes_registered_bearer_and_signed_grants(signed_service, service, path):
    svc, private = signed_service
    async with svc.repository.engine.begin() as conn:
        await conn.execute(text('INSERT INTO base_api VALUES(3,:service,:path,\'GET\',1,1)'), {'service': service, 'path': path})
        await conn.execute(text("INSERT INTO base_authority VALUES('privileged',3,1,'API_read',10,NULL)"))
        await conn.execute(text("INSERT INTO base_authority_apikey VALUES(30,'privileged',1,NULL)"))
    with pytest.raises(HTTPException) as exc:
        await svc.check({'service': service, 'method': 'GET', 'path': path}, 'Bearer user')
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        await svc.check(proof(private, service=service, path=path), '')
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_document_boundary_precedes_registered_api_grants(signed_service):
    svc, private = signed_service
    async with svc.repository.engine.begin() as conn:
        await conn.execute(text("INSERT INTO base_api VALUES(3,'push','/openapi.json','GET',1,1)"))
        await conn.execute(text("INSERT INTO base_authority VALUES('doc',3,1,'API_read',10,NULL)"))
        await conn.execute(text("INSERT INTO base_authority_apikey VALUES(30,'doc',1,NULL)"))
    body = {"service": "push", "method": "GET", "path": "/openapi.json"}
    with pytest.raises(HTTPException) as exc:
        await svc.check(body, "Bearer user")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        await svc.check(proof(private, service="push", path="/openapi.json"), "")
    assert exc.value.status_code == 403
    svc.auth.authenticate.return_value = {"clientId": "gateway", "scope": "internal"}
    assert (await svc.check(body, "Bearer service"))["allowed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [{"bodyHash": "0" * 64}, {"tenant": "8"}, {"project": "other"}, {"timestamp": "1000000000000"}],
)
async def test_tampering_and_expired_proof_are_denied(signed_service, changed):
    svc, private = signed_service
    body = proof(private)
    body.update(changed)
    with pytest.raises(HTTPException):
        await svc.check(body, "")


@pytest.mark.asyncio
async def test_revocation_is_checked_for_existing_token_and_key(signed_service):
    svc, private = signed_service
    bearer = dict(service="iot-platform", method="GET", path="/devices/123")
    assert (await svc.check(bearer, "Bearer unchanged"))["allowed"]
    svc.auth.authenticate.return_value["permissions"] = []
    with pytest.raises(HTTPException) as exc:
        await svc.check(bearer, "Bearer unchanged")
    assert exc.value.status_code == 403
    async with svc.repository.engine.begin() as conn:
        await conn.execute(text("UPDATE base_api_key SET status=0"))
    with pytest.raises(HTTPException) as exc:
        await svc.check(proof(private), "")
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_http_headers_use_signature_guard_before_business_handler(signed_service):
    service, private = signed_service
    writes = []
    app = FastAPI()
    async with httpx.AsyncClient() as upstream:
        auth = UserInfoAuthClient({}, upstream)
        auth.access_checker = service.check

        @app.middleware("http")
        async def guard(request: Request, call_next):
            try:
                request.state.identity = await auth.authenticate_request(request, "iot-platform")
            except HTTPException as exc:
                return JSONResponse(status_code=exc.status_code, content={"message": exc.detail})
            return await call_next(request)

        @app.get("/devices/{device_id}")
        async def endpoint(device_id: int):
            writes.append(device_id)
            return {"device": device_id}

        body = proof(private)
        headers = {
            "X-App-Id": body["key"],
            "X-Timestamp": body["timestamp"],
            "X-Nonce": body["nonce"],
            "X-Signature": body["signature"],
            "X-Signature-Version": "2",
            "X-Tenant-Id": "7",
            "X-Project-Id": "one",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://terminal"
        ) as client:
            assert (await client.get("/devices/123", headers=headers)).status_code == 200
            assert (await client.get("/devices/123", headers=headers)).status_code == 401
            assert writes == [123]
            assert (
                await client.get("/devices/123", headers={"Authorization": "Bearer existing"})
            ).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("console", ["MENU_iot_app_console", "MENU_iot_console"])
async def test_mobile_building_reads_are_bound_to_the_request_not_the_session(console):
    identity = {"userId": 7, "tenantId": 88, "permissions": [
        console, "ACTION_iot.platform.read",
    ]}
    service = RequestAccessService(None, None, SimpleNamespace(authenticate=AsyncMock(return_value=identity)))
    service.api = AsyncMock(return_value=None)
    root = "/api/v1/building/"
    body = {"service": "smart-building-app", "method": "GET", "tenant": "88",
            "project": "42", "query": "projectId=42", "path": root + "master-data/projects"}
    for endpoint in ("master-data/projects", "master-data/device-bindings", "master-data/structures",
                     "operations/weather", "operations/summary"):
        query = "projectId=42" + ("&includeCost=false" if endpoint.endswith("summary") else "")
        result = await service.check(dict(body, path=root + endpoint, query=query), "Bearer test")
        assert result["allowed"] and result["identity"]["iotReadProject"] == "42"
        assert "iotReadProject" not in identity
    for change in ({"tenant": "89"}, {"project": "41"}, {"query": ""},
                   {"query": "projectId=42&projectId=42"}, {"query": "projectId=42&project_id=13"},
                   {"method": "POST"}, {"method": "DELETE"}, {"path": root + "master-data/projects/42"},
                   {"path": root + "operations/summary"}, {"path": root + "operations/trends"},
                   {"path": root + "operations/summary", "query": "projectId=42&includeCost=true"}):
        with pytest.raises(HTTPException) as denied:
            await service.check({**body, **change}, "Bearer test")
        assert denied.value.status_code == 403
    summary = dict(body, path=root + "operations/summary", query="includeCost=false&projectId=42")
    service.api.return_value = {"api_id": 3, "status": 1}
    assert (await service.check(summary, "Bearer test"))["identity"]["iotReadProject"] == "42"
    service.api.return_value = {"api_id": 3, "status": 0}
    with pytest.raises(HTTPException, match="接口已停用"):
        await service.check(summary, "Bearer test")
    with pytest.raises(HTTPException, match="接口已停用"):
        await service.check(body, "Bearer test")
    service.api.return_value = None
    for change in ({"userId": None}, {"permissions": ["MENU_iot_app_console"]},
                   {"permissions": ["iot.platform.read"]}, {"delegationId": "123"}):
        service.auth.authenticate.return_value = {**identity, **change}
        with pytest.raises(HTTPException) as denied:
            await service.check(body, "Bearer test")
        assert denied.value.status_code == 403
