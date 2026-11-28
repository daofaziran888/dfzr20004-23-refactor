"""卸货交接领域服务：关联运单和航次，并管理本票货损证据附件。

交接证据规则（与货损追溯、航次全程跟踪共用可核对关联集合）：
- 可作为本票附件的，只能是同时挂在本卸货单同一运单、同一航次且已核实（已确认）
  的货损记录；同船异票、另船同名货、未核实记录一律不能作为附件。
- 完成交接时必须已从本票可用证据中选定一份；选定结果连同取值快照与所用依据
  持久化在卸货单上，已完成的交接事后仍能取回当时所附的那一份。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.services.trace_links import build_trace_link_index
from app.store import store

# 证据核实通过后应处于的状态
EVIDENCE_VERIFIED_STATUS = "已确认"
# 证据附件保存在卸货单上的字段
ATTACHED_EVIDENCE_FIELD = "attached_evidence"


class DischargeService(BaseModuleService):
    MODULE = "discharge"
    ENTITY = "卸货单"
    OPERATION_TERM = "完成交接"
    LIST_FIELDS = ["卸货港口", "收货单位", "实卸重量", "交接时间", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["卸货港口", "收货单位", "实卸重量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"完成交接": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    REF_FIELDS = ["voyage_id", "cargo_manifest_id"]

    # ── 本票货损证据 ──────────────────────────────────────────────────

    def evidence_candidates(self, discharge_id: int) -> dict[str, Any]:
        """返回本卸货单可核对的货损证据集合，以及被排除记录的原因。

        收货人据此查验：哪些货损能作为本票附件，同船异票/另船同名货为何不能。
        """
        discharge = store.find(self.MODULE, discharge_id)
        if discharge is None:
            return {"found": False, "discharge_id": discharge_id, "candidates": [], "rejected": []}

        index = build_trace_link_index()
        discharge_link = index.get(self.MODULE, discharge_id)
        manifest_id = discharge.get("cargo_manifest_id")
        voyage_id = discharge.get("voyage_id")

        candidates: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []

        for damage in store.rows("cargo_damage"):
            damage_link = index.get("cargo_damage", damage.get("id"))
            same_manifest = (
                damage_link is not None
                and damage_link.manifest_id is not None
                and damage_link.manifest_id == manifest_id
            )
            same_voyage = (
                damage_link is not None
                and damage_link.voyage_id is not None
                and damage_link.voyage_id == voyage_id
            )

            reason: str | None = None
            if not damage_link or not damage_link.consistent:
                reason = damage_link.issue if damage_link else "货损记录不在可核对关联集合内"
            elif not same_voyage:
                reason = "货损属于另一航次（另船/同名货），不能作为本票附件"
            elif not same_manifest:
                reason = "货损挂在同船其他运单（同船异票），不能作为本票附件"
            elif damage.get("status") != EVIDENCE_VERIFIED_STATUS:
                reason = f"货损尚未核实（当前状态：{damage.get('status')}）"

            if reason:
                rejected.append({
                    "damage_id": damage.get("id"),
                    "货损品名": damage.get("货损品名"),
                    "reason": reason,
                })
                continue

            candidates.append(self._evidence_summary(damage))

        return {
            "found": True,
            "discharge_id": discharge_id,
            "manifest_id": manifest_id,
            "voyage_id": voyage_id,
            "discharge_consistent": bool(discharge_link and discharge_link.consistent),
            "candidates": candidates,
            "rejected": rejected,
        }

    def select_evidence(self, discharge_id: int, damage_id: int) -> tuple[dict[str, Any] | None, str]:
        """从本票可用证据中选定一份作为交接附件，并留存取值快照与依据。"""
        discharge = store.find(self.MODULE, discharge_id)
        if discharge is None:
            return None, f"{self.ENTITY} {discharge_id} 不存在或已归档"

        damage = store.find("cargo_damage", damage_id)
        if damage is None:
            return None, f"货损报告 {damage_id} 不存在或已归档"

        index = build_trace_link_index()
        damage_link = index.get("cargo_damage", damage_id)
        same_manifest = (
            damage_link is not None
            and damage_link.manifest_id is not None
            and damage_link.manifest_id == discharge.get("cargo_manifest_id")
        )
        same_voyage = (
            damage_link is not None
            and damage_link.voyage_id is not None
            and damage_link.voyage_id == discharge.get("voyage_id")
        )
        if not damage_link or not damage_link.consistent or not same_voyage or not same_manifest:
            return None, "该货损与本卸货单不是同一运单同一航次，不能作为本票附件（同船异票/另船同名货已拦截）"
        if damage.get("status") != EVIDENCE_VERIFIED_STATUS:
            return None, f"该货损尚未核实（当前状态：{damage.get('status')}），不能作为交接证据"

        attachment = {
            "damage_id": damage_id,
            "登记编号": damage.get("登记编号"),
            "货损品名": damage.get("货损品名"),
            "损毁程度": damage.get("损毁程度"),
            "发现时间": damage.get("发现时间"),
            "责任认定": damage.get("责任认定"),
            "证据状态": damage.get("status"),
            "cargo_manifest_id": damage_link.manifest_id,
            "voyage_id": damage_link.voyage_id,
            "依据": (
                f"货损 {damage_id} 与本卸货单同属运单 {damage_link.manifest_id}、"
                f"航次 {damage_link.voyage_id}，且状态为{EVIDENCE_VERIFIED_STATUS}"
            ),
            "附件取值时间": datetime.now().isoformat(timespec="seconds"),
        }
        discharge[ATTACHED_EVIDENCE_FIELD] = attachment
        return discharge, f"已选定货损证据 {damage_id} 作为本票交接附件"

    def get_attached_evidence(self, discharge_id: int) -> dict[str, Any] | None:
        """读取交接时所附的那一份证据快照（已完成交接也能取回）。"""
        discharge = store.find(self.MODULE, discharge_id)
        if discharge is None:
            return None
        return discharge.get(ATTACHED_EVIDENCE_FIELD)

    def _evidence_summary(self, damage: dict[str, Any]) -> dict[str, Any]:
        return {
            "damage_id": damage.get("id"),
            "登记编号": damage.get("登记编号"),
            "货损品名": damage.get("货损品名"),
            "损毁程度": damage.get("损毁程度"),
            "发现时间": damage.get("发现时间"),
            "责任认定": damage.get("责任认定"),
            "status": damage.get("status"),
            "cargo_manifest_id": damage.get("cargo_manifest_id"),
            "voyage_id": damage.get("voyage_id"),
        }

    # ── 状态流转：完成交接必须先选定证据 ───────────────────────────────

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "完成交接":
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if not entry.get(ATTACHED_EVIDENCE_FIELD):
                return None, "完成交接前必须先从本票可用货损证据中选定一份附件"
        return super().run_action(entry_id, action)
