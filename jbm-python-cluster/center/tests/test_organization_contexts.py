import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from jbm_cluster_py.platform.auth.repository import AuthRepository
from jbm_cluster_py.platform.center.modules.governance.application.service import GovernanceService
from jbm_cluster_py.platform.center.modules.governance.infrastructure.repository import SqlGovernanceRepository


@pytest.mark.asyncio
async def test_three_personal_and_three_enterprise_accounts_are_isolated(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("JBM_ORGANIZATION_CONTEXTS_ENABLED", "true")
    config = {"url": f"sqlite+aiosqlite:///{tmp_path / 'organizations.db'}"}
    repository = SqlGovernanceRepository(config)
    auth = AuthRepository(config)
    async with repository.engine.begin() as conn:
        for sql in (
            "CREATE TABLE base_org (id INTEGER, status INTEGER, parent_id INTEGER, org_name TEXT, org_type TEXT)",
            "CREATE TABLE base_user_org (user_id INTEGER, org_id INTEGER, expire_time TEXT, code TEXT)",
            "CREATE TABLE base_tenant_app (tenant_id INTEGER, app_id INTEGER, status INTEGER)",
            "CREATE TABLE base_role (role_id INTEGER, role_code TEXT, role_name TEXT, role_desc TEXT, status INTEGER, parent_id INTEGER, app_id INTEGER)",
            "CREATE TABLE base_role_user (user_id INTEGER, role_id INTEGER, app_id INTEGER, tenant_id INTEGER)",
            "CREATE TABLE base_operator_application (tenant_id INTEGER, app_id INTEGER, status INTEGER)",
            "CREATE TABLE base_tenant_delegation (id INTEGER, operator_tenant_id INTEGER, owner_tenant_id INTEGER, operator_user_id INTEGER, app_id INTEGER, status INTEGER, valid_from TEXT, valid_to TEXT, permission_codes TEXT, resource_types TEXT, data_scope TEXT)",
            "INSERT INTO base_org VALUES (1,1,NULL,'个人1','account'), (2,1,NULL,'个人2','account'), (3,1,NULL,'个人3','account'), (10,1,NULL,'企业A','enterprise'), (20,1,NULL,'企业B','enterprise'), (30,1,NULL,'企业C','enterprise')",
            "INSERT INTO base_tenant_app SELECT id,99,1 FROM base_org",
            "INSERT INTO base_user_org (user_id,org_id,expire_time) VALUES (11,1,NULL),(11,10,NULL),(11,20,NULL),(11,30,NULL),(12,2,NULL),(12,10,NULL),(12,30,NULL),(13,3,NULL),(21,10,NULL),(22,20,NULL),(23,30,NULL)",
            "INSERT INTO base_role VALUES (1,'super_admin','Root',NULL,1,NULL,NULL),(2,'tenant_admin','Administrator',NULL,1,NULL,99),(3,'iot_reader','Viewer',NULL,1,NULL,99),(4,'iot_operator','Operator',NULL,1,NULL,99)",
            "INSERT INTO base_role_user VALUES (11,1,99,NULL),(11,2,99,10),(11,3,99,20),(11,4,99,30),(12,4,99,10),(12,4,99,30),(21,2,99,10),(22,2,99,20),(23,2,99,30)",
            "INSERT INTO base_operator_application VALUES (30,99,1)",
        ):
            await conn.execute(text(sql))
        await conn.execute(text("""
            INSERT INTO base_tenant_delegation VALUES
            (1,30,20,11,99,1,NULL,'2099-01-01',:permissions,:resources,:b),
            (2,30,10,12,99,1,NULL,'2099-01-01',:permissions,:resources,:a),
            (3,30,10,NULL,99,1,NULL,'2099-01-01',:permissions,:resources,:a)
        """), {"permissions": json.dumps(["iot.platform.read", "iot.platform.operate"]),
               "resources": json.dumps(["device", "project"]),
               "a": json.dumps({"projectIds": [101], "organizationContext": True}),
               "b": json.dumps({"projectIds": [201], "organizationContext": True})})
    try:
        async def roles(user_id, org):
            return {row["role_code"] for row in await auth.user_roles(user_id, 99, org, scoped=True)}

        assert await roles(11, 10) == {"tenant_admin"}
        assert await roles(11, 20) == {"iot_reader"}
        assert await roles(11, 30) == {"iot_operator"}
        assert await roles(12, 10) == {"iot_operator"}
        assert await roles(13, 3) == set()
        assert await asyncio.gather(*(auth.organization_context(user, 99, org) for user, org in (
            (11, 20), (12, 30), (13, 20), (21, 10), (22, 10), (23, 30),
        ))) == [True, True, False, True, False, True]

        service = GovernanceService(repository)
        actor = {"userId": 11, "tenantId": 30, "appId": 99}
        direct = {**actor, "tenantId": 20}
        async def allowed(identity, owner, project, explicit=True):
            result = await service.check_delegation(
                identity, owner, "iot.platform.operate", "device",
                project_id=project, organization_context=explicit,
            )
            return result["allowed"]

        assert await allowed(actor, 20, 201)
        assert not await allowed(direct, 20, 201)
        assert not await allowed(actor, 20, 202)
        assert not await allowed(actor, 10, 101)
        assert not await allowed(actor, 20, 201, explicit=False)
        assert await allowed({**actor, "userId": 12}, 10, 101)
        assert not await allowed({**actor, "userId": 23}, 20, 201)
        choices = await service.organization_contexts(actor)
        assert {(row["actorTenantId"], row["resourceTenantId"]) for row in choices} == {
            ("10", "10"), ("20", "20"), ("30", "30"), ("30", "20"),
        }

        async with repository.engine.begin() as conn:
            await conn.execute(text("UPDATE base_tenant_delegation SET status=0 WHERE id=1"))
            await conn.execute(text("UPDATE base_user_org SET expire_time='2000-01-01' WHERE user_id=12 AND org_id=30"))
        assert not await allowed(actor, 20, 201)
        assert not await allowed({**actor, "userId": 12}, 10, 101)
        assert not await auth.organization_context(12, 99, 30)
    finally:
        await auth.engine.dispose()
        await repository.engine.dispose()
