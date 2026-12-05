"""仓批编号迁移过渡领域服务。

背景
----
旧约定：采购订单通过 ``warehouse.登记编号`` 文本关联仓储批次。两个合作库（东库/西库）
曾共用登记号 ``JK-12``，旧库数据里同号会重复；新约定改为关联稳定的仓批实体
（``warehouse.id`` / ``仓批实体号``，如 ``BATCH-EAST-JK12``）。

本服务把切换期的业务规则集中在一处，路由层不做判断：

1. 引用解析 ``resolve_reference``
   - 引用本身是稳定仓批实体号/记录 id -> 直接定位实际仓批（新入口）；
   - 旧文本在仓储台账中唯一 -> 唯一可辨，可迁移到实际仓批（``unique_number``）；
   - 旧文本命中多个同号仓批且没有库别/凭据/已核定指向等依据 -> 生成并保留
     ``消歧请求``（冻结候选快照），**绝不默认第一条**；
   - 有库别提示、过渡凭据或订单既有核定指向时，按依据定位，并校验凭据的仓库作用域
     （西库不得借东库凭据）。
2. 过渡凭据 ``credentials``：按仓库作用域绑定旧文本与实际仓批实体，承接已承诺提货；
   采购继续下达时消费并写入台账，每次消费都能核对当次具体实体。
3. 更正登记号 ``correct_registration``：只改仓储记录的登记文本并留变更史；
   已确认/已核定订单上的原登记文本、货物快照与稳定指向不动，未消歧请求的候选快照不动。
4. 采购下达 ``issue_purchase``：原子完成“解析 -> 快照 -> 核定指向 -> 占用 -> 消费凭据
   -> 审计事件”；幂等键/同一订单重放不重复占货；无法辨认时订单保持草稿并挂消歧请求，
   可从原草稿（请求核定后 ``continue_issue``）继续处理。
5. 审计台账 ``events``：每次解析、消歧、改号、凭据签发/消费、订单下达/撤回都记录
   当次使用的具体实体与依据，支持历史部署回查。

状态文档存于与业务表同一个 SQLite 文件的 ``migration_doc`` 表（单行 JSON），
业务模块行仍在 ``modules`` 表；所有写操作在同一个 ``BEGIN IMMEDIATE`` 事务内
同时更新两类数据。
"""
from __future__ import annotations

import copy
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.seed import MIGRATION_SEED_DOC
from app.store import store

# 引用切换模式
MODE_LEGACY = "legacy"  # 旧环境：只接受旧登记文本
MODE_DUAL = "dual"      # 切换期：旧文本与新实体引用都接受（默认）
MODE_NEW = "new"        # 新环境：只接受稳定仓批实体引用
VALID_MODES = (MODE_LEGACY, MODE_DUAL, MODE_NEW)

# 凭据/请求状态
CRED_ACTIVE = "有效"
CRED_EXHAUSTED = "已用尽"
REQ_OPEN = "待消歧"
REQ_RESOLVED = "已核定"
REQ_CANCELLED = "已忽略"

# 属于“订单已经核发占用”的事件类型（用于同单重放幂等）
ISSUE_EVENT_TYPES = ("order_issued", "order_migrated")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS migration_doc (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    doc TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


class MigrationError(Exception):
    """业务可预期错误；``status_code`` 供路由映射为 HTTP 状态。"""

    def __init__(self, message: str, *, code: str = "migration_error",
                 status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


class MigrationNotFound(MigrationError):
    def __init__(self, message: str, *, code: str = "migration_not_found"):
        super().__init__(message, code=code, status_code=404)


class MigrationConflict(MigrationError):
    def __init__(self, message: str, *, code: str = "migration_conflict"):
        super().__init__(message, code=code, status_code=409)


class MigrationBadRequest(MigrationError):
    def __init__(self, message: str, *, code: str = "migration_bad_request"):
        super().__init__(message, code=code, status_code=400)


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def pick(payload: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """从请求体里按多个候选键取第一个非空值（兼容中英文契约）。"""
    for key in keys:
        if key in payload and payload[key] is not None and str(payload[key]).strip() != "":
            return payload[key]
    return default


def parse_quantity(value: Any, default: float = 0) -> float:
    if value is None or value == "":
        return default
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        raise MigrationError(f"数量不是有效数字：{value}", code="bad_quantity")
    return int(number) if number == int(number) else number


def qty_number(value: Any) -> int | float:
    number = parse_quantity(value, 0)
    return int(number) if isinstance(number, float) and number.is_integer() else number


def entity_brief(wh: dict[str, Any]) -> dict[str, Any]:
    """仓批实体的稳定身份摘要：审计/快照/候选列表统一使用。"""
    batch_ref = wh.get("仓批实体号") or f"warehouse-{wh.get('id')}"
    return {
        "warehouse_id": wh.get("id"),
        "id": wh.get("id"),
        "batch_ref": batch_ref,
        "仓批实体号": batch_ref,
        "登记编号": wh.get("登记编号"),
        "old_registration_no": wh.get("登记编号"),
        "批次编号": wh.get("批次编号"),
        "所属仓库": wh.get("所属仓库"),
        "warehouse": wh.get("所属仓库"),
        "仓库名称": wh.get("仓库名称"),
        "warehouse_name": wh.get("仓库名称"),
        "入库数量": wh.get("入库数量"),
        "入库日期": wh.get("入库日期"),
        "status": wh.get("status"),
    }


def candidate_snapshot(wh: dict[str, Any], credential_id: str | None = None) -> dict[str, Any]:
    snap = entity_brief(wh)
    snap["credential_id"] = credential_id
    snap["过渡凭据编号"] = credential_id
    return snap


class MigrationService:
    """仓批编号迁移过渡的全部领域操作。"""

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path) if db_path else Path(store.path)

    # ------------------------------------------------------------------ 存储
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        try:
            conn.execute(_SCHEMA_SQL)
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _load_module(db: sqlite3.Connection, module: str) -> list[dict[str, Any]]:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    @staticmethod
    def _save_module(db: sqlite3.Connection, module: str,
                      rows: list[dict[str, Any]]) -> None:
        db.execute(
            "INSERT INTO modules(name, records) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET records = excluded.records",
            (module, json.dumps(rows, ensure_ascii=False)),
        )

    def _init_doc(self, db: sqlite3.Connection) -> dict[str, Any]:
        row = db.execute("SELECT doc FROM migration_doc WHERE id=1").fetchone()
        if row:
            return json.loads(row[0])
        doc = copy.deepcopy(MIGRATION_SEED_DOC)
        db.execute(
            "INSERT INTO migration_doc(id, doc, updated_at) VALUES (1, ?, ?)",
            (json.dumps(doc, ensure_ascii=False), now_iso()),
        )
        return doc

    @staticmethod
    def _save_doc(db: sqlite3.Connection, doc: dict[str, Any]) -> None:
        db.execute(
            "UPDATE migration_doc SET doc=?, updated_at=? WHERE id=1",
            (json.dumps(doc, ensure_ascii=False), now_iso()),
        )

    # ------------------------------------------------------------------ 工具
    def _next_id(self, doc: dict[str, Any], seq_key: str, prefix: str,
                 width: int = 4) -> str:
        seq = doc.setdefault("seq", {})
        seq[seq_key] = int(seq.get(seq_key, 0)) + 1
        return f"{prefix}-{seq[seq_key]:0{width}d}"

    def _event(self, doc: dict[str, Any], event_type: str, *,
               actor: str = "系统", channel: str | None = None,
               message: str = "", **fields: Any) -> dict[str, Any]:
        event_id = self._next_id(doc, "event", "EV", 4)
        event = {
            "event_id": event_id,
            "id": event_id,
            "type": event_type,
            "event_type": event_type,
            "at": now_iso(),
            "time": now_iso(),
            "actor": actor,
            "channel": channel,
            "message": message,
        }
        event.update(fields)
        doc.setdefault("events", []).append(event)
        return event

    @staticmethod
    def _find_credential(doc: dict[str, Any], credential_id: str | None) -> dict[str, Any] | None:
        if not credential_id:
            return None
        return next(
            (c for c in doc.get("credentials", [])
             if c.get("credential_id") == credential_id or c.get("凭据编号") == credential_id),
            None,
        )

    @staticmethod
    def _credential_for_batch(doc: dict[str, Any], batch_ref: str,
                              old_text: str | None = None) -> dict[str, Any] | None:
        for cred in doc.get("credentials", []):
            if cred.get("batch_ref") == batch_ref and cred.get("status") == CRED_ACTIVE:
                if old_text is None or cred.get("old_text") == old_text:
                    return cred
        return None

    @staticmethod
    def _find_warehouse_row(rows: list[dict[str, Any]],
                            *, warehouse_id: Any = None,
                            batch_ref: str | None = None) -> dict[str, Any] | None:
        if warehouse_id is not None and str(warehouse_id).strip() != "":
            try:
                wid = int(warehouse_id)
            except (TypeError, ValueError):
                wid = None
            if wid is not None:
                return next((r for r in rows if int(r.get("id", -1)) == wid), None)
        if batch_ref:
            ref = str(batch_ref).strip()
            row = next((r for r in rows if str(r.get("仓批实体号") or "") == ref), None)
            if row:
                return row
            if ref.isdigit():
                return next((r for r in rows if int(r.get("id", -1)) == int(ref)), None)
        return None

    @staticmethod
    def _find_entity(rows: list[dict[str, Any]], ref: str) -> dict[str, Any] | None:
        """新入口引用：仓批实体号或仓储记录 id。"""
        value = str(ref or "").strip()
        if not value:
            return None
        row = next((r for r in rows if str(r.get("仓批实体号") or "") == value), None)
        if row:
            return row
        if value.isdigit():
            return next((r for r in rows if int(r.get("id", -1)) == int(value)), None)
        return None

    @staticmethod
    def _match_hint(rows: list[dict[str, Any]], hint: str) -> dict[str, Any] | None:
        """库别/仓库名/实体号/id 提示，在给定行集合中定位唯一仓批。"""
        value = str(hint or "").strip()
        if not value:
            return None
        row = MigrationService._find_entity(rows, value)
        if row:
            return row
        if value.isdigit():
            return None
        for r in rows:
            if value in (str(r.get("所属仓库") or ""), str(r.get("仓库名称") or ""),
                         str(r.get("批次编号") or ""), str(r.get("登记编号") or "")):
                return r
        for r in rows:  # 模糊包含（如“城东”匹配“城东合作库（东库）”）
            if value in str(r.get("仓库名称") or "") or value in str(r.get("所属仓库") or ""):
                return r
        return None

    def _scope_guard(self, cred: dict[str, Any] | None, chosen: dict[str, Any]) -> None:
        """凭据按仓库作用域绑定：西库不得借东库凭据，反之亦然。"""
        if not cred:
            return
        cred_wh = str(cred.get("scope_warehouse") or cred.get("所属仓库") or "")
        chosen_wh = str(chosen.get("所属仓库") or "")
        if cred_wh and chosen_wh and cred_wh != chosen_wh:
            raise MigrationConflict(
                f"过渡凭据 {cred.get('credential_id')} 仅作用于{cred_wh}实体 "
                f"{cred.get('batch_ref')}，不能借用于{chosen_wh}批次 "
                f"{chosen.get('仓批实体号')}；合作库凭据不得跨库使用",
                code="credential_scope_violation",
            )
        cred_ref = cred.get("batch_ref")
        chosen_ref = chosen.get("仓批实体号") or f"warehouse-{chosen.get('id')}"
        if cred_ref and chosen_ref and cred_ref != chosen_ref:
            raise MigrationConflict(
                f"过渡凭据 {cred.get('credential_id')} 绑定 {cred_ref}，"
                f"与本次核定实体 {chosen_ref} 不一致",
                code="credential_entity_mismatch",
            )

    @staticmethod
    def _ensure_batch_confirmed(chosen: dict[str, Any]) -> None:
        """延续旧规则：只有已确认入库的仓批才能被采购提交/下达使用。"""
        status = str(chosen.get("status") or "")
        if status and status != "已确认":
            label = (chosen.get("仓批实体号") or chosen.get("batch_ref")
                     or chosen.get("登记编号") or chosen.get("批次编号")
                     or f"warehouse-{chosen.get('warehouse_id') or chosen.get('id')}")
            wh = chosen.get("所属仓库") or chosen.get("warehouse") or ""
            location = f"（{wh}）" if wh else ""
            raise MigrationConflict(
                f"仓储批次 {label}{location} 状态为 {status}，"
                f"需先确认入库后才能提交/下达采购订单",
                code="batch_not_confirmed")

    # ------------------------------------------------------------------ 模式
    def get_mode(self) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            return {"mode": doc.get("mode", MODE_DUAL), "modes": list(VALID_MODES)}

    def set_mode(self, mode: str, *, actor: str = "管理员") -> dict[str, Any]:
        mode = str(mode or "").strip()
        if mode not in VALID_MODES:
            raise MigrationBadRequest(f"未知切换模式：{mode}，可选 {VALID_MODES}")
        with self.transaction() as db:
            doc = self._init_doc(db)
            old = doc.get("mode", MODE_DUAL)
            doc["mode"] = mode
            self._event(doc, "mode_changed", actor=actor,
                        message=f"仓批引用切换模式由 {old} 切换为 {mode}",
                        old_mode=old, new_mode=mode)
            self._save_doc(db, doc)
            return {"ok": True, "mode": mode, "old_mode": old,
                    "message": f"仓批引用模式已切换为 {mode}"}

    # ------------------------------------------------------------------ 仓批清单
    def list_batches(self) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            rows = self._load_module(db, "warehouse")
            text_groups: dict[str, list[dict[str, Any]]] = {}
            for r in rows:
                text = str(r.get("登记编号") or "").strip()
                if text:
                    text_groups.setdefault(text, []).append(r)
            cred_by_batch = {c.get("batch_ref"): c for c in doc.get("credentials", [])}
            items = []
            for r in rows:
                text = str(r.get("登记编号") or "").strip()
                group = text_groups.get(text, [])
                cred = cred_by_batch.get(r.get("仓批实体号"))
                brief = entity_brief(r)
                brief.update({
                    "duplicate": len(group) > 1,
                    "duplicate_count": len(group),
                    "同号仓批数": len(group),
                    "credential_id": cred.get("credential_id") if cred else None,
                    "过渡凭据编号": cred.get("credential_id") if cred else None,
                    "迁移状态": r.get("迁移状态"),
                })
                items.append(brief)
            duplicate_groups = [
                {"old_text": text, "旧登记文本": text, "count": len(group),
                 "candidates": [candidate_snapshot(
                     g, cred_by_batch.get(g.get("仓批实体号"), {}).get("credential_id"))
                     for g in group]}
                for text, group in text_groups.items() if len(group) > 1
            ]
            return {"items": items, "total": len(items),
                    "duplicate_groups": duplicate_groups}

    # ------------------------------------------------------------------ 解析
    def resolve_reference(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/migration/resolve：持久化消歧请求与审计事件。"""
        with self.transaction() as db:
            doc = self._init_doc(db)
            outcome = self._resolve_in_tx(db, doc, payload, log=True)
            self._save_doc(db, doc)
            return outcome

    def preview_reference(self, payload: dict[str, Any]) -> dict[str, Any]:
        """GET /api/migration/resolve：只计算，不创建请求/事件。"""
        payload = dict(payload)
        payload["_persist"] = False
        with self.transaction() as db:
            doc = self._init_doc(db)
            return self._resolve_in_tx(db, doc, payload, log=False)

    def _resolve_in_tx(self, db: sqlite3.Connection, doc: dict[str, Any],
                       payload: dict[str, Any], *, log: bool) -> dict[str, Any]:
        reference = pick(payload, "reference", "旧登记文本", "登记编号", "ref", "batch",
                         "仓批引用")
        if reference is None or str(reference).strip() == "":
            raise MigrationError("缺少仓批引用：请提供旧登记文本（如 JK-12）或新仓批实体号",
                                 code="missing_reference")
        raw = str(reference).strip()
        channel = pick(payload, "channel", "入口渠道")
        actor = str(pick(payload, "actor", "operator", "操作人", default="系统"))
        warehouse_hint = pick(payload, "warehouse", "库别", "所属仓库", "仓库", "仓库名称")
        credential_id = pick(payload, "credential_id", "凭据编号", "过渡凭据编号")
        order_id = pick(payload, "order_id", "订单id", "order")
        draft_id = pick(payload, "draft_id", "草稿id", "draft")
        request_id = pick(payload, "request_id", "消歧请求编号")
        persist = payload.get("_persist", True)

        rows = self._load_module(db, "warehouse")

        # 0) 若指定了已存在的消歧请求，以其冻结候选为解析边界
        frozen_request = None
        if request_id:
            frozen_request = self._find_request(doc, str(request_id))
            if frozen_request is None:
                raise MigrationNotFound(f"消歧请求 {request_id} 不存在")

        # 1) 新入口：稳定实体引用直接命中实际仓批
        entity_row = self._find_entity(rows, raw)
        if entity_row is not None and not (frozen_request and raw == frozen_request["old_text"]):
            chosen = entity_row
            outcome = self._resolved_outcome(
                doc, chosen, reference_text=str(chosen.get("登记编号") or raw),
                basis="new_entity_ref", channel=channel, actor=actor, log=log,
                candidates=[chosen], credential=self._credential_for_batch(
                    doc, chosen.get("仓批实体号") or f"warehouse-{chosen.get('id')}"),
            )
            return outcome

        # 2) 旧文本：按 登记编号 找全部同号仓批
        candidates = [r for r in rows if str(r.get("登记编号") or "").strip() == raw]
        if not candidates:
            raise MigrationNotFound(
                f"旧登记文本 {raw} 在仓储台账中没有对应仓批记录（可能已更正登记号，"
                f"可改用仓批实体号或过渡凭据解析）",
                code="reference_not_found")

        reference_text = raw
        cred = self._find_credential(doc, str(credential_id)) if credential_id else None
        if credential_id and cred is None:
            raise MigrationNotFound(f"过渡凭据 {credential_id} 不存在")
        cred_row = None
        if cred:
            cred_row = self._find_warehouse_row(
                rows, warehouse_id=cred.get("warehouse_id"), batch_ref=cred.get("batch_ref"))

        order = None
        if order_id is not None:
            order = self._find_order(db, order_id)
            if order is None:
                raise MigrationNotFound(f"采购订单 {order_id} 不存在")
            if not warehouse_hint:
                warehouse_hint = order.get("意向库别") or order.get("核定所属仓库")
            if not credential_id:
                credential_id = order.get("过渡凭据编号") or order.get("凭据编号")
                cred = self._find_credential(doc, str(credential_id)) if credential_id else None
                if cred:
                    cred_row = self._find_warehouse_row(
                        rows, warehouse_id=cred.get("warehouse_id"),
                        batch_ref=cred.get("batch_ref"))

        # 3) 订单上已经核定的稳定指向优先（更正登记号后依然保留）
        if order is not None:
            pointer = order.get("核定仓批实体号") or order.get("仓批实体号")
            if pointer:
                prow = self._find_entity(rows, str(pointer))
                if prow is not None:
                    pcred = cred or self._credential_for_batch(
                        doc, prow.get("仓批实体号") or f"warehouse-{prow.get('id')}",
                        reference_text)
                    self._scope_guard(pcred, prow)
                    return self._resolved_outcome(
                        doc, prow, reference_text=order.get("旧登记文本") or raw,
                        basis="approved_pointer", channel=channel, actor=actor, log=log,
                        candidates=candidates, credential=pcred, order=order)

        # 4) 依据选择：过渡凭据（改号后仍能桥回原实体）> 库别提示 > 唯一候选
        selected = None
        basis = None
        if cred and cred_row is not None:
            selected, basis = cred_row, "transition_credential"
        if warehouse_hint:
            hint_row = self._match_hint(candidates, str(warehouse_hint))
            if hint_row is None:
                # 更正登记号后，提示可能指向凭据绑定、当前文本已变更的实体
                hint_row = self._match_hint(rows, str(warehouse_hint))
            if hint_row is not None:
                if selected is not None and int(selected.get("id", -1)) != int(hint_row.get("id", -1)):
                    raise MigrationConflict(
                        f"库别依据「{warehouse_hint}」指向 {entity_brief(hint_row)['batch_ref']}，"
                        f"与凭据 {cred.get('credential_id')} 指向 "
                        f"{entity_brief(selected)['batch_ref']} 冲突",
                        code="basis_conflict")
                selected = hint_row
                basis = basis or "warehouse_hint"
        if selected is None and len(candidates) == 1:
            selected, basis = candidates[0], "unique_number"

        if selected is not None:
            active_cred = cred or self._credential_for_batch(
                doc, selected.get("仓批实体号") or f"warehouse-{selected.get('id')}",
                reference_text)
            self._scope_guard(active_cred, selected)
            return self._resolved_outcome(
                doc, selected, reference_text=reference_text, basis=basis,
                channel=channel, actor=actor, log=log, candidates=candidates,
                credential=active_cred)

        # 5) 重复旧号且无更多依据 -> 消歧请求（冻结候选），绝不默认第一条
        request = None
        if persist:
            request = self._upsert_request(
                doc, text=raw, candidates=candidates, draft_id=draft_id,
                order_id=order_id, channel=channel, actor=actor)
            if log:
                self._event(
                    doc, "resolution_ambiguous", actor=actor, channel=channel,
                    message=f"旧登记号 {raw} 命中 {len(candidates)} 个同号仓批，"
                            f"缺少库别/凭据依据，已保留消歧请求 {request['request_id']}",
                    reference_text=raw, request_id=request["request_id"],
                    mode=doc.get("mode", MODE_DUAL),
                    candidates=[entity_brief(c) for c in candidates],
                    candidate_count=len(candidates),
                    draft_id=draft_id, order_id=order_id)
        return {
            "ok": False,
            "status": "ambiguous",
            "outcome": "ambiguous",
            "mode": doc.get("mode", MODE_DUAL),
            "reference": raw,
            "旧登记文本": raw,
            "candidates": [self._candidate_out(c, doc) for c in candidates],
            "request": self._request_out(request) if request else None,
            "message": f"旧登记号 {raw} 在 {len(candidates)} 个合作库仓批中重复，"
                       f"且没有可判定的库别/凭据依据；已生成消歧请求，不能默认第一条",
        }

    def _candidate_out(self, wh: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
        cred = self._credential_for_batch(doc, wh.get("仓批实体号") or f"warehouse-{wh.get('id')}")
        return candidate_snapshot(wh, cred.get("credential_id") if cred else None)

    def _resolved_outcome(self, doc: dict[str, Any], chosen: dict[str, Any], *,
                          reference_text: str, basis: str, channel: str | None,
                          actor: str, log: bool, candidates: list[dict[str, Any]],
                          credential: dict[str, Any] | None,
                          order: dict[str, Any] | None = None) -> dict[str, Any]:
        brief = entity_brief(chosen)
        mode = doc.get("mode", MODE_DUAL)
        if log:
            self._event(
                doc, "reference_resolved", actor=actor, channel=channel,
                message=f"旧引用 {reference_text} 经「{basis}」核定到仓批实体 "
                        f"{brief['batch_ref']}（{brief['所属仓库']}）",
                reference_text=reference_text, basis=basis, mode=mode,
                entity=brief, candidates=[entity_brief(c) for c in candidates],
                candidate_count=len(candidates),
                credential_id=credential.get("credential_id") if credential else None,
                order_id=order.get("id") if order else None)
        return {
            "ok": True,
            "status": "resolved",
            "outcome": "resolved",
            "mode": mode,
            "reference": reference_text,
            "旧登记文本": reference_text,
            "basis": basis,
            "依据": basis,
            "chosen": brief,
            "entity": brief,
            "batch": brief,
            "candidates": [entity_brief(c) for c in candidates],
            "candidate_count": len(candidates),
            "credential": self._credential_out(credential) if credential else None,
            "request": None,
            "message": f"已按依据「{basis}」解析到 {brief['所属仓库']} 仓批 {brief['batch_ref']}",
        }

    # ------------------------------------------------------------------ 消歧请求
    @staticmethod
    def _find_request(doc: dict[str, Any], request_id: str) -> dict[str, Any] | None:
        return next((r for r in doc.get("requests", [])
                     if r.get("request_id") == request_id or r.get("id") == request_id), None)

    def _upsert_request(self, doc: dict[str, Any], *, text: str,
                        candidates: list[dict[str, Any]], draft_id: Any,
                        order_id: Any, channel: str | None, actor: str) -> dict[str, Any]:
        for req in doc.get("requests", []):
            if (req.get("status") == REQ_OPEN and req.get("old_text") == text
                    and ((draft_id is not None and str(req.get("draft_id")) == str(draft_id))
                         or (order_id is not None and str(req.get("order_id")) == str(order_id)))):
                req["last_seen_at"] = now_iso()
                req.setdefault("timeline", []).append(
                    {"at": now_iso(), "action": "再次提交解析，仍缺少消歧依据", "actor": actor})
                return req
        request_id = self._next_id(doc, "request", "DR", 4)
        snapshots = []
        cred_by_batch = {c.get("batch_ref"): c for c in doc.get("credentials", [])}
        for c in candidates:
            cred = cred_by_batch.get(c.get("仓批实体号"))
            snapshots.append(candidate_snapshot(c, cred.get("credential_id") if cred else None))
        req = {
            "request_id": request_id,
            "id": request_id,
            "old_text": text,
            "旧登记文本": text,
            "status": REQ_OPEN,
            "状态": REQ_OPEN,
            "created_at": now_iso(),
            "last_seen_at": now_iso(),
            "draft_id": draft_id,
            "order_id": order_id,
            "channel": channel,
            "candidates": snapshots,  # 冻结快照：后续改号/补录不回写
            "chosen": None,
            "timeline": [
                {"at": now_iso(),
                 "action": f"创建消歧请求：旧号 {text} 同号仓批 {len(snapshots)} 个，"
                           f"无库别/凭据依据，未默认第一条",
                 "actor": actor},
            ],
        }
        doc.setdefault("requests", []).append(req)
        return req

    def list_requests(self, status: str | None = None, text: str | None = None) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            reqs = doc.get("requests", [])
            if status:
                reqs = [r for r in reqs if r.get("status") == status or r.get("状态") == status]
            if text:
                reqs = [r for r in reqs if str(r.get("old_text")) == str(text)]
            return {"items": [self._request_out(r) for r in reversed(reqs)],
                    "total": len(reqs)}

    def get_request(self, request_id: str) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            req = self._find_request(doc, request_id)
            if req is None:
                raise MigrationNotFound(f"消歧请求 {request_id} 不存在")
            return self._request_out(req)

    def resolve_request(self, request_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """核定一个未消歧请求；可携带 continue_issue 从原草稿继续下达。

        核定选择既支持嵌套 ``choice: {warehouse_id|batch_ref|credential_id|warehouse}``，
        也支持请求体顶层的同名字段（两种写法都会参与凭据作用域校验）。
        """
        actor = str(pick(payload, "actor", "operator", "操作人", default="仓储管理员"))
        reason = pick(payload, "reason", "核定说明", default="人工核对库别与原始采购约定")
        continue_issue = bool(pick(payload, "continue_issue", "继续处理", "resume",
                                   default=False))
        idem_key = pick(payload, "idempotency_key", "幂等键")
        quantity = pick(payload, "quantity", "数量")
        channel = pick(payload, "channel", "入口渠道", default="migration_console")
        choice = pick(payload, "choice", "核定选择")
        if not isinstance(choice, dict):
            choice = payload  # 兼容扁平请求体

        with self.transaction() as db:
            doc = self._init_doc(db)
            req = self._find_request(doc, request_id)
            if req is None:
                raise MigrationNotFound(f"消歧请求 {request_id} 不存在")
            if req.get("status") == REQ_RESOLVED:
                return {"ok": True, "deduplicated": True,
                        "request": self._request_out(req),
                        "message": f"消歧请求 {request_id} 已核定，指向保持不变"}
            rows = self._load_module(db, "warehouse")

            chosen = None
            cred_id = (pick(choice, "credential_id", "凭据编号", "过渡凭据编号")
                       or pick(payload, "credential_id", "凭据编号", "过渡凭据编号"))
            wid = pick(choice, "warehouse_id", "id", "仓批记录id")
            bref = pick(choice, "batch_ref", "仓批实体号")
            wh_hint = pick(choice, "warehouse", "所属仓库", "库别")
            if wid is not None:
                chosen = self._find_warehouse_row(rows, warehouse_id=wid)
            elif bref:
                chosen = self._find_warehouse_row(rows, batch_ref=bref)
            elif cred_id:
                cred0 = self._find_credential(doc, str(cred_id))
                if cred0 is None:
                    raise MigrationNotFound(f"过渡凭据 {cred_id} 不存在")
                chosen = self._find_warehouse_row(
                    rows, warehouse_id=cred0.get("warehouse_id"),
                    batch_ref=cred0.get("batch_ref"))
            elif wh_hint:
                chosen = self._match_hint(rows, str(wh_hint))
            if chosen is None:
                # 兼容直接在请求体顶层给 warehouse_id/batch_ref
                wid = pick(payload, "warehouse_id", "仓批记录id")
                bref = pick(payload, "batch_ref", "仓批实体号")
                if wid is not None:
                    chosen = self._find_warehouse_row(rows, warehouse_id=wid)
                elif bref:
                    chosen = self._find_warehouse_row(rows, batch_ref=bref)
            if chosen is None:
                raise MigrationError(
                    "核定选择无效：需提供候选仓批的 warehouse_id / batch_ref / credential_id",
                    code="invalid_choice")

            cred = self._find_credential(doc, str(cred_id)) if cred_id else None
            if cred is None:
                cred = self._credential_for_batch(
                    doc, chosen.get("仓批实体号") or f"warehouse-{chosen.get('id')}",
                    req.get("old_text"))
            self._scope_guard(cred, chosen)

            brief = entity_brief(chosen)
            req["status"] = REQ_RESOLVED
            req["状态"] = REQ_RESOLVED
            req["resolved_at"] = now_iso()
            req["resolved_by"] = actor
            req["resolve_reason"] = reason
            req["chosen"] = {
                **brief,
                "basis": pick(choice if isinstance(choice, dict) else {},
                              "basis", "核定依据", default="manual_disambiguation"),
                "resolved_at": now_iso(),
                "operator": actor,
                "credential_id": cred.get("credential_id") if cred else None,
            }
            req.setdefault("timeline", []).append(
                {"at": now_iso(),
                 "action": f"核定指向 {brief['batch_ref']}（{brief['所属仓库']}）：{reason}",
                 "actor": actor})
            self._event(doc, "request_resolved", actor=actor, channel=channel,
                        message=f"消歧请求 {request_id} 核定到 {brief['所属仓库']} "
                                f"{brief['batch_ref']}",
                        request_id=request_id, reference_text=req.get("old_text"),
                        order_id=req.get("order_id"), draft_id=req.get("draft_id"),
                        entity=brief, credential_id=cred.get("credential_id") if cred else None)

            result: dict[str, Any] = {"ok": True, "request": self._request_out(req),
                                      "message": f"消歧请求 {request_id} 已核定"}
            if continue_issue and req.get("order_id") is not None:
                purchase_rows = self._load_module(db, "purchase")
                linked_order = next(
                    (r for r in purchase_rows
                     if int(r.get("id", -1)) == int(req["order_id"])), None)
                if linked_order is None:
                    raise MigrationNotFound(
                        f"消歧请求关联的原草稿订单 {req['order_id']} 不存在")
                linked_order["消歧请求编号"] = request_id
                issue = self._issue_in_tx(
                    db, doc, order=linked_order, purchase_rows=purchase_rows,
                    reference=req.get("old_text") or linked_order.get("关联仓储批次"),
                    warehouse_hint=chosen.get("所属仓库"),
                    credential_id=cred.get("credential_id") if cred else None,
                    idempotency_key=idem_key or linked_order.get("幂等键")
                                    or linked_order.get("提交键"),
                    quantity=quantity if quantity not in (None, "")
                             else linked_order.get("订购数量"),
                    channel=channel, actor=actor,
                    remark=f"消歧请求 {request_id} 核定后从原草稿继续",
                    resume_request_id=request_id,
                    forced_chosen=chosen, forced_credential=cred)
                result["issue"] = issue
                result["order"] = issue.get("order")
                result["message"] += "；原草稿已继续下达"
            self._save_doc(db, doc)
            return result

    def cancel_request(self, request_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        actor = str(pick(payload, "actor", "operator", default="管理员"))
        reason = pick(payload, "reason", default="人工忽略，保留备查")
        with self.transaction() as db:
            doc = self._init_doc(db)
            req = self._find_request(doc, request_id)
            if req is None:
                raise MigrationNotFound(f"消歧请求 {request_id} 不存在")
            req["status"] = REQ_CANCELLED
            req["状态"] = REQ_CANCELLED
            req["resolved_at"] = now_iso()
            req["resolved_by"] = actor
            req["resolve_reason"] = reason
            req.setdefault("timeline", []).append(
                {"at": now_iso(), "action": f"请求标记为已忽略：{reason}", "actor": actor})
            self._event(doc, "request_cancelled", actor=actor,
                        message=f"消歧请求 {request_id} 已忽略（记录保留）",
                        request_id=request_id)
            self._save_doc(db, doc)
            return {"ok": True, "request": self._request_out(req),
                    "message": f"消歧请求 {request_id} 已忽略并保留"}

    @staticmethod
    def _request_out(req: dict[str, Any]) -> dict[str, Any]:
        return dict(req)

    # ------------------------------------------------------------------ 凭据
    def list_credentials(self, *, text: str | None = None,
                          warehouse: str | None = None,
                          status: str | None = None) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            creds = doc.get("credentials", [])
            if text:
                creds = [c for c in creds if str(c.get("old_text")) == str(text)]
            if warehouse:
                creds = [c for c in creds
                         if str(c.get("所属仓库") or c.get("scope_warehouse")) == str(warehouse)]
            if status:
                creds = [c for c in creds if c.get("status") == status]
            return {"items": [self._credential_out(c) for c in creds], "total": len(creds)}

    def get_credential(self, credential_id: str) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            cred = self._find_credential(doc, credential_id)
            if cred is None:
                raise MigrationNotFound(f"过渡凭据 {credential_id} 不存在")
            return self._credential_out(cred)

    def create_credential(self, payload: dict[str, Any]) -> dict[str, Any]:
        actor = str(pick(payload, "actor", "operator", "created_by", default="仓储管理员"))
        with self.transaction() as db:
            doc = self._init_doc(db)
            rows = self._load_module(db, "warehouse")
            wid = pick(payload, "warehouse_id", "id", "仓批记录id")
            bref = pick(payload, "batch_ref", "仓批实体号")
            wh = self._find_warehouse_row(rows, warehouse_id=wid, batch_ref=bref)
            if wh is None:
                raise MigrationNotFound("无法定位凭据绑定的仓批实体：请提供 warehouse_id 或 仓批实体号")
            old_text = pick(payload, "old_text", "旧登记文本", "登记编号") or wh.get("登记编号")
            if not old_text:
                raise MigrationError("凭据必须绑定旧登记文本", code="missing_old_text")
            committed = qty_number(pick(payload, "committed_quantity", "承诺数量",
                                        default=0))
            quota = pick(payload, "quota_quantity", "消费上限")
            cred_id = self._next_id(doc, "credential", "TC", 4)
            cred = {
                "credential_id": cred_id,
                "凭据编号": cred_id,
                "credential_type": "transition",
                "凭据类型": "仓批编号过渡凭据",
                "old_text": str(old_text),
                "旧登记文本": str(old_text),
                "batch_ref": wh.get("仓批实体号") or f"warehouse-{wh.get('id')}",
                "仓批实体号": wh.get("仓批实体号") or f"warehouse-{wh.get('id')}",
                "warehouse_id": wh.get("id"),
                "warehouse": wh.get("所属仓库"),
                "所属仓库": wh.get("所属仓库"),
                "warehouse_name": wh.get("仓库名称"),
                "仓库名称": wh.get("仓库名称"),
                "status": CRED_ACTIVE,
                "状态": CRED_ACTIVE,
                "scope_warehouse": wh.get("所属仓库"),
                "作用域仓库": wh.get("所属仓库"),
                "committed_quantity": committed,
                "承诺数量": committed,
                "consumed_quantity": 0,
                "已消费数量": 0,
                "quota_quantity": qty_number(quota) if quota is not None else None,
                "created_at": now_iso(),
                "created_by": actor,
                "source_order_id": pick(payload, "source_order_id", "来源订单id"),
                "source_order_no": pick(payload, "source_order_no", "来源订单号"),
                "来源": pick(payload, "source", "来源",
                             default="人工签发：旧登记文本迁移过渡"),
                "备注": pick(payload, "remark", "备注说明", default=""),
                "ledger": [],
            }
            doc.setdefault("credentials", []).append(cred)
            self._event(doc, "credential_issued", actor=actor,
                        message=f"签发过渡凭据 {cred_id}：旧文本 {old_text} -> "
                                f"{cred['batch_ref']}（{cred['所属仓库']}）",
                        credential_id=cred_id, reference_text=str(old_text),
                        entity=entity_brief(wh), quantity=committed)
            self._save_doc(db, doc)
            return {"ok": True, "credential": self._credential_out(cred),
                    "message": f"过渡凭据 {cred_id} 已签发，作用域 {cred['所属仓库']}"}

    def consume_credential(self, credential_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """独立消费凭据（也被订单下达内部调用）；带幂等键时重放不重复消费。"""
        with self.transaction() as db:
            doc = self._init_doc(db)
            cred = self._find_credential(doc, credential_id)
            if cred is None:
                raise MigrationNotFound(f"过渡凭据 {credential_id} 不存在")
            key = pick(payload, "idempotency_key", "幂等键")
            if key:
                prior = self._find_key_event(doc, str(key))
                if prior is not None:
                    return {"ok": True, "deduplicated": True,
                            "credential": self._credential_out(cred), "event": prior,
                            "message": f"幂等键 {key} 已消费过凭据，未重复扣减"}
            if cred.get("status") != CRED_ACTIVE:
                raise MigrationConflict(f"凭据 {credential_id} 当前状态为 {cred.get('status')}，不可消费")
            quantity = qty_number(pick(payload, "quantity", "数量", default=0))
            if quantity <= 0:
                raise MigrationError("消费数量必须大于 0", code="bad_quantity")
            order_id = pick(payload, "order_id", "订单id")
            draft_id = pick(payload, "draft_id", "草稿id")
            actor = str(pick(payload, "actor", "operator", default="采购下达"))
            channel = pick(payload, "channel", "入口渠道", default="purchase_issue")
            # 若指定订单，核对订单核定实体与凭据作用域一致
            if order_id is not None:
                order = self._find_order(db, order_id)
                if order is not None:
                    ptr = order.get("核定仓批实体号")
                    if ptr and str(ptr) != str(cred.get("batch_ref")):
                        rows = self._load_module(db, "warehouse")
                        prow = self._find_entity(rows, str(ptr))
                        if prow is not None:
                            self._scope_guard(cred, prow)
            cred["consumed_quantity"] = qty_number(
                float(cred.get("consumed_quantity", 0) or 0) + float(quantity))
            cred["已消费数量"] = cred["consumed_quantity"]
            quota = cred.get("quota_quantity")
            if quota is not None and float(cred["consumed_quantity"]) >= float(quota):
                cred["status"] = CRED_EXHAUSTED
                cred["状态"] = CRED_EXHAUSTED
            event = self._event(
                doc, "credential_consumed", actor=actor, channel=channel,
                message=f"消费过渡凭据 {credential_id} {quantity}kg，"
                        f"当次实体 {cred.get('batch_ref')}（{cred.get('所属仓库')}）",
                credential_id=credential_id, reference_text=cred.get("old_text"),
                quantity=quantity, order_id=order_id, draft_id=draft_id,
                idempotency_key=key, entity={
                    "warehouse_id": cred.get("warehouse_id"),
                    "batch_ref": cred.get("batch_ref"),
                    "所属仓库": cred.get("所属仓库"),
                    "登记编号": cred.get("old_text"),
                })
            cred.setdefault("ledger", []).append({
                "event_id": event["event_id"], "type": "consume",
                "at": event["at"], "quantity": quantity,
                "order_id": order_id, "draft_id": draft_id,
                "idempotency_key": key,
                "message": event["message"],
            })
            self._save_doc(db, doc)
            return {"ok": True, "deduplicated": False,
                    "credential": self._credential_out(cred), "event": event,
                    "message": f"凭据 {credential_id} 已消费 {quantity}kg"}

    @staticmethod
    def _credential_out(cred: dict[str, Any]) -> dict[str, Any]:
        return dict(cred)

    # ------------------------------------------------------------------ 更正登记号
    def correct_registration(self, warehouse_id: Any, payload: dict[str, Any]) -> dict[str, Any]:
        new_no = pick(payload, "new_registration_no", "new_no", "新登记编号",
                      "更正后登记号", "登记编号")
        reason = str(pick(payload, "reason", "更正原因", default="仓储核对后更正登记号"))
        actor = str(pick(payload, "actor", "operator", "操作人", default="仓储管理员"))
        if new_no is None or str(new_no).strip() == "":
            raise MigrationError("更正登记号需要提供 new_registration_no（更正后登记编号）",
                                 code="missing_new_no")
        new_no = str(new_no).strip()
        with self.transaction() as db:
            doc = self._init_doc(db)
            rows = self._load_module(db, "warehouse")
            wh = self._find_warehouse_row(rows, warehouse_id=warehouse_id)
            if wh is None:
                raise MigrationNotFound(f"仓储记录 {warehouse_id} 不存在")
            old_no = str(wh.get("登记编号") or "").strip()
            if new_no == old_no:
                return {"ok": True, "unchanged": True,
                        "warehouse": entity_brief(wh),
                        "message": f"登记编号已是 {new_no}，无需更正"}
            # 同号冲突提示（不阻止更正，但留痕）
            clash = [r for r in rows if int(r.get("id", -1)) != int(wh.get("id", -1))
                     and str(r.get("登记编号") or "").strip() == new_no]
            wh["更正前登记编号"] = old_no
            wh.setdefault("登记号变更历史", []).append({
                "from": old_no, "to": new_no, "at": now_iso(),
                "by": actor, "reason": reason,
            })
            wh["登记编号"] = new_no
            self._save_module(db, "warehouse", rows)

            correction = {
                "correction_id": self._next_id(doc, "correction", "COR", 4),
                "at": now_iso(), "actor": actor, "reason": reason,
                "warehouse_id": wh.get("id"),
                "batch_ref": wh.get("仓批实体号"),
                "所属仓库": wh.get("所属仓库"),
                "old_no": old_no, "new_no": new_no,
                "collision_with": [entity_brief(c) for c in clash],
                "retained": {
                    "approved_pointers": "采购订单已核定的稳定仓批指向不变",
                    "order_snapshots": "已确认订单的原登记文本与当时货物快照不变",
                    "open_requests": "未消歧请求的候选快照冻结保留，不随改号回写",
                    "credentials": "过渡凭据保留旧文本桥接，作用域不变",
                },
            }
            doc.setdefault("corrections", []).append(correction)
            self._event(
                doc, "registration_corrected", actor=actor,
                message=f"{wh.get('所属仓库')}仓批 {wh.get('仓批实体号')} 登记号 "
                        f"{old_no} 更正为 {new_no}；已核定指向/货物快照/未消歧请求均保留",
                warehouse_id=wh.get("id"),
                batch_ref=wh.get("仓批实体号"),
                所属仓库=wh.get("所属仓库"),
                old_no=old_no, new_no=new_no, reason=reason,
                entity=entity_brief(wh), correction=correction)
            self._save_doc(db, doc)
            return {"ok": True, "correction": correction,
                    "warehouse": entity_brief(wh),
                    "message": f"东库/仓批登记号已由 {old_no} 更正为 {new_no}，"
                               f"既有核定指向与未消歧请求分别保留"}

    # ------------------------------------------------------------------ 审计
    def list_events(self, *, event_type: str | None = None, text: str | None = None,
                    order_id: Any = None, credential_id: str | None = None,
                    request_id: str | None = None, limit: int = 200) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            events = list(doc.get("events", []))
            if event_type:
                events = [e for e in events if e.get("type") == event_type]
            if text:
                events = [e for e in events if str(e.get("reference_text") or "") == str(text)]
            if order_id is not None:
                events = [e for e in events if str(e.get("order_id")) == str(order_id)]
            if credential_id:
                events = [e for e in events
                          if str(e.get("credential_id") or "") == str(credential_id)]
            if request_id:
                events = [e for e in events if str(e.get("request_id") or "") == str(request_id)]
            events = events[-int(limit):] if limit else events
            return {"items": list(reversed(events)), "total": len(events)}

    def overview(self) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            batches = self._load_module(db, "warehouse")
            texts: dict[str, list[dict[str, Any]]] = {}
            for r in batches:
                t = str(r.get("登记编号") or "").strip()
                if t:
                    texts.setdefault(t, []).append(r)
            dup_texts = [t for t, group in texts.items() if len(group) > 1]
            cred_by_batch = {c.get("batch_ref"): c for c in doc.get("credentials", [])}
            duplicate_groups = [
                {"old_text": text, "旧登记文本": text, "count": len(group),
                 "candidates": [candidate_snapshot(
                     g, cred_by_batch.get(g.get("仓批实体号"), {}).get("credential_id"))
                     for g in group]}
                for text, group in texts.items() if len(group) > 1
            ]
            reqs = doc.get("requests", [])
            return {
                "ok": True,
                "mode": doc.get("mode", MODE_DUAL),
                "modes": list(VALID_MODES),
                "counts": {
                    "warehouse_batches": len(batches),
                    "duplicate_texts": len(dup_texts),
                    "credentials": len(doc.get("credentials", [])),
                    "requests_open": sum(1 for r in reqs if r.get("status") == REQ_OPEN),
                    "requests_resolved": sum(1 for r in reqs if r.get("status") == REQ_RESOLVED),
                    "requests_cancelled": sum(1 for r in reqs if r.get("status") == REQ_CANCELLED),
                    "events": len(doc.get("events", [])),
                    "corrections": len(doc.get("corrections", [])),
                },
                "duplicate_texts": dup_texts,
                "duplicate_groups": duplicate_groups,
                "credentials": [self._credential_out(c) for c in doc.get("credentials", [])],
                "open_requests": [self._request_out(r) for r in reqs
                                   if r.get("status") == REQ_OPEN],
                "recent_events": list(reversed(doc.get("events", [])))[-12:],
            }

    # ------------------------------------------------------------------ 订单参考档案
    def order_reference(self, order_id: Any) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            order = self._find_order(db, order_id)
            if order is None:
                raise MigrationNotFound(f"采购订单 {order_id} 不存在")
            events = [e for e in doc.get("events", [])
                      if str(e.get("order_id")) == str(order_id)]
            cred_id = order.get("过渡凭据编号") or order.get("凭据编号")
            cred = self._find_credential(doc, str(cred_id)) if cred_id else None
            pointer = order.get("核定仓批实体号") or order.get("仓批实体号")
            # 档案事件 = 直接挂订单的事件 + 该单所用凭据的签发/消费事件
            events = [e for e in doc.get("events", [])
                      if str(e.get("order_id")) == str(order_id)
                      or (cred is not None
                          and str(e.get("credential_id") or "") == str(cred.get("credential_id")))]
            return {
                "order_id": order.get("id"),
                "order_no": order.get("登记编号"),
                "采购商": order.get("采购商"),
                "药材品种": order.get("药材品种"),
                "订购数量": order.get("订购数量"),
                "status": order.get("status"),
                "reference_text": order.get("原登记文本") or order.get("旧登记文本")
                                   or order.get("关联仓储批次"),
                "原登记文本": order.get("原登记文本") or order.get("旧登记文本")
                              or order.get("关联仓储批次"),
                "goods_snapshot": order.get("货物快照"),
                "当时货物": order.get("货物快照"),
                "approved_pointer": {
                    "batch_ref": pointer,
                    "warehouse_id": order.get("resolved_warehouse_id"),
                    "warehouse": order.get("核定所属仓库"),
                    "迁移状态": order.get("迁移状态"),
                } if pointer else None,
                "credential": self._credential_out(cred) if cred else None,
                "events": events,
                "idempotency_key": order.get("幂等键") or order.get("提交键"),
                "migrated": bool(pointer),
            }

    # ------------------------------------------------------------------ 采购下达
    @staticmethod
    def _find_order(db: sqlite3.Connection, order_id: Any) -> dict[str, Any] | None:
        rows = MigrationService._load_module(db, "purchase")
        try:
            oid = int(order_id)
        except (TypeError, ValueError):
            return None
        return next((r for r in rows if int(r.get("id", -1)) == oid), None)

    @staticmethod
    def _find_key_event(doc: dict[str, Any], key: str) -> dict[str, Any] | None:
        matches = [e for e in doc.get("events", [])
                   if str(e.get("idempotency_key") or "") == str(key)
                   and e.get("type") in ISSUE_EVENT_TYPES + ("credential_consumed",)]
        if not matches:
            return None
        # 同一幂等键可能同时挂在凭据消费与订单核发事件上；重放以核发事件为准
        issue = next((e for e in reversed(matches)
                      if e.get("type") in ISSUE_EVENT_TYPES), None)
        return issue or matches[-1]

    def _build_purchase_row(self, rows: list[dict[str, Any]],
                            values: dict[str, Any]) -> dict[str, Any]:
        required = ["采购商", "药材品种", "订购数量"]
        missing = [f for f in required if not str(values.get(f) or "").strip()]
        if missing:
            raise MigrationError(f"缺少必填字段：{'、'.join(missing)}", code="missing_fields")
        from app.services.purchase import PurchaseService  # 复用字段契约，避免循环导入问题

        entry: dict[str, Any] = {
            "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
            "status": "草稿",
            "pending": True,
            "abnormal": False,
        }
        entry.update({field: values.get(field) for field in PurchaseService.LIST_FIELDS})
        for field in ("关联仓储批次",):
            if field in values and values.get(field) is not None:
                entry[field] = values[field]
        for field in PurchaseService.PRESERVE_FIELDS:
            if field in values and values.get(field) is not None:
                entry[field] = values[field]
        rows.append(entry)
        return entry

    def submit_submission(self, payload: dict[str, Any]) -> dict[str, Any]:
        """统一新旧入口的提交：可带 order_id 操作已有草稿，或带 draft 内联建单。

        action: draft（仅建草稿）/ submit（解析核定到待确认）/ issue（解析并下达，默认）。
        """
        action = str(pick(payload, "action", default="issue")).strip()
        with self.transaction() as db:
            doc = self._init_doc(db)
            purchase_rows = self._load_module(db, "purchase")
            order = None
            order_id = pick(payload, "order_id", "订单id")
            if order_id is not None:
                order = self._find_order(db, order_id)
                if order is None:
                    raise MigrationNotFound(f"采购订单 {order_id} 不存在")
            draft_values = pick(payload, "draft", "values", "订单内容")
            if order is None and isinstance(draft_values, dict):
                order = self._build_purchase_row(purchase_rows, draft_values)
                self._save_module(db, "purchase", purchase_rows)
                order_id = order["id"]
            if order is None:
                raise MigrationError("需要 order_id 或 draft 订单内容", code="missing_order")

            common = dict(
                reference=pick(payload, "reference", "旧登记文本", "登记编号",
                              "仓批引用", default=order.get("关联仓储批次")),
                warehouse_hint=pick(payload, "warehouse", "库别", "所属仓库",
                                    default=order.get("意向库别")),
                credential_id=pick(payload, "credential_id", "凭据编号", "过渡凭据编号",
                                   default=order.get("过渡凭据编号")),
                idempotency_key=pick(payload, "idempotency_key", "幂等键",
                                     default=order.get("幂等键") or order.get("提交键")),
                quantity=pick(payload, "quantity", "数量", default=order.get("订购数量")),
                channel=pick(payload, "channel", "入口渠道",
                             default=order.get("提交渠道") or "unified_entry"),
                actor=str(pick(payload, "actor", "operator", default="采购-周明")),
                remark=pick(payload, "remark", "备注", default=""),
                resume_request_id=pick(payload, "resume_request_id", "消歧请求编号"),
            )
            if action == "draft":
                self._save_module(db, "purchase", purchase_rows)
                self._save_doc(db, doc)
                return {"ok": True, "outcome": "draft", "order": order,
                        "message": f"采购草稿 {order.get('登记编号') or order['id']} 已保存"}
            if action == "submit":
                submit_kwargs = {k: v for k, v in common.items()
                                 if k != "resume_request_id"}
                result = self._submit_in_tx(db, doc, order, purchase_rows, **submit_kwargs)
            else:
                result = self._issue_in_tx(db, doc, order=order, purchase_rows=purchase_rows,
                                           **common)
            self._save_doc(db, doc)
            return result

    def submit_purchase(self, order_id: Any, *, actor: str = "工作台",
                        channel: str = "standard_entry") -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            rows = self._load_module(db, "purchase")
            order = self._find_order(db, order_id)
            if order is None:
                raise MigrationNotFound(f"采购订单 {order_id} 不存在")
            result = self._submit_in_tx(
                db, doc, order, rows,
                reference=order.get("关联仓储批次") or order.get("旧登记文本"),
                warehouse_hint=order.get("意向库别") or order.get("核定所属仓库"),
                credential_id=order.get("过渡凭据编号") or order.get("凭据编号"),
                idempotency_key=order.get("幂等键") or order.get("提交键"),
                quantity=order.get("订购数量"), channel=channel, actor=actor)
            self._save_doc(db, doc)
            return result

    def issue_purchase(self, order_id: Any, *, actor: str = "工作台",
                       channel: str = "standard_entry", **overrides: Any) -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            rows = self._load_module(db, "purchase")
            order = self._find_order(db, order_id)
            if order is None:
                raise MigrationNotFound(f"采购订单 {order_id} 不存在")
            result = self._issue_in_tx(
                db, doc, order=order, purchase_rows=rows,
                reference=overrides.get("reference")
                          or order.get("关联仓储批次") or order.get("旧登记文本"),
                warehouse_hint=overrides.get("warehouse_hint")
                                or order.get("意向库别") or order.get("核定所属仓库"),
                credential_id=overrides.get("credential_id")
                                or order.get("过渡凭据编号") or order.get("凭据编号"),
                idempotency_key=overrides.get("idempotency_key")
                                 or order.get("幂等键") or order.get("提交键"),
                quantity=overrides.get("quantity") or order.get("订购数量"),
                channel=channel, actor=actor,
                remark=overrides.get("remark", ""),
                resume_request_id=overrides.get("resume_request_id"),
                forced_chosen=overrides.get("forced_chosen"),
                forced_credential=overrides.get("forced_credential"))
            self._save_doc(db, doc)
            return result

    def withdraw_purchase(self, order_id: Any, *, actor: str = "工作台") -> dict[str, Any]:
        with self.transaction() as db:
            doc = self._init_doc(db)
            rows = self._load_module(db, "purchase")
            order = self._find_order(db, order_id)
            if order is None:
                raise MigrationNotFound(f"采购订单 {order_id} 不存在")
            if order.get("status") == "已撤回":
                return {"ok": True, "deduplicated": True, "order": order,
                        "message": f"订单 {order.get('登记编号')} 已撤回"}
            qty = qty_number(order.get("订购数量", 0))
            ptr = order.get("核定仓批实体号") or order.get("仓批实体号")
            alloc = doc.get("allocations", {}).get(ptr) if ptr else None
            if alloc:
                alloc["occupied_quantity"] = qty_number(
                    max(0.0, float(alloc.get("occupied_quantity", 0) or 0) - float(qty)))
                if order.get("id") in alloc.get("order_ids", []):
                    alloc["order_ids"].remove(order["id"])
            issue_ev = next((e for e in reversed(doc.get("events", []))
                             if str(e.get("order_id")) == str(order_id)
                             and e.get("type") in ISSUE_EVENT_TYPES), None)
            if issue_ev and issue_ev.get("credential_id"):
                cred = self._find_credential(doc, str(issue_ev["credential_id"]))
                if cred:
                    cred["consumed_quantity"] = qty_number(
                        max(0.0, float(cred.get("consumed_quantity", 0) or 0) - float(qty)))
                    cred["已消费数量"] = cred["consumed_quantity"]
            order["status"] = "已撤回"
            order["pending"] = False
            order["abnormal"] = True
            self._event(doc, "order_withdrawn", actor=actor,
                        message=f"采购订单 {order.get('登记编号')} 撤回，释放仓批占用 {qty}",
                        order_id=order_id, order_no=order.get("登记编号"),
                        entity={"batch_ref": ptr} if ptr else None, quantity=qty)
            self._save_module(db, "purchase", rows)
            self._save_doc(db, doc)
            return {"ok": True, "order": order,
                    "message": f"订单 {order.get('登记编号')} 已撤回并释放占用"}

    # -- 动作适配器（供 PurchaseService.run_action 调用，保持统一资源接口契约）--
    def submit_for_action(self, order_id: int, actor: str = "工作台操作") -> tuple[dict | None, str]:
        try:
            result = self.submit_purchase(order_id, actor=actor, channel="workbench_action")
        except MigrationError as exc:
            return None, exc.message
        if not result.get("ok"):
            return None, result.get("message", "提交确认失败")
        return result["order"], result["message"]

    def issue_for_action(self, order_id: int, actor: str = "工作台操作") -> tuple[dict | None, str]:
        try:
            result = self.issue_purchase(order_id, actor=actor, channel="workbench_action")
        except MigrationError as exc:
            return None, exc.message
        if not result.get("ok"):
            return None, result.get("message", "下达失败")
        return result["order"], result["message"]

    def withdraw_for_action(self, order_id: int, actor: str = "工作台操作") -> tuple[dict | None, str]:
        try:
            result = self.withdraw_purchase(order_id, actor=actor)
        except MigrationError as exc:
            return None, exc.message
        return result["order"], result["message"]

    # -- 内部：提交确认（解析 + 核定指向，不消费凭据/不占新货）--
    def _submit_in_tx(self, db: sqlite3.Connection, doc: dict[str, Any],
                      order: dict[str, Any], purchase_rows: list[dict[str, Any]], *,
                      reference: Any, warehouse_hint: Any, credential_id: Any,
                      idempotency_key: Any, quantity: Any, channel: str | None,
                      actor: str, remark: str = "") -> dict[str, Any]:
        if order.get("status") in ("待确认", "已确认") and order.get("核定仓批实体号"):
            return {"ok": True, "outcome": "submitted", "deduplicated": True,
                    "order": order,
                    "message": f"订单 {order.get('登记编号')} 已在{order.get('status')}状态，"
                               f"核定指向 {order.get('核定仓批实体号')} 保持不变"}
        resolution = self._resolve_in_tx(db, doc, {
            "reference": reference, "warehouse": warehouse_hint,
            "credential_id": credential_id, "order_id": order.get("id"),
            "draft_id": order.get("id"), "channel": channel, "actor": actor,
        }, log=True)
        if resolution["status"] == "ambiguous":
            order["消歧请求编号"] = resolution["request"]["request_id"]
            order["迁移状态"] = REQ_OPEN
            self._save_module(db, "purchase", purchase_rows)
            return {"ok": False, "outcome": "ambiguous", "order": order,
                    "request": resolution["request"], "resolution": resolution,
                    "message": resolution["message"] +
                               f"；已挂接消歧请求 {resolution['request']['request_id']}，"
                               f"订单保留草稿，可从原草稿继续处理"}
        chosen = resolution["chosen"]
        self._ensure_batch_confirmed(chosen)
        self._stamp_order(order, resolution, chosen, at=now_iso())
        order["status"] = "待确认"
        order["pending"] = True
        order["abnormal"] = False
        order["迁移状态"] = "已核定待下达"
        self._event(doc, "order_submitted", actor=actor, channel=channel,
                    message=f"订单 {order.get('登记编号')} 提交确认，仓批指向核定为 "
                            f"{chosen['batch_ref']}（{chosen['所属仓库']}）",
                    order_id=order.get("id"), order_no=order.get("登记编号"),
                    reference_text=resolution["reference"], basis=resolution["basis"],
                    entity=chosen,
                    credential_id=resolution["credential"]["credential_id"]
                    if resolution.get("credential") else None)
        self._save_module(db, "purchase", purchase_rows)
        return {"ok": True, "outcome": "submitted", "order": order,
                "resolution": resolution,
                "message": f"订单 {order.get('登记编号')} 已提交确认，"
                           f"仓批 {chosen['batch_ref']} 指向已核定"}

    # -- 内部：下达（解析 + 快照 + 占用 + 消费凭据 + 事件，单事务）--
    def _issue_in_tx(self, db: sqlite3.Connection, doc: dict[str, Any], *,
                     order: dict[str, Any], purchase_rows: list[dict[str, Any]],
                     reference: Any, warehouse_hint: Any, credential_id: Any,
                     idempotency_key: Any, quantity: Any, channel: str | None,
                     actor: str, remark: str = "",
                     resume_request_id: str | None = None,
                     forced_chosen: dict[str, Any] | None = None,
                     forced_credential: dict[str, Any] | None = None) -> dict[str, Any]:
        key = str(idempotency_key) if idempotency_key else None

        # 幂等：同一幂等键的核发已发生 -> 直接返回原结果，不重复占货/消费
        if key:
            prior = self._find_key_event(doc, key)
            if prior is not None:
                return self._dedup_result(order, prior, key)
        # 同一订单重复下达（无显式键时按订单核发事件回放）
        if order.get("status") == "已确认":
            prior = next((e for e in reversed(doc.get("events", []))
                          if str(e.get("order_id")) == str(order.get("id"))
                          and e.get("type") in ISSUE_EVENT_TYPES), None)
            if prior is not None:
                return self._dedup_result(order, prior, order.get("幂等键") or order.get("提交键"))

        # 从消歧请求恢复：以请求核定的选择为强制实体
        resume_req = None
        if resume_request_id:
            resume_req = self._find_request(doc, str(resume_request_id))
            if resume_req is None:
                raise MigrationNotFound(f"消歧请求 {resume_request_id} 不存在")
            if forced_chosen is None and resume_req.get("chosen"):
                rows = self._load_module(db, "warehouse")
                forced_chosen = self._find_warehouse_row(
                    rows, warehouse_id=resume_req["chosen"].get("warehouse_id"),
                    batch_ref=resume_req["chosen"].get("batch_ref"))
            if forced_credential is None and resume_req.get("chosen", {}).get("credential_id"):
                forced_credential = self._find_credential(
                    doc, resume_req["chosen"]["credential_id"])

        if forced_chosen is not None:
            chosen = entity_brief(forced_chosen)
            cred = forced_credential or self._credential_for_batch(
                doc, chosen["batch_ref"], str(reference or order.get("关联仓储批次") or ""))
            self._scope_guard(cred, forced_chosen)
            self._ensure_batch_confirmed(chosen)
            resolution = {
                "status": "resolved", "outcome": "resolved",
                "reference": reference or order.get("关联仓储批次"),
                "basis": "disambiguation_resume" if resume_req else "explicit_choice",
                "chosen": chosen, "entity": chosen,
                "candidates": [], "credential": self._credential_out(cred) if cred else None,
            }
        else:
            resolution = self._resolve_in_tx(db, doc, {
                "reference": reference, "warehouse": warehouse_hint,
                "credential_id": credential_id, "order_id": order.get("id"),
                "draft_id": order.get("id"), "channel": channel, "actor": actor,
            }, log=True)
            if resolution["status"] == "ambiguous":
                order["消歧请求编号"] = resolution["request"]["request_id"]
                order["迁移状态"] = REQ_OPEN
                self._save_module(db, "purchase", purchase_rows)
                return {"ok": False, "outcome": "ambiguous", "order": order,
                        "request": resolution["request"], "resolution": resolution,
                        "message": resolution["message"] +
                                   f"；请核定消歧请求 {resolution['request']['request_id']} "
                                   f"后从原草稿继续"}
            chosen = resolution["chosen"]
            self._ensure_batch_confirmed(chosen)
            cred = None
            if resolution.get("credential"):
                cred = self._find_credential(doc, resolution["credential"]["credential_id"])

        qty = qty_number(quantity if quantity not in (None, "") else order.get("订购数量", 0))
        if qty <= 0:
            raise MigrationError("下单数量必须大于 0", code="bad_quantity")

        # 1) 保留原登记文本与“当时货物”快照；核定稳定指向
        self._stamp_order(order, resolution, chosen, at=now_iso(), qty=qty)
        if key:
            order["幂等键"] = key
            order["提交键"] = key
        order["status"] = "已确认"
        order["pending"] = False
        order["abnormal"] = False
        order["迁移状态"] = "已核定下达"

        # 2) 按实际仓批实体占用货量（重提同单已在上面幂等拦截）
        batch_ref = chosen["batch_ref"]
        alloc = doc.setdefault("allocations", {}).setdefault(batch_ref, {
            "batch_ref": batch_ref, "warehouse_id": chosen.get("warehouse_id"),
            "warehouse": chosen.get("所属仓库"), "occupied_quantity": 0, "order_ids": []})
        alloc["occupied_quantity"] = qty_number(
            float(alloc.get("occupied_quantity", 0) or 0) + float(qty))
        if order.get("id") not in alloc["order_ids"]:
            alloc["order_ids"].append(order["id"])

        # 3) 消费仓批编号过渡凭据（若本次路径由凭据承接）
        consumed_event = None
        if cred is not None:
            cred["consumed_quantity"] = qty_number(
                float(cred.get("consumed_quantity", 0) or 0) + float(qty))
            cred["已消费数量"] = cred["consumed_quantity"]
            quota = cred.get("quota_quantity")
            if quota is not None and float(cred["consumed_quantity"]) >= float(quota):
                cred["status"] = CRED_EXHAUSTED
                cred["状态"] = CRED_EXHAUSTED
            consumed_event = self._event(
                doc, "credential_consumed", actor=actor, channel=channel,
                message=f"订单 {order.get('登记编号')} 下达消费凭据 "
                        f"{cred.get('credential_id')} {qty}kg，当次实体 {batch_ref}",
                credential_id=cred.get("credential_id"),
                reference_text=order.get("原登记文本") or reference,
                quantity=qty, order_id=order.get("id"),
                order_no=order.get("登记编号"), idempotency_key=key,
                entity=dict(chosen))
            cred.setdefault("ledger", []).append({
                "event_id": consumed_event["event_id"], "type": "consume",
                "at": consumed_event["at"], "quantity": qty,
                "order_id": order.get("id"), "order_no": order.get("登记编号"),
                "idempotency_key": key, "message": consumed_event["message"]})
            order["过渡凭据编号"] = cred.get("credential_id")
            order["凭据编号"] = cred.get("credential_id")

        # 4) 核发审计事件：明确记录当次具体用了哪个实体、哪条依据
        issue_event = self._event(
            doc, "order_issued", actor=actor, channel=channel,
            message=f"采购订单 {order.get('登记编号')} 已下达：旧文本 "
                    f"{order.get('原登记文本')} -> 实体 {batch_ref}"
                    f"（{chosen.get('所属仓库')}），数量 {qty}",
            order_id=order.get("id"), order_no=order.get("登记编号"),
            reference_text=order.get("原登记文本") or reference,
            basis=resolution.get("basis"), entity=dict(chosen),
            credential_id=cred.get("credential_id") if cred else None,
            quantity=qty, idempotency_key=key,
            allocation_after=alloc["occupied_quantity"],
            resume_request_id=resume_req.get("request_id") if resume_req else None,
            remark=remark)
        order["最近核发事件"] = issue_event["event_id"]

        self._save_module(db, "purchase", purchase_rows)
        return {
            "ok": True,
            "outcome": "issued",
            "deduplicated": False,
            "order": order,
            "event": issue_event,
            "consumption_event": consumed_event,
            "resolution": {k: v for k, v in resolution.items() if k != "request"},
            "credential": self._credential_out(cred) if cred else None,
            "allocation": alloc,
            "message": f"订单 {order.get('登记编号')} 已下达，当次核定实体为 "
                       f"{chosen.get('所属仓库')} {batch_ref}（旧号 "
                       f"{order.get('原登记文本')}），占用 {qty}kg",
        }

    def _dedup_result(self, order: dict[str, Any], prior: dict[str, Any],
                      key: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "outcome": "issued",
            "deduplicated": True,
            "order": order,
            "event": prior,
            "idempotency_key": key,
            "message": f"同一单（幂等键 {key or order.get('登记编号')}）已在事件 "
                       f"{prior.get('event_id')} 核发到实体 "
                       f"{(prior.get('entity') or {}).get('batch_ref')}，"
                       f"新旧入口重提未重复占用货、未重复消费凭据",
        }

    @staticmethod
    def _stamp_order(order: dict[str, Any], resolution: dict[str, Any],
                     chosen: dict[str, Any], *, at: str, qty: Any = None) -> None:
        raw_text = resolution.get("reference") or order.get("关联仓储批次")
        order["旧登记文本"] = order.get("旧登记文本") or order.get("原登记文本") or raw_text
        order["原登记文本"] = order.get("原登记文本") or order.get("旧登记文本") or raw_text
        order["核定仓批实体号"] = chosen["batch_ref"]
        order["仓批实体号"] = chosen["batch_ref"]
        order["resolved_warehouse_id"] = chosen.get("warehouse_id")
        order["核定所属仓库"] = chosen.get("所属仓库")
        order["核定依据"] = resolution.get("basis")
        if not order.get("货物快照"):
            order["货物快照"] = {
                "快照时间": at,
                "登记文本": order.get("原登记文本"),
                "仓批记录id": chosen.get("warehouse_id"),
                "仓批实体号": chosen["batch_ref"],
                "所属仓库": chosen.get("所属仓库"),
                "仓库名称": chosen.get("仓库名称"),
                "批次编号": chosen.get("批次编号"),
                "登记编号_当时": chosen.get("登记编号"),
                "入库数量": chosen.get("入库数量"),
                "入库日期": chosen.get("入库日期"),
                "status": chosen.get("status"),
                "药材品种": order.get("药材品种"),
                "订购数量": qty if qty is not None else order.get("订购数量"),
                "货物说明": f"核定时点仓批 {chosen['batch_ref']} 的台账货物信息",
            }


migration_service = MigrationService()
