import asyncio
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from jbm_cluster_py.platform.job import workflow_router


def test_only_super_admin_can_submit_and_see_real_workflow_runs(monkeypatch):
    endpoint = "/sysJob/workflows/history-recovery-check"
    job_id = "39896ce9-1028-4125-b036-6726fce4d30a"
    upstream = AsyncMock(side_effect=[
        httpx.Response(201, text=job_id),
        httpx.Response(200, json=[{"id": job_id, "success": False}]),
    ])
    monkeypatch.setenv("JBM_WINDMILL_TOKEN", "fixture-token")
    monkeypatch.setattr(workflow_router, "call_windmill", upstream)
    app = FastAPI()

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.identity = {"admin": request.headers.get("X-Test-Admin") == "yes"}
        return await call_next(request)

    app.include_router(workflow_router.build_workflow_router())
    client = TestClient(app)
    assert client.get(endpoint).status_code == client.post(endpoint).status_code == 403
    assert not upstream.called
    admin = {"X-Test-Admin": "yes"}
    assert client.post(endpoint, headers=admin).json()["result"] == {"id": job_id}
    assert client.get(endpoint, headers=admin).json()["result"]["runs"][0]["state"] == "FAILED"
    assert upstream.await_args_list[0].args == ("POST", f"jobs/run/p/{workflow_router.SCRIPT_PATH}")


def test_calculation_summary_distinguishes_overlap_from_verified_result(monkeypatch):
    row = {"id": "job", "started_at": "2026-12-01T06:40:45Z", "success": True}
    upstream = AsyncMock(side_effect=[
        httpx.Response(200, json={"result": "not allowed to overlap with other, scheduling next iteration"}),
        httpx.Response(200, json={"result": {"waitingSource": 240, "verifiedRows": 5544}}),
    ])
    monkeypatch.setattr(workflow_router, "call_windmill", upstream)

    skipped = asyncio.run(workflow_router.calculation_run_summary(row))
    passed = asyncio.run(workflow_router.calculation_run_summary(row))

    assert skipped["state"] == "SKIPPED"
    assert skipped["createdAt"] == row["started_at"]
    assert passed["state"] == "SUCCESS"
    assert passed["waitingSource"] == 240
    assert passed["verifiedRows"] == 5544
