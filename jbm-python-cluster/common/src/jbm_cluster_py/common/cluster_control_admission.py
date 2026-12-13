"""Shared control decisions and the database versions that fence them."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass

from redis.exceptions import RedisError
from sqlalchemy import text
from .shared_session import shared_control_proof_key

logger = logging.getLogger(__name__)
SINGLE = re.compile(r"/device/([1-9][0-9]{0,18})/properties/set")
BATCH = "/devices/properties/set"
IDENTITY_FIELDS = (
    "userId", "username", "userName", "nickname", "nickName", "name", "tenantId", "companyId",
    "appId", "clientId", "departmentId", "organizationContext", "organizationMembership", "roles",
    "admin", "permissions", "mustChangePassword", "passwordExpired", "userType", "authTime",
)


@dataclass(frozen=True)
class ControlScope:
    tenant: str
    project: str
    route: str

    def __post_init__(self):
        if not all(re.fullmatch(r"[1-9][0-9]{0,18}", part) for part in (self.tenant, self.project)):
            raise ValueError("Invalid control tenant or project")
        if self.route != BATCH and SINGLE.fullmatch(self.route) is None:
            raise ValueError("Invalid control operation")

    def key(self, authorization):
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise ValueError("Missing control bearer")
        digest = hashlib.sha256(token.strip().encode()).hexdigest()
        raw = json.dumps([digest, self.tenant, self.project, self.route], separators=(",", ":"))
        return "jbm:authz:device-control:v2:" + hashlib.sha256(raw.encode()).hexdigest()


def table_name(schema, table):
    if not schema:
        return table
    if not re.fullmatch(r"[A-Za-z0-9_]+", schema):
        raise ValueError("Invalid authorization schema")
    return f"`{schema}`.{table}"


class ControlPolicyVersions:
    def __init__(self, engine, jbm_schema, building_schema=None):
        self.engine = engine
        jbm = table_name(jbm_schema, "base_control_policy_revision")
        project = table_name(building_schema, "building_control_policy_revision")
        version_columns = "a.generation,a.revision,b.generation,b.revision"
        version_rows = f"FROM {jbm} a CROSS JOIN {project} b WHERE a.id=1 AND b.id=1"
        self.versions_sql = text(f"SELECT {version_columns} {version_rows}")
        if engine.dialect.name == "sqlite":
            interval = "(julianday(MIN(deadline))-julianday('now'))*86400"
        else:
            interval = "TIMESTAMPDIFF(SECOND,CURRENT_TIMESTAMP,MIN(deadline))"
        terms = " UNION ALL ".join(
            f"SELECT MIN(expire_time) AS deadline FROM {table_name(jbm_schema, table)} "
            "WHERE expire_time>CURRENT_TIMESTAMP" for table in
            ("base_authority_role", "base_authority_user", "base_user_org", "base_authority_action")
        )
        deadline_query = f"SELECT {interval} FROM ({terms}) deadlines"
        self.snapshot_sql = text(f"SELECT {version_columns}, ({deadline_query}) {version_rows}")

    async def current(self):
        async with self.engine.connect() as conn:
            a, av, b, bv = (await conn.execute(self.versions_sql)).one()
        return (str(a), int(av)), (str(b), int(bv))

    async def snapshot(self):
        async with self.engine.connect() as conn:
            a, av, b, bv, seconds = (await conn.execute(self.snapshot_sql)).one()
        lifetime = None if seconds is None else max(0, int(seconds))
        return ((str(a), int(av)), (str(b), int(bv))), lifetime


def valid_control_user_id(value: object) -> bool:
    """JBM user zero is a real account. Missing, boolean and malformed IDs cannot authorize control."""
    return type(value) in (int, str) and re.fullmatch(r"0|[1-9][0-9]{0,18}", str(value)) is not None


class ControlAdmissionGrants:
    def __init__(self, redis):
        self.redis = redis

    async def read(self, scope, bearer):
        key = scope.key(bearer)
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.get(key)
            pipe.info("server")
            pipe.pttl(shared_control_proof_key(bearer))
            raw, server, session_ttl = await pipe.execute()
        if not raw or not server.get("run_id"):
            return None
        row = json.loads(raw)
        if not isinstance(row, dict) or row["epoch"] != server["run_id"]:
            return None
        remaining = row["deadline"] - time.time()
        if remaining <= 0:
            return None
        actor = row["identity"]
        if (not isinstance(actor, dict) or str(actor.get("tenantId") or actor.get("companyId")) != scope.tenant
                or not valid_control_user_id(actor.get("userId"))):
            return None
        a, b = row["versions"]
        return (tuple(a), tuple(b)), actor, min(remaining, max(0, session_ttl) / 1000)

    async def publish(self, scope, bearer, identity, versions, deadline):
        key = scope.key(bearer)
        if (not valid_control_user_id(identity.get("userId"))
                or str(identity.get("tenantId") or identity.get("companyId")) != scope.tenant):
            return False
        started = time.time()
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.info("server")
            pipe.pttl(shared_control_proof_key(bearer))
            server, session_ttl = await pipe.execute()
        epoch = server.get("run_id")
        session_deadline = started + session_ttl / 1000
        deadline = session_deadline if deadline is None else min(deadline, session_deadline)
        remaining = int((deadline - time.time()) * 1000)
        if not epoch or remaining <= 0:
            return False
        row = {"versions": versions, "deadline": deadline, "epoch": epoch,
               "identity": {key: identity[key] for key in IDENTITY_FIELDS if key in identity}}
        await self.redis.set(key, json.dumps(row, ensure_ascii=False), px=remaining)
        return True


async def read_grant(grants, versions, sessions, scope, bearer, *, on_expiring=None):
    """Check live session and SQL versions on every hit, including on a second API instance."""
    try:
        async with asyncio.timeout(0.18):
            cached = await grants.read(scope, bearer)
            if cached is None:
                return "miss", None
            snapshot, actor, remaining = cached
            async with asyncio.TaskGroup() as group:
                session = group.create_task(sessions.check(bearer, snapshot[0]))
                current = group.create_task(versions.current())
            if session.result() == "revoked":
                return "revoked", None
            if session.result() == "unavailable":
                return "unavailable", None
            if session.result() == "active" and current.result() == snapshot:
                if on_expiring is not None and remaining < 8:
                    on_expiring()
                return "hit", actor
    except (TimeoutError, RedisError, ExceptionGroup) as exc:
        logger.debug("Shared control grant unavailable (%s)", type(exc).__name__)
        return "unavailable", None
    except (ValueError, KeyError, TypeError) as exc:
        logger.debug("Shared control grant unavailable (%s)", type(exc).__name__)
    return "miss", None
