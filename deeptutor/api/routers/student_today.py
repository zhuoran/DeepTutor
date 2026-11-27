"""GET /api/student-today/tasks —— 当前登录学生的今日任务（只读）。

身份唯一来源 = 平台认证（require_auth）；不接受请求参数声明身份。
状态语义（G09-3）：401 认证失效；403 认证未启用/local-admin；503 配置/台账故障；
200 仅 ready/empty/unbound（ready 指读取成功，不是教学就绪）；内容可用性逐条 content_state。
所有响应（含错误）带防缓存头。
"""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from deeptutor.api.routers.auth import require_auth
from deeptutor.multi_user.context import get_current_user
from deeptutor.student_today.binding import BindingConfigError, binding_path_from_env, load_binding
from deeptutor.student_today.service import (
    LedgerReadError,
    RegistryConfigError,
    load_registry,
    load_student_retests,
    no_store_headers,
    project_response,
    read_student_tasks,
)

class PrivateTaskRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def private(request):
            try:
                response = await original(request)
            except RequestValidationError:
                raise _err(422, "invalid_request", "请求格式无效。") from None
            except StarletteHTTPException as exc:
                headers = dict(exc.headers or {})
                vary = {v.strip() for k, value in headers.items() if k.lower() == "vary" for v in value.split(",") if v.strip()}
                headers = {k: v for k, v in headers.items() if k.lower() not in {"cache-control", "pragma", "vary"}}
                headers.update(no_store_headers())
                headers["Vary"] = ", ".join(sorted(vary | {"Authorization", "Cookie"}))
                exc.headers = headers
                raise
            vary = {v.strip() for v in response.headers.get("vary", "").split(",") if v.strip()}
            response.headers.update(no_store_headers())
            response.headers["Vary"] = ", ".join(sorted(vary | {"Authorization", "Cookie"}))
            return response

        return private


router = APIRouter(route_class=PrivateTaskRoute)

_STUDENT_VIEW_UNBOUND = {
    "title": "学习任务",
    "note": "当前账号未绑定学生身份；请联系教练完成绑定。",
    "engineering_simulation": True,
}


def _err(status: int, code: str, detail: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": detail}, headers=no_store_headers())


def _ok(body: dict) -> JSONResponse:
    return JSONResponse(body, headers=no_store_headers())


@router.get("/student-today/tasks")
async def student_today_tasks(
    request: Request,
    payload=Depends(require_auth),
    x_deeptutor_workspace: str | None = Header(default=None),
) -> JSONResponse:
    if payload is None:
        # AUTH_ENABLED=false → require_auth 已安装 local-admin；开发默认身份不得取任务。
        raise _err(403, "auth_disabled", "认证未启用（开发模式），学生任务不可用。")
    user = get_current_user()
    if user is None or not getattr(user, "id", "") or user.id == "local-admin":
        raise _err(403, "auth_disabled", "当前为开发默认身份，不能查看学生任务。")

    # 工作区头（可选）：与平台其它路由一致地验证；数据只随身份，不随工作区变化。
    if x_deeptutor_workspace:
        try:
            from deeptutor.services.workspace.context import workspace_context

            with workspace_context(x_deeptutor_workspace.strip() or ""):
                pass
        except Exception:
            raise _err(404, "workspace_not_found", "工作区不存在。") from None

    try:
        binding = load_binding(binding_path_from_env())
    except BindingConfigError as exc:
        raise _err(503, "binding_config_error", "学生任务绑定配置异常，请联系管理员。") from exc

    student_id = binding.get(user.id)
    if student_id is None:
        return _ok({"state": "unbound", "student_view": _STUDENT_VIEW_UNBOUND, "tasks": []})

    try:
        visible = read_student_tasks(os.environ.get("STUDENT_TODAY_LEDGER_DB") or None, student_id)
    except LedgerReadError as exc:
        raise _err(503, "ledger_error", "学习台账暂不可用，请稍后再试。") from exc

    # Z20：复测行与任务列表同库；读取失败视为台账故障（缺表=无复测，正常）。
    try:
        retests = load_student_retests(os.environ.get("STUDENT_TODAY_LEDGER_DB") or None, student_id)
    except LedgerReadError as exc:
        raise _err(503, "ledger_error", "学习台账暂不可用，请稍后再试。") from exc

    try:
        registry = load_registry(os.environ.get("STUDENT_TODAY_REGISTRY") or None)
    except RegistryConfigError as exc:
        raise _err(503, "registry_config_error", "学生任务内容注册表异常，请联系管理员。") from exc

    return _ok(project_response(visible, registry, retests))
