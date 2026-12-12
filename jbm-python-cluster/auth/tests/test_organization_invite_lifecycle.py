import asyncio
import base64
import hashlib
import os
import uuid
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
import httpx
import pytest
from sqlalchemy import text

from jbm_cluster_py.platform.auth.main import create_app
from jbm_cluster_py.platform.auth.service import _hash_token
from jbm_cluster_py.platform.center.modules.governance.application.organization_membership import (
    build_organization_membership_router,
)
from jbm_cluster_py.platform.center.modules.governance.application.request_access import RequestAccessService
from jbm_cluster_py.platform.center.modules.governance.infrastructure.auth_client import CenterAuthClient
from test_auth_compat import auth_config, rsa_pair_base64, seed_database


@pytest.mark.asyncio
async def test_mobile_registration_invite_promotion_removal_and_logout(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'invite-lifecycle.db'}"
    public, private = rsa_pair_base64()
    await seed_database(url, public, private)
    config = auth_config(url)
    redis_url = os.environ.get("JBM_AUTH_TEST_REDIS_URL")
    if redis_url:
        config.raw["integrations"]["redis"] = {"enabled": True, "url": redis_url}
        config.raw["jbm"]["auth"].update({"cache-prefix": f"test:password-proof:{uuid.uuid4().hex}", "require-redis": True})
    auth_app = create_app(config)
    credentials = {"client_id": "JBM", "client_secret": "demo-secret"}
    password = "MobileReg@57test"
    auth_transport = httpx.ASGITransport(app=auth_app)
    async with auth_app.router.lifespan_context(auth_app), httpx.AsyncClient(
        transport=auth_transport, base_url="http://auth.test",
        headers={"User-Agent": "Mozilla/5.0 (Linux; Android 15) Mobile Safari/537.36"},
    ) as auth_http:
        def session(token, org=None):
            return {"Authorization": "Bearer " + token,
                    **({"X-Actor-Tenant-Id": str(org)} if org else {})}

        key = serialization.load_der_public_key(base64.b64decode(public))

        async def issue_proof(headers, action, target, secret=password):
            encrypted = base64.b64encode(key.encrypt(secret.encode(), padding.PKCS1v15())).decode()
            return await auth_http.post("/oauth2/password-proofs", headers=headers, json={
                "action": action, "target": str(target), "password": encrypted,
            })

        async def verified(headers, action, target, secret=password):
            response = await issue_proof(headers, action, target, secret)
            assert response.status_code == 200, response.json()
            data = response.json()["result"]
            assert data["expiresIn"] == 60
            ttl = await auth_app.state.auth_service.cache.remaining_ttl(
                "action-password-proof:" + _hash_token(data["verificationToken"]),
            )
            assert 0 < ttl <= 60
            return {**headers, "X-Password-Verification": data["verificationToken"]}

        async def login(username, secret=password):
            response = await auth_http.post("/oauth2/token", data={
                **credentials, "grant_type": "password", "username": username,
                "password": secret, "vcode": "9999",
            })
            assert response.status_code == 200 and "access_token" in response.json()
            return response.json()

        async def register(username):
            response = await auth_http.post("/oauth2/register", data={
                **credentials, "userName": username, "password": password, "vcode": "9999",
            })
            assert response.status_code == 200 and response.json()["success"]
            token = await login(username)
            info = await auth_http.get("/oauth2/userinfo", headers=session(token["access_token"]))
            return token, info.json()["result"]

        owner, owner_info = await register("fixture_enterprise_owner")
        new, new_info = await register("fixture_mobile_registration")
        other, _ = await register("fixture_wrong_account")
        org, user = int(owner_info["tenantId"]), int(new_info["userId"])
        repo = auth_app.state.repository
        migrations = Path(__file__).resolve().parents[2] / "center/migrations/versions"

        def upgrade(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for filename in ("20261207_32_organization_invites.py", "20261210_34_mobile_invites.py",
                                 "20261210_35_shared_organization_invites.py"):
                    spec = spec_from_file_location(filename[:-3], migrations / filename)
                    migration = module_from_spec(spec)
                    spec.loader.exec_module(migration)
                    migration.upgrade()

        async with repo.engine.begin() as conn:
            await conn.execute(text("UPDATE base_org SET org_type='enterprise',org_name='验证企业' WHERE id=:org"), {"org": org})
            await conn.execute(text("UPDATE base_user SET nick_name='邀请管理员' WHERE user_id=:user"),
                               {"user": int(owner_info["userId"])})
            await conn.execute(text("""
                INSERT INTO base_role(role_id,app_id,role_code,role_name,status)
                VALUES (81,1000,'iot_viewer','成员',1),(82,1000,'iot_admin','管理员',1)
            """))
            await conn.execute(text("""
                INSERT INTO base_authority(authority_id,app_id,authority,status)
                VALUES (81,1000,'iot.platform.read',1),(82,1000,'iot.platform.operate',1),
                       (83,1000,'iot.platform.admin',1),(84,1000,'MENU_iot_app_resources',1)
            """))
            await conn.execute(text("""
                INSERT INTO base_authority_role(role_id,authority_id)
                VALUES (81,81),(81,84),(82,81),(82,82),(82,83),(82,84)
            """))
            await conn.execute(text(
                "CREATE TABLE base_api (api_id INTEGER, service_id TEXT, path TEXT,"
                " request_method TEXT, status INTEGER, is_open INTEGER)"
            ))
            await conn.run_sync(upgrade)

        center = FastAPI()
        center_auth = CenterAuthClient({"enabled": True, "userinfo-url": "http://auth.test/oauth2/userinfo"}, auth_http)
        access = RequestAccessService(repo, None, center_auth)
        center_auth.access_checker = access.check

        @center.middleware("http")
        async def authorize(request: Request, call_next):
            if center_auth.is_public(request.url.path):
                return await call_next(request)
            try:
                request.state.identity = await center_auth.authenticate_request(request, "jbm-cluster-platform-center")
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
            return await call_next(request)

        center.include_router(build_organization_membership_router(repo.engine, center_auth))
        prefix = "/organization-memberships"
        owner_session = session(owner["access_token"], org)
        home_session = session(new["access_token"])
        org_session = session(new["access_token"], org)
        self_path = f"{prefix}/{org}/self"
        member_path = f"{prefix}/{org}/members/{user}"

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=center), base_url="http://center.test") as http:
            async def invite():
                response = await http.post(f"{prefix}/{org}/invites", headers=owner_session,
                                           json={"username": "fixture_mobile_registration"})
                assert response.status_code == 200
                return response.json()["result"]["code"]

            async def join(code):
                return await http.post(f"{prefix}/accept", headers=home_session, json={"code": code})

            async def permissions(headers):
                response = await auth_http.get("/oauth2/userinfo", headers=headers)
                assert response.status_code == 200
                return response.json()["result"]["permissions"]

            async def device_access(method, path):
                return await access.check(
                    {"service": "iot-platform", "method": method, "path": path,
                     "actorTenant": str(org), "tenant": str(org)},
                    home_session["Authorization"],
                )

            mobile = "10055550199"
            not_registered = await http.post(f"{prefix}/{org}/invites", headers=owner_session,
                                             json={"mobile": mobile})
            assert not_registered.status_code == 200
            mobile_code = not_registered.json()["result"]["code"]
            assert (await http.post(f"{prefix}/preview", json={"code": mobile_code})).status_code == 401
            public_preview = f"{prefix}/query-public-preview"
            targeted = await http.post(public_preview, json={"code": mobile_code})
            assert targeted.status_code == 200 and targeted.json()["result"] is None
            assert (await http.post(public_preview, json={"code": "not-an-invitation"})).status_code == 404
            assert (await http.post(public_preview, json={"code": "a" * 43})).status_code == 404
            assert (await http.post(f"{prefix}/preview", headers=session(other["access_token"]),
                                    json={"code": mobile_code})).status_code == 404
            assert (await http.post(f"{prefix}/accept", json={"code": mobile_code})).status_code == 401

            async def verify_phone_code(phone, code):
                return phone == mobile and code == "99999"

            auth_app.state.auth_service.verify_phone_code = verify_phone_code
            registered = await auth_http.post("/oauth2/token", data={
                **credentials, "grant_type": "password", "loginType": "SMS",
                "username": mobile, "password": "99999", "vcode": "9999",
            })
            assert registered.status_code == 200, registered.json()
            mobile_session = session(registered.json()["access_token"])
            preview = await http.post(f"{prefix}/preview", headers=mobile_session, json={"code": mobile_code})
            assert preview.json()["result"] == {
                "organizationId": str(org), "organizationName": "验证企业", "joined": False,
                "inviterName": "邀请管理员", "invitedRole": "iot_viewer",
                "expiresAt": not_registered.json()["result"]["expiresAt"],
            }
            joined = await http.post(f"{prefix}/accept", headers=mobile_session, json={"code": mobile_code})
            assert joined.json()["result"]["joined"] is True
            assert await permissions(session(registered.json()["access_token"], org)) == [
                "MENU_iot_app_resources", "iot.platform.read",
            ]
            assert (await http.post(f"{prefix}/accept", headers=session(other["access_token"]),
                                    json={"code": mobile_code})).status_code == 404

            shared = f"{prefix}/{org}/invites"
            queue = f"{prefix}/{org}/join-requests"
            other_session = session(other["access_token"])
            created = await http.post(shared, headers=owner_session, json={"mode": "direct", "role": "iot_admin"})
            assert created.status_code == 200
            payload = {"code": created.json()["result"]["code"]}
            visible = await http.post(public_preview, json=payload)
            assert visible.status_code == 200 and visible.headers["cache-control"] == "no-store"
            details = visible.json()["result"]
            assert set(details) == {"organizationName", "inviterName", "invitedRole", "expiresAt", "joinMode"}
            assert details["joinMode"] == "direct" and details["invitedRole"] == "iot_viewer"
            assert details["organizationName"] == created.json()["result"]["organizationName"]
            assert (await http.post(f"{prefix}/accept", json=payload)).status_code == 401
            assert (await http.post(f"{prefix}/preview", json=payload)).status_code == 401
            assert (await http.post(f"{prefix}/accept", headers=owner_session, json=payload)).json()["result"]["joined"]
            assert (await http.post(f"{prefix}/preview", headers=home_session,
                                    json=payload)).json()["result"]["joined"] is False
            racers = [other_session, home_session]
            attempts = await asyncio.gather(*(http.post(f"{prefix}/accept", headers=headers, json=payload)
                                               for headers in racers))
            assert sorted(reply.status_code for reply in attempts) == [200, 410]
            winner = next(index for index, reply in enumerate(attempts) if reply.status_code == 200)
            winner_headers = {**racers[winner], "X-Actor-Tenant-Id": str(org)}
            assert await permissions(winner_headers) == ["MENU_iot_app_resources", "iot.platform.read"]
            assert (await http.post(f"{prefix}/accept", headers=racers[winner], json=payload)).json()["result"]["joined"]
            assert (await http.post(f"{prefix}/preview", headers=racers[1-winner], json=payload)).status_code == 410
            assert (await http.post(public_preview, json=payload)).status_code == 410
            assert (await http.get(queue, headers=other_session)).status_code == 403
            assert (await http.get(queue, headers=owner_session)).json()["result"] == []
            assert (await http.post(f"{queue}/1/decision", headers=owner_session,
                                    json={"decision": "approved"})).status_code == 410
            leave = await verified(winner_headers, "organization.leave", org)
            assert (await http.delete(self_path, headers=leave)).status_code == 200
            for headers in racers:
                assert (await http.post(f"{prefix}/accept", headers=headers, json=payload)).status_code == 410

            legacy = await http.post(shared, headers=owner_session, json={"mode": "approval"})
            assert legacy.status_code == 200 and legacy.json()["result"]["joinMode"] == "direct"
            legacy_code = legacy.json()["result"]["code"]
            async with repo.engine.begin() as conn:
                await conn.execute(text(
                    "UPDATE base_organization_invite SET join_mode='approval' WHERE digest=:digest"
                ), {"digest": hashlib.sha256(legacy_code.encode()).hexdigest()})
            assert (await http.post(public_preview, json={"code": legacy_code})).status_code == 410
            assert (await http.post(f"{prefix}/accept", headers=other_session,
                                    json={"code": legacy_code})).status_code == 410

            code = await invite()
            preview = await http.post(f"{prefix}/preview", headers=home_session, json={"code": code})
            details = preview.json()["result"]
            assert (details["inviterName"], details["invitedRole"], details["joined"]) == ("邀请管理员", "iot_viewer", False)
            assert details["expiresAt"].endswith("Z")
            assert (await http.post(f"{prefix}/accept", headers=session(other["access_token"]), json={"code": code})).status_code == 404
            accepted = await asyncio.gather(join(code), join(code))
            assert all(response.status_code == 200 and response.json()["result"]["joined"] for response in accepted)
            assert await permissions(org_session) == ["MENU_iot_app_resources", "iot.platform.read"]
            assert (await device_access("GET", "/device/42/overview"))["allowed"]
            with pytest.raises(HTTPException) as viewer:
                await device_access("POST", "/device/42/properties/set")
            assert viewer.value.status_code == 403
            assert (await http.put(member_path, headers=org_session, json={"role": "iot_admin"})).status_code == 403
            assert (await http.put(member_path, headers=owner_session, json={"role": "iot_admin"})).status_code == 200
            assert await permissions(org_session) == [
                "MENU_iot_app_resources", "iot.platform.admin", "iot.platform.operate", "iot.platform.read",
            ]
            assert (await device_access("POST", "/device/42/properties/set"))["allowed"]
            assert (await auth_http.get("/oauth2/password-proofs/key", headers=owner_session)).json()["result"] == public
            owner_leave = await verified(owner_session, "organization.leave", org)
            assert (await http.delete(self_path, headers=owner_leave)).status_code == 409
            assert (await http.delete(member_path, headers=owner_session)).status_code == 403
            assert (await issue_proof(owner_session, "organization.remove", f"{org}:{user}", "wrong-password")).status_code == 403
            wrong_target = await verified(owner_session, "organization.remove", f"{org}:{user + 1}")
            assert (await http.delete(member_path, headers=wrong_target)).status_code == 403
            removal = await verified(owner_session, "organization.remove", f"{org}:{user}")
            different_login = session((await login("fixture_enterprise_owner"))["access_token"], org)
            assert (await http.delete(member_path, headers={
                **different_login, "X-Password-Verification": removal["X-Password-Verification"],
            })).status_code == 403
            owner_session = different_login
            removal = await verified(owner_session, "organization.remove", f"{org}:{user}")
            attempts = await asyncio.gather(*(http.delete(member_path, headers=removal) for _ in range(2)))
            assert sorted(response.status_code for response in attempts) == [200, 403]
            assert (await auth_http.get("/oauth2/userinfo", headers=org_session)).status_code == 403
            with pytest.raises(HTTPException) as removed:
                await device_access("POST", "/device/42/properties/set")
            assert removed.value.status_code == 403
            assert (await auth_http.get("/oauth2/userinfo", headers=home_session)).status_code == 200
            assert (await join(code)).status_code in (404, 410)

            assert (await join(await invite())).status_code == 200
            assert (await http.delete(self_path, headers=org_session)).status_code == 403
            leave = await verified(org_session, "organization.leave", org)
            assert (await http.delete(self_path, headers=leave)).json()["result"]["reauthenticate"] is False
            assert (await auth_http.get("/oauth2/userinfo", headers=org_session)).status_code == 403
            assert (await join(await invite())).status_code == 200
            assert (await http.put(member_path, headers=owner_session, json={"role": "iot_admin"})).status_code == 200
            assert (await http.get(self_path, headers=org_session)).json()["result"] == {
                "owner": False, "canLeave": True, "canManage": True,
            }
            leave = await verified(org_session, "organization.leave", org)
            assert (await http.delete(self_path, headers=leave)).status_code == 200
            assert (await auth_http.get("/oauth2/userinfo", headers=org_session)).status_code == 403

            assert (await join(await invite())).status_code == 200
            assert (await http.put(member_path, headers=owner_session, json={"role": "iot_admin"})).status_code == 200
            async with repo.engine.begin() as conn:
                await conn.execute(text("UPDATE base_user SET company_id=:org WHERE user_id=:user"), {"org": org, "user": user})
            enterprise_session = session((await login("fixture_mobile_registration"))["access_token"], org)
            leave = await verified(enterprise_session, "organization.leave", org)
            assert (await http.delete(self_path, headers=leave)).json()["result"]["reauthenticate"] is True
            new = await login("fixture_mobile_registration")
            home_session = session(new["access_token"])
            restored = (await auth_http.get("/oauth2/userinfo", headers=home_session)).json()["result"]
            assert restored["userId"] == new_info["userId"] and restored["tenantId"] == new_info["tenantId"]

        platform_admin = await login("admin", "admin123")
        token_id = _hash_token(new["access_token"])
        admin_session = session(platform_admin["access_token"])
        assert (await auth_http.delete(f"/online/kickout/{token_id}", headers=admin_session)).status_code == 403
        assert (await auth_http.delete(f"/online/logout/{token_id}", headers=admin_session)).status_code == 403
        assert (await auth_http.post("/online/expireImmediately", headers=admin_session, json={"tokenId": token_id})).status_code == 403
        assert (await auth_http.get("/oauth2/userinfo", headers=home_session)).status_code == 200
        kick = await verified(admin_session, "session.kick", token_id, "admin123")
        assert (await auth_http.delete(f"/online/kickout/{token_id}", headers=kick)).status_code == 200
        assert (await auth_http.delete(f"/online/kickout/{token_id}", headers=kick)).status_code == 403
        assert (await auth_http.get("/oauth2/userinfo", headers=home_session)).status_code == 401
        ended = await auth_http.get("/oauth2/session/status", headers=home_session)
        assert ended.status_code == 401 and ended.json()["session_reason"] == "kicked"
        assert "管理员强制下线" in ended.json()["message"]
        renewed = await auth_http.post("/oauth2/token", data={
            **credentials, "grant_type": "refresh_token", "refresh_token": new["refresh_token"],
        })
        assert renewed.status_code in (400, 401)
        assert renewed.json()["error"] == "invalid_grant" and "access_token" not in renewed.json()
        assert (await auth_http.get("/oauth2/userinfo", headers=session((await login("fixture_mobile_registration"))["access_token"]))).status_code == 200
