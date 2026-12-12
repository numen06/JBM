import json
import time
from unittest.mock import AsyncMock
import httpx

import pytest
from sqlalchemy import text

from jbm_cluster_py.common.security_audit import AuditOutbox, audit_event
from jbm_cluster_py.platform.logs.security_audit import SecurityAuditStore
from jbm_cluster_py.platform.logs.loki import LokiSink
from jbm_cluster_py.platform.logs.security_audit import audit_reader_scope, audit_query_scope
from fastapi import HTTPException
from starlette.datastructures import Headers
from jbm_cluster_py.common.security_audit import login_succeeded


@pytest.mark.asyncio
async def test_publisher_backlog_health_is_tenant_scoped_and_never_false_green(tmp_path):
    sink=loki_sink();store=SecurityAuditStore({'enabled':True,'integrity-key':'x'*32,'backup-directory':str(tmp_path)},loki=sink)
    store._range=AsyncMock(return_value=[])
    now=int(time.time()*1000)
    store.publisher_health=AsyncMock(return_value=[{'heartbeat':now,'pending':2,'oldest':now-60000,'byTenant':{'2':{'pending':2,'oldest':now-60000}}}])
    own=await store.health('1');global_=await store.health()
    assert own['healthy'] and own['pendingEvents']==0 and own['publisherCount'] is None
    assert not global_['healthy'] and global_['pendingEvents']==2
    store.publisher_health.return_value=[{'heartbeat':now-60000,'pending':0,'byTenant':{}}]
    assert not (await store.health('1'))['healthy']
    await sink.stop()


def test_mysql_bit_and_tinyint_login_result_have_the_same_meaning():
    for value in (b"\x01", memoryview(b"\x01"), 1, "1", True):
        assert login_succeeded(value) is True
    for value in (b"\x00", 0, "0", False):
        assert login_succeeded(value) is False
    assert login_succeeded(None) is None
    assert login_succeeded("unknown") is None


def test_legacy_missing_login_time_is_not_invented_from_creation_time():
    from jbm_cluster_py.platform.logs.archive_legacy import event_for
    row = {"id": 1, "user_id": 2, "login_time": None, "create_time": "2025-01-22 13:35:27", "status": b"\x01", "login_type": "PASSWORD"}
    event, raw = event_for("base_account_logs", "id", row)
    assert event['category'] == 'legacy-record'
    assert event['operation'] == 'LEGACY_RECORD'
    assert event['timestampSource'] == 'create_time'
    assert event['legacy']['login_time'] is None
    event, _ = event_for("base_account_logs", "id", {**row, 'login_time': '2025-01-22 13:35:26'})
    assert event['category'] == 'login' and 'timestampSource' not in event
    with pytest.raises(ValueError, match='保留SQL'):
        event_for("base_account_logs", "id", {**row, 'create_time': None})


@pytest.mark.asyncio
@pytest.mark.parametrize('concurrent_change', [False, True])
async def test_null_event_time_cursor_migrates_all_pages_using_real_creation_time(tmp_path, monkeypatch, concurrent_change):
    from types import SimpleNamespace
    from sqlalchemy.ext.asyncio import create_async_engine
    from jbm_cluster_py.platform.logs import archive_legacy
    url = 'sqlite+aiosqlite:///' + (tmp_path / 'history.db').as_posix()
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text('CREATE TABLE base_account_logs(id INTEGER PRIMARY KEY,user_id INTEGER,login_time TEXT,create_time TEXT,status INTEGER,login_type TEXT)'))
        await conn.execute(text("INSERT INTO base_account_logs VALUES (:id,1,NULL,'2025-01-22 13:35:27',1,'PASSWORD')"), [{'id': i} for i in range(1, 103)])
        await conn.execute(text('CREATE TABLE gateway_logs(id TEXT PRIMARY KEY,request_time TEXT)'))
    await engine.dispose()
    facts = []
    class Archive:
        enabled = True
        backup = tmp_path / 'backup'
        def __init__(self, *args, **kwargs): pass
        async def start(self): pass
        async def handle_many(self, events):
            facts.extend(events)
            if concurrent_change:
                async with engine.begin() as conn:
                    await conn.execute(text("UPDATE base_account_logs SET login_type='CHANGED' WHERE id=99"))
    monkeypatch.setattr(archive_legacy, 'SecurityAuditStore', Archive)
    config = SimpleNamespace(database={'url': url}, get=lambda *args: {})
    if concurrent_change:
        with pytest.raises(ValueError, match='并发变化'):
            await archive_legacy.migrate(config, delete=True)
        async with engine.connect() as conn:
            assert (await conn.execute(text('SELECT COUNT(*) FROM base_account_logs'))).scalar() == 102
        await engine.dispose()
        return
    result = await archive_legacy.migrate(config, delete=True)
    assert result[0]['verified'] == result[0]['deleted'] == 102
    assert result[0]['remainingSqlRows'] == 0
    assert len(facts) == 102 and all(row['category'] == 'legacy-record' for row in facts)
    assert len(list((tmp_path / 'backup').rglob('*.json'))) == 102


def test_tenant_admin_scope_is_server_bound_and_global_admin_is_unrestricted():
    tenant = {"userId": 2100, "tenantId": 1, "roles": ["tenant_admin"]}
    assert audit_reader_scope(tenant, Headers()) == "1"
    assert audit_query_scope({"tenantScopeVerified": False}, "1") == {"tenantId": "1", "tenantScopeVerified": True}
    assert audit_query_scope({"tenantId": 1}, "1")["tenantScopeVerified"] is True
    for name in ("tenantId", "X-Tenant-Id", "X-Resource-Tenant-Id"):
        with pytest.raises(HTTPException):
            audit_reader_scope(tenant, Headers({name: "2"}))
    for body in ({"tenantId": "2"}, {"tenantId": ["1", "2"]}):
        with pytest.raises(HTTPException):
            audit_query_scope(body, "1")
    for actor in ({"roles": ["tenant_admin"]}, {"tenantId": 1, "roles": ["business_user"]}, {"roles": ["security_auditor"]}):
        with pytest.raises(HTTPException):
            audit_reader_scope(actor, Headers())
    assert audit_reader_scope({"admin": True, "tenantId": 1}, Headers()) is None
    assert audit_reader_scope({"roles": ["security_auditor"], "permissions": ["ACTION_security.audit.read"]}, Headers()) is None


@pytest.mark.asyncio
async def test_loki_query_requires_verified_tenant_scope_even_for_root_owned_records(tmp_path):
    sink = loki_sink()
    store = SecurityAuditStore({"integrity-key": "x" * 32, "backup-directory": str(tmp_path)}, loki=sink)
    store._range = AsyncMock(return_value=[])
    async def count(request):
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})
    await sink.client.aclose()
    sink.client = httpx.AsyncClient(transport=httpx.MockTransport(count))
    await store.query(audit_query_scope({}, "1"))
    selector = store._range.call_args.args[0]
    assert '| tenantId = "1"' in selector
    assert '| tenantScopeVerified = "true"' in selector
    await store.query(audit_query_scope({}, None))
    assert "tenantScopeVerified" not in store._range.call_args.args[0]
    await sink.stop()


def loki_sink():
    sink = LokiSink({"enabled": True, "url": "http://test/loki/api/v1/push", "username": "test", "password": "test"})
    async def handler(request):
        return httpx.Response(204)
    sink.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return sink


@pytest.mark.asyncio
async def test_outbox_survives_delivery_failure_and_only_archive_ack_cleans_it(tmp_path):
    kafka = type("Kafka", (), {"enabled": True, "publish_json": AsyncMock(side_effect=ConnectionError("offline"))})()
    db = {"url": "sqlite+aiosqlite:///" + (tmp_path / "queue.db").as_posix()}
    outbox = AuditOutbox({"enabled": True}, kafka, db)
    await outbox.start()
    await outbox.stop()
    event = audit_event("auth", userId="1", operation="LOGIN", password="must-not-store")
    assert "password" not in event
    await outbox.record(event)
    with pytest.raises(ConnectionError):
        await outbox.flush()
    kafka.publish_json.side_effect = None
    await outbox.flush()
    async with outbox.engine.connect() as conn:
        assert (await conn.execute(text("SELECT COUNT(*) FROM security_audit_outbox"))).scalar() == 1
    sink = loki_sink()
    store = SecurityAuditStore({"enabled": True, "integrity-key": "x" * 32, "backup-directory": str(tmp_path / "backup")}, loki=sink, outbox_engine=outbox.engine)
    saved = []
    async def find(_event):
        if not saved:
            saved.append({**event, "integritySignature": store.envelope(event)[1]})
            return []
        return saved
    store._find = find
    await store.handle(event)
    await store.handle(event)  # Kafka redelivery is idempotent, backup is not overwritten.
    async with outbox.engine.connect() as conn:
        assert (await conn.execute(text("SELECT COUNT(*) FROM security_audit_outbox"))).scalar() == 0
    assert len(list((tmp_path / "backup").rglob("*.json"))) == 1
    await store.stop()
    await sink.stop()
    await outbox.engine.dispose()


@pytest.mark.asyncio
async def test_tampering_and_archive_failure_do_not_erase_outbox(tmp_path):
    config = {"enabled": True, "integrity-key": "x" * 32, "backup-directory": str(tmp_path)}
    sink = loki_sink()
    store = SecurityAuditStore(config, loki=sink)
    event = audit_event("gateway", userId="1", tenantId="2", operation="PUT", target="/user/3/roles", success=False)
    store._find = AsyncMock(return_value=[])
    # An acknowledged insert without matching readback must fail.
    with pytest.raises(ValueError, match="回读"):
        await store.handle(event)
    changed = {**event, "success": True}
    with pytest.raises(ValueError, match="冲突"):
        await store.handle(changed)
    payload, signature = store.envelope(event)
    with pytest.raises(ValueError, match="完整性"):
        store.verify(payload + " ", signature)
    rotated = SecurityAuditStore({**config, "integrity-key-id": "v2", "integrity-key": "y" * 32, "verification-keys": {"v1": "x" * 32}}, loki=sink)
    rotated.verify(payload, signature)
    await store.stop()
    await rotated.stop()
    await sink.stop()


def test_no_short_retention_or_default_integrity_secret():
    with pytest.raises(ValueError):
        SecurityAuditStore({"keep-days": 30}, loki=loki_sink())


@pytest.mark.asyncio
async def test_bulk_backup_verifies_every_fact_and_preserves_it_on_redelivery(tmp_path):
    sink = loki_sink()
    store = SecurityAuditStore({"enabled": True, "integrity-key": "x" * 32, "backup-directory": str(tmp_path)}, loki=sink)
    saved, pushes = [], []
    async def transport(request):
        body = json.loads(request.content)
        pushes.append(body)
        assert len(list(tmp_path.rglob('*.json'))) == 100
        for stream in body['streams']:
            saved.extend(stream['values'])
        return httpx.Response(204)
    await sink.client.aclose()
    sink.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    store._range = AsyncMock(side_effect=lambda *args: list(saved))
    events = [audit_event('legacy-login', userId=i, operation='PASSWORD', success=True) for i in range(100)]
    await store.handle_many(events)
    await store.handle_many(events)
    assert len(pushes) == 1 and len(saved) == 100
    for event in events:
        envelope = json.loads(store.backup_path(event).read_text())
        store.verify(envelope['payload'], envelope['signature'])
    with pytest.raises(ValueError, match='冲突'):
        await store.handle_many([{**events[0], 'success': False}])
    assert len(pushes) == 1
    await sink.stop()


@pytest.mark.asyncio
async def test_security_publisher_keeps_source_until_loki_receipt_without_resending(tmp_path):
    from types import SimpleNamespace

    from jbm_cluster_py.common.operation_audit import OperationAuditor
    from jbm_cluster_py.common.security_audit import OPERATION_ACK_PREFIX, audit_digest
    from jbm_cluster_py.common.security_audit_delivery import SecurityAuditPublisher

    config = SimpleNamespace(service_name="auth", kafka={"enabled": True}, get={
        "jbm.security-audit.enabled": True,
        "jbm.security-audit.operation-spool-directory": str(tmp_path),
    }.get)
    sender = SecurityAuditPublisher(config, source="auth")
    sender.receipts = SimpleNamespace(client=SimpleNamespace(get=AsyncMock(return_value=None)))
    sender.kafka = SimpleNamespace(publish_json=AsyncMock(side_effect=ConnectionError("offline")))
    event = {**audit_event("auth", operation="LOGIN"), "category": "login"}
    await sender.record(event)
    source = sender.directory / (event["eventId"] + ".json")
    assert json.loads(source.read_text()) == event
    with pytest.raises(ConnectionError):
        await sender.flush()
    sender.kafka.publish_json.side_effect = None
    await sender.flush()

    restarted = SecurityAuditPublisher(config, source="auth")
    restarted.kafka = sender.kafka
    restarted.receipts = sender.receipts
    await restarted.flush()
    assert sender.kafka.publish_json.await_count == 2
    assert source.is_file()

    ack_client = SimpleNamespace(set=AsyncMock())
    log_auditor = SimpleNamespace(receipts=SimpleNamespace(client=ack_client))
    await OperationAuditor.acknowledge(log_auditor, event)
    ack_client.set.assert_awaited_once_with(
        OPERATION_ACK_PREFIX + event["eventId"], audit_digest(event), ex=7 * 86400,
    )
    sender.receipts.client.get.return_value = audit_digest(event)
    await restarted.flush()
    assert not source.exists()
    assert not (sender.directory / "submitted" / source.name).exists()


@pytest.mark.asyncio
async def test_batch_only_skips_events_with_matching_archive_receipts(tmp_path):
    from types import SimpleNamespace
    from jbm_cluster_py.common.operation_audit import OperationAuditor
    from jbm_cluster_py.common.security_audit import audit_digest

    archived = audit_event("auth", operation="LOGIN")
    pending = audit_event("gateway", operation="ACCESS")
    client = SimpleNamespace(mget=AsyncMock(return_value=[audit_digest(archived), "mismatched"]))
    publisher = SimpleNamespace(receipts=SimpleNamespace(client=client))
    sink = loki_sink()
    store = SecurityAuditStore({"enabled": True, "backup-directory": str(tmp_path)}, loki=sink)
    store.confirmed_batch = lambda events: OperationAuditor.confirmed_audit_batch(publisher, events)
    store.handle = AsyncMock()
    await store.handle_batch([archived, pending])
    store.handle.assert_awaited_once_with(pending)
    await sink.stop()


@pytest.mark.asyncio
async def test_audit_batch_commits_only_after_complete_handler_succeeds():
    from types import SimpleNamespace

    from aiokafka import TopicPartition
    from jbm_cluster_py.integrations.kafka import KafkaClient

    kafka = KafkaClient({"enabled": True, "retry-seconds": 0})
    kafka.retry_seconds = 0
    partition = TopicPartition("audit", 0)
    messages = [SimpleNamespace(offset=13, value=b'{"eventId":"one"}'),
                SimpleNamespace(offset=14, value=b'{"eventId":"two"}')]
    consumer = SimpleNamespace(getmany=AsyncMock(return_value={partition: messages}))
    calls = []

    async def handler(events):
        assert [event["eventId"] for event in events] == ["one", "two"]
        calls.append("handle")
        if len(calls) == 1:
            raise RuntimeError("Loki unavailable")

    async def commit(offsets):
        assert offsets == {partition: 15}
        calls.append("commit")
        kafka._stopped = True

    consumer.commit = commit
    await kafka._consume_batch(consumer, "audit", handler, 1000)
    assert calls == ["handle", "handle", "commit"]


@pytest.mark.asyncio
async def test_single_kafka_consumer_commits_only_the_confirmed_partition():
    from types import SimpleNamespace

    from aiokafka import TopicPartition
    from jbm_cluster_py.integrations.kafka import KafkaClient

    kafka = KafkaClient({})
    kafka.retry_seconds = 0
    actions = []

    class Consumer:
        async def __aiter__(self):
            yield SimpleNamespace(topic="business", partition=2, offset=21, value=b'{"eventId":"one"}')

        async def commit(self, offsets):
            actions.append(offsets)

    async def handler(event):
        actions.append(event["eventId"])
        if len(actions) == 1:
            raise RuntimeError("Archive read-back unavailable")

    await kafka._consume(Consumer(), "business", handler)
    assert actions == ["one", "one", {TopicPartition("business", 2): 22}]
