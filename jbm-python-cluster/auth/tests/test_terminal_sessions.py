"""Cross-terminal isolation, mobile lifetime, and concurrent eviction regressions."""

import asyncio
import os
import time
from types import SimpleNamespace

import pytest
from jbm_cluster_py.platform.auth import service as auth_module
from jbm_cluster_py.platform.auth.service import AuthError, _hash_token
from test_session_lifecycle import Repository, backends, service


class Terminals(Repository):
    def __init__(self):
        super().__init__()
        self.clients = {
            terminal: {
                **self.client,
                "clientId": "test-" + terminal,
                "terminalType": terminal,
                "publicClient": True,
            }
            for terminal in ("web", "miniapp", "app")
        }

    async def find_client(self, client_id):
        return (
            next((dict(c) for c in self.clients.values() if c["clientId"] == client_id), None)
            if self.client_enabled
            else None
        )


async def login(auth, terminal, installation=None):
    repo = auth.repository
    return await auth._issue_user_token(
        repo.clients[terminal], repo.account, repo.user, "all",
        app_installation_hash=_hash_token(installation) if installation else None,
    )


def form(token):
    return {"client_id": "test-" + token["terminal_type"], "refresh_token": token["refresh_token"]}


async def terminal_lifecycle(redis_url=None):
    async with backends(redis_url) as (cache1, cache2):
        auth, other = service(cache1, Terminals()), service(cache2, Terminals())
        other.signer = auth.signer
        tokens = {t: await login(auth, t) for t in ("web", "miniapp", "app")}
        for terminal, token in tokens.items():
            assert (await other.userinfo(token["access_token"]))["userId"] == 7
            assert auth.signer.verify(token["access_token"])["terminal_type"] == terminal
            assert token["expires_in"] == 1800
            assert token["refresh_expires_in"] == (43200 if terminal == "web" else 1296000)

        # Only the same terminal is evicted; its refresh cannot revive it.
        old = tokens["miniapp"]
        tokens["miniapp"] = await login(other, "miniapp")
        with pytest.raises(AuthError):
            await auth.userinfo(old["access_token"])
        with pytest.raises(AuthError):
            await auth.refresh_token(form(old))
        for token in tokens.values():
            assert (await auth.userinfo(token["access_token"]))["userId"] == 7

        # Client identity cannot be switched by a request parameter.
        with pytest.raises(AuthError):
            await auth.refresh_token(
                {**form(tokens["app"]), "client_id": "test-web", "terminalType": "app"}
            )
        current = await other.refresh_token(form(tokens["app"]))
        await auth.logout(tokens["app"]["access_token"])
        with pytest.raises(AuthError):
            await other.refresh_token(form(current))
        for terminal in ("web", "miniapp"):
            assert (await other.userinfo(tokens[terminal]["access_token"]))["userId"] == 7

        # The per-user/application lock bounds simultaneous Web sessions across workers.
        results = await asyncio.gather(
            *(login(auth if i % 2 else other, "web") for i in range(8)), return_exceptions=True
        )
        live = 0
        for result in results:
            if isinstance(result, AuthError):
                continue
            try:
                await auth.userinfo(result["access_token"])
                live += 1
            except AuthError:
                with pytest.raises(AuthError):
                    await other.refresh_token(form(result))
        assert live == 3

        # Pause old rotation before registration; a new login wins permanently.
        first = await login(auth, "miniapp")
        publishing, resume = asyncio.Event(), asyncio.Event()
        original = auth._record_online_session

        async def paused(*args, **kwargs):
            publishing.set()
            await resume.wait()
            await original(*args, **kwargs)

        auth._record_online_session = paused
        rotating = asyncio.create_task(auth.refresh_token(form(first)))
        await asyncio.wait_for(publishing.wait(), 3)
        winner = await login(other, "miniapp")
        resume.set()
        with pytest.raises(AuthError):
            await rotating
        assert (await other.userinfo(winner["access_token"]))["userId"] == 7
        renewed = await other.refresh_token(form(winner))
        assert renewed["refresh_token"] != winner["refresh_token"]


def test_terminal_lifecycle_in_memory():
    asyncio.run(terminal_lifecycle())


@pytest.mark.parametrize("terminal", ["web", "miniapp"])
def test_same_terminal_replaces_even_a_session_with_expired_access(terminal):
    async def exercise():
        async with backends() as (cache, _):
            auth = service(cache, Terminals())
            auth.web_session_limit = 1
            first = await login(auth, terminal)
            # The access token can expire while its refresh family stays live.
            await cache.delete("access:" + _hash_token(first["access_token"]))
            second = await login(auth, terminal)
            with pytest.raises(AuthError):
                await auth.refresh_token(form(first))
            renewed = await auth.refresh_token(form(second))
            assert (await auth.userinfo(renewed["access_token"]))["userId"] == 7
            assert renewed["terminal_type"] == terminal

    asyncio.run(exercise())


async def app_capacity(redis_url=None):
    async with backends(redis_url) as (cache1, cache2):
        auth, other = service(cache1, Terminals()), service(cache2, Terminals())
        other.signer = auth.signer
        web, miniapp = await login(auth, "web"), await login(auth, "miniapp")
        apps = [await login(auth if i % 2 else other, "app") for i in range(3)]
        # A refresh must not make the oldest device look like a new login.
        apps[0] = await other.refresh_token(form(apps[0]))
        # Expired access still occupies a slot while refresh remains valid.
        await cache1.delete("access:" + _hash_token(apps[0]["access_token"]))
        fourth = await login(other, "app")
        with pytest.raises(AuthError):
            await auth.refresh_token(form(apps[0]))
        for token in [*apps[1:], fourth, web, miniapp]:
            assert (await other.userinfo(token["access_token"]))["userId"] == 7
        for token in [*apps[1:], fourth]:
            assert (await auth.refresh_token(form(token)))["terminal_type"] == "app"
        # A device logout frees only its own slot.
        await auth.logout(fourth["access_token"])
        replacement = await login(other, "app")
        assert (await auth.userinfo(replacement["access_token"]))["userId"] == 7

    async with backends(redis_url) as (cache1, cache2):
        auth, other = service(cache1, Terminals()), service(cache2, Terminals())
        other.signer = auth.signer
        results = await asyncio.gather(
            *(login(auth if i % 2 else other, "app") for i in range(8)),
            return_exceptions=True,
        )
        live = []
        for token in results:
            if isinstance(token, AuthError):
                continue
            try:
                await other.userinfo(token["access_token"])
                live.append(token)
            except AuthError:
                with pytest.raises(AuthError):
                    await auth.refresh_token(form(token))
        assert len(live) == 3
        for token in live:
            assert (await other.refresh_token(form(token)))["terminal_type"] == "app"


async def app_installations(redis_url=None):
    async with backends(redis_url) as (cache1, cache2):
        auth, other = service(cache1, Terminals()), service(cache2, Terminals())
        other.signer = auth.signer
        first_id, second_id, third_id = (letter * 43 for letter in "ABC")
        original = await login(auth, "app")
        with pytest.raises(AuthError, match="安装标识无效"):
            await other.refresh_token({**form(original), "app_installation_id": "invalid"})
        original = await other.refresh_token({**form(original), "app_installation_id": first_id})
        second = await login(other, "app", second_id)
        third = await login(other, "app", third_id)
        # A signed-in installation cannot change its slot through a refresh request.
        third = await auth.refresh_token({**form(third), "app_installation_id": second_id})
        first = await login(other, "app", first_id)
        with pytest.raises(AuthError):
            await auth.refresh_token(form(original))
        for token in (first, second, third):
            assert (await auth.userinfo(token["access_token"]))["userId"] == 7
        await auth.logout(first["access_token"])
        for token in (second, third):
            assert (await other.refresh_token(form(token)))["terminal_type"] == "app"

    async with backends(redis_url) as (cache1, cache2):
        auth, other = service(cache1, Terminals()), service(cache2, Terminals())
        other.signer = auth.signer
        legacy = await login(auth, "app")
        current = await login(other, "app", first_id)
        with pytest.raises(AuthError):
            await auth.refresh_token({**form(legacy), "app_installation_id": first_id})
        assert (await other.userinfo(current["access_token"]))["userId"] == 7


def test_app_installation_relogin_replaces_only_own_session():
    asyncio.run(app_installations())


def test_app_three_device_capacity_in_memory():
    asyncio.run(app_capacity())


def test_app_three_device_capacity_across_redis_workers():
    url = os.environ.get("JBM_AUTH_TEST_REDIS_URL")
    if not url:
        pytest.skip("set JBM_AUTH_TEST_REDIS_URL")
    asyncio.run(app_capacity(url))
    asyncio.run(app_installations(url))


def test_terminal_lifecycle_across_real_redis_workers():
    url = os.environ.get("JBM_AUTH_TEST_REDIS_URL")
    if not url:
        pytest.skip("set JBM_AUTH_TEST_REDIS_URL")
    asyncio.run(terminal_lifecycle(url))


def test_mobile_refresh_rolls_for_active_use_and_expires_after_inactivity(monkeypatch):
    now = [int(time.time())]
    monkeypatch.setattr(auth_module, "time", SimpleNamespace(time=lambda: now[0]))

    async def exercise():
        async with backends() as (cache, _):
            auth = service(cache, Terminals())
            token = await login(auth, "app")
            state = await cache.get_json("refresh:" + _hash_token(token["refresh_token"]))
            family = state["familyId"]
            for _ in range(3):
                now[0] += 14 * 86400
                token = await auth.refresh_token(form(token))
                state = await cache.get_json("refresh:" + _hash_token(token["refresh_token"]))
                assert state["familyId"] == family
                assert state["refreshSeconds"] == 15 * 86400
                assert token["refresh_expires_in"] == 15 * 86400
            now[0] += 15 * 86400 + 1
            with pytest.raises(AuthError):
                await auth.refresh_token(form(token))

    asyncio.run(exercise())


def test_mobile_replay_after_a_week_still_revokes_the_current_family(monkeypatch):
    now = [int(time.time())]
    monkeypatch.setattr(auth_module, "time", SimpleNamespace(time=lambda: now[0]))

    async def exercise():
        async with backends() as (cache, _):
            auth = service(cache, Terminals())
            original = await login(auth, "miniapp")
            rotated = await auth.refresh_token(form(original))
            now[0] += 8 * 86400
            with pytest.raises(AuthError, match="已被使用"):
                await auth.refresh_token(form(original))
            with pytest.raises(AuthError):
                await auth.refresh_token(form(rotated))

    asyncio.run(exercise())


async def independent_web_sessions(redis_url=None):
    async with backends(redis_url) as (cache1, cache2):
        a, b = service(cache1, Terminals()), service(cache2, Terminals())
        b.signer = a.signer
        first = await login(a, "web")
        second = await login(b, "web")
        third = await login(a, "web")
        assert (await b.userinfo(first["access_token"]))["userId"] == 7
        # Refresh neither takes a new slot nor changes the original login order.
        rotated = await b.refresh_token(form(first))
        fourth = await login(b, "web")
        with pytest.raises(AuthError):
            await a.userinfo(rotated["access_token"])
        with pytest.raises(AuthError):
            await a.refresh_token(form(rotated))
        await b.logout(second["access_token"])
        with pytest.raises(AuthError):
            await a.refresh_token(form(second))
        for session in (third, fourth):
            assert (await a.userinfo(session["access_token"]))["userId"] == 7
            assert (await b.refresh_token(form(session)))["terminal_type"] == "web"


def test_independent_web_sessions():
    asyncio.run(independent_web_sessions())


def test_independent_web_sessions_across_workers():
    url = os.getenv("JBM_AUTH_TEST_REDIS_URL")
    if not url:
        pytest.skip("set JBM_AUTH_TEST_REDIS_URL")
    asyncio.run(independent_web_sessions(url))
