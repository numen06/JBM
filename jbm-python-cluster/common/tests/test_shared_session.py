import json
import time

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.hazmat.primitives.asymmetric import rsa
from jbm_cluster_py.common.shared_session import ScopedAuthorizationCache, SharedControlSession, auth_session_key, session_policy_matches, session_policy_version
import jwt


class Redis:
    def __init__(self):
        self.values = {}
        self.run_id = "redis-node-1"

    def pipeline(self, transaction):
        queued = []
        backend = self
        class Pipe:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *exc):
                return False
            def get(self, key):
                queued.append(key)
            def info(self, section):
                assert section == "server"
                queued.append(None)
            async def execute(self):
                return [backend.values.get(key) if key is not None else {"run_id": backend.run_id} for key in queued]
        return Pipe()


def test_activity_keeps_existing_proof_only_when_idle_deadline_can_move_forward():
    policy = {"createdAt": 1000, "lastActivityAt": 1002, "lastRefreshAt": 1000, "isRoot": False}
    proof = {
        "policy": session_policy_version(policy),
        "policyActivityAt": policy["lastActivityAt"],
        "policyStable": session_policy_version(policy, ignore_activity=True),
    }
    assert session_policy_matches({**policy, "lastActivityAt": 1005}, proof)
    assert not session_policy_matches({**policy, "lastActivityAt": 1001}, proof)
    assert not session_policy_matches({**policy, "lastActivityAt": 1005, "isRoot": True}, proof)


@pytest.mark.asyncio
async def test_shared_session_revalidates_token_revision_and_lifecycle():
    r = Redis()
    reader = SharedControlSession(SimpleNamespace(client=r), None, "https://auth.invalid", prefix="test")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    reader._keys, reader._issuer, reader._keys_until = {"proof-key": key.public_key()}, "issuer", time.monotonic()+60
    now = int(time.time())
    claims = dict(iss="issuer", aud="cluster", exp=now+20, jti="test-jti", user_id=42, client_id="app")
    token = jwt.encode(claims, key, headers={"kid":"proof-key"}, algorithm="RS256")
    auth = "Bearer " + token
    revision = ('gen', 5)
    proof_key = auth_session_key(token)
    access = "test:access:" + proof_key.rsplit(":",1)[1]
    policy = {"createdAt": now}
    fid = 'family-id'
    r.values.update({
        access:json.dumps({"familyId":fid,"jti":"test-jti"}),
        "test:session_policy:"+fid:json.dumps(policy),
        "test:"+proof_key: json.dumps(dict(family=fid, revision=list(revision), deadline=now+10,
             audience="cluster", client="app", user=42, policy=session_policy_version(policy), redisEpoch=r.run_id)),
    })
    assert await reader.check(auth,revision) == "active"
    r.run_id = "redis-node-2"
    assert await reader.check(auth, revision) == "miss"
    r.run_id = "redis-node-1"
    identity_key = "test:" + auth_session_key(token, identity=True)
    assert await reader.identity(auth, revision) == ("miss", None, None)
    identity = {"userId":42, "tenantId":1, "permissions":["test"]}
    r.values[identity_key] = json.dumps({**json.loads(r.values["test:"+proof_key]),"identity":identity})
    assert await reader.identity(auth, revision) == ("active", identity, revision)
    org_key = "test:" + auth_session_key(token, identity=True, actor_tenant="15")
    assert await reader.identity(auth, revision, actor_tenant="15") == ("miss", None, None)
    org_identity = {**identity, "tenantId": 15, "organizationContext": True}
    r.values[org_key] = json.dumps({
        **json.loads(r.values[identity_key]), "actorTenant": "15", "identity": org_identity,
    })
    assert await reader.identity(auth, revision, actor_tenant="15") == ("active", org_identity, revision)
    assert await reader.identity(auth, revision, actor_tenant="16") == ("miss", None, None)
    assert await reader.identity(auth, revision) == ("active", identity, revision)
    assert await reader.identity(auth, (revision[0],revision[1]+1)) == ("miss", None, None)
    assert await reader.check(auth,("gen",6)) == "miss"
    assert await reader.check(auth,("old-gen",5)) == "miss"
    r.values["test:revoked:test-jti"]='{}'
    assert await reader.check(auth,revision) == "revoked"
    assert await reader.identity(auth, revision, actor_tenant="15") == ("revoked", None, None)
    del r.values["test:revoked:test-jti"]
    r.values["test:refresh_family_revoked:"+fid]='{}'
    assert await reader.check(auth,revision) == "revoked"
    del r.values["test:refresh_family_revoked:"+fid]
    r.values["test:session_policy:"+fid]=json.dumps({"createdAt":now-7})
    assert await reader.check(auth,revision) == "miss"
    assert await reader.check(auth[:-10]+"XXXXXXXXXX",revision) == "miss"


def test_sdk_defaults_to_redis_and_accepts_rest_override(monkeypatch):
    from jbm_cluster_py.common.shared_session import shared_session_mode

    monkeypatch.delenv("JBM_SHARED_SESSION_MODE", raising=False)
    assert shared_session_mode() == "redis"
    assert shared_session_mode({"mode": "rest"}) == "authority"

    monkeypatch.setenv("JBM_SHARED_SESSION_MODE", "REST")
    assert shared_session_mode({"mode": "redis"}) == "authority"


@pytest.mark.asyncio
async def test_authorization_cache_reuses_scope_and_checks_the_live_revision():
    values = {}
    redis = SimpleNamespace(get=AsyncMock(side_effect=values.get),
                            set=AsyncMock(side_effect=lambda key, value, **_: values.update({key: value})))
    one, two = ScopedAuthorizationCache(redis), ScopedAuthorizationCache(redis)
    version = (("accounts", 1), ("projects", 1))
    snapshot = AsyncMock(return_value=(version, 60))
    current = AsyncMock(return_value=version)
    authority = AsyncMock(side_effect=[["41", "42"], ["65"], ["42"], []])
    scope = (7, 20, 10, False)

    def resolve(cache, scope):
        return cache.resolve("project-memberships", scope, snapshot, current, authority)

    assert await resolve(one, scope) == ["41", "42"]
    assert await resolve(two, scope) == ["41", "42"]
    assert authority.await_count == 1
    assert await resolve(two, (7, 20, 11, True)) == ["65"]
    current.return_value = (("accounts", 1), ("projects", 2))
    assert await resolve(two, scope) == ["42"]
    snapshot.return_value = (current.return_value, 0)
    assert await resolve(one, scope) == []
    assert redis.set.await_count == 2
