"""Publish committed invitation outcomes to JBM Push."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from .organization_membership import SINGLE_USE

logger = logging.getLogger(__name__)
TOPIC = "jbm.organization-notices.v1"


class OrganizationNoticePublisher:
    def __init__(self, engine, redis, kafka, since: str):
        self.engine = engine
        self.redis = redis
        self.kafka = kafka
        self.since = datetime.fromisoformat(since.replace("Z", "+00:00")).replace(tzinfo=None)

    async def run(self):
        while True:
            try:
                await self._publish_joined()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Organization notification publishing will retry")
            await asyncio.sleep(3)

    async def _publish_joined(self):
        if self.redis.client is None:
            raise RuntimeError("Shared Redis is required for the organization notification cursor")
        watermark = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5)
        cursor = "jbm:organization-notice:cursor:resolved:v1"
        saved = await self.redis.client.get(cursor)
        after = max(self.since, datetime.fromisoformat(saved) - timedelta(seconds=15)) if saved else self.since
        if after >= watermark:
            return
        row_id = 0
        while True:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text("""
                    SELECT q.id,q.tenant_id,q.app_id,q.user_id,q.status,
                           i.issuer_id,i.join_mode,o.org_name,
                           COALESCE(NULLIF(u.nick_name,''),u.user_name) AS applicant,
                           q.reviewed_at AS event_time
                    FROM base_organization_join_request q
                    JOIN base_organization_invite i ON i.digest=q.invite_digest AND i.join_mode=:mode
                    JOIN base_org o ON o.id=q.tenant_id AND o.status=1
                    JOIN base_user u ON u.user_id=q.user_id AND u.status=1
                    WHERE q.status='approved' AND q.reviewed_at<=:through
                      AND (q.reviewed_at>:after OR (q.reviewed_at=:after AND q.id>:row_id))
                    ORDER BY q.reviewed_at,q.id LIMIT 100
                """), {"mode": SINGLE_USE, "after": after, "through": watermark, "row_id": row_id})).mappings().all()
            for row in rows:
                marker = f"jbm:organization-notice:sent:resolved:{row['id']}:approved"
                if not await self.redis.client.exists(marker):
                    await self.kafka.publish_json(TOPIC, {**dict(row), "stage": "resolved"}, key=str(row["id"]))
                    await self.redis.client.set(marker, "1", ex=120)
            if len(rows) < 100:
                break
            after, row_id = rows[-1]["event_time"], rows[-1]["id"]
        # Concurrent publishers may finish out of order.
        await self.redis.client.eval(
            "local v=redis.call('GET',KEYS[1]); if not v or v < ARGV[1] "
            "then return redis.call('SET',KEYS[1],ARGV[1]) end",
            1, cursor, watermark.isoformat(timespec="microseconds"),
        )
