"""婚车调度：旧到达时间迁移为带时区的调度时刻，并开具到场时刻凭证。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.domain.arrival_time import (
    CONFIRMED_SOURCE_LABEL,
    TimeParseError,
    date_from_text,
    legacy_rows_to_migrate,
    normalize_arrival_at,
    normalize_confirmed_timezone,
    parse_arrival_text,
)
from app.domain.arrival_voucher import (
    VOUCHER_MODULE,
    issue_voucher,
    voucher_for_entry,
)
from app.services.base import BaseModuleService
from app.store import store

DATE_FIELDS = ["用车日期", "婚礼日期", "服务日期", "登记日期"]
SUPPLEMENT_ACTIONS = {"补报到场", "补报地点"}


class TransportService(BaseModuleService):
    MODULE = "transport"
    ENTITY = "车辆安排"
    OPERATION_TERM = "排车确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "车辆型号", "司机安排", "接送路线", "车辆编号", "用车日期",
        "到达时间", "到场时刻", "时区", "到场核实", "补报地点",
        "登记编号", "负责人", "生效版本", "备注说明", "到场时刻凭证号",
    ]
    REQUIRED_FIELDS = ["车辆型号", "司机安排", "接送路线"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"排车确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---- 登记 -------------------------------------------------------

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        prepared = dict(values)
        try:
            self._prepare_arrival(prepared)
        except TimeParseError as exc:
            return None, [str(exc)]
        with store.edit_many([self.MODULE, VOUCHER_MODULE]) as records:
            entry, missing = super()._create_entry(prepared)
            if entry is None:
                return None, missing
            if entry.get("车辆编号") and not entry.get("登记编号"):
                entry["登记编号"] = entry["车辆编号"]
            self._link_voucher(entry, records, source="新车登记")
            return entry, []

    # ---- 迁移 -------------------------------------------------------

    def migrate_arrivals(self) -> dict[str, Any]:
        """把旧自由文字迁移成带时区调度时刻；重复执行只复用原凭证。"""
        with store.edit_many([self.MODULE, VOUCHER_MODULE]) as records:
            rows = records[self.MODULE]
            vouchers = records[VOUCHER_MODULE]
            migrated, confirmed, pending = 0, 0, 0
            for row in legacy_rows_to_migrate(rows):
                voucher = self._migrate_row(row, vouchers)
                migrated += 1
                if voucher.get("已确证"):
                    confirmed += 1
                else:
                    pending += 1
            return {
                "migrated": migrated,
                "confirmed": confirmed,
                "pending": pending,
                "vouchers": len(vouchers),
            }

    def _migrate_row(
        self,
        row: dict[str, Any],
        vouchers: list[dict[str, Any]],
    ) -> dict[str, Any]:
        raw_text = str(row.get("到达时间") or "")
        vehicle_no = self._vehicle_no(row)
        business_date = self._business_date(row) or self._fallback_date(vehicle_no)
        row["车辆编号"] = vehicle_no
        if business_date:
            row["用车日期"] = business_date
        try:
            parsed = parse_arrival_text(raw_text, business_date=business_date)
        except TimeParseError as exc:
            parsed = None
            reason = str(exc)
        else:
            reason = None
        if parsed is None:
            arrival_at, source_tz, confirmed = None, None, False
        else:
            arrival_at, source_tz, confirmed = (
                parsed.arrival_at, parsed.source_tz, parsed.confirmed
            )
        if not confirmed and reason is None:
            reason = self._pending_reason(row, business_date)
        voucher, _ = issue_voucher(
            vouchers,
            vehicle_no=vehicle_no,
            business_date=business_date,
            raw_text=raw_text,
            arrival_at=arrival_at,
            confirmed=confirmed,
            source="旧记录迁移",
            source_ref=f"transport#{row.get('id')}",
            source_tz=source_tz,
            pending_reason=reason,
        )
        row["到场时刻凭证号"] = voucher["凭证号"]
        if confirmed and arrival_at:
            row["到场时刻"] = arrival_at
            row["到场核实"] = "已确证"
        else:
            row["到场时刻"] = None
            row["到场核实"] = "未确证"
        if source_tz:
            row["时区"] = source_tz
        return voucher

    def migrate_schedule_links(self) -> dict[str, Any]:
        """旧迎宾节点补齐车辆关联后，把可确证的到场凭证同步回排期。"""
        from app.services import service_for

        schedule = service_for("rehearsal_schedule")
        with store.edit_many(
            [self.MODULE, VOUCHER_MODULE, "rehearsal_schedule"]
        ) as records:
            vouchers = records[VOUCHER_MODULE]
            synced = 0
            for entry in records["rehearsal_schedule"]:
                if not schedule._depends_on_arrival(entry):
                    continue
                link = schedule._resolve_vehicle(entry, records[self.MODULE])
                if link is None:
                    continue
                schedule._bind_vehicle(entry, link, records[self.MODULE])
                readiness = schedule._readiness(entry, vouchers)
                if not readiness["ready"] or entry.get("启动时间"):
                    continue
                already = (
                    entry.get("前置到场凭证") == readiness["voucher_no"]
                    and entry.get("到场核对") == "已确证"
                )
                if not already:
                    schedule._record_evidence(entry, readiness, started=False)
                    synced += 1
            return {"synced": synced}

    # ---- 动作 -------------------------------------------------------

    def run_action(self, entry_id: int, action: str, values: dict[str, Any] | None = None):
        with store.edit_many([self.MODULE, VOUCHER_MODULE]) as records:
            if action in SUPPLEMENT_ACTIONS:
                return self._supplement(entry_id, action, values or {}, records)
            return self._run_action(entry_id, action)

    def _supplement(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any],
        records: dict[str, list[dict[str, Any]]],
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        location = str(values.get("补报地点") or values.get("地点") or "").strip()
        if location:
            entry["补报地点"] = location
            existing = self.voucher_detail(entry_id)
            if existing is not None:
                # 只补地点也要落到凭证上：报告的是同一次到站。
                existing["补报地点"] = location

        raw_text = str(
            values.get("到达时间")
            or values.get("原始文字")
            or entry.get("到达时间")
            or ""
        ).strip()
        timezone_hint = (
            values.get("来源时区")
            or values.get("时区")
            or values.get("timezone")
        )
        confirmed_tz = normalize_confirmed_timezone(
            str(timezone_hint) if timezone_hint else None
        )
        explicit_arrival = str(values.get("到场时刻") or "").strip()

        business_date = (
            str(values.get("用车日期") or "").strip()
            or self._business_date(entry)
            or self._fallback_date(self._vehicle_no(entry))
        )
        if business_date:
            entry["用车日期"] = business_date

        arrival_at: str | None = None
        if explicit_arrival:
            try:
                arrival_at = normalize_arrival_at(explicit_arrival)
            except TimeParseError as exc:
                return None, str(exc)
            confirmed_tz = confirmed_tz or self._offset_label(explicit_arrival)
        elif confirmed_tz:
            try:
                parsed = parse_arrival_text(
                    raw_text,
                    business_date=business_date,
                    source_confirmed=True,
                )
            except TimeParseError as exc:
                return None, str(exc)
            if parsed.arrival_at is None:
                # 地点可以补，时间不能猜：旧文字只有钟点就请司机把日期一并发来。
                return None, (
                    "旧到达时间缺少日期，无法换算正式到站；"
                    "请在「到达时间」补成含日期的写法（如 2026-09-01 09:20）"
                )
            arrival_at = parsed.arrival_at
        elif action == "补报地点":
            # 只补地点，不替司机确认来源时区：保留未确证状态。
            return entry, "地点已补报；来源时区尚未确认，到场时刻仍未确证"
        else:
            return None, "补报到场需要确认来源时区（北京时间 / +08:00），不能默认猜测"

        if not arrival_at:
            return None, "缺少可换算的到达时间，无法确证到场时刻"

        voucher, _ = issue_voucher(
            records[VOUCHER_MODULE],
            vehicle_no=self._vehicle_no(entry),
            business_date=business_date,
            raw_text=raw_text,
            arrival_at=arrival_at,
            confirmed=True,
            source="司机补报",
            source_ref=f"transport#{entry.get('id')}",
            source_tz=confirmed_tz or CONFIRMED_SOURCE_LABEL,
        )
        entry["到场时刻"] = arrival_at
        entry["时区"] = confirmed_tz or CONFIRMED_SOURCE_LABEL
        entry["到场核实"] = "已确证"
        entry["到场时刻凭证号"] = voucher["凭证号"]
        # 凭证留痕：补报地点与司机确认的来源时区都可追溯，原文不被覆盖。
        voucher["补报来源时区"] = entry["时区"]
        if location:
            voucher["补报地点"] = location
        return entry, "补报已确认，到场时刻凭证可用"

    def voucher_detail(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        voucher = voucher_for_entry(
            store.rows(VOUCHER_MODULE),
            self._vehicle_no(entry),
            self._business_date(entry),
        )
        return voucher

    # ---- 工具 -------------------------------------------------------

    def _prepare_arrival(self, values: dict[str, Any]) -> None:
        """新车登记：只接受明确时区，绝不按浏览器/服务器本地时区补全。"""
        vehicle = str(values.get("车辆编号") or "").strip()
        if not vehicle and values.get("登记编号"):
            vehicle = str(values["登记编号"]).strip()
        if vehicle:
            values["车辆编号"] = vehicle

        explicit = str(values.get("到场时刻") or "").strip()
        if explicit:
            normalized = normalize_arrival_at(explicit)
            values["到场时刻"] = normalized
            values["时区"] = (
                str(values.get("时区") or "").strip()
                or self._offset_label(explicit)
                or CONFIRMED_SOURCE_LABEL
            )
            values["到场核实"] = "已确证"
            return

        raw = str(values.get("到达时间") or "").strip()
        if not raw:
            return
        business_date = self._business_date(values)
        if business_date:
            values["用车日期"] = business_date
        timezone_hint = values.get("时区") or values.get("来源时区")
        parsed = parse_arrival_text(
            raw,
            business_date=business_date,
            source_confirmed=bool(normalize_confirmed_timezone(str(timezone_hint or ""))),
        )
        if parsed.confirmed and parsed.arrival_at:
            values["到场时刻"] = parsed.arrival_at
            values["时区"] = parsed.source_tz or CONFIRMED_SOURCE_LABEL
            values["到场核实"] = "已确证"
        else:
            values["到场核实"] = "未确证"
            if parsed.source_tz:
                values["时区"] = parsed.source_tz

    def _link_voucher(
        self,
        entry: dict[str, Any],
        records: dict[str, list[dict[str, Any]]],
        *,
        source: str,
    ) -> None:
        if not entry.get("车辆编号"):
            return
        if not entry.get("到场时刻") and not entry.get("到达时间"):
            return
        date = str(entry.get("用车日期") or "") or self._fallback_date(
            str(entry["车辆编号"])
        )
        if date:
            entry["用车日期"] = date
        voucher, _ = issue_voucher(
            records[VOUCHER_MODULE],
            vehicle_no=str(entry["车辆编号"]),
            business_date=date,
            raw_text=str(entry.get("到达时间") or entry.get("到场时刻") or ""),
            arrival_at=entry.get("到场时刻"),
            confirmed=entry.get("到场核实") == "已确证",
            source=source,
            source_ref=f"transport#{entry.get('id')}",
            source_tz=entry.get("时区"),
            pending_reason=(
                None if entry.get("到场核实") == "已确证" else "到达时间未写来源时区，需补报确认"
            ),
        )
        entry["到场时刻凭证号"] = voucher["凭证号"]

    @staticmethod
    def _vehicle_no(row: dict[str, Any]) -> str:
        vehicle = str(row.get("车辆编号") or "").strip()
        if vehicle:
            return vehicle
        registration = str(row.get("登记编号") or "").strip()
        if registration:
            return registration
        return f"record-{row.get('id')}"

    @staticmethod
    def _schedule_business_dates() -> dict[str, str]:
        """旧车队没写用车日期时，用排期节点上的同一天补齐到站日期。

        只取明确写了日期（YYYY-MM-DD）的排期，且同一辆车只对应一个日期，
        避免把午宴和晚宴的不同到站混成一次。
        """
        dates: dict[str, set[str]] = {}
        for item in store.rows("rehearsal_schedule"):
            refs = {str(item.get("关联车辆编号") or "").strip()}
            dependency = str(item.get("前置依赖") or "").replace("，", " ").replace(",", " ")
            refs.update(dependency.split())
            refs.discard("")
            if not refs:
                continue
            day = next(
                (
                    parsed
                    for field in ("用车日期", "开始时间", "截止时间")
                    if (parsed := date_from_text(str(item.get(field) or "")))
                ),
                None,
            )
            if not day:
                continue
            for ref in refs:
                dates.setdefault(ref, set()).add(day)
        return {
            vehicle: next(iter(values))
            for vehicle, values in dates.items()
            if len(values) == 1
        }

    def _fallback_date(self, vehicle_no: str, business_date: str = "") -> str:
        if business_date:
            return business_date
        return self._schedule_business_dates().get(vehicle_no, "")

    @staticmethod
    def _pending_reason(row: dict[str, Any], business_date: str) -> str:
        raw = str(row.get("到达时间") or "").strip()
        if not raw:
            return "旧记录没有到达时间"
        if not business_date:
            return "旧记录没有业务日期，只凭钟点无法定位到站日期"
        return "到达时间未写来源时区，需司机补报确认"

    @staticmethod
    def _business_date(row: dict[str, Any]) -> str:
        for field in DATE_FIELDS:
            value = str(row.get(field) or "").strip()
            if not value:
                continue
            parsed = date_from_text(value)
            if parsed:
                return parsed
        return date_from_text(str(row.get("到达时间") or "")) or ""

    @staticmethod
    def _offset_label(value: str) -> str:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return ""
        if moment.tzinfo is None:
            return ""
        return moment.strftime("%z") or None
