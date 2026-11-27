"""修缮日志归档收拢服务：统一承接工序编排「完成工序」与验收记录「签署验收」的日志归档。

两处调用方的既有归档规则保持不变：
- 完成工序：仅归档状态为「已审核」或「已填写」的关联日志；
- 签署验收：按验收工序归档对应日志，其他工序不受影响。

收拢后新增：
1. 归档台账：以日志 id 为键记录实际发生过的归档操作，兼容此前已归档的日志，
   中断重试与重复提交都不会再触发第二次归档（不会产生新的归档痕迹或交接条目）；
2. 修缮日志交接清单：每个工序一条交接记录，现场负责人据此确认上一个作业班次
   是否封存（已封存 / 未办妥），并列出该工序仍在途、未归档的日志；
3. 待续补写登记：班次已封存后迟到的日志提交会被明确拒绝，原内容快照保留，
   可从该日志继续办理。
"""
from __future__ import annotations

import time
from typing import Any

from app.store import store

# 完成工序与签署验收共同认可的可归档日志状态
ARCHIVABLE_LOG_STATUSES = ("已审核", "已填写")
ARCHIVED_STATUS = "已归档"
SEALED_STATUS = "已封存"
UNSEALED_STATUS = "未办妥"

# 内部表名（不进入 18 个业务模块配置，仅通过专用接口查询）
HANDOVER_TABLE = "restoration_log_handover"
PENDING_REWRITE_TABLE = "restoration_log_pending_rewrite"
ARCHIVE_LEDGER_TABLE = "restoration_log_archive_ledger"


class LogHandoverService:
    """统一的日志归档与班次封存服务。"""

    def __init__(self) -> None:
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        for table in (HANDOVER_TABLE, PENDING_REWRITE_TABLE, ARCHIVE_LEDGER_TABLE):
            store.rows(table)

    # ── 内部查询辅助 ──
    def _logs_for_process(self, process: str) -> list[dict[str, Any]]:
        return [
            log for log in store.rows("restoration_log")
            if log.get("对应工序", "") == process
        ]

    def _find_handover(self, process: str) -> dict[str, Any] | None:
        for row in store.rows(HANDOVER_TABLE):
            if row.get("工序名称", "") == process:
                return row
        return None

    def _is_archived_in_ledger(self, log_id: int) -> bool:
        return any(
            int(row.get("日志id", 0)) == int(log_id)
            for row in store.rows(ARCHIVE_LEDGER_TABLE)
        )

    def _record_archive(self, log: dict[str, Any], *, source: str, source_id: int) -> None:
        store.rows(ARCHIVE_LEDGER_TABLE).append({
            "id": max((int(r.get("id", 0)) for r in store.rows(ARCHIVE_LEDGER_TABLE)), default=0) + 1,
            "日志id": int(log.get("id", 0)),
            "工序名称": log.get("对应工序", ""),
            "来源动作": source,
            "来源记录id": source_id,
            "归档时间": time.time(),
        })

    # ── 核心收口：两个调用方共用的唯一归档入口 ──
    def archive_process_logs(
        self, process: str, *, source: str, source_id: int
    ) -> dict[str, Any]:
        """归档指定工序当前可归档（已审核/已填写）的日志，并同步交接清单。

        返回包含实际归档日志、在途日志和交接记录的归档结果。重复调用安全：
        已归档（含此前由其他流程归档）的日志不会被二次处理。
        """
        self._ensure_tables()
        logs = self._logs_for_process(process)
        archived: list[dict[str, Any]] = []
        skipped_already_archived: list[int] = []

        for log in logs:
            log_id = int(log.get("id", 0))
            status = log.get("status", "")
            # 兼容既有已归档日志：台账已有记录或状态已是已归档，均跳过，不重复归档
            if status == ARCHIVED_STATUS or self._is_archived_in_ledger(log_id):
                if status == ARCHIVED_STATUS:
                    skipped_already_archived.append(log_id)
                continue
            if status in ARCHIVABLE_LOG_STATUSES:
                log["status"] = ARCHIVED_STATUS
                log["pending"] = False
                self._record_archive(log, source=source, source_id=source_id)
                archived.append(dict(log))

        handover = self._upsert_handover(
            process,
            archived_count=len(archived),
            source=source,
            source_id=source_id,
        )
        return {
            "工序名称": process,
            "来源动作": source,
            "来源记录id": source_id,
            "本次归档日志": archived,
            "本次归档数量": len(archived),
            "跳过已归档日志id": skipped_already_archived,
            "在途日志": self._pending_logs(process),
            "交接记录": handover,
        }

    def _pending_logs(self, process: str) -> list[dict[str, Any]]:
        """仍在途（未归档）的日志：迟到补写、待填写/审核中的日志都属于在途。"""
        return [
            {"id": int(log.get("id", 0)), "状态": log.get("status", ""),
             "施工日期": log.get("施工日期", "")}
            for log in self._logs_for_process(process)
            if log.get("status", "") != ARCHIVED_STATUS
        ]

    def _upsert_handover(
        self, process: str, *, archived_count: int, source: str, source_id: int
    ) -> dict[str, Any] | None:
        """把归档结果同步到修缮日志交接清单（每工序一条，重复触发为更新而非新增）。"""
        logs = self._logs_for_process(process)
        if not logs:
            # 该工序没有任何日志，不产生交接条目
            return None

        existing = self._find_handover(process)
        archived_total = sum(
            1 for log in logs if log.get("status", "") == ARCHIVED_STATUS
        )
        pending = self._pending_logs(process)
        now = time.time()
        track_entry = {
            "时间": now,
            "来源动作": source,
            "来源记录id": source_id,
            "本次归档数量": archived_count,
        }

        if existing is not None:
            handover = existing
            handover["已归档日志数"] = archived_total
            handover["在途日志"] = pending
            handover["更新时间"] = now
            handover.setdefault("操作轨迹", []).append(track_entry)
            if not pending:
                # 所有日志均已归档（本次或早前归档），班次封存；
                # 已封存状态不会因后续触发而回退。
                handover["封存状态"] = SEALED_STATUS
                handover["封存时间"] = handover.get("封存时间") or now
                handover["未办妥原因"] = ""
            return handover

        is_sealed = not pending
        handover = {
            "id": max((int(r.get("id", 0)) for r in store.rows(HANDOVER_TABLE)), default=0) + 1,
            "工序名称": process,
            "封存状态": SEALED_STATUS if is_sealed else UNSEALED_STATUS,
            "已归档日志数": archived_total,
            "在途日志": pending,
            "未办妥原因": "" if is_sealed else "仍有在途（未归档）日志，班次尚未封存",
            "封存时间": now if is_sealed else None,
            "创建时间": now,
            "更新时间": now,
            "操作轨迹": [track_entry],
        }
        store.rows(HANDOVER_TABLE).append(handover)
        return handover

    # ── 班次封存查询：现场负责人确认上一个作业班次是否封存 ──
    def handover_checklist(self, process: str | None = None) -> list[dict[str, Any]]:
        """返回修缮日志交接清单；可按工序过滤。"""
        rows = store.rows(HANDOVER_TABLE)
        if process is not None:
            rows = [row for row in rows if row.get("工序名称", "") == process]
        return [dict(row) for row in rows]

    # ── 迟到补写：封存后提交被拒，原内容保留可续办 ──
    def register_pending_rewrite(
        self, log: dict[str, Any], *, reason: str
    ) -> dict[str, Any]:
        """登记一条被封存班次拒绝的待续补写。同一日志重复拒绝不重复登记。"""
        self._ensure_tables()
        log_id = int(log.get("id", 0))
        for row in store.rows(PENDING_REWRITE_TABLE):
            if int(row.get("日志id", 0)) == log_id:
                row["最近拒绝时间"] = time.time()
                row["拒绝原因"] = reason
                return dict(row)

        snapshot = dict(log)
        entry = {
            "id": max((int(r.get("id", 0)) for r in store.rows(PENDING_REWRITE_TABLE)), default=0) + 1,
            "日志id": log_id,
            "工序名称": log.get("对应工序", ""),
            "拒绝原因": reason,
            "原内容快照": snapshot,
            "登记时间": time.time(),
            "最近拒绝时间": time.time(),
        }
        store.rows(PENDING_REWRITE_TABLE).append(entry)
        # 在原日志上保留可查证的指引，原业务内容不动，状态不动
        log["待续补写id"] = entry["id"]
        return entry

    def pending_rewrites(self, process: str | None = None) -> list[dict[str, Any]]:
        rows = store.rows(PENDING_REWRITE_TABLE)
        if process is not None:
            rows = [row for row in store.rows(PENDING_REWRITE_TABLE)
                    if row.get("工序名称", "") == process]
        return [dict(row) for row in rows]

    # ── 日志继续提交：封存前办成则纳入本次封存证据 ──
    def re_archive_from_log_submission(self, process: str, log_id: int) -> dict[str, Any] | None:
        """日志补写提交成功后，若该工序已存在交接清单，则重新收口一次归档。

        没有交接清单（该工序从未触发过完成/验收归档）时返回 None，保持日志提交的
        既有行为不变。
        """
        if self._find_handover(process) is None:
            return None
        return self.archive_process_logs(
            process, source="日志继续提交", source_id=log_id
        )

    def archive_ledger(self, process: str | None = None) -> list[dict[str, Any]]:
        """归档台账：查证每一次实质归档操作的来源与时间。"""
        rows = store.rows(ARCHIVE_LEDGER_TABLE)
        if process is not None:
            rows = [row for row in rows if row.get("工序名称", "") == process]
        return [dict(row) for row in rows]


log_handover_service = LogHandoverService()
