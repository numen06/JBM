"""Bounded successful device-control decisions; command data never enters the cache."""
import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from contextvars import ContextVar
from weakref import WeakValueDictionary

from fastapi import HTTPException
from redis.exceptions import RedisError
from jbm_cluster_py.common.shared_session import control_revision, policy_window, shared_control_proof_key
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)
control_request_id = ContextVar("control_request_id", default="")


class ControlGrants:
    def __init__(self, engine, auth, redis=None):
        self.engine = engine
        self.auth = auth
        self.redis = redis
        self.entries = OrderedDict()
        self.locks = WeakValueDictionary()
        self.refreshes = {}

    async def revision(self):
        return await control_revision(self.engine)

    async def window(self):
        return await policy_window(self.engine)

    async def resolve(self, bearer, scope, load):
        try:
            return await self._resolve(bearer, scope, load)
        except SQLAlchemyError as exc:
            raise HTTPException(503, "控制授权数据暂不可用") from exc

    def shared_cache(self):
        if getattr(self.auth, "shared_session_mode", None) == "redis" and self.redis is not None:
            return self.redis.client
        return None

    async def _shared_entry(self, cache, key):
        try:
            async with asyncio.timeout(0.08):
                raw = await cache.get(key)
            if not raw:
                return None
            snapshot = json.loads(raw)
            remaining = snapshot["deadline"] - time.time()
            generation, revision = snapshot["revision"]
            result = snapshot["result"]
            if (remaining <= 0 or not isinstance(generation, str) or not isinstance(revision, int)
                    or not isinstance(result, dict) or result.get("allowed") is not True):
                return None
            return ((generation, revision), time.monotonic() + remaining, result)
        except (TimeoutError, RedisError, TypeError, KeyError, ValueError):
            return None

    async def _share_entry(self, cache, key, revision, expires, result):
        remaining = expires - time.monotonic()
        if remaining <= 0:
            return
        try:
            async with asyncio.timeout(0.08):
                await cache.set(key, json.dumps({
                    "revision": revision, "deadline": time.time() + remaining, "result": result,
                }), px=max(1, int(remaining * 1000)))
        except (TimeoutError, RedisError):
            logger.warning("Shared control grant publication unavailable")

    async def _session_expiry(self, bearer, cache):
        started = time.monotonic()
        if cache is None:
            # The REST authority continues to validate every reuse.
            return started + 120
        try:
            async with asyncio.timeout(0.08):
                remaining = await cache.pttl(shared_control_proof_key(bearer))
            return started + max(0, remaining) / 1000
        except (TimeoutError, RedisError):
            return started

    async def _resolve(self, bearer, scope, load):
        key = (hashlib.sha256(bearer.encode()).digest(), *scope)
        cache = self.shared_cache()
        shared_key = "jbm:authz:control:v1:" + hashlib.sha256(
            json.dumps((key[0].hex(), *scope), separators=(",", ":")).encode()
        ).hexdigest()

        async def lookup():
            entry = self.entries.get(key)
            if entry is None and cache is not None:
                shared = await self._shared_entry(cache, shared_key)
                if shared is not None:
                    entry = self.entries.setdefault(key, shared)
            if not entry or time.monotonic() >= entry[1]:
                return None
            started = time.monotonic()
            if getattr(self.auth, "shared_control_session", None) is not None:
                await self.auth.validate_control_session(bearer, revision=entry[0])
                validated = time.monotonic()
                # Read the authority's revision after checking Redis, even on a cache hit.
                current = await self.revision()
            else:
                await self.auth.validate_control_session(bearer)
                validated = time.monotonic()
                current = await self.revision()
            latest = self.entries.get(key)
            now = time.monotonic()
            hit = latest is not None and latest[0] == entry[0] == current and now < latest[1]
            if control_request_id.get():
                logger.info("Control grant request_id=%s live_session_ms=%.2f revision_ms=%.2f "
                            "revision_matches=%s remaining_ms=%.2f hit=%s",
                            control_request_id.get(), (validated-started)*1000, (now-validated)*1000,
                            current == entry[0], (entry[1]-now)*1000, hit)
            if hit:
                self.entries.move_to_end(key)
                if len(self.entries) > 512:
                    self.entries.popitem(last=False)
                if latest[1] - now < 6 and key not in self.refreshes and len(self.refreshes) < 32:
                    self.refreshes[key] = asyncio.create_task(refresh(latest))
                return latest[2]
            if latest is entry:
                self.entries.pop(key, None)
            return None

        async def fill(replacing=None):
            begin = time.monotonic()
            version, lifetime = await self.window()
            started = time.monotonic()
            result = await load()
            loaded = time.monotonic()
            current = await self.revision()
            if control_request_id.get():
                logger.info("Control fill request_id=%s policy_window_ms=%.2f routes_ms=%.2f revision_after_ms=%.2f",
                            control_request_id.get(), (started-begin)*1000, (loaded-started)*1000,
                            (time.monotonic()-loaded)*1000)
            if current != version:
                raise HTTPException(409, "控制权限已变更，请重新操作")
            session_expiry = await self._session_expiry(bearer, cache)
            expires = session_expiry if lifetime is None else min(begin + lifetime, session_expiry)
            if time.monotonic() < expires and (replacing is None or self.entries.get(key) is replacing):
                self.entries[key] = (version, expires, result)
                self.entries.move_to_end(key)
                if len(self.entries) > 512:
                    self.entries.popitem(last=False)
                if cache is not None:
                    await self._share_entry(cache, shared_key, version, expires, result)
            return result

        lock = self.locks.setdefault(key, asyncio.Lock())

        async def refresh(entry):
            # This task only reads policy. A request can use the old grant only
            # inside its original lifetime and after its own live validation.
            token = control_request_id.set("")
            try:
                async with lock:
                    if self.entries.get(key) is entry:
                        await fill(replacing=entry)
            except Exception as exc:
                if self.entries.get(key) is entry:
                    self.entries.pop(key, None)
                logger.warning("Control policy prefetch failed (%s)", type(exc).__name__)
            finally:
                control_request_id.reset(token)
                self.refreshes.pop(key, None)

        grant = await lookup()
        if grant is not None:
            return grant
        # Only a waiter can have received another request's freshly loaded
        # grant. An uncontended miss goes directly to full authorization.
        waited = lock.locked()
        async with lock:
            if waited:
                grant = await lookup()
                if grant is not None:
                    return grant
            return await fill()
