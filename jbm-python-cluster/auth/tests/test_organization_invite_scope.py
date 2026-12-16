from pathlib import Path
from types import SimpleNamespace
from importlib.util import module_from_spec, spec_from_file_location

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from jbm_cluster_py.platform.auth.repository import SQLITE_DDL
from jbm_cluster_py.platform.center.modules.governance.application.organization_membership import (
    OrganizationMembership, _caller,
)

IOT = 1636962232823
BUILDING = 1805188141576134658


def test_only_explicit_zero_is_a_valid_user():
    def caller(**fields):
        return _caller(SimpleNamespace(state=SimpleNamespace(identity={"appId": IOT, **fields})))

    assert caller(userId=0) == caller(userId="0") == (IOT, 0)
    for fields in [{}, {"userId": None}, {"userId": False}, {"userId": -1},
                   {"userId": ""}, {"userId": "invalid"}, {"userId": 0, "credentialType": "api_key"}]:
        with pytest.raises(HTTPException) as exc:
            caller(**fields)
        assert exc.value.status_code == 403


def migrations(conn):
    folder = Path(__file__).resolve().parents[2] / "center/migrations/versions"
    with Operations.context(MigrationContext.configure(conn)):
        for revision in ("20261207_32", "20261210_34", "20261210_35"):
            spec = spec_from_file_location(revision, next(folder.glob(revision + "_*.py")))
            module = module_from_spec(spec)
            spec.loader.exec_module(module)
            module.upgrade()


@pytest.mark.asyncio
@pytest.mark.parametrize("source,target", [(BUILDING, IOT), (IOT, BUILDING)])
async def test_shared_link_needs_both_app_grants_and_only_grants_recipient_scope(source, target):
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            for ddl in SQLITE_DDL:
                await conn.execute(text(ddl))
            await conn.run_sync(migrations)
            await conn.execute(text("INSERT INTO base_org(id,org_name,org_type,status) VALUES (10,'Org','company',1)"))
            await conn.execute(text("""INSERT INTO base_user(user_id,user_name,company_id,status) VALUES
                (0,'admin',10,1),(2,'old',10,1),(3,'new',11,1),(4,'other',11,1),(5,'staff',10,1)"""))
            for app in (source, target, 123):
                await conn.execute(text("INSERT INTO base_tenant_app(tenant_id,app_id,status) VALUES (10,:app,1)"),
                                   {"app": app})
            await conn.execute(text("INSERT INTO base_role(role_id,role_code,status) VALUES (51,'tenant_admin',1)"))
            await conn.execute(text("""INSERT INTO base_role_user(user_id,tenant_id,role_id,app_id)
                VALUES (2,10,51,:source),(2,10,51,:target),(4,10,51,:source)"""), dict(source=source, target=target))

        service = OrganizationMembership(engine)
        assert (await service.current(10, source, 0)) == {"canLeave": False, "canManage": True, "owner": False}
        assert not (await service.current(10, source, 5))["canManage"]

        async def create(user):
            return await service.invite(10, source, user, mode="direct", username="", mobile="")

        for uid, status in ((4, 403), (5, 403), (2, 409)):
            with pytest.raises(HTTPException) as exc:
                await create(uid)
            assert exc.value.status_code == status
        async with engine.begin() as conn:
            assert not (await conn.scalar(text("SELECT COUNT(*) FROM base_organization_invite")))
            await conn.execute(text("INSERT INTO base_role(role_id,role_code,status) VALUES (52,'iot_viewer',1)"))
        code = (await create(2))["code"]
        phone = await service.invite(10, source, 2, username="", mobile="13900001234")
        with pytest.raises(HTTPException) as exc:
            await service.answer(phone["code"], source, 0)
        assert exc.value.status_code == 404
        direct = await service.invite(10, source, 2, username="new", mobile="")
        for invalid, app in ((code, 123), (direct["code"], target)):
            with pytest.raises(HTTPException) as exc:
                await service.answer(invalid, app, 3, accept=True)
            assert exc.value.status_code == 404
        assert (await service.answer(code, target, 2, accept=True))["joined"]
        for app in (target, source):
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE base_role_user SET tenant_id=12 WHERE app_id=:app"), {"app": app})
            with pytest.raises(HTTPException) as exc:
                await service.answer(code, target, 3, accept=True)
            assert exc.value.status_code == 410
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE base_role_user SET tenant_id=10 WHERE app_id=:app"), {"app": app})
        assert (await service.answer(code, target, 3, accept=True))["joined"]
        with pytest.raises(HTTPException) as exc:
            await service.answer(code, source, 4, accept=True)
        assert exc.value.status_code == 410
        async with engine.begin() as conn:
            assert (await conn.execute(text(
                "SELECT tenant_id,app_id,role_id FROM base_role_user WHERE user_id=3"
            ))).all() == [(10, target, 52)]
            await conn.execute(text("""INSERT INTO base_user_org(user_id,org_id,expire_time)
                VALUES (2,10,'2001-01-01')"""))
        with pytest.raises(HTTPException) as exc:
            await create(2)
        assert exc.value.status_code == 403
    finally:
        await engine.dispose()
