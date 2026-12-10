import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from jbm_cluster_py.platform.center.modules.governance.application.control_grants import ControlGrants


@pytest.mark.asyncio
async def test_cached_decision_tracks_commits_session_and_scope():
    path = next((Path(__file__).parents[1] / "migrations/versions").glob("20261209_33_*.py"))
    spec = importlib.util.spec_from_file_location("policy_revision", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_async_engine("sqlite+aiosqlite://")
    session = AsyncMock()
    grants = ControlGrants(engine, SimpleNamespace(validate_control_session=session))
    load = AsyncMock(return_value={"allowed": True})
    scope = ("1", "12", "/device/3/properties/set")
    async def resolve(key="Bearer test", target=scope):
        return await grants.resolve(key, target, load)
    try:
        async with engine.begin() as conn:
            for table in migration.TABLES:
                await conn.execute(text(f"CREATE TABLE {table}(expire_time DATETIME)"))
            def install(connection):
                with Operations.context(MigrationContext.configure(connection)):
                    migration.upgrade()
                    migration.upgrade()
            await conn.run_sync(install)
        results = await asyncio.gather(*(resolve() for _ in range(6)))
        assert all(r == {"allowed": True} for r in results)
        assert load.await_count == 1 and session.await_count == 5
        session.side_effect = HTTPException(401, "revoked")
        with pytest.raises(HTTPException, match="revoked"):
            await resolve()
        session.side_effect = None
        async with engine.connect() as conn:
            await conn.execute(text("INSERT INTO base_authority_role VALUES (NULL)"))
            await conn.rollback()
        await resolve()
        assert load.await_count == 1
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO base_authority_role VALUES (NULL)"))
        load.side_effect = HTTPException(403, "permission removed")
        with pytest.raises(HTTPException, match="permission removed"):
            await resolve()
        load.side_effect = None
        await resolve()
        await resolve(key="Bearer other")
        await resolve(target=("1", "13", scope[-1]))
        assert load.await_count == 5
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE base_control_policy_revision"))
        with pytest.raises(HTTPException) as denied:
            await resolve()
        assert denied.value.status_code == 503
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_revision_changes_during_fill_are_denied():
    grants = ControlGrants(None, None)
    grants.revision = AsyncMock(return_value=("g", 3))
    grants.window = AsyncMock(return_value=(("g", 2), 30))
    with pytest.raises(HTTPException) as changed:
        await grants.resolve("Bearer test", ("tenant", "project", "device"), AsyncMock(return_value={"allowed": True}))
    assert changed.value.status_code == 409 and not grants.entries


@pytest.mark.asyncio
async def test_expiring_grant_does_not_survive_without_a_policy_write():
    grants = ControlGrants(None, None)
    grants.revision = AsyncMock(return_value=("generation", 1))
    grants.window = AsyncMock(return_value=(("generation", 1), 0))
    load = AsyncMock(side_effect=[{"allowed": True}, HTTPException(403, "expired")])
    scope = ("tenant", "project", "/device/3/properties/set")

    assert await grants.resolve("Bearer test", scope, load) == {"allowed": True}
    assert not grants.entries
    with pytest.raises(HTTPException) as denied:
        await grants.resolve("Bearer test", scope, load)
    assert denied.value.status_code == 403
    assert load.await_count == 2


@pytest.mark.asyncio
async def test_concurrently_refreshed_same_scope_uses_one_live_session_check():
    session = AsyncMock()
    grants = ControlGrants(None, SimpleNamespace(validate_control_session=session))
    grants.revision = AsyncMock(return_value=("generation", 7))
    grants.window = AsyncMock(return_value=(("generation", 7), 30))
    scope = ("tenant", "project", "/device/3/properties/set")
    load = AsyncMock(return_value={"allowed": True, "member": "original"})
    await grants.resolve("Bearer test", scope, load)
    key, (revision, expiry, _) = next(iter(grants.entries.items()))
    refreshed = {"allowed": True, "member": "refreshed"}
    async def concurrent_refresh(bearer):
        grants.entries[key] = (revision, expiry, refreshed)
    session.side_effect = concurrent_refresh
    assert await grants.resolve("Bearer test", scope, load) is refreshed
    assert session.await_count == 1
    assert load.await_count == 1
    # An invalidation committed during validation still forces a policy read.
    grants.revision.return_value = ("generation", 8)
    load.side_effect = HTTPException(403, "revoked")
    with pytest.raises(HTTPException, match="revoked"):
        await grants.resolve("Bearer test", scope, load)


@pytest.mark.asyncio
async def test_refresh_does_not_block_valid_siblings_or_extend_revoked_grant():
    import time
    session = AsyncMock()
    grants = ControlGrants(None, SimpleNamespace(validate_control_session=session))
    grants.revision = AsyncMock(return_value=("g", 1))
    grants.window = AsyncMock(return_value=(("g", 1), 30))
    scope = ("tenant", "project", "/device/3/properties/set")
    load = AsyncMock(return_value={"allowed": True})
    await grants.resolve("Bearer test", scope, load)
    key, (revision, _, allowed) = next(iter(grants.entries.items()))
    deadline = time.monotonic() + 4
    grants.entries[key] = (revision, deadline, allowed)
    started, finish = asyncio.Event(), asyncio.Event()

    async def revoked():
        started.set()
        await finish.wait()
        raise HTTPException(403, "removed")

    load.side_effect = revoked
    assert await grants.resolve("Bearer test", scope, load) is allowed
    task = grants.refreshes[key]
    await asyncio.wait_for(started.wait(), 1)
    assert await grants.resolve("Bearer test", scope, load) is allowed
    assert grants.entries[key][1] == deadline and grants.refreshes[key] is task
    session.side_effect = HTTPException(401, "revoked session")
    with pytest.raises(HTTPException, match="revoked session"):
        await grants.resolve("Bearer test", scope, load)
    finish.set()
    await task
    assert not grants.entries and not grants.refreshes
    assert session.await_count == 3 and load.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "revision_changes", "shared_status", "uses_authority"), [
    ("authority", False, "active", True),
    ("shadow", False, "active", True),
    ("redis", False, "active", False),
    ("redis", True, "active", True),
    ("redis", False, "miss", True),
])
async def test_cluster_userinfo_uses_only_current_verified_identity(monkeypatch, mode, revision_changes,
                                                               shared_status, uses_authority):
    import httpx
    from jbm_cluster_py.common import auth as common_auth
    from jbm_cluster_py.platform.center.modules.governance.infrastructure import auth_client

    shared_identity = {"userId": 12, "tenantId": 1}
    authority_identity = {"userId": 12, "tenantId": 1, "source": "auth"}
    calls = []
    def http(req):
        calls.append(req.url.path)
        return httpx.Response(200, json={"success": True, "result": authority_identity})

    first = ("generation", 4)
    last = ("generation", 5) if revision_changes else first
    monkeypatch.setattr(common_auth, "control_revision", AsyncMock(return_value=last))
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client_:
        client = auth_client.CenterAuthClient({}, client_)
        client.shared_identity_engine = object()
        client.shared_session_mode = mode
        client.shared_control_session = SimpleNamespace(identity=AsyncMock(
            return_value=(shared_status, shared_identity if shared_status == "active" else None, first),
        ))
        result = await client.authenticate("Bearer test")
    assert result == (authority_identity if uses_authority else shared_identity)
    assert calls == (["/oauth2/userinfo"] if uses_authority else [])
    if mode == "authority":
        client.shared_control_session.identity.assert_not_awaited()


@pytest.mark.asyncio
async def test_control_grant_reused_by_a_second_center_and_rechecked_after_revision():
    cache = {}
    async def get(key):
        return cache.get(key)
    async def set_(key, value, *, px):
        assert px > 0
        cache[key] = value

    connector = SimpleNamespace(client=SimpleNamespace(get=get, set=set_, pttl=AsyncMock(return_value=900_000)))
    auth = SimpleNamespace(shared_session_mode="redis", validate_control_session=AsyncMock())
    first = ControlGrants(None, auth, connector)
    second = ControlGrants(None, auth, connector)
    first.revision = AsyncMock(return_value=("gen", 4))
    second.revision = AsyncMock(return_value=("gen", 4))
    first.window = AsyncMock(return_value=(("gen", 4), None))
    second.window = AsyncMock(return_value=(("gen", 4), None))
    result = {"allowed": True, "identity": {"userId": 12, "tenantId": 1}}
    load = AsyncMock(return_value=result)
    scope = ("1", "2", "/device/3/properties/set")
    assert await first.resolve("Bearer same", scope, load) == result
    assert await second.resolve("Bearer same", scope, load) == result
    assert load.await_count == 1
    auth.validate_control_session.assert_awaited_once_with("Bearer same")
    second.revision.return_value = ("gen", 5)
    second.window.return_value = (("gen", 5), 30)
    await second.resolve("Bearer same", scope, load)
    assert load.await_count == 2
