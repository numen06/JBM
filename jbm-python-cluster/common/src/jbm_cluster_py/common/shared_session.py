"""Read-only validation of Auth-issued user sessions in the same trust domain."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from collections.abc import Mapping
from contextvars import ContextVar

import httpx
from redis.exceptions import RedisError
from sqlalchemy import text


MODES = {"authority", "shadow", "redis"}
session_request_id: ContextVar[str] = ContextVar("session_request_id", default="")


def valid_session_request_id(value: str) -> str:
    return value if re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value) else ""


def shared_session_mode(config: Mapping | None = None) -> str:
    value = str(os.getenv("JBM_SHARED_SESSION_MODE") or (config or {}).get("mode") or "redis").strip().lower()
    if value == "rest":
        return "authority"
    if value not in MODES:
        raise ValueError("Invalid JBM shared session mode")
    return value


async def control_revision(engine) -> tuple[str, int]:
    async with engine.connect() as conn:
        row = (await conn.execute(text(
            "SELECT generation, revision FROM base_control_policy_revision WHERE id=1"
        ))).one()
        return str(row[0]), int(row[1])


async def policy_window(engine) -> tuple[tuple[str, int], int | None]:
    """Return the policy revision and time to the next scheduled permission expiry."""
    interval = (
        "(julianday(MIN(deadline))-julianday('now'))*86400"
        if engine.dialect.name == "sqlite" else
        "TIMESTAMPDIFF(SECOND,CURRENT_TIMESTAMP,MIN(deadline))"
    )
    async with engine.connect() as conn:
        generation, revision, seconds = (await conn.execute(text(f"""
            SELECT generation, revision, (
              SELECT {interval} FROM (
                SELECT MIN(expire_time) AS deadline FROM base_authority_role WHERE expire_time>CURRENT_TIMESTAMP
                UNION ALL SELECT MIN(expire_time) FROM base_authority_user WHERE expire_time>CURRENT_TIMESTAMP
                UNION ALL SELECT MIN(expire_time) FROM base_user_org WHERE expire_time>CURRENT_TIMESTAMP
                UNION ALL SELECT MIN(expire_time) FROM base_authority_action WHERE expire_time>CURRENT_TIMESTAMP
              ) deadlines
            ) FROM base_control_policy_revision WHERE id=1
        """))).one()
    return (str(generation), int(revision)), None if seconds is None else max(0, int(seconds))


def auth_session_key(token: str, *, identity: bool = False, actor_tenant: str = "") -> str:
    kind = "identity" if identity else "control"
    actor = f"{actor_tenant}:" if identity and actor_tenant else ""
    return f"shared_{kind}:v1:{actor}" + hashlib.sha256(token.encode()).hexdigest()


def shared_control_proof_key(authorization: str) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ValueError("Missing control bearer")
    return "jbm:auth:" + auth_session_key(token.strip())


def session_policy_version(policy: Mapping, *, ignore_activity: bool = False) -> str:
    if ignore_activity:
        policy = {key: value for key, value in policy.items() if key != "lastActivityAt"}
    return hashlib.sha256(json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def session_policy_matches(policy: Mapping, proof: Mapping) -> bool:
    if session_policy_version(policy) == proof.get("policy"):
        return True
    # Activity can extend the authoritative idle deadline. The existing proof
    # still expires at its original, earlier deadline.
    activity, issued_activity = policy.get("lastActivityAt"), proof.get("policyActivityAt")
    return (
        isinstance(activity, int)
        and isinstance(issued_activity, int)
        and activity >= issued_activity
        and session_policy_version(policy, ignore_activity=True) == proof.get("policyStable")
    )


class SharedControlSession:
    """Session proof is usable only while the authority's live SQL version matches."""

    def __init__(self, redis, http: httpx.AsyncClient, issuer_endpoint: str, *, prefix: str = "jbm:auth"):
        self.redis = redis
        self.http = http
        self.issuer_endpoint = issuer_endpoint.rstrip("/")
        self.prefix = prefix.rstrip(":")
        self._keys = {}
        self._issuer = ""
        self._keys_until = 0.0
        self._key_lock = asyncio.Lock()

    async def _verify(self, token: str) -> dict:
        import jwt

        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str) or header.get("crit") or header.get("b64") is False:
            raise ValueError("Unsupported session token")
        if time.monotonic() >= self._keys_until or kid not in self._keys:
            async with self._key_lock:
                if time.monotonic() >= self._keys_until or kid not in self._keys:
                    self._issuer, self._keys = await self._load_keys()
                    self._keys_until = time.monotonic() + 60
        key = self._keys.get(kid)
        if key is None:
            raise ValueError("Unknown session key")
        # The expected audience comes from the Auth-issued proof below.
        return jwt.decode(token, key, algorithms=["RS256"], issuer=self._issuer,
                          options={"require": ["iss", "exp", "aud", "jti", "user_id", "client_id"], "verify_aud": False})

    async def _load_keys(self):
        import jwt

        metadata, public_keys = await asyncio.gather(
            self.http.get(self.issuer_endpoint + "/.well-known/openid-configuration"),
            self.http.get(self.issuer_endpoint + "/jwks.json"),
        )
        metadata.raise_for_status()
        public_keys.raise_for_status()
        issuer = metadata.json()["issuer"]
        keys = {row["kid"]: jwt.PyJWK.from_dict(row, algorithm="RS256").key
                for row in public_keys.json()["keys"] if row.get("kty") == "RSA"}
        return issuer, keys

    async def check(self, authorization: str, revision: tuple[str, int]) -> str:
        status, _, _ = await self._read(authorization, revision, identity=False)
        return status

    async def identity(self, authorization: str, revision: tuple[str, int] | None = None, *, actor_tenant: str = ""):
        # When no revision is supplied, the caller must compare the returned
        # revision to the database before using the identity.
        if actor_tenant and not re.fullmatch(r"[1-9][0-9]{0,18}", actor_tenant):
            return "miss", None, None
        return await self._read(authorization, revision, identity=True, actor_tenant=actor_tenant)

    async def _read(self, authorization: str, revision: tuple[str, int] | None, *, identity: bool, actor_tenant: str = "") -> tuple[str, dict | None, tuple[str, int] | None]:
        import jwt

        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token or self.redis.client is None:
            return "miss", None, None
        token = token.strip()
        try:
            async with asyncio.timeout(0.12):
                return await self._check(token, revision, identity=identity, actor_tenant=actor_tenant)
        except (TimeoutError, httpx.HTTPError, RedisError):
            return "unavailable", None, None
        except (jwt.PyJWTError, ValueError, TypeError, KeyError):
            return "miss", None, None

    async def _check(self, token: str, revision: tuple[str, int] | None, *, identity: bool, actor_tenant: str) -> tuple[str, dict | None, tuple[str, int] | None]:
        claims = await self._verify(token)
        proof_key = auth_session_key(token, identity=identity, actor_tenant=actor_tenant)
        digest = proof_key.rsplit(":", 1)[1]
        keys = ("access:" + digest, "revoked:" + claims["jti"], proof_key)
        async with self.redis.client.pipeline(transaction=False) as pipe:
            for key in keys:
                pipe.get(self.prefix + ":" + key)
            pipe.info("server")
            access, revoked, proof, server = await pipe.execute()
        if revoked:
            return "revoked", None, None
        if not access or not proof:
            return "miss", None, None
        access, proof = json.loads(access), json.loads(proof)
        if not isinstance(access, dict) or not isinstance(proof, dict):
            return "miss", None, None
        family = str(access.get("familyId") or "")
        redis_epoch = server.get("run_id") if isinstance(server, dict) else None
        generation, version = proof["revision"]
        if not isinstance(generation, str) or not isinstance(version, int):
            return "miss", None, None
        proof_revision = (generation, version)
        if (not redis_epoch or proof.get("redisEpoch") != redis_epoch
                or not family or access.get("jti") != claims["jti"]
                or proof.get("family") != family or (revision is not None and proof_revision != revision)
                or proof.get("audience") != claims["aud"] or proof.get("client") != claims["client_id"]
                or str(proof.get("user")) != str(claims["user_id"])
                or time.time() >= proof.get("deadline", 0)):
            return "miss", None, None
        async with self.redis.client.pipeline(transaction=False) as pipe:
            # Recheck individual revocation in the final read alongside the whole-family tombstone.
            for key in ("revoked:" + claims["jti"], "refresh_family_revoked:" + family, "session_policy:" + family,
                        "access:" + digest):
                pipe.get(self.prefix + ":" + key)
            pipe.info("server")
            revoked, family_revoked, policy, current_access, current_server = await pipe.execute()
        if revoked or family_revoked:
            return "revoked", None, None
        if (not isinstance(current_server, dict) or current_server.get("run_id") != redis_epoch
                or not policy or not current_access or access != json.loads(current_access)):
            return "miss", None, None
        policy = json.loads(policy)
        if not isinstance(policy, dict):
            return "miss", None, None
        if not session_policy_matches(policy, proof):
            return "miss", None, None
        record = proof.get("identity") if identity else None
        if identity and (
            not isinstance(record, dict)
            or str(record.get("userId")) != str(claims["user_id"])
            or str(proof.get("actorTenant") or "") != actor_tenant
            or (actor_tenant and str(record.get("tenantId")) != actor_tenant)
        ):
            return "miss", None, None
        return "active", record, proof_revision
