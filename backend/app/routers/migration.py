"""仓批编号迁移过渡接口。

所有业务判断在 ``app.services.migration.MigrationService``；本路由只做参数接收、
错误映射和结果返回。路由在资源路由之前注册，``/api/migration/**`` 与
``/api/warehouse/**`` 下的迁移专用路径不会被通用 ``/{module}/{entry_id}`` 吞掉。

接口同时接受中英文键名（由服务层 ``pick`` 兼容），返回体也保留中英文业务字段。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from app.services.migration import MigrationError, migration_service

router = APIRouter(tags=["仓批编号迁移过渡"])


def _call(fn, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except MigrationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc


# ---------------------------------------------------------------- 总览/模式
@router.get("/api/migration/overview")
def migration_overview() -> dict[str, Any]:
    """迁移切换总览：模式、计数、同号组、凭据、未消歧请求、最近事件。"""
    return _call(migration_service.overview)


@router.get("/api/migration/mode")
def get_migration_mode() -> dict[str, Any]:
    """读取新旧环境仓批引用切换模式（legacy/dual/new）。"""
    return _call(migration_service.get_mode)


@router.post("/api/migration/mode")
def set_migration_mode(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """切换仓批引用模式：legacy 旧文本 / dual 双轨 / new 稳定实体。"""
    mode = body.get("mode") or body.get("切换模式")
    return _call(migration_service.set_mode, str(mode),
                 actor=str(body.get("actor") or body.get("operator") or "管理员"))


# ---------------------------------------------------------------- 引用解析
@router.get("/api/migration/resolve")
def preview_resolve(
    reference: str = Query(...),
    warehouse: str | None = Query(default=None),
    credential_id: str | None = Query(default=None),
    order_id: int | None = Query(default=None),
    draft_id: int | None = Query(default=None),
    channel: str | None = Query(default=None),
    actor: str = Query(default="查询"),
) -> dict[str, Any]:
    """只解析不落库：唯一可辨返回 resolved；重复无依据返回 ambiguous 与候选。"""
    payload = {
        "reference": reference, "warehouse": warehouse,
        "credential_id": credential_id, "order_id": order_id,
        "draft_id": draft_id, "channel": channel, "actor": actor,
    }
    return _call(migration_service.preview_reference, payload)


@router.post("/api/migration/resolve")
def resolve_reference(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """解析旧登记文本/新实体引用；重复且无依据时创建或复用消歧请求并写审计。"""
    return _call(migration_service.resolve_reference, body)


@router.get("/api/migration/batches")
def list_migration_batches() -> dict[str, Any]:
    """仓批实体清单及同号分组、凭据绑定情况。"""
    return _call(migration_service.list_batches)


# ---------------------------------------------------------------- 过渡凭据
@router.get("/api/migration/credentials")
def list_credentials(
    text: str | None = Query(default=None),
    warehouse: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    return _call(migration_service.list_credentials, text=text,
                 warehouse=warehouse, status=status)


@router.post("/api/migration/credentials")
def create_credential(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """为实际仓批签发仓批编号过渡凭据（仓库作用域）。"""
    return _call(migration_service.create_credential, body)


@router.get("/api/migration/credentials/{credential_id}")
def get_credential(credential_id: str) -> dict[str, Any]:
    return _call(migration_service.get_credential, credential_id)


@router.post("/api/migration/credentials/{credential_id}/consume")
def consume_credential(credential_id: str,
                       body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """采购继续下达时消费过渡凭据；支持幂等键，重放不重复扣减。"""
    return _call(migration_service.consume_credential, credential_id, body)


# ---------------------------------------------------------------- 消歧请求
@router.get("/api/migration/requests")
def list_requests(status: str | None = Query(default=None),
                  text: str | None = Query(default=None)) -> dict[str, Any]:
    """列出消歧请求（候选快照在创建时冻结，改号不回写）。"""
    return _call(migration_service.list_requests, status=status, text=text)


@router.get("/api/migration/requests/{request_id}")
def get_request(request_id: str) -> dict[str, Any]:
    return _call(migration_service.get_request, request_id)


@router.post("/api/migration/requests/{request_id}/resolve")
def resolve_request(request_id: str,
                    body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """核定消歧请求到具体仓批；continue_issue=true 时从原草稿继续下达。"""
    return _call(migration_service.resolve_request, request_id, body)


@router.post("/api/migration/requests/{request_id}/cancel")
def cancel_request(request_id: str,
                   body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """忽略/关闭消歧请求，但记录保留。"""
    return _call(migration_service.cancel_request, request_id, body)


# ---------------------------------------------------------------- 审计/回查
@router.get("/api/migration/events")
def list_events(
    event_type: str | None = Query(default=None),
    text: str | None = Query(default=None),
    order_id: int | None = Query(default=None),
    credential_id: str | None = Query(default=None),
    request_id: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=2000),
) -> dict[str, Any]:
    """审计台账：核对每次解析/改号/消费/核发当次具体使用的实体。"""
    return _call(migration_service.list_events, event_type=event_type, text=text,
                 order_id=order_id, credential_id=credential_id,
                 request_id=request_id, limit=limit)


@router.get("/api/migration/audit")
def audit_ledger(
    event_type: str | None = Query(default=None),
    order_id: int | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=2000),
) -> dict[str, Any]:
    """审计台账别名（历史部署回查入口）。"""
    return _call(migration_service.list_events, event_type=event_type,
                 order_id=order_id, limit=limit)


@router.get("/api/migration/orders/{order_id}/reference")
def order_reference(order_id: int) -> dict[str, Any]:
    """采购单的旧约定参考档案：原登记文本、当时货物快照、核定指向与全部相关事件。"""
    return _call(migration_service.order_reference, order_id)


# ---------------------------------------------------------------- 统一提交/下达
@router.post("/api/migration/submissions")
def submit_submission(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """新旧入口统一提交：action=draft/submit/issue；支持 order_id 或内联 draft。

    重复旧号无依据时返回 ``ok=false, outcome=ambiguous`` 与消歧请求；
    带相同 idempotency_key 重提同一单返回 deduplicated=true，不重复占货。
    """
    return _call(migration_service.submit_submission, body)


@router.post("/api/migration/purchase/{order_id}/submit")
def submit_purchase(order_id: int,
                    body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """对已有采购单执行迁移感知的提交确认（解析并核定指向）。"""
    actor = str(body.get("actor") or body.get("operator") or "工作台")
    return _call(migration_service.submit_purchase, order_id, actor=actor,
                 channel=str(body.get("channel") or "migration_api"))


@router.post("/api/migration/purchase/{order_id}/issue")
def issue_purchase(order_id: int,
                   body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """对已有采购单执行迁移感知下达：快照、核定、占货、消费凭据、审计。"""
    return _call(migration_service.issue_purchase, order_id,
                 actor=str(body.get("actor") or body.get("operator") or "工作台"),
                 channel=str(body.get("channel") or "migration_api"),
                 idempotency_key=body.get("idempotency_key") or body.get("幂等键"),
                 quantity=body.get("quantity") or body.get("数量"),
                 reference=body.get("reference") or body.get("旧登记文本"),
                 warehouse_hint=body.get("warehouse") or body.get("库别"),
                 credential_id=body.get("credential_id") or body.get("凭据编号"),
                 resume_request_id=body.get("resume_request_id") or body.get("消歧请求编号"),
                 remark=body.get("remark") or body.get("备注", ""))


@router.post("/api/migration/purchase/{order_id}/withdraw")
def withdraw_purchase(order_id: int,
                       body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """撤回采购单并释放仓批占用、回退凭据消费。"""
    return _call(migration_service.withdraw_purchase, order_id,
                 actor=str(body.get("actor") or body.get("operator") or "工作台"))


# ---------------------------------------------------------------- 更正登记号
@router.post("/api/migration/warehouse/{warehouse_id}/correct-number")
def correct_warehouse_number(warehouse_id: int,
                             body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """更正东库/西库仓批的登记编号；保留核定指向、货物快照与未消歧请求。"""
    return _call(migration_service.correct_registration, warehouse_id, body)


# ----------------------------------------------- 资源风格别名（便于旧入口/联调）
@router.post("/api/warehouse/{warehouse_id}/correct-registration")
def correct_registration_alias(warehouse_id: int,
                               body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """通用仓储资源风格的更正登记号入口。"""
    return _call(migration_service.correct_registration, warehouse_id, body)


@router.post("/api/warehouse/{warehouse_id}/correct-number")
def correct_number_alias(warehouse_id: int,
                         body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(migration_service.correct_registration, warehouse_id, body)


@router.get("/api/warehouse/transition-credentials")
def list_transition_credentials(
    text: str | None = Query(default=None),
    warehouse: str | None = Query(default=None),
) -> dict[str, Any]:
    return _call(migration_service.list_credentials, text=text, warehouse=warehouse)


@router.post("/api/warehouse/transition-credentials")
def create_transition_credential(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(migration_service.create_credential, body)


@router.post("/api/warehouse/transition-credentials/{credential_id}/consume")
def consume_transition_credential(credential_id: str,
                                  body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(migration_service.consume_credential, credential_id, body)


@router.get("/api/warehouse/disambiguations")
def list_disambiguations(status: str | None = Query(default=None),
                         text: str | None = Query(default=None)) -> dict[str, Any]:
    return _call(migration_service.list_requests, status=status, text=text)


@router.post("/api/warehouse/disambiguations/{request_id}/resolve")
def resolve_disambiguation(request_id: str,
                           body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return _call(migration_service.resolve_request, request_id, body)


@router.get("/api/warehouse/migration-events")
def warehouse_migration_events(
    event_type: str | None = Query(default=None),
    order_id: int | None = Query(default=None),
    limit: int = Query(default=300, ge=1, le=2000),
) -> dict[str, Any]:
    return _call(migration_service.list_events, event_type=event_type,
                 order_id=order_id, limit=limit)
