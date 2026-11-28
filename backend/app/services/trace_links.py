"""货损追溯与航次全程跟踪共用的可核对关联集合。

两处流水线（``app.services.pipeline`` 中的货损追溯链、航次全程跟踪链）以及
卸货交接取证都从这里取关联，不再各自按字段拼接，避免同船异票、另船同名货
被误挂到本票上。

关联规则（两处共用同一份）：
- 关联键严格使用整数外键精确匹配：``voyage_id`` / ``cargo_manifest_id``，
  不做字符串宽松匹配，杜绝同名货物、编号字符串巧合造成的串单。
- 同时持有航次与运单两个引用的记录（配载、卸货、货损）须通过一致性核对：
  所引运单必须存在，且该运单归属的航次与记录上的航次是同一个。
  核对不通过的关联标记为 ``consistent=False``，不作为任何追溯/跟踪/取证关系返回。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.store import store

# 纳入可核对关联集合的四个模块：运单引用 + 配载、卸货与货损
LINK_MODULES = ("cargo_manifest", "load_plan", "discharge", "cargo_damage")


@dataclass
class TraceLink:
    """一条可核对关联：模块记录 + 规整后的外键 + 一致性结论。"""

    module: str
    row: dict[str, Any]
    voyage_id: int | None
    manifest_id: int | None
    consistent: bool
    issue: str | None = None

    @property
    def id(self) -> int | None:
        return self.row.get("id")


@dataclass
class TraceLinkIndex:
    """一次构建、两处共用的关联集合，按航次/运单两个维度索引。"""

    links: dict[str, list[TraceLink]] = field(default_factory=dict)

    def _module(self, module: str) -> list[TraceLink]:
        return self.links.setdefault(module, [])

    def by_voyage(self, module: str, voyage_id: int | None) -> list[TraceLink]:
        """取某航次下某模块的全部一致关联（航次维度，保留各流水线原有深度）。"""
        if voyage_id is None:
            return []
        return [
            link for link in self._module(module)
            if link.consistent and link.voyage_id == voyage_id
        ]

    def by_manifest(self, module: str, manifest_id: int | None) -> list[TraceLink]:
        """取某运单下某模块的全部一致关联（运单维度）。"""
        if manifest_id is None:
            return []
        return [
            link for link in self._module(module)
            if link.consistent and link.manifest_id == manifest_id
        ]

    def get(self, module: str, entry_id: int | None) -> TraceLink | None:
        if entry_id is None:
            return None
        for link in self._module(module):
            if link.id == entry_id:
                return link
        return None


def _ref_id(row: dict[str, Any], key: str) -> int | None:
    """外键规整：只接受可转整数的值，其余一律视为无有效引用。"""
    value = row.get(key)
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def build_trace_link_index() -> TraceLinkIndex:
    """从内存仓库构建一份可核对关联集合。

    每次调用都基于当前数据重新构建，保证补登证据后两处取到的是同一套规则下
    的最新关系；构建逻辑只有这一份，追溯链与全程跟踪不会再出现口径差异。
    """
    index = TraceLinkIndex()
    for module in LINK_MODULES:
        for row in store.rows(module):
            voyage_id = _ref_id(row, "voyage_id")
            manifest_id = _ref_id(row, "cargo_manifest_id")
            consistent = True
            issue: str | None = None

            # 运单本身只挂航次；其余三类若带运单引用，须与航次双向对得上。
            if module != "cargo_manifest" and manifest_id is not None:
                manifest = store.find("cargo_manifest", manifest_id)
                if manifest is None:
                    consistent = False
                    issue = f"引用的运单 {manifest_id} 不存在"
                else:
                    manifest_voyage = _ref_id(manifest, "voyage_id")
                    if voyage_id is not None and manifest_voyage != voyage_id:
                        consistent = False
                        issue = (
                            f"运单 {manifest_id} 属于航次 {manifest_voyage}，"
                            f"与记录所在航次 {voyage_id} 不一致（跨船/跨票引用）"
                        )

            index.links.setdefault(module, []).append(
                TraceLink(
                    module=module,
                    row=row,
                    voyage_id=voyage_id,
                    manifest_id=manifest_id,
                    consistent=consistent,
                    issue=issue,
                )
            )
    return index
