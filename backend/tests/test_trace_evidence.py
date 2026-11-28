"""货损追溯 / 航次全程跟踪共用关联集合，以及卸货交接证据附件的端到端测试。

覆盖需求要点：
1. 两处流水线共用同一份可核对关联集合，关系范围/响应字段/缺关系返回保持原样；
2. 同船异票、另船同名货都不能作为本票附件，也不进入追溯/跟踪关系；
3. 首份与补登的两份本票证据在同一交接办理窗口里可核对，完成交接须选定一份；
4. 附件取值与所用依据可由收货人查验，已完成交接仍能取回当时所附那一份。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app
from app.services.discharge import ATTACHED_EVIDENCE_FIELD, DischargeService
from app.services.pipeline import cargo_damage_trace, voyage_full_track
from app.services.trace_links import build_trace_link_index

client = TestClient(app)


def _create(module: str, fields: dict) -> int:
    resp = client.post(f"/api/{module}", json={"values": fields})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"], data.get("message")
    return data["entry"]["id"]


def _action(module: str, entry_id: int, action: str) -> dict:
    resp = client.post(f"/api/{module}/{entry_id}/actions", json={"action": action})
    assert resp.status_code == 200
    return resp.json()


def _confirm(module: str, entry_id: int, confirm_action: str) -> None:
    result = _action(module, entry_id, confirm_action)
    assert result["ok"], result["message"]
    assert result["entry"]["status"] == "已确认"


def _setup_voyage(tag: str) -> tuple[int, int, int]:
    """造一艘船、一条航线、一个航次，返回三者 id。"""
    vessel_id = _create("vessel", {
        "船名": f"证据测试船-{tag}", "船舶类型": "散货船", "载重吨位": "3000吨",
    })
    route_id = _create("route", {
        "起点港": f"起港-{tag}", "终点港": f"终港-{tag}", "航程公里": "600公里",
    })
    voyage_id = _create("voyage", {
        "航次编号": f"EVID-VOY-{tag}", "计划开航": "2026-12-01", "预计到达": "2026-12-08",
        "vessel_id": vessel_id, "route_id": route_id,
    })
    return vessel_id, route_id, voyage_id


def _manifest(voyage_id: int, goods: str) -> int:
    return _create("cargo_manifest", {
        "货物品名": goods, "托运重量": "1000", "装货港": "起港", "卸货港": "终港",
        "voyage_id": voyage_id,
    })


def _load_plan(voyage_id: int, manifest_id: int) -> int:
    return _create("load_plan", {
        "装载顺序": "标准码放", "舱位分配": "1号舱1000吨",
        "voyage_id": voyage_id, "cargo_manifest_id": manifest_id,
    })


def _damage(voyage_id: int, manifest_id: int | None, goods: str) -> int:
    return _create("cargo_damage", {
        "货损品名": goods, "损毁程度": "轻微", "发现时间": "2026-12-05",
        "voyage_id": voyage_id, "cargo_manifest_id": manifest_id,
    })


def _discharge(voyage_id: int, manifest_id: int) -> int:
    return _create("discharge", {
        "卸货港口": "终港", "收货单位": "证据测试收货方", "实卸重量": "998",
        "voyage_id": voyage_id, "cargo_manifest_id": manifest_id,
    })


# ── 1. 两处流水线共用同一份可核对关联集合 ─────────────────────────────

def test_trace_and_full_track_share_one_link_set():
    _, _, voyage_id = _setup_voyage("S1")
    manifest_id = _manifest(voyage_id, "共享集合专用货")
    load_id = _load_plan(voyage_id, manifest_id)
    discharge_id = _discharge(voyage_id, manifest_id)
    damage_id = _damage(voyage_id, manifest_id, "共享集合专用货")

    # 同一份索引：一条追溯里看到的运单、配载、卸货都落在同一关联集合内
    index = build_trace_link_index()
    indexed_manifests = {link.id for link in index.by_voyage("cargo_manifest", voyage_id)}
    indexed_loads = {link.id for link in index.by_voyage("load_plan", voyage_id)}
    indexed_discharges = {link.id for link in index.by_voyage("discharge", voyage_id)}
    indexed_damages = {link.id for link in index.by_manifest("cargo_damage", manifest_id)}
    assert {manifest_id} <= indexed_manifests
    assert {load_id} <= indexed_loads
    assert {discharge_id} <= indexed_discharges
    assert {damage_id} <= indexed_damages

    trace = cargo_damage_trace(damage_id)
    assert trace["found"]
    assert trace["manifest"]["id"] == manifest_id
    assert trace["voyage"]["id"] == voyage_id
    assert {lp["id"] for lp in trace["load_plans"]} == indexed_loads
    assert {d["id"] for d in trace["discharges"]} == indexed_discharges

    track = voyage_full_track(voyage_id)
    track_ids: dict[str, set] = {}
    for step in track["chain"]:
        track_ids.setdefault(step["module"], set()).add(step["data"]["id"])
    assert manifest_id in track_ids["cargo_manifest"]
    assert load_id in track_ids["load_plan"]
    assert discharge_id in track_ids["discharge"]
    assert damage_id in track_ids["cargo_damage"]

    # 两边深度不同但来源相同：全程跟踪保留更多模块，追溯只保留四段
    assert {"vessel", "route", "voyage", "cargo_manifest", "load_plan",
            "discharge", "cargo_damage"} <= set(track_ids)


# ── 2. 另船同名货：不能进入本航次跟踪，也不能作为本票附件 ─────────────

def test_other_vessel_same_named_goods_excluded():
    _, _, voyage_a = _setup_voyage("S2A")
    manifest_a = _manifest(voyage_a, "同名煤炭")
    discharge_a = _discharge(voyage_a, manifest_a)

    _, _, voyage_b = _setup_voyage("S2B")
    manifest_b = _manifest(voyage_b, "同名煤炭")  # 另船同名货
    damage_b = _damage(voyage_b, manifest_b, "同名煤炭")
    _confirm("cargo_damage", damage_b, "上报货损")

    # 另船的货损不进入本航次全程跟踪
    track = voyage_full_track(voyage_a)
    track_damage_ids = {
        step["data"]["id"] for step in track["chain"] if step["module"] == "cargo_damage"
    }
    assert damage_b not in track_damage_ids
    assert manifest_b not in {
        step["data"]["id"] for step in track["chain"] if step["module"] == "cargo_manifest"
    }

    # 也不能作为本船卸货单的附件
    svc = DischargeService()
    candidates = svc.evidence_candidates(discharge_a)
    assert candidates["found"]
    assert all(c["damage_id"] != damage_b for c in candidates["candidates"])
    assert any(r["damage_id"] == damage_b for r in candidates["rejected"])

    entry, message = svc.select_evidence(discharge_a, damage_b)
    assert entry is None
    assert "同一运单同一航次" in message


# ── 3. 同船异票：同航次另一运单的货损不能作为本票附件 ────────────────

def test_same_vessel_other_manifest_rejected():
    _, _, voyage_id = _setup_voyage("S3")
    manifest_own = _manifest(voyage_id, "本票钢材")
    manifest_other = _manifest(voyage_id, "同船异票水泥")
    discharge_own = _discharge(voyage_id, manifest_own)

    damage_other = _damage(voyage_id, manifest_other, "同船异票水泥")
    _confirm("cargo_damage", damage_other, "上报货损")

    svc = DischargeService()
    candidates = svc.evidence_candidates(discharge_own)
    assert all(c["damage_id"] != damage_other for c in candidates["candidates"])
    rejected = next(r for r in candidates["rejected"] if r["damage_id"] == damage_other)
    assert "同船其他运单" in rejected["reason"]

    entry, message = svc.select_evidence(discharge_own, damage_other)
    assert entry is None

    # 该异票货损也不应出现在本票运单维度的关联集合里
    index = build_trace_link_index()
    assert all(link.id != damage_other for link in index.by_manifest("cargo_damage", manifest_own))


# ── 4. 跨票/跨航次硬串的货损：关联核对不通过，追溯不暴露运单 ─────────

def test_inconsistent_damage_link_is_not_traceable():
    _, _, voyage_id = _setup_voyage("S4")
    manifest_own = _manifest(voyage_id, "本票矿石")
    _, _, other_voyage = _setup_voyage("S4X")
    manifest_other = _manifest(other_voyage, "他船矿石")

    # 货损挂本航次，却引用了另一航次的运单 —— 一致性核对不通过
    bogus_damage = _damage(voyage_id, manifest_other, "本票矿石")

    index = build_trace_link_index()
    link = index.get("cargo_damage", bogus_damage)
    assert link is not None
    assert link.consistent is False
    assert link.issue is not None

    trace = cargo_damage_trace(bogus_damage)
    assert trace["found"]
    assert trace["manifest"] is None  # 跨票引用不暴露给收货人
    assert trace["voyage"]["id"] == voyage_id  # 航次级深度与原返回结构不变

    # 该货损不进入任何一处正常关联
    assert all(link.id != bogus_damage for link in index.by_manifest("cargo_damage", manifest_own))
    track = voyage_full_track(voyage_id)
    assert bogus_damage not in {
        step["data"]["id"] for step in track["chain"] if step["module"] == "cargo_damage"
    }


# ── 5. 两份本票已核实证据进入同一交接窗口，完成交接须选定一份 ────────

def test_two_verified_evidences_select_one_before_handover():
    _, _, voyage_id = _setup_voyage("S5")
    manifest_id = _manifest(voyage_id, "双证据化肥")
    discharge_id = _discharge(voyage_id, manifest_id)

    first_damage = _damage(voyage_id, manifest_id, "双证据化肥")
    second_damage = _damage(voyage_id, manifest_id, "双证据化肥")  # 岸员补登的另一份
    _confirm("cargo_damage", first_damage, "上报货损")
    _confirm("cargo_damage", second_damage, "上报货损")

    svc = DischargeService()
    candidates = svc.evidence_candidates(discharge_id)
    candidate_ids = {c["damage_id"] for c in candidates["candidates"]}
    assert candidate_ids == {first_damage, second_damage}
    assert all(c["status"] == "已确认" for c in candidates["candidates"])

    # 未选证据前，完成交接被拒绝
    blocked = _action("discharge", discharge_id, "完成交接")
    assert not blocked["ok"]
    assert "必须先" in blocked["message"]

    # 收货人实际拿首份去办理
    entry, message = svc.select_evidence(discharge_id, first_damage)
    assert entry is not None and "已选定" in message

    # 办理窗口仍能同时核对两份证据；附件取值与依据可查验
    again = svc.evidence_candidates(discharge_id)
    assert {c["damage_id"] for c in again["candidates"]} == {first_damage, second_damage}
    attached = svc.get_attached_evidence(discharge_id)
    assert attached is not None
    assert attached["damage_id"] == first_damage
    assert attached["cargo_manifest_id"] == manifest_id
    assert attached["voyage_id"] == voyage_id
    assert attached["证据状态"] == "已确认"
    assert str(manifest_id) in attached["依据"] and str(voyage_id) in attached["依据"]

    # 选定后才能完成交接
    done = _action("discharge", discharge_id, "完成交接")
    assert done["ok"]
    assert done["entry"]["status"] == "已确认"

    # 已完成交接仍能取回当时所附的那一份（快照保留）
    kept = svc.get_attached_evidence(discharge_id)
    assert kept is not None and kept["damage_id"] == first_damage
    assert done["entry"][ATTACHED_EVIDENCE_FIELD]["damage_id"] == first_damage


# ── 6. 交接窗口可改用补登的第二份证据，附件随之切换且留痕 ────────────

def test_switch_attached_evidence_keeps_chosen_snapshot():
    _, _, voyage_id = _setup_voyage("S6")
    manifest_id = _manifest(voyage_id, "切换证据粮食")
    discharge_id = _discharge(voyage_id, manifest_id)
    first_damage = _damage(voyage_id, manifest_id, "切换证据粮食")
    second_damage = _damage(voyage_id, manifest_id, "切换证据粮食")
    _confirm("cargo_damage", first_damage, "上报货损")
    _confirm("cargo_damage", second_damage, "上报货损")

    svc = DischargeService()
    svc.select_evidence(discharge_id, first_damage)
    assert svc.get_attached_evidence(discharge_id)["damage_id"] == first_damage

    entry, message = svc.select_evidence(discharge_id, second_damage)
    assert entry is not None
    assert svc.get_attached_evidence(discharge_id)["damage_id"] == second_damage

    done = _action("discharge", discharge_id, "完成交接")
    assert done["ok"]
    assert done["entry"][ATTACHED_EVIDENCE_FIELD]["damage_id"] == second_damage


# ── 7. 未核实货损不能选定为交接证据 ──────────────────────────────────

def test_unverified_damage_cannot_be_selected():
    _, _, voyage_id = _setup_voyage("S7")
    manifest_id = _manifest(voyage_id, "待核实木材")
    discharge_id = _discharge(voyage_id, manifest_id)
    pending_damage = _damage(voyage_id, manifest_id, "待核实木材")  # 仍是草稿

    svc = DischargeService()
    candidates = svc.evidence_candidates(discharge_id)
    assert all(c["damage_id"] != pending_damage for c in candidates["candidates"])
    rejected = next(r for r in candidates["rejected"] if r["damage_id"] == pending_damage)
    assert "尚未核实" in rejected["reason"]

    entry, message = svc.select_evidence(discharge_id, pending_damage)
    assert entry is None
    assert "尚未核实" in message

    # 核实之后即可选定并完成交接
    _confirm("cargo_damage", pending_damage, "上报货损")
    entry, _ = svc.select_evidence(discharge_id, pending_damage)
    assert entry is not None
    assert _action("discharge", discharge_id, "完成交接")["ok"]


# ── 8. 缺少关系时的返回结构保持原样 ──────────────────────────────────

def test_missing_relation_returns_unchanged():
    # 不存在的货损 / 航次 / 卸货单
    assert cargo_damage_trace(999999) == {"found": False, "damage_id": 999999}
    missing_track = voyage_full_track(999999)
    assert missing_track == {"found": False, "voyage_id": 999999, "chain": []}

    svc = DischargeService()
    assert svc.evidence_candidates(999999) == {
        "found": False, "discharge_id": 999999, "candidates": [], "rejected": [],
    }
    entry, message = svc.select_evidence(999999, 1)
    assert entry is None and "不存在" in message

    # 无运单引用的货损：追溯结构保留，manifest 为 None
    _, _, voyage_id = _setup_voyage("S8")
    loose_damage = _damage(voyage_id, None, "无主原油")
    trace = cargo_damage_trace(loose_damage)
    assert trace["found"]
    assert trace["manifest"] is None
    assert trace["voyage"]["id"] == voyage_id
