from __future__ import annotations

import logging
from typing import Any, Mapping

logger = logging.getLogger(__name__)

PUBLIC_INVITATION_PREVIEW = "/organization-memberships/query-public-preview"

import httpx
from fastapi import HTTPException, Request

from jbm_cluster_py.common.auth import UserInfoAuthClient


class CenterAuthClient(UserInfoAuthClient):
    def __init__(self, config: Mapping[str, Any], client: httpx.AsyncClient) -> None:
        super().__init__(
            config,
            client,
            default_public_paths=(
                "/actuator/health",
                "/health",
                "/captcha/pkey",
                "/baseAppConfig/getAppConfigByKey",
                "/security/authorize",
            ),
        )
        self.public_paths = (*self.public_paths, PUBLIC_INVITATION_PREVIEW)

    async def validate_control_session(
        self, authorization: str, *, revision: tuple[str, int] | None = None,
    ) -> None:
        from ..application.control_grants import control_request_id
        shared = getattr(self, "shared_control_session", None)
        candidate = "miss"
        if self.shared_session_mode != "authority" and shared is not None and revision is not None:
            candidate = await shared.check(authorization, revision)
        if getattr(self, "shared_session_mode", None) == "redis":
            if candidate == "active":
                if request_id := control_request_id.get():
                    logger.info("Control session source request_id=%s source=redis", request_id)
                return
            if candidate == "revoked":
                raise HTTPException(401, "登录会话已失效")
        url = self.userinfo_url.rsplit("/", 1)[0] + "/control-session/validate"
        headers = {"Authorization": authorization}
        if request_id := control_request_id.get():
            headers["X-Request-ID"] = request_id
        try:
            response = await self.client.post(url, headers=headers)
            if response.status_code in (401, 403):
                if candidate == "active":
                    logger.warning("Control shared session differs from Auth request_id=%s", control_request_id.get())
                raise HTTPException(response.status_code, "登录会话或账号授权已失效")
            response.raise_for_status()
            body = response.json()
            if body.get("success") is not True or body.get("result") != {"active": True}:
                raise ValueError("Invalid session response")
            if shared is not None and (request_id := control_request_id.get()):
                logger.info("Control session source request_id=%s source=authority shadow=%s", request_id, candidate)
            if candidate == "revoked":
                logger.warning("Control shared session differs from Auth request_id=%s", control_request_id.get())
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise HTTPException(503, "会话校验服务不可用") from exc

    async def consume_password_proof(self, request: Request, action: str, target: str) -> None:
        proof = request.headers.get("X-Password-Verification")
        if not proof:
            raise HTTPException(403, "请先验证当前账号密码")
        url = self.userinfo_url.rsplit("/", 1)[0] + "/password-proofs/consume"
        try:
            response = await self.client.post(
                url, headers={"Authorization": request.headers.get("Authorization", "")},
                json={"verificationToken": proof, "action": action, "target": target},
            )
            body = response.json()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(503, "密码验证服务暂不可用") from None
        if response.status_code >= 500:
            raise HTTPException(503, "密码验证服务暂不可用")
        if response.status_code != 200 or not isinstance(body, dict) or body.get("success") is not True:
            raise HTTPException(403, "密码验证已过期、已使用或与本次操作不符，请重新输入密码")
