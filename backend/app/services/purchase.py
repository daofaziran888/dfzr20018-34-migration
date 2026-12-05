"""采购订单领域服务。

旧约定下采购单以 ``关联仓储批次`` 文本（仓储 ``登记编号``）关联仓批；迁移期同号
（东库/西库 JK-12）会重复。登记建草稿时只做存在性与状态的候选校验，真正的
解析/消歧/凭据消费/占货在动作与迁移接口中由 ``app.services.migration`` 统一完成，
保证“重复旧号没有依据时不默认第一条、同单重提不多占货”。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.migration import migration_service
from app.store import store


class PurchaseService(BaseModuleService):
    MODULE = "purchase"
    ENTITY = "订单"
    OPERATION_TERM = "下达订单"
    LIST_FIELDS = ["采购商", "药材品种", "订购数量", "交货日期", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["采购商", "药材品种", "订购数量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"下达订单": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    ACTION_HOLD = None
    # 迁移过渡相关字段随采购单持久化（不在通用列表列中，也不是跨模块引用字段）
    PRESERVE_FIELDS = [
        "关联仓储批次",  # 兼容旧入口直接作为扩展字段提交
        "旧登记文本", "原登记文本", "意向库别", "核定所属仓库",
        "核定仓批实体号", "仓批实体号", "resolved_warehouse_id", "核定依据",
        "过渡凭据编号", "凭据编号", "幂等键", "提交键", "提交渠道",
        "源草稿编号", "消歧请求编号", "迁移状态", "货物快照", "最近核发事件",
    ]

    def _warehouse_candidates(self, ref: str) -> list[dict[str, Any]]:
        """按旧登记文本或新实体号找仓批候选（读当前事务快照）。"""
        rows = store.rows("warehouse")
        value = str(ref or "").strip()
        if not value:
            return []
        entity = migration_service._find_entity(rows, value)  # noqa: SLF001
        if entity is not None:
            return [entity]
        return [r for r in rows if str(r.get("登记编号") or "").strip() == value]

    def _validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors = []
        warehouse_id = values.get("关联仓储批次") or values.get("旧登记文本") or values.get("原登记文本")
        if warehouse_id:
            candidates = self._warehouse_candidates(str(warehouse_id))
            if not candidates:
                errors.append(f"仓储批次 {warehouse_id} 不存在")
            elif len(candidates) == 1 and candidates[0].get("status") != "已确认":
                errors.append(
                    f"仓储批次 {warehouse_id} 状态为 {candidates[0].get('status')}，需先确认入库")
            # 多个同号候选时草稿允许登记；提交/下达阶段必须消歧或凭凭据/库别依据核定
        return errors

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """采购动作改走迁移感知流程，保证解析、消歧、凭据消费与幂等占用一致。"""
        if action == "提交确认":
            return migration_service.submit_for_action(entry_id)
        if action == "下达订单":
            return migration_service.issue_for_action(entry_id)
        if action == "撤回记录":
            return migration_service.withdraw_for_action(entry_id)
        return super().run_action(entry_id, action)

    def _validate_action(self, entry: dict[str, Any], action: str) -> str | None:
        # 动作校验已由 MigrationService 在单事务内完成；保留钩子兼容性。
        return None
