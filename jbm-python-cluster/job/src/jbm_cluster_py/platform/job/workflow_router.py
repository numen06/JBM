import os
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from jbm_cluster_py.common.api_access import is_super_admin
from jbm_cluster_py.common.result import ok


SCRIPT_PATH = "u/admin/jbm_history_recovery_check"
CALCULATION_FLOWS = (
    ("定时计算", "u/admin/building_scheduled_calculation"),
    ("历史补算", "u/admin/building_historical_recovery"),
)


def require_super_admin(request: Request) -> None:
    if not is_super_admin(getattr(request.state, "identity", {})):
        raise HTTPException(403, "仅超级管理员可查看和运行计算工作流")


async def call_windmill(method: str, path: str, *, optional: bool = False, **kwargs) -> httpx.Response:
    token = os.environ.get("JBM_WINDMILL_TOKEN")
    if not token:
        raise HTTPException(503, "计算工作流尚未配置")
    url = os.environ.get("JBM_WINDMILL_URL", "http://windmill:8000").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            response = await client.request(
                method, f"{url}/api/w/jbm/{path}",
                headers={"Authorization": f"Bearer {token}"}, **kwargs,
            )
            if not optional or response.status_code != 404:
                response.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(502, "计算工作流服务未能处理请求") from exc
    return response


def run_summary(row: dict) -> dict:
    return {
        "id": row["id"],
        "createdAt": row.get("created_at"),
        "durationMs": row.get("duration_ms"),
        "state": ("SUCCESS" if row["success"] else "FAILED") if "success" in row
                 else "RUNNING" if row.get("running") else "PENDING",
    }


async def calculation_run_summary(row: dict) -> dict:
    summary = run_summary(row)
    summary["createdAt"] = row["started_at"]
    if summary["state"] != "SUCCESS":
        return summary
    response = await call_windmill(
        "GET", f"jobs_u/get/{row['id']}", params={"no_code": "true", "no_logs": "true"}
    )
    job = response.json()
    result = job.get("result")
    if isinstance(result, str) and result.startswith("not allowed to overlap with "):
        summary["state"] = "SKIPPED"
    elif isinstance(result, dict):
        summary["waitingSource"] = result.get("waitingSource")
        summary["verifiedRows"] = result.get("verifiedRows")
    return summary


def build_workflow_router() -> APIRouter:
    router = APIRouter(prefix="/sysJob/workflows", dependencies=[Depends(require_super_admin)])

    @router.get("/history-recovery-check")
    async def runs():
        if not os.environ.get("JBM_WINDMILL_TOKEN"):
            return ok({"available": False, "runs": []})
        response = await call_windmill("GET", "jobs/list", params={
            "script_path_exact": SCRIPT_PATH, "per_page": 5,
        })
        return ok({"available": True, "runs": [run_summary(row) for row in response.json()]})

    @router.get("/calculations")
    async def calculations():
        workflows = []
        if not os.environ.get("JBM_WINDMILL_TOKEN"):
            return ok(workflows)
        for name, path in CALCULATION_FLOWS:
            schedule = await call_windmill("GET", f"schedules/get/{path}", optional=True)
            if schedule.status_code == 404:
                continue
            response = await call_windmill(
                "GET", "jobs/list", params={
                    "script_path_exact": path, "job_kinds": "flow", "per_page": 6,
                },
            )
            recent = max(
                (row for row in response.json() if row.get("started_at")),
                key=lambda row: row["started_at"],
                default=None,
            )
            definition = schedule.json()
            workflows.append({"name": name, "enabled": definition["enabled"],
                              "cron": definition["schedule"],
                              "recent": await calculation_run_summary(recent) if recent else None})
        return ok(workflows)

    @router.post("/history-recovery-check")
    async def submit():
        response = await call_windmill("POST", f"jobs/run/p/{SCRIPT_PATH}", json={})
        try:
            job_id = str(UUID(response.text.strip()))
        except ValueError as exc:
            raise HTTPException(502, "计算工作流未返回有效任务编号") from exc
        return ok({"id": job_id})

    return router
