from __future__ import annotations

import base64
import html
import logging
import os
import re
from typing import Any, Mapping

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from jbm_cluster_py.common.result import fail, ok
from jbm_cluster_py.platform.auth.jwt import JwtError
from jbm_cluster_py.platform.auth.service import AuthError, AuthService
from jbm_cluster_py.common.api_access import is_platform

logger = logging.getLogger(__name__)


def build_auth_router(auth_service: AuthService) -> APIRouter:
    router = APIRouter()

    @router.get("/oauth2/session/status")
    @router.post("/oauth2/session/activity")
    async def session_status(request: Request) -> JSONResponse:
        try:
            result = await auth_service.session_status(_bearer_token(request), activity=request.method == "POST")
            return JSONResponse(content=ok(result), headers={"Cache-Control": "no-store"})
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content={**fail(None, str(exc), code), "error": getattr(exc, "oauth_error", None) or "invalid_token", "session_reason": getattr(exc, "session_reason", None)}, headers={"Cache-Control": "no-store"})

    async def password_proof_response(action):
        try:
            return JSONResponse(content=ok(await action()), headers={"Cache-Control": "no-store"})
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code),
                                headers={"Cache-Control": "no-store"})

    @router.get("/oauth2/password-proofs/key")
    async def password_proof_key(request: Request):
        return await password_proof_response(lambda: auth_service.password_proof_key(_bearer_token(request)))

    @router.post("/oauth2/password-proofs")
    async def issue_password_proof(request: Request, body: dict):
        return await password_proof_response(lambda: auth_service.issue_password_proof(_bearer_token(request), body))

    @router.post("/oauth2/password-proofs/consume")
    async def consume_password_proof(request: Request, body: dict):
        return await password_proof_response(lambda: auth_service.consume_password_proof(
            _bearer_token(request), body.get("verificationToken"), body.get("action"), body.get("target"),
        ))

    @router.post("/oauth2/token")
    async def token(request: Request) -> JSONResponse:
        form = await _request_params(request)
        _add_login_context(form, request)
        form["password_encrypted"] = _password_encrypted(request)
        try:
            grant_type = str(form.get("grant_type") or "").strip()
            if grant_type == "password":
                result = await auth_service.password_token(form)
            elif grant_type == "client_credentials":
                result = await auth_service.client_credentials_token(form)
            elif grant_type == "refresh_token":
                result = await auth_service.refresh_token(form)
            elif grant_type == "authorization_code":
                result = await auth_service.authorization_code_token(form)
            else:
                raise AuthError(
                    "不支持的grant_type: %s" % (grant_type or "<empty>"),
                    400,
                    "unsupported_grant_type",
                )
            return JSONResponse(
                status_code=200,
                content=result,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        except AuthError as exc:
            await auth_service.record_token_failure(form, exc)
            message = str(exc)
            error = exc.oauth_error or (
                "unsupported_grant_type"
                if "grant_type" in message
                else "invalid_client"
                if "客户端" in message and exc.code == 401
                else "invalid_grant"
                if exc.code in {401, 423}
                else "invalid_request"
            )
            return JSONResponse(
                status_code=503 if exc.code >= 500 else 401 if error == "invalid_client" else 400,
                content={"error": error, "error_description": message, **({"captcha_required": True} if exc.captcha_required else {})},
                headers={
                    "Cache-Control": "no-store",
                    "Pragma": "no-cache",
                    **({"WWW-Authenticate": 'Basic realm="oauth2/token"'} if error == "invalid_client" else {}),
                },
            )

    @router.get("/oauth2/authorize")
    async def authorize(request: Request) -> HTMLResponse:
        params = dict(request.query_params)
        try:
            await auth_service.validate_authorization_request(params)
            return HTMLResponse(_authorize_login_html(params))
        except AuthError as exc:
            return HTMLResponse(
                _authorize_error_html(exc.oauth_error or "invalid_request", str(exc)),
                status_code=exc.code,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

    @router.post("/oauth2/authorize")
    async def authorize_submit(request: Request):
        form = await _request_params(request)
        _add_login_context(form, request)
        form["password_encrypted"] = _password_encrypted(request)
        try:
            location = await auth_service.authorize_code_login(form)
            return RedirectResponse(
                location,
                status_code=303,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        except AuthError as exc:
            return HTMLResponse(
                _authorize_error_html(exc.oauth_error or "access_denied", str(exc)),
                status_code=exc.code,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

    @router.get("/oauth2/miniapp/options")
    async def miniapp_options(client_id: str = "", app_id: str = "") -> JSONResponse:
        return JSONResponse(content=ok(auth_service.wechat_phone_options(client_id, app_id)),
                            headers={"Cache-Control": "no-store"})

    @router.post("/oauth2/doLogin")
    async def oauth_do_login(request: Request) -> JSONResponse:
        form = await _request_params(request)
        _add_login_context(form, request)
        form["password_encrypted"] = _password_encrypted(request)
        try:
            return JSONResponse(status_code=200, content=ok(await auth_service.authorize_code_login(form)))
        except AuthError as exc:
            if not getattr(exc, "login_audited", False):
                await auth_service.record_session_event("LOGIN_FAILED", {}, form, status=0, message=str(exc))
            body = fail(None, str(exc), exc.code)
            if exc.captcha_required:
                body["captcha_required"] = True
            if exc.oauth_error == "miniapp_phone_required":
                body["error"] = exc.oauth_error
            return JSONResponse(status_code=exc.code, content=body)

    @router.get("/oauth2/apps")
    async def oauth_apps() -> JSONResponse:
        return JSONResponse(status_code=200, content=ok(await auth_service.public_clients()))

    @router.post("/oauth2/refresh")
    async def refresh(request: Request) -> JSONResponse:
        form = await _request_params(request)
        _add_login_context(form, request)
        form.setdefault("grant_type", "refresh_token")
        try:
            return JSONResponse(status_code=200, content=ok(await auth_service.refresh_token(form)))
        except AuthError as exc:
            await auth_service.record_token_failure(form, exc)
            return JSONResponse(status_code=exc.code, content=fail(None, str(exc), exc.code))

    @router.post("/oauth2/client_token")
    async def client_token(request: Request) -> JSONResponse:
        form = await _request_params(request)
        form.setdefault("grant_type", "client_credentials")
        try:
            return JSONResponse(status_code=200, content=ok(await auth_service.client_credentials_token(form)))
        except AuthError as exc:
            return JSONResponse(status_code=exc.code, content=fail(None, str(exc), exc.code))

    @router.post("/oauth2/register")
    async def register(request: Request) -> JSONResponse:
        form = await _request_params(request)
        form["password_encrypted"] = _password_encrypted(request)
        try:
            return JSONResponse(status_code=200, content=ok(await auth_service.register(form)))
        except AuthError as exc:
            return JSONResponse(status_code=exc.code, content=fail(None, str(exc), exc.code))

    @router.post("/oauth2/mobile/code")
    async def mobile_bind_code(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            token = await _require_login(request, auth_service)
            return JSONResponse(
                status_code=200,
                content=ok(await auth_service.send_mobile_bind_code(token, str(params.get("mobile") or ""))),
            )
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(False, str(exc), code))

    @router.post("/oauth2/miniapp/mobile/bind")
    async def wechat_mobile_bind(request: Request) -> JSONResponse:
        params = await _request_params(request)
        _add_login_context(params, request)
        try:
            token = await _require_login(request, auth_service)
            return JSONResponse(content=ok(await auth_service.bind_wechat_mobile(token, params)))
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code))

    @router.post("/oauth2/mobile/bind")
    async def mobile_bind(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            token = await _require_login(request, auth_service)
            return JSONResponse(
                status_code=200,
                content=ok(
                    await auth_service.bind_mobile(
                        token,
                        str(params.get("mobile") or ""),
                        str(params.get("code") or ""),
                    )
                ),
            )
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code))

    @router.post("/oauth2/email/code")
    async def email_bind_code(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            token = await _require_login(request, auth_service)
            return JSONResponse(
                status_code=200,
                content=ok(await auth_service.send_email_bind_code(token, str(params.get("email") or ""))),
            )
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(False, str(exc), code))

    @router.post("/oauth2/email/bind")
    async def email_bind(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            token = await _require_login(request, auth_service)
            return JSONResponse(
                status_code=200,
                content=ok(
                    await auth_service.bind_email(
                        token,
                        str(params.get("email") or ""),
                        str(params.get("code") or ""),
                    )
                ),
            )
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code))

    @router.post("/oauth2/renewal")
    async def renewal(request: Request) -> JSONResponse:
        try:
            await _require_login(request, auth_service)
            return JSONResponse(status_code=200, content=ok(None, "续签成功"))
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code))

    @router.post("/oauth2/doConfirm")
    async def oauth_do_confirm(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            return JSONResponse(
                status_code=200,
                content=ok(await auth_service.confirm_qr_login(str(params.get("code") or ""), _bearer_token(request))),
            )
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code))

    @router.get("/oauth2/thirdparty/{provider}/callback")
    async def thirdparty_callback(provider: str, request: Request) -> JSONResponse:
        params = await _request_params(request)
        _add_login_context(params, request)
        try:
            return JSONResponse(
                status_code=200,
                content=ok(await auth_service.thirdparty_code_login(provider, params)),
            )
        except AuthError as exc:
            return JSONResponse(status_code=exc.code, content=fail(None, str(exc), exc.code))

    @router.get("/oauth2/callback")
    async def oauth_callback() -> JSONResponse:
        return JSONResponse(status_code=503, content=fail(None, "授权码登录通道未配置", 503))

    @router.post("/oauth2/control-session/validate")
    async def validate_control_session(request: Request) -> JSONResponse:
        request_id = request.headers.get("X-Request-ID", "")
        trace = os.getenv("JBM_CONTROL_TIMING") == "1" and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_id)
        try:
            if trace:
                timings = {}
                await auth_service.validate_control_session(_bearer_token(request), timings=timings)
                logger.info("Control session request_id=%s %s", request_id,
                            " ".join(f"{key}_ms={value:.2f}" for key,value in timings.items()))
            else:
                await auth_service.validate_control_session(_bearer_token(request))
        except (AuthError, JwtError) as exc:
            status = getattr(exc, "code", 401)
            return JSONResponse(content=fail(None, str(exc), status), status_code=status,
                                headers={"Cache-Control": "no-store"})
        return JSONResponse(content=ok({"active": True}), headers={"Cache-Control": "no-store"})

    @router.get("/oauth2/userinfo")
    async def userinfo_get(request: Request) -> JSONResponse:
        return await _userinfo(request, auth_service)

    @router.post("/oauth2/userinfo")
    async def userinfo_post(request: Request) -> JSONResponse:
        return await _userinfo(request, auth_service)

    @router.delete("/oauth2/logout")
    @router.post("/oauth2/logout")
    async def logout(request: Request) -> JSONResponse:
        params = await _request_params(request)
        _add_login_context(params, request)
        token = _bearer_token(request) or str(params.get("access_token") or "")
        refresh_token = str(params.get("refresh_token") or "")
        return JSONResponse(status_code=200, content=ok(await auth_service.logout(token, refresh_token, params)))

    @router.post("/oauth2/revoke")
    async def revoke(request: Request) -> JSONResponse:
        form = await _request_params(request)
        _add_login_context(form, request)
        try:
            await auth_service.revoke_token(form)
            return JSONResponse(
                status_code=200,
                content={},
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        except AuthError as exc:
            error = exc.oauth_error or "invalid_request"
            return JSONResponse(
                status_code=401 if error == "invalid_client" else 400,
                content={"error": error, "error_description": str(exc)},
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

    @router.post("/oauth2/introspect")
    async def introspect(request: Request) -> JSONResponse:
        form = await _request_params(request)
        try:
            result = await auth_service.introspect_token(form)
            return JSONResponse(
                status_code=200,
                content=result,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        except AuthError as exc:
            error = exc.oauth_error or "invalid_request"
            return JSONResponse(
                status_code=401 if error == "invalid_client" else 400,
                content={"error": error, "error_description": str(exc)},
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

    @router.get("/oauth2/publicKey")
    async def public_key(app_id: str = "") -> JSONResponse:
        public_key_value = await auth_service.public_key(app_id)
        if not public_key_value:
            return JSONResponse(status_code=404, content=fail(None, "客户端不存在或未配置公钥", 404))
        return JSONResponse(status_code=200, content=ok(public_key_value))

    @router.get("/captcha/pkey")
    async def captcha_public_key(appKey: str = "") -> JSONResponse:
        public_key_value = await auth_service.public_key(appKey)
        if not public_key_value:
            return JSONResponse(status_code=404, content=fail(None, "客户端不存在或未配置公钥", 404))
        return JSONResponse(status_code=200, content=ok(public_key_value))

    @router.get("/captcha/vcode64")
    async def captcha_vcode64(width: int = 120, height: int = 40) -> JSONResponse:
        return JSONResponse(status_code=200, content=ok(await auth_service.captcha_base64(width, height)))

    @router.post("/captcha/verify")
    async def captcha_verify(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            return JSONResponse(
                status_code=200,
                content=ok(await auth_service.verify_captcha(str(params.get("vcode") or ""))),
            )
        except AuthError as exc:
            return JSONResponse(status_code=exc.code, content=fail(False, str(exc), exc.code))

    @router.post("/captcha/pcode")
    async def captcha_pcode(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            return JSONResponse(
                status_code=200,
                content=ok(
                    await auth_service.send_phone_code(
                        str(params.get("phone") or ""),
                        str(params.get("vcode") or ""),
                    )
                ),
            )
        except AuthError as exc:
            return JSONResponse(status_code=exc.code, content=fail(False, str(exc), exc.code))

    @router.get("/captcha/pcode/config")
    async def captcha_pcode_config() -> JSONResponse:
        return JSONResponse(status_code=200, content=ok(auth_service.phone_code_config()))

    @router.post("/captcha/pcode/verify")
    async def captcha_pcode_verify(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            return JSONResponse(
                status_code=200,
                content=ok(
                    await auth_service.verify_phone_code(
                        str(params.get("phone") or ""),
                        str(params.get("vcode") or ""),
                    )
                ),
            )
        except AuthError as exc:
            return JSONResponse(status_code=exc.code, content=fail(False, str(exc), exc.code))

    @router.post("/qrcode/login")
    async def qrcode_login(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            return JSONResponse(
                status_code=200,
                content=ok(
                    await auth_service.create_qr_login(
                        str(params.get("client_id") or ""),
                        str(params.get("redirect_uri") or ""),
                        int(params.get("width") or 200),
                        int(params.get("height") or 200),
                        str(params.get("code_challenge") or ""),
                        str(params.get("code_challenge_method") or ""),
                    )
                ),
            )
        except AuthError as exc:
            return JSONResponse(status_code=exc.code, content=fail(None, str(exc), exc.code))

    @router.get("/qrcode/check")
    async def qrcode_check(code: str = "") -> JSONResponse:
        try:
            state = await auth_service.qr_state(code)
            if isinstance(state, Mapping):
                return JSONResponse(status_code=200, content=ok(dict(state)))
            return JSONResponse(status_code=202, content=fail(state, "已扫描，待确认" if state == 1 else "请扫描", 202))
        except AuthError as exc:
            return JSONResponse(status_code=exc.code, content=fail(0, str(exc), exc.code))

    @router.post("/qrcode/scanned")
    async def qrcode_scanned(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            return JSONResponse(
                status_code=200,
                content=ok(await auth_service.mark_qr_scanned(str(params.get("code") or ""))),
            )
        except AuthError as exc:
            return JSONResponse(status_code=exc.code, content=fail(0, str(exc), exc.code))

    @router.post("/qrcode/confirm")
    async def qrcode_confirm(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            return JSONResponse(
                status_code=200,
                content=ok(await auth_service.confirm_qr_login(str(params.get("code") or ""), _bearer_token(request))),
            )
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code))

    @router.get("/.well-known/openid-configuration")
    @router.get("/.well-known/oauth-authorization-server")
    async def openid_configuration() -> dict[str, Any]:
        return auth_service.openid_configuration()

    @router.get("/jwks.json")
    async def jwks() -> dict[str, Any]:
        return auth_service.jwks()

    @router.post("/online/pageList")
    async def online_users(request: Request) -> JSONResponse:
        params = await _request_params(request)
        try:
            current_token = await _require_session_management(request, auth_service, "MENU_onlineUsers", "monitor:online:list")
            return JSONResponse(
                status_code=200,
                content=ok(await auth_service.online_users(params, current_token)),
            )
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code))

    @router.delete("/online/kickout/{token_id:path}")
    async def online_kickout(token_id: str, request: Request) -> JSONResponse:
        return await _online_revoke(
            token_id,
            request,
            auth_service,
            "ACTION_monitor:online:forceLogout",
            "monitor:online:forceLogout",
        )

    @router.delete("/online/logout/{token_id:path}")
    async def online_logout(token_id: str, request: Request) -> JSONResponse:
        return await _online_revoke(
            token_id,
            request,
            auth_service,
            "ACTION_monitor:online:logout",
            "monitor:online:logout",
        )

    @router.post("/online/expire")
    async def online_expire(request: Request) -> JSONResponse:
        params = await _request_params(request)
        token_id = str(params.get("tokenId") or params.get("token_id") or "")
        try:
            await _require_session_management(request, auth_service, "monitor:online:forceLogout", "monitor:online:logout")
            if not token_id:
                raise AuthError("tokenId不能为空", 400)
            minutes = max(int(params.get("minutes") or 30), 1)
            await auth_service.expire_access_session(token_id, minutes * 60)
            state = await auth_service.cache.get_json("access:" + token_id) or {}
            context = {}
            _add_login_context(context, request)
            actor = auth_service.signer.verify(_bearer_token(request)).get("user_id")
            await auth_service.record_session_event("ADMIN_EXPIRE", state, context, message="调整访问凭证有效期为" + str(minutes) + "分钟，执行者ID=" + str(actor))
            return JSONResponse(status_code=200, content=ok("设置成功"))
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code))

    @router.post("/online/expireImmediately")
    async def online_expire_immediately(request: Request) -> JSONResponse:
        params = await _request_params(request)
        token_id = str(params.get("tokenId") or params.get("token_id") or "")
        try:
            actor_token = await _require_session_management(request, auth_service, "monitor:online:forceLogout", "monitor:online:logout")
            if not token_id:
                raise AuthError("tokenId不能为空", 400)
            token_id = token_id.strip().lower()
            await auth_service.consume_password_proof(
                actor_token, request.headers.get("X-Password-Verification"), "session.kick", token_id,
            )
            state = await auth_service.cache.get_json("access:" + token_id) or await auth_service.cache.get_json("session_family:" + token_id) or {}
            if state.get("familyId"):
                state = await auth_service.cache.get_json("family_session:" + str(state["familyId"])) or state
            await auth_service.revoke_access_session(token_id)
            context = {}
            _add_login_context(context, request)
            actor = auth_service.signer.verify(_bearer_token(request)).get("user_id")
            await auth_service.record_session_event("ADMIN_REVOKE", state, context, message="管理员立即下线会话，执行者ID=" + str(actor))
            return JSONResponse(status_code=200, content=ok("设置成功"))
        except (AuthError, JwtError) as exc:
            code = getattr(exc, "code", 401)
            return JSONResponse(status_code=code, content=fail(None, str(exc), code))

    return router


def _authorize_login_html(params: Mapping[str, Any]) -> str:
    def field(name: str, default: str = "") -> str:
        return html.escape(str(params.get(name) or default), quote=True)

    client_id = field("client_id")
    redirect_uri = field("redirect_uri")
    scope = field("scope", "all")
    state = field("state")
    response_type = field("response_type", "code")
    code_challenge = field("code_challenge")
    code_challenge_method = field("code_challenge_method")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>JBM 认证中心</title>
  <style>
    body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #f8fafc; color: #0f172a; }}
    main {{ width: min(420px, calc(100vw - 32px)); border: 1px solid #e2e8f0; border-radius: 8px; background: #fff; padding: 28px; box-shadow: 0 10px 30px rgba(15, 23, 42, .08); }}
    h1 {{ margin: 0 0 6px; font-size: 22px; }}
    p {{ margin: 0 0 18px; color: #64748b; font-size: 14px; }}
    label {{ display: block; margin: 14px 0 6px; font-size: 13px; font-weight: 600; }}
    input {{ box-sizing: border-box; width: 100%; height: 38px; border: 1px solid #cbd5e1; border-radius: 6px; padding: 0 10px; font-size: 14px; }}
    button {{ width: 100%; height: 40px; margin-top: 18px; border: 0; border-radius: 6px; background: #2563eb; color: #fff; font-weight: 600; cursor: pointer; }}
    button:disabled {{ opacity: .65; cursor: default; }}
    .client {{ margin-top: 14px; padding: 10px; border-radius: 6px; background: #f1f5f9; color: #475569; font-size: 12px; word-break: break-all; }}
    .error {{ display: none; margin-top: 12px; color: #dc2626; font-size: 13px; }}
  </style>
</head>
<body>
  <main>
    <h1>JBM 认证中心</h1>
    <p>登录后将授权当前应用并返回业务系统。</p>
    <form id="loginForm" method="post" action="/oauth2/authorize">
      <input type="hidden" name="response_type" value="{response_type}">
      <input type="hidden" name="client_id" value="{client_id}">
      <input type="hidden" name="redirect_uri" value="{redirect_uri}">
      <input type="hidden" name="scope" value="{scope}">
      <input type="hidden" name="state" value="{state}">
      <input type="hidden" name="code_challenge" value="{code_challenge}">
      <input type="hidden" name="code_challenge_method" value="{code_challenge_method}">
      <label for="username">用户名</label>
      <input id="username" name="username" autocomplete="username" required autofocus>
      <label for="password">密码</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required>
      <button id="submitBtn" type="submit">登录并授权</button>
      <div id="error" class="error"></div>
      <div class="client">Client ID: {client_id or "未指定"}</div>
    </form>
  </main>
</body>
</html>"""


def _authorize_error_html(error: str, description: str) -> str:
    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>OAuth 授权请求无效</title></head>
<body><main><h1>授权请求无效</h1><p>%s</p><p>%s</p></main></body></html>""" % (
        html.escape(error),
        html.escape(description),
    )


async def _userinfo(request: Request, auth_service: AuthService) -> JSONResponse:
    token = _bearer_token(request) or str(request.query_params.get("access_token") or "")
    if not token:
        return JSONResponse(status_code=401, content=fail(None, "未提供access_token", 401))
    try:
        result = getattr(request.state, "oauth2_userinfo_result", None)
        if isinstance(result, (AuthError, JwtError)):
            raise result
        if result is None:
            actor_tenant = request.headers.get("X-Actor-Tenant-Id", "")
            result = await auth_service.userinfo(token, **({"actor_tenant": actor_tenant} if actor_tenant else {}))
        return JSONResponse(status_code=200, content=ok(result))
    except AuthError as exc:
        logger.warning("Userinfo authentication rejected: code=%s reason=%s", exc.code, str(exc))
        if exc.code >= 500:
            return JSONResponse(status_code=503, content=fail(None, "认证服务不可用", 503))
        if exc.code == 403:
            return JSONResponse(status_code=403, content=fail(None, "访问未获授权", 403))
        return JSONResponse(status_code=401, content=fail(None, "无效的access_token", 401))
    except JwtError as exc:
        logger.warning("Userinfo authentication rejected: reason=%s", str(exc))
        return JSONResponse(status_code=401, content=fail(None, "无效的access_token", 401))


async def _request_params(request: Request) -> dict[str, Any]:
    params: dict[str, Any] = {}
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("basic "):
        try:
            client_id, client_secret = (
                base64.b64decode(auth_header.split(None, 1)[1]).decode("utf-8").split(":", 1)
            )
            params["client_id"] = client_id
            params["client_secret"] = client_secret
        except Exception:
            pass
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
        if isinstance(body, Mapping):
            params.update(dict(body))
    elif request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        form = await request.form()
        params.update(dict(form))
    params.update(dict(request.query_params))
    return params


def _add_login_context(form: dict[str, Any], request: Request) -> None:
    from .login_security import add_login_context
    # Server-derived fields must never be supplied by login form parameters.
    form.pop("credential_id", None)
    add_login_context(form, request)


def _bearer_token(request: Request) -> str:
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return ""


async def _require_login(request: Request, auth_service: AuthService) -> str:
    token = _bearer_token(request)
    await auth_service.verify_permissions(token)
    return token


async def _require_session_management(request: Request, auth_service: AuthService, *permissions: str) -> str:
    token = _bearer_token(request)
    identity = await auth_service.userinfo(token)
    if not is_platform(identity):
        raise AuthError("会话管理仅限平台管理账号", 403)
    await auth_service.verify_permissions(token, *permissions)
    return token


async def _online_revoke(
    token_id: str,
    request: Request,
    auth_service: AuthService,
    *permissions: str,
) -> JSONResponse:
    try:
        actor_token = await _require_session_management(request, auth_service, *permissions)
        if not token_id:
            raise AuthError("tokenId不能为空", 400)
        token_id = token_id.strip().lower()
        await auth_service.consume_password_proof(
            actor_token, request.headers.get("X-Password-Verification"), "session.kick", token_id,
        )
        state = await auth_service.cache.get_json("access:" + token_id) or await auth_service.cache.get_json("session_family:" + token_id) or {}
        if state.get("familyId"):
            state = await auth_service.cache.get_json("family_session:" + str(state["familyId"])) or state
        context = {}
        _add_login_context(context, request)
        actor = auth_service.signer.verify(actor_token).get("user_id")
        await auth_service.revoke_access_session(token_id)
        await auth_service.record_session_event("ADMIN_REVOKE", state, context, message="管理员撤销会话，执行者ID=" + str(actor))
        return JSONResponse(status_code=200, content=ok(None))
    except (AuthError, JwtError) as exc:
        code = getattr(exc, "code", 401)
        return JSONResponse(status_code=code, content=fail(None, str(exc), code))


def _password_encrypted(request: Request) -> bool:
    value = request.headers.get("X-Password-Encrypted") or request.headers.get("x-password-encrypted") or ""
    return value.strip().lower() in {"1", "true", "yes", "y"}
