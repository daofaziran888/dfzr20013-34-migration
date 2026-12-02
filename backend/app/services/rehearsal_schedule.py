"""排期统筹：消费到场时刻迁移凭证判断迎宾任务何时具备启动条件。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.domain.arrival_voucher import (
    VOUCHER_MODULE,
    state_of,
    voucher_for_entry,
)
from app.services.base import BaseModuleService
from app.store import store

PREREQUISITE_FIELDS = ["关联车辆编号", "用车日期", "前置到场凭证", "到场核对", "到场原始文字", "到场凭证来源"]
# 只有真正开始迎宾才要求前置到场已确证；恢复旧的迎宾确认可以先落排期。
START_ACTIONS = {"启动迎宾"}
RESTORE_ACTIONS = {"恢复迎宾确认"}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


class RehearsalScheduleService(BaseModuleService):
    MODULE = "rehearsal_schedule"
    ENTITY = "时间节点"
    OPERATION_TERM = "确认排期"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "任务名称", "开始时间", "截止时间", "前置依赖", *PREREQUISITE_FIELDS,
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["任务名称", "开始时间", "截止时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "迎宾中", "已撤回"]
    ACTION_RULES = {
        "确认排期": "已确认",
        "恢复迎宾确认": "待确认",
        "启动迎宾": "迎宾中",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def list_entries(self, **kwargs):
        rows, total = super().list_entries(**kwargs)
        for row in rows:
            self._decorate(row)
        return rows, total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is not None:
            self._decorate(entry)
        return entry

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        prepared = dict(values)
        with store.edit_many([self.MODULE, VOUCHER_MODULE]) as records:
            entry, missing = super()._create_entry(prepared)
            if entry is None:
                return None, missing
            link = self._resolve_vehicle(entry, store.rows("transport"))
            if link:
                entry["关联车辆编号"] = link["车辆编号"]
                if link["用车日期"]:
                    entry["用车日期"] = link["用车日期"]
            self._decorate(entry)
            return entry, []

    def run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ):
        with store.edit_many([self.MODULE, VOUCHER_MODULE, "transport"]) as records:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            target = self.ACTION_RULES.get(action)
            if target is None:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

            if action in (START_ACTIONS | RESTORE_ACTIONS) and self._depends_on_arrival(entry):
                transports = store.rows("transport")
                link = self._resolve_vehicle(entry, transports)
                if link is None:
                    return None, "迎宾任务未关联到婚车记录，无法核验前置到场"
                self._bind_vehicle(entry, link, transports)
                readiness = self._readiness(entry, records[VOUCHER_MODULE])
                if action in START_ACTIONS:
                    # 已经开始迎宾的任务保留既有凭证链，重试不要求重新确证。
                    if not entry.get("启动时间") and not readiness["ready"]:
                        return None, readiness["reason"]
                    self._record_evidence(entry, readiness, started=action == "启动迎宾")
                elif action in RESTORE_ACTIONS:
                    # 恢复旧确认可以带着未确证凭证先恢复流程，但不能据此启动迎宾。
                    if readiness["voucher_no"]:
                        self._record_evidence(entry, readiness, started=False)
            entry["status"] = target
            entry["pending"] = target not in ("已确认", "迎宾中", self.STATUS_ORDER[-1])
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
            if action == "启动迎宾" and not entry.get("启动时间"):
                entry["启动时间"] = _now()
            return entry, f"{self.ENTITY}已{action}"

    def arrival_readiness(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        link = self._resolve_vehicle(entry, store.rows("transport"))
        if link:
            entry["关联车辆编号"] = link["车辆编号"]
            if link["用车日期"]:
                entry["用车日期"] = link["用车日期"]
        return self._readiness(entry, store.rows(VOUCHER_MODULE))

    # ---- 到场凭证消费 ------------------------------------------------

    def _readiness(
        self, entry: dict[str, Any], vouchers: list[dict[str, Any]]
    ) -> dict[str, Any]:
        vehicle_no = str(entry.get("关联车辆编号") or "").strip()
        business_date = str(entry.get("用车日期") or "").strip()
        voucher = voucher_for_entry(vouchers, vehicle_no, business_date)
        if voucher is None and vehicle_no:
            # 旧车队不一定有业务日期；凭证号已能唯一定位时按车辆回退。
            candidates = [row for row in vouchers if row.get("车辆编号") == vehicle_no]
            if len(candidates) == 1:
                voucher = candidates[0]
        if voucher is None:
            return {
                "ready": False,
                "voucher_no": None,
                "reason": f"车辆 {vehicle_no or '（未关联）'} 尚无到场时刻迁移凭证，前置到场未完成",
                "evidence": None,
            }
        state = state_of(voucher)
        if not state.confirmed:
            detail = f"（{state.pending_reason}）" if state.pending_reason else ""
            return {
                "ready": False,
                "voucher_no": state.voucher_no,
                "reason": (
                    f"车辆 {vehicle_no} 的到达时间「{state.raw_text}」尚未确证"
                    f"{detail}，凭证 {state.voucher_no} 不可用于启动迎宾；"
                    "请司机补报确认来源时区后再启动"
                ),
                "evidence": {
                    "凭证号": state.voucher_no,
                    "原始文字": state.raw_text,
                    "来源": state.source,
                },
            }
        if state.superseded_by:
            return {
                "ready": False,
                "voucher_no": state.voucher_no,
                "reason": (
                    f"凭证 {state.voucher_no} 已被 {state.superseded_by} 替代，"
                    "请按最新到场时刻办理"
                ),
                "evidence": {
                    "凭证号": state.voucher_no,
                    "原始文字": state.raw_text,
                    "来源": state.source,
                },
            }
        return {
            "ready": True,
            "voucher_no": state.voucher_no,
            "reason": f"前置到场已完成（凭证 {state.voucher_no}，{state.arrival_at}）",
            "evidence": {
                "凭证号": state.voucher_no,
                "原始文字": state.raw_text,
                "到场时刻": state.arrival_at,
                "来源": state.source,
            },
        }

    def _record_evidence(
        self, entry: dict[str, Any], readiness: dict[str, Any], *, started: bool
    ) -> None:
        evidence = readiness.get("evidence") or {}
        entry["前置到场凭证"] = readiness.get("voucher_no")
        entry["到场核对"] = "已确证" if readiness.get("ready") else "未确证"
        entry["到场原始文字"] = evidence.get("原始文字")
        entry["到场凭证来源"] = evidence.get("来源")
        if readiness.get("ready") and not entry.get("启动时间") and started:
            entry["启动时间"] = _now()

    def _decorate(self, entry: dict[str, Any]) -> None:
        if not self._depends_on_arrival(entry):
            entry.setdefault("到场核对", "无需核验")
            return
        transports = store.rows("transport")
        link = self._resolve_vehicle(entry, transports)
        if link:
            self._bind_vehicle(entry, link, transports)
        readiness = self._readiness(entry, store.rows(VOUCHER_MODULE))
        # 已开始迎宾的节点保留启动时的证据，不用当前凭证覆盖历史。
        if entry.get("启动时间") and entry.get("前置到场凭证"):
            entry["到场核对"] = "已确证（已启动）"
        else:
            entry["到场核对"] = "可启动" if readiness["ready"] else "未确证"
            entry["前置到场凭证"] = readiness.get("voucher_no")

    # ---- 关联车辆 ----------------------------------------------------

    @staticmethod
    def _bind_vehicle(
        entry: dict[str, Any],
        link: dict[str, Any],
        transports: list[dict[str, Any]],
    ) -> None:
        """补全车辆关联；旧车没写用车日期时，回填车辆记录上已迁移的日期。"""
        entry["关联车辆编号"] = link["车辆编号"]
        if link["用车日期"]:
            entry["用车日期"] = link["用车日期"]
            return
        vehicle = next(
            (row for row in transports if row.get("车辆编号") == link["车辆编号"]),
            None,
        )
        if vehicle and vehicle.get("用车日期"):
            entry["用车日期"] = vehicle["用车日期"]

    def _depends_on_arrival(self, entry: dict[str, Any]) -> bool:
        if str(entry.get("关联车辆编号") or "").strip():
            return True
        name = str(entry.get("任务名称") or "")
        dependency = str(entry.get("前置依赖") or "")
        if "迎宾" in name:
            return True
        return "迎宾" in dependency or "到场" in dependency

    @staticmethod
    def _resolve_vehicle(
        entry: dict[str, Any], transports: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        ref = str(entry.get("关联车辆编号") or "").strip()
        if not ref:
            # 前置依赖里可能直接写车辆编号或登记编号。
            dependency = str(entry.get("前置依赖") or "").replace("，", " ").replace(",", " ")
            tokens = dependency.split()
            ref = next(
                (
                    token for token in tokens
                    if any(
                        token in {
                            str(row.get("车辆编号") or ""),
                            str(row.get("登记编号") or ""),
                        }
                        for row in transports
                    )
                ),
                "",
            )
        if not ref:
            return None
        for row in transports:
            if ref in {
                str(row.get("车辆编号") or ""),
                str(row.get("登记编号") or ""),
                str(row.get("id") or ""),
            }:
                return {
                    "车辆编号": str(row.get("车辆编号") or row.get("登记编号") or ref),
                    "用车日期": str(row.get("用车日期") or ""),
                }
        return None
