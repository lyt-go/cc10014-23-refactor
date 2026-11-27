"""修缮日志归档收拢测试。

覆盖：
- 工序编排「完成工序」与验收记录「签署验收」归档行为收拢后，既有归档范围不变；
- 归档结果同步到修缮日志交接清单，现场负责人据此确认班次封存；
- 兼容此前已归档的日志，签验中断重试不触发第二次归档；
- 北廊完工与验收同时提交、迟到可补笔日志的两条竞争分支；
- 封存后继续填写该班次日志被拒且原内容可续办；
- 后到的验收不能把未办妥或已封存的交接当作新的成功归档；
- 其他工序不受影响。
"""
from __future__ import annotations

import pytest

from app.services.log_handover import (
    ARCHIVE_LEDGER_TABLE,
    HANDOVER_TABLE,
    PENDING_REWRITE_TABLE,
    log_handover_service,
)
from app.services.acceptance_record import AcceptanceRecordService
from app.services.construction_schedule import ConstructionScheduleService
from app.services.quality_inspect import QualityInspectService
from app.services.restoration_log import RestorationLogService
from app.services.safety_briefing import SafetyBriefingService
from app.services.work_sequence import WorkSequenceService
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    store._idempotent_log.clear()
    store._resource_locks.clear()
    from app.seed import SEED_ROWS
    for name in list(store._tables.keys()):
        if name in SEED_ROWS:
            store._tables[name] = [dict(row) for row in SEED_ROWS[name]]
        else:
            store._tables[name] = []
    yield


work_service = WorkSequenceService()
log_service = RestorationLogService()
safety_service = SafetyBriefingService()
schedule_service = ConstructionScheduleService()
quality_service = QualityInspectService()
acceptance_service = AcceptanceRecordService()


def _make_process(process: str):
    """创建并发布一道可施工的工序，返回工序卡。"""
    safety = safety_service.create_entry({
        "交底工序": process, "危险源": "高处作业", "防护措施": "安全带",
    })[0]
    safety_service.run_action(safety["id"], "执行交底")
    safety_service.run_action(safety["id"], "签认确认")

    ws = work_service.create_entry({
        "工序名称": process, "前置工序": "无", "所需工匠": "泥瓦工",
        "施工区域": "北廊", "预计工时": "20小时",
    })[0]
    sched = schedule_service.create_entry({
        "计划工序": process, "开始日期": "2026-11-01", "结束日期": "2026-11-10",
    })[0]
    work_service.run_action(ws["id"], "发布工序")
    schedule_service.run_action(sched["id"], "发布排期")
    work_service.run_action(ws["id"], "开始施工")
    return ws, sched


def _make_log(process: str, date: str, content: str, *, submit: bool = True, review: bool = False):
    log = log_service.create_entry({
        "施工日期": date, "对应工序": process, "施工内容": content,
    })[0]
    if submit:
        log_service.run_action(log["id"], "提交日志")
    if review:
        log_service.run_action(log["id"], "审核通过")
    return store.find("restoration_log", log["id"])


def _make_acceptance_ready(process: str):
    """质量检查通过并准备好可签署的验收记录，返回验收记录 id。"""
    qi = quality_service.create_entry({
        "检查工序": process, "检查项目": "平整度", "技术标准": "GB50210",
    })[0]
    quality_service.run_action(qi["id"], "开始检查")
    quality_service.run_action(qi["id"], "出具报告")
    acc_rows = store.query_by_field("acceptance_record", "验收工序", process)
    assert acc_rows, "质量检查通过后应自动创建验收记录"
    acc = acc_rows[0]
    acceptance_service.run_action(acc["id"], "开始验收")
    return acc["id"]


def _handover(process: str):
    rows = log_handover_service.handover_checklist(process)
    assert len(rows) == 1, f"{process} 应只有一条交接记录"
    return rows[0]


# ═══════════════════════════════════════════════════════════════════
# 1. 完成工序：仅归档已审核/已填写日志，待填写不受影响，交接清单同步封存
# ═══════════════════════════════════════════════════════════════════

def test_complete_process_archives_only_reviewed_or_filled_logs():
    process = "北廊木作"
    ws, _ = _make_process(process)
    reviewed = _make_log(process, "2026-11-02", "已审核日志", review=True)
    filled = _make_log(process, "2026-11-03", "已填写日志")
    draft = _make_log(process, "2026-11-04", "待填写日志", submit=False)

    entry, msg = work_service.run_action(ws["id"], "完成工序")
    assert entry is not None, msg

    assert store.find("restoration_log", reviewed["id"])["status"] == "已归档"
    assert store.find("restoration_log", filled["id"])["status"] == "已归档"
    # 待填写（在途）日志不被完成工序归档
    assert store.find("restoration_log", draft["id"])["status"] == "待填写"

    handover = _handover(process)
    # 仍有在途的待填写日志，交接清单为未办妥；待该日志办妥后才可确认封存
    assert handover["封存状态"] == "未办妥"
    assert handover["已归档日志数"] == 2
    pending_ids = [item["id"] for item in handover["在途日志"]]
    assert pending_ids == [draft["id"]]

    ledger = log_handover_service.archive_ledger(process)
    assert sorted(item["日志id"] for item in ledger) == sorted([reviewed["id"], filled["id"]])
    assert all(item["来源动作"] == "完成工序" for item in ledger)


# ═══════════════════════════════════════════════════════════════════
# 2. 兼容此前已归档的日志：完成工序不重复归档，台账不产生第二条记录
# ═══════════════════════════════════════════════════════════════════

def test_already_archived_logs_are_not_re_archived():
    process = "北廊瓦作"
    ws, _ = _make_process(process)
    log = _make_log(process, "2026-11-02", "早前已归档", review=True)
    # 模拟此前由其他流程归档的历史数据：状态已是已归档，台账无记录
    log_row = store.find("restoration_log", log["id"])
    log_row["status"] = "已归档"
    log_row["pending"] = False

    entry, msg = work_service.run_action(ws["id"], "完成工序")
    assert entry is not None, msg
    assert store.find("restoration_log", log["id"])["status"] == "已归档"
    # 兼容旧数据：不会为已归档日志补记或重复归档
    assert log_handover_service.archive_ledger(process) == []

    handover = _handover(process)
    # 已归档日志计入归档数，班次仍可确认
    assert handover["已归档日志数"] == 1
    assert handover["封存状态"] == "已封存"


# ═══════════════════════════════════════════════════════════════════
# 3. 签署验收按验收工序归档对应日志，其他工序不受影响
# ═══════════════════════════════════════════════════════════════════

def test_acceptance_sign_archives_only_matching_process():
    process_a, process_b = "北廊油漆", "东廊油漆"
    ws_a, _ = _make_process(process_a)
    _make_process(process_b)
    work_service.run_action(ws_a["id"], "完成工序")
    log_a = _make_log(process_a, "2026-11-05", "北廊日志", review=True)
    log_b = _make_log(process_b, "2026-11-05", "东廊日志", review=True)

    acc_id = _make_acceptance_ready(process_a)
    entry, msg = acceptance_service.run_action(acc_id, "签署验收")
    assert entry is not None, msg

    assert store.find("restoration_log", log_a["id"])["status"] == "已归档"
    # 其他工序日志不受验收签署影响
    assert store.find("restoration_log", log_b["id"])["status"] == "已审核"

    handover = _handover(process_a)
    assert handover["封存状态"] == "已封存"
    ledger = log_handover_service.archive_ledger(process_a)
    assert all(item["来源动作"] == "签署验收" for item in ledger)
    assert log_handover_service.handover_checklist(process_b) == []


# ═══════════════════════════════════════════════════════════════════
# 4. 签验中断重试：幂等拦截，不产生第二次归档、不重复建档案条目
# ═══════════════════════════════════════════════════════════════════

def test_acceptance_retry_does_not_retrigger_archive():
    process = "北廊彩绘"
    ws, _ = _make_process(process)
    work_service.run_action(ws["id"], "完成工序")
    log = _make_log(process, "2026-11-06", "验收日志", review=True)
    acc_id = _make_acceptance_ready(process)

    first, msg1 = acceptance_service.run_action(acc_id, "签署验收")
    assert first is not None, msg1
    ledger_count = len(log_handover_service.archive_ledger(process))
    assert ledger_count == 1
    arch_count_before = len(store.rows("archive_mgmt"))

    # 模拟响应中断后的重试：同一动作再次提交
    second, msg2 = acceptance_service.run_action(acc_id, "签署验收")
    assert second is not None
    assert "已执行过" in msg2
    # 归档台账没有新增，档案条目没有重复创建
    assert len(log_handover_service.archive_ledger(process)) == ledger_count
    assert len(store.rows("archive_mgmt")) == arch_count_before
    assert store.find("restoration_log", log["id"])["status"] == "已归档"
    # 交接清单仍是同一条，轨迹中不会出现第二次实质归档
    handover = _handover(process)
    assert handover["封存状态"] == "已封存"


# ═══════════════════════════════════════════════════════════════════
# 5. 北廊竞赛分支 A：迟到补写先从日志继续提交办成，可作本次封存证据
# ═══════════════════════════════════════════════════════════════════

def test_late_rewrite_allowed_then_resealed_when_submitted_first():
    process = "北廊罩棚"
    ws, _ = _make_process(process)
    # 完工/验收提交时，迟到日志仍是待填写（监理尚未放行补笔）
    late_log = _make_log(process, "2026-11-08", "迟到补写-待填写", submit=False)
    reviewed = _make_log(process, "2026-11-02", "常规日志", review=True)
    work_service.run_action(ws["id"], "完成工序")

    # 常规日志已实质归档，但迟到补写仍在途：交接清单为未办妥，尚不能确认封存
    handover = _handover(process)
    assert handover["封存状态"] == "未办妥"
    assert [item["id"] for item in handover["在途日志"]] == [late_log["id"]]
    assert handover["已归档日志数"] == 1

    # 负责人从该日志继续提交，封存尚未拒绝该笔：放行并成为封存证据
    updated, msg = log_service.run_action(late_log["id"], "提交日志")
    assert updated is not None, msg
    assert store.find("restoration_log", late_log["id"])["status"] == "已归档"

    handover2 = _handover(process)
    assert handover2["id"] == handover["id"]  # 仍是同一条交接记录
    assert handover2["封存状态"] == "已封存"
    assert handover2["已归档日志数"] == 2
    assert handover2["在途日志"] == []
    # 归档台账中可查证该日志由“日志继续提交”收口
    ledger = log_handover_service.archive_ledger(process)
    late_entries = [e for e in ledger if e["日志id"] == late_log["id"]]
    assert len(late_entries) == 1
    assert late_entries[0]["来源动作"] == "日志继续提交"
    # 没有产生待续补写登记
    assert log_handover_service.pending_rewrites(process) == []
    assert reviewed["id"] in [e["日志id"] for e in ledger]


# ═══════════════════════════════════════════════════════════════════
# 6. 北廊竞赛分支 B：封存先办成，迟到补写被明确拒绝且原内容可续办
# ═══════════════════════════════════════════════════════════════════

def test_late_rewrite_rejected_after_seal_with_original_content_preserved():
    process = "北廊檐口"
    ws, _ = _make_process(process)
    # 该班次日志均已归档，封存先办成；此后又出现一份迟到补写
    _make_log(process, "2026-11-02", "常规日志", review=True)
    work_service.run_action(ws["id"], "完成工序")
    assert _handover(process)["封存状态"] == "已封存"

    late_log = _make_log(process, "2026-11-09", "迟到补写-封存后到达", submit=False)
    original = dict(store.find("restoration_log", late_log["id"]))
    updated, msg = log_service.run_action(late_log["id"], "提交日志")
    assert updated is None, "封存后迟到补写必须被拒绝"
    assert "已封存" in msg and "待续补写" in msg

    # 原日志内容与状态保持不变，可继续办理
    row = store.find("restoration_log", late_log["id"])
    assert row["status"] == "待填写"
    assert row["施工内容"] == original["施工内容"]
    assert row["施工日期"] == original["施工日期"]

    rewrites = log_handover_service.pending_rewrites(process)
    assert len(rewrites) == 1
    pending = rewrites[0]
    assert pending["日志id"] == late_log["id"]
    assert pending["原内容快照"]["施工内容"] == original["施工内容"]
    assert row.get("待续补写id") == pending["id"]

    # 再次尝试拒绝不重复登记，且原内容仍可查
    again, msg_again = log_service.run_action(late_log["id"], "提交日志")
    assert again is None and "已封存" in msg_again
    assert "已执行过" not in msg_again, "业务拒绝不应被幂等缓存吞掉，重试仍需返回明确拒绝原因"
    assert len(log_handover_service.pending_rewrites(process)) == 1
    assert store.find("restoration_log", late_log["id"])["施工内容"] == original["施工内容"]


# ═══════════════════════════════════════════════════════════════════
# 7. 完工与验收同时提交：验收不产生第二次归档，交接清单保持一条
# ═══════════════════════════════════════════════════════════════════

def test_completion_and_acceptance_submitted_together_archive_once():
    process = "北廊地面"
    ws, _ = _make_process(process)
    log = _make_log(process, "2026-11-03", "同时提交场景日志", review=True)
    # 先完工（归档发生在这里）
    work_service.run_action(ws["id"], "完成工序")
    # 验收几乎同时签署
    acc_id = _make_acceptance_ready(process)
    entry, msg = acceptance_service.run_action(acc_id, "签署验收")
    assert entry is not None, msg

    ledger = log_handover_service.archive_ledger(process)
    # 同一日志只归档一次：完成工序已归档，验收签署不再重复
    assert [item["日志id"] for item in ledger] == [log["id"]]
    assert ledger[0]["来源动作"] == "完成工序"
    handovers = store.rows(HANDOVER_TABLE)
    assert [h["工序名称"] for h in handovers] == [process]
    assert handovers[0]["封存状态"] == "已封存"


# ═══════════════════════════════════════════════════════════════════
# 8. 后到的验收不能把未办妥/已封存交接当作新的成功归档
# ═══════════════════════════════════════════════════════════════════

def test_late_acceptance_does_not_fake_successful_archive():
    process = "北廊台基"
    ws, _ = _make_process(process)
    # 只有一份待填写日志：完成工序无日志可归档
    late_log = _make_log(process, "2026-11-04", "始终在途", submit=False)
    work_service.run_action(ws["id"], "完成工序")

    handover = _handover(process)
    assert handover["封存状态"] == "未办妥"
    assert handover["已归档日志数"] == 0
    assert "在途" in handover["未办妥原因"]
    assert log_handover_service.archive_ledger(process) == []

    # 后到的验收签署：日志仍未办妥，不能制造一次“成功归档”
    acc_id = _make_acceptance_ready(process)
    entry, msg = acceptance_service.run_action(acc_id, "签署验收")
    assert entry is not None, msg
    assert store.find("restoration_log", late_log["id"])["status"] == "待填写"
    assert log_handover_service.archive_ledger(process) == []

    handover2 = _handover(process)
    assert handover2["id"] == handover["id"]
    assert handover2["封存状态"] == "未办妥"
    assert handover2["已归档日志数"] == 0
    # 操作轨迹记录了两次触发，但都没有实质归档
    assert len(handover2["操作轨迹"]) == 2
    assert all(track["本次归档数量"] == 0 for track in handover2["操作轨迹"])


def test_late_acceptance_after_seal_does_not_create_new_handover():
    process = "北廊柱础"
    ws, _ = _make_process(process)
    _make_log(process, "2026-11-02", "完工时归档", review=True)
    work_service.run_action(ws["id"], "完成工序")
    first_handover = _handover(process)
    assert first_handover["封存状态"] == "已封存"

    acc_id = _make_acceptance_ready(process)
    acceptance_service.run_action(acc_id, "签署验收")

    # 已封存的交接不会被后到验收当作新的成功归档：不新增交接、台账不新增
    handovers = log_handover_service.handover_checklist(process)
    assert len(handovers) == 1
    assert handovers[0]["id"] == first_handover["id"]
    assert handovers[0]["封存状态"] == "已封存"
    ledger = log_handover_service.archive_ledger(process)
    assert len(ledger) == 1


# ═══════════════════════════════════════════════════════════════════
# 9. 未办妥不拦截补写：从未建成清单的工序提交日志保持原有行为
# ═══════════════════════════════════════════════════════════════════

def test_unsealed_handover_allows_rewrite_and_no_handover_for_logless_process():
    process = "北廊散水"
    ws, _ = _make_process(process)
    late_log = _make_log(process, "2026-11-05", "未办妥期间补写", submit=False)
    work_service.run_action(ws["id"], "完成工序")
    assert _handover(process)["封存状态"] == "未办妥"

    # 未办妥不是封存，补写放行；放行后重新收口，办成封存证据
    updated, msg = log_service.run_action(late_log["id"], "提交日志")
    assert updated is not None, msg
    handover = _handover(process)
    assert handover["封存状态"] == "已封存"
    assert handover["已归档日志数"] == 1
    assert log_handover_service.pending_rewrites(process) == []

    # 没有任何日志的工序完成后不产生交接条目
    empty_process = "北廊备用工序"
    ws2, _ = _make_process(empty_process)
    work_service.run_action(ws2["id"], "完成工序")
    assert log_handover_service.handover_checklist(empty_process) == []


# ═══════════════════════════════════════════════════════════════════
# 10. 接口汇总数据可用于现场负责人查证
# ═══════════════════════════════════════════════════════════════════

def test_handover_checklist_summary_counts():
    p_sealed, p_unsealed = "北廊封存档", "北廊未办妥档"
    ws1, _ = _make_process(p_sealed)
    _make_log(p_sealed, "2026-11-02", "可归档", review=True)
    work_service.run_action(ws1["id"], "完成工序")

    ws2, _ = _make_process(p_unsealed)
    _make_log(p_unsealed, "2026-11-02", "在途", submit=False)
    work_service.run_action(ws2["id"], "完成工序")

    checklist = log_handover_service.handover_checklist()
    assert len(checklist) == 2
    statuses = {item["工序名称"]: item["封存状态"] for item in checklist}
    assert statuses[p_sealed] == "已封存"
    assert statuses[p_unsealed] == "未办妥"

    # 内部表不进入业务模块注册表
    from app.services import SERVICES
    for table in (HANDOVER_TABLE, PENDING_REWRITE_TABLE, ARCHIVE_LEDGER_TABLE):
        assert table not in SERVICES
