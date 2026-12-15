"""Idle, absolute and rolling deadlines are independent server-side boundaries."""
import asyncio
import os
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt.api_jwt
import pytest
from sqlalchemy import text

from jbm_cluster_py.common.auth import UserInfoAuthClient
from jbm_cluster_py.common.shared_session import USER_AUTHORIZATION_FIELDS, USER_PROFILE_FIELDS, auth_session_key
from jbm_cluster_py.platform.auth import service as module
from jbm_cluster_py.platform.auth.repository import AuthRepository
from jbm_cluster_py.platform.auth.service import AuthError, _hash_token
from test_session_lifecycle import backends, service
from test_terminal_sessions import Terminals, form, login
from test_auth_compat import PKCE_CHALLENGE, PKCE_VERIFIER


@pytest.fixture
def clock(monkeypatch):
    now = [int(time.time())]
    monkeypatch.setattr(module, 'time', SimpleNamespace(time=lambda: now[0], perf_counter=time.perf_counter))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(now[0], tz=tz)

    monkeypatch.setattr(jwt.api_jwt, 'datetime', Clock)
    return now


@pytest.mark.asyncio
async def test_shared_session_and_identity_follow_token_and_scheduled_permission(clock):
    auth = object.__new__(module.AuthService)
    revision = ("epoch", 3)
    auth._shared_control_revision = AsyncMock(return_value=revision)
    auth._policy_deadlines = lambda _: {"reauthRequiredAt": clock[0] + 7200}
    auth.cache = SimpleNamespace(
        redis_client=SimpleNamespace(client=SimpleNamespace(info=AsyncMock(return_value={"run_id": "redis-epoch"}))),
        set_json=AsyncMock(),
    )
    claims = {"exp": clock[0] + 3600, "aud": "web", "client_id": "client", "user_id": 2}
    state = {"familyId": "test-family"}
    policy = {"lastActivityAt": clock[0]}
    identity = {"userId": 2, "appId": 20, "tenantId": 10, "roles": [], "admin": False, "permissions": []}
    await auth._publish_shared_control("token", claims, state, policy, revision, None, identity=identity)
    assert [call.args[2] for call in auth.cache.set_json.await_args_list] == [3600, 86400, 86400, 3600]

    auth.cache.set_json.reset_mock()
    await auth._publish_shared_control("token", claims, state, policy, revision, None,
                                      identity=identity, grant_deadline=clock[0] + 300)
    assert [call.args[2] for call in auth.cache.set_json.await_args_list] == [3600, 86400, 86400, 300]


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", [7, 0])
async def test_user_profile_is_shared_across_independent_terminal_sessions(monkeypatch, tmp_path, user_id):
    redis_url = os.getenv("JBM_AUTH_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Requires an isolated Redis")
    monkeypatch.setenv("JBM_SHARED_SESSION_MODE", "redis")
    database = AuthRepository({"url": f"sqlite+aiosqlite:///{tmp_path / 'profiles.db'}"})
    engine = database.engine
    try:
        await database.start()
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE base_control_policy_revision (id INTEGER, generation TEXT, revision INTEGER)"))
            await conn.execute(text("INSERT INTO base_control_policy_revision VALUES (1, 'test', 1)"))
            await conn.execute(text("CREATE TABLE IF NOT EXISTS base_authority_action (expire_time DATETIME)"))
            await conn.execute(text("""
                INSERT INTO base_user (user_id, user_name, user_type, company_id, status, real_name, nick_name)
                VALUES (:uid, 'alice', 'normal', 10, 1, 'Alice', 'Before')
            """), {'uid': user_id})
            await conn.execute(text("""
                INSERT INTO base_account (account_id, user_id, account, password, account_type, status, domain)
                VALUES (1, :uid, 'alice', '', 'username', 1, '@admin.com')
            """), {'uid': user_id})
            await conn.execute(text("""
                CREATE TRIGGER profile_update AFTER UPDATE ON base_user FOR EACH ROW BEGIN
                    UPDATE base_control_policy_revision SET revision=revision+1 WHERE id=1;
                END
            """))

        repo = Terminals()
        repo.engine = engine
        repo.identity_reads = database.identity_reads
        repo.find_session_identity = database.find_session_identity
        repo.user = await database.find_user(user_id)
        repo.account = await database.find_account("alice", "username", "@admin.com")
        async with backends(redis_url) as (writer_cache, reader_cache):
            auth = service(writer_cache, repo)
            tokens = {terminal: (await login(auth, terminal))["access_token"]
                      for terminal in ("web", "app", "miniapp")}
            sdk = UserInfoAuthClient({}, None)
            sdk.configure_shared_session(reader_cache.redis_client, {"prefix": reader_cache.prefix}, engine)
            reader = sdk.shared_control_session
            reader._load_keys = AsyncMock(return_value=(
                auth.issuer, {key["kid"]: jwt.PyJWK.from_dict(key).key for key in auth.signer.jwks()["keys"]},
            ))

            async def authority(bearer, *, actor_tenant):
                return await auth.userinfo(bearer.split(" ", 1)[1], actor_tenant)

            sdk._authenticate_authority = AsyncMock(side_effect=authority)
            for terminal, token in tokens.items():
                identity = await sdk.authenticate("Bearer " + token)
                assert (identity["nickname"], identity["clientId"]) == ("Before", "test-" + terminal)
            sdk._authenticate_authority.assert_not_awaited()

            profile_keys = [key async for key in reader.redis.client.scan_iter(reader_cache.prefix + f":shared_user_profile:v1:{user_id}:*")]
            assert len(profile_keys) == 1
            assert await reader.redis.client.ttl(profile_keys[0]) > 23 * 3600
            identities = [
                await reader_cache.get_json(auth_session_key(token, identity=True, identity_version=3))
                for token in tokens.values()
            ]
            assert len({snapshot["profileRevision"] for snapshot in identities}) == 1
            assert len({snapshot["authorizationRevision"] for snapshot in identities}) == 1
            moved = set(USER_PROFILE_FIELDS) | set(USER_AUTHORIZATION_FIELDS)
            assert all(moved.isdisjoint(snapshot["identity"]) for snapshot in identities)
            grants = [key async for key in reader.redis.client.scan_iter(reader_cache.prefix + f":shared_user_authorization:v1:{user_id}:*")]
            assert len(grants) == 1

            # A profile edit fences both existing proofs. The unchanged JWTs
            # each rebuild authorization and share the newly read profile.
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE base_user SET nick_name='After' WHERE user_id=:uid"), {"uid": user_id})
            repo.user_authorities = AsyncMock(return_value=["READ", "OPERATE"])
            for token in tokens.values():
                assert auth.signer.verify(token)["nickname"] == "Before"
                for _ in range(2):
                    identity = await sdk.authenticate("Bearer " + token)
                    assert identity["nickname"] == "After"
                    assert identity["permissions"] == ["READ", "OPERATE"]
            assert sdk._authenticate_authority.await_count == 3
            await auth.logout(tokens["web"])
            with pytest.raises(PermissionError, match="登录会话已失效"):
                await sdk.authenticate("Bearer " + tokens["web"])
            for terminal in ("app", "miniapp"):
                assert (await sdk.authenticate("Bearer " + tokens[terminal]))["nickname"] == "After"
            assert sdk._authenticate_authority.await_count == 3
    finally:
        await database.stop()


@pytest.mark.parametrize('root,limit', [(False, 7200), (True, 3600)])
def test_polling_and_refresh_do_not_extend_human_idle_deadline(clock, root, limit):
    async def exercise():
        async with backends() as (cache, _):
            repo = Terminals()
            if root:
                repo.user['user_name'] = 'admin'
            auth = service(cache, repo)
            original = await login(auth, 'web')
            clock[0] += limit - 30
            token = await auth.refresh_token(form(original))
            status = await auth.session_status(token['access_token'])
            assert status['idleTimeoutSeconds'] == limit
            assert status['authTime'] == clock[0] - limit + 30
            assert (await auth.userinfo(token['access_token']))['authTime'] == status['authTime']
            clock[0] += 30
            with pytest.raises(AuthError, match='超时'):
                await auth.userinfo(token['access_token'])
            with pytest.raises(AuthError):
                await auth.refresh_token(form(token))
    asyncio.run(exercise())


def test_userinfo_reads_each_session_key_once(monkeypatch):
    async def exercise():
        async with backends() as (cache, _):
            auth = service(cache, Terminals())
            token = (await login(auth, 'web'))['access_token']
            access_key = 'access:' + _hash_token(token)
            original = cache.get_json
            access = await original(access_key)
            family_keys = {'session_policy:' + access['familyId'],
                           'refresh_family_revoked:' + access['familyId']}
            observed = []

            async def track(key):
                if key in family_keys or key == access_key:
                    observed.append(key)
                return await original(key)

            monkeypatch.setattr(cache, 'get_json', track)
            assert (await auth.userinfo(token))['userId'] == 7
            assert sorted(observed) == sorted([access_key, *family_keys])

    asyncio.run(exercise())


def test_human_activity_extends_idle_but_neither_refresh_nor_activity_extends_twelve_hours(clock):
    async def exercise():
        async with backends() as (cache, _):
            auth = service(cache, Terminals())
            token = await login(auth, 'web')
            initial = await auth.session_status(token['access_token'])
            for _ in range(11):
                clock[0] += 3600
                token = await auth.refresh_token(form(token))
                status = await auth.session_status(token['access_token'], activity=True)
                assert status['absoluteExpiresAt'] == initial['absoluteExpiresAt']
                assert status['authTime'] == initial['authTime']
            clock[0] += 3600
            with pytest.raises(AuthError):
                await auth.refresh_token(form(token))
    asyncio.run(exercise())


def test_mobile_fifteen_days_inactivity_and_ninety_days_absolute(clock):
    async def exercise():
        async with backends() as (cache, _):
            auth = service(cache, Terminals())
            token = await login(auth, 'miniapp')
            initial = await auth.session_status(token['access_token'])
            assert initial['idleTimeoutSeconds'] is None
            assert token['refresh_expires_in'] == 15 * 86400
            for _ in range(6):
                clock[0] += 14 * 86400
                token = await auth.refresh_token(form(token))
                current = await auth.session_status(token['access_token'])
                assert current['absoluteExpiresAt'] == initial['absoluteExpiresAt']
                assert current['authTime'] == initial['authTime']
            clock[0] += 6 * 86400
            with pytest.raises(AuthError):
                await auth.refresh_token(form(token))
            token = await login(auth, 'app')
            clock[0] += 15 * 86400
            with pytest.raises(AuthError):
                await auth.refresh_token(form(token))
    asyncio.run(exercise())


def test_existing_thirty_day_token_cannot_keep_old_expiration_after_configuration_change(clock):
    async def exercise():
        async with backends() as (cache, _):
            auth = service(cache, Terminals())
            auth.mobile_refresh_seconds = 30 * 86400
            token = await login(auth, 'app')
            auth.mobile_refresh_seconds = 15 * 86400
            clock[0] += 16 * 86400
            with pytest.raises(AuthError, match='超时'):
                await auth.refresh_token(form(token))
    asyncio.run(exercise())


def test_configurable_limits_and_legacy_bootstrap_preserve_original_authentication(clock):
    async def exercise():
        async with backends() as (cache, _):
            auth = service(cache, Terminals())
            auth.session_policy_config['web-idle-seconds'] = 5
            token = await login(auth, 'web')
            state = await cache.get_json('refresh:' + _hash_token(token['refresh_token']))
            await cache.delete('session_policy:' + state['familyId'])
            clock[0] += 4
            status = await auth.session_status(token['access_token'])
            assert status['idleTimeoutSeconds'] == 5
            assert status['authTime'] == clock[0] - 4
            clock[0] += 1
            with pytest.raises(AuthError):
                await auth.session_status(token['access_token'], activity=True)
    asyncio.run(exercise())


def test_delayed_authorization_code_exchange_does_not_reset_recent_authentication(clock):
    from urllib.parse import parse_qs, urlparse
    async def exercise():
        async with backends() as (cache, _):
            repo = Terminals()
            auth = service(cache, repo)
            authenticated = clock[0]
            redirect = await auth._authorization_redirect(repo.clients['web'], '/callback', {
                'userId': 7, 'account': 'alice', 'accountType': 'username',
                'codeChallenge': PKCE_CHALLENGE, 'codeChallengeMethod': 'S256',
            })
            clock[0] += 120
            token = await auth.authorization_code_token({
                'client_id': 'test-web', 'redirect_uri': '/callback',
                'code': parse_qs(urlparse(redirect).query)['code'][0], 'code_verifier': PKCE_VERIFIER,
            })
            assert (await auth.userinfo(token['access_token']))['authTime'] == authenticated
    asyncio.run(exercise())


@pytest.mark.parametrize('operation', ['userinfo', 'activity'])
def test_promoted_super_admin_immediately_uses_shorter_idle_limit(clock, operation):
    async def exercise():
        async with backends() as (cache, _):
            repo = Terminals()
            auth = service(cache, repo)
            token = await login(auth, 'web')
            clock[0] += 3500
            token = await auth.refresh_token(form(token))
            async def promoted(*_):
                return [{'role_id': 1, 'role_code': 'super_admin'}]
            repo.user_roles = promoted
            clock[0] += 101
            with pytest.raises(AuthError, match='超时'):
                if operation == 'activity':
                    await auth.session_status(token['access_token'], activity=True)
                else:
                    await auth.userinfo(token['access_token'])
    asyncio.run(exercise())
