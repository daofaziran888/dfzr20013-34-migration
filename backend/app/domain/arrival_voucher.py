"""到场时刻迁移凭证：一次到站只发一份可用凭证，重跑迁移复用而不复制。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.domain.arrival_time import arrival_key

VOUCHER_MODULE = "arrival_voucher"
VOUCHER_ID_FIELD = "到场时刻凭证号"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


@dataclass(frozen=True)
class VoucherState:
    """凭证的对外视图：只有 ``confirmed`` 为真且未被替代才算正式到场凭证。"""

    voucher_no: str
    vehicle_no: str
    business_date: str
    arrival_at: str | None
    raw_text: str
    confirmed: bool
    source: str
    superseded_by: str | None
    predecessors: tuple[str, ...]
    source_tz: str | None = None
    source_ref: str | None = None
    migrated_at: str | None = None
    supplemented_at: str | None = None
    pending_reason: str | None = None
    supplement_location: str | None = None
    supplement_timezone: str | None = None

    @property
    def usable(self) -> bool:
        return self.confirmed and not self.superseded_by


def _next_voucher_no(rows: list[dict[str, Any]]) -> str:
    serial = max((int(row.get("序号", 0)) for row in rows), default=0) + 1
    return f"ARR-{serial:06d}"


def find_by_key(rows: list[dict[str, Any]], vehicle_no: str, business_date: str) -> dict | None:
    key = arrival_key(vehicle_no, business_date)
    for row in rows:
        if row.get("幂等键") == key:
            return row
    return None


def usable_voucher(rows: list[dict[str, Any]], vehicle_no: str, business_date: str) -> dict | None:
    row = find_by_key(rows, vehicle_no, business_date)
    if row and row.get("已确证") and not row.get("被替代为"):
        return row
    return None


def _find_existing(
    rows: list[dict[str, Any]], vehicle_no: str, business_date: str
) -> dict | None:
    existing = find_by_key(rows, vehicle_no, business_date)
    if existing is not None:
        return existing
    if business_date:
        # 迁移时业务日期不明，先发过占位凭证；补出日期后应升级同一份，
        # 而不是按新键再开一份。只在占位唯一时回退，避免张冠李戴。
        placeholders = [
            row for row in rows
            if row.get("车辆编号") == vehicle_no and not row.get("业务日期")
        ]
        if len(placeholders) == 1:
            return placeholders[0]
    return None


def issue_voucher(
    rows: list[dict[str, Any]],
    *,
    vehicle_no: str,
    business_date: str,
    raw_text: str,
    arrival_at: str | None,
    confirmed: bool,
    source: str,
    source_ref: str,
    source_tz: str | None = None,
    pending_reason: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """为一次到站开具或复用凭证，返回 (凭证, 是否新建)。

    幂等键已存在时：已确证的凭证原样复用（重跑迁移不产生第二份可用凭证）；
    原先是未确证的，则用补报后的确认结果升级同一条记录，保留原文与来源。
    """
    existing = _find_existing(rows, vehicle_no, business_date)
    if existing is not None:
        if business_date and not existing.get("业务日期"):
            existing["业务日期"] = business_date
        if business_date:
            existing["幂等键"] = arrival_key(vehicle_no, business_date)
        if source_tz and not existing.get("来源时区"):
            existing["来源时区"] = source_tz
        if confirmed and not existing.get("已确证"):
            existing.update(
                到场时刻=arrival_at,
                原始文字=raw_text,
                来源时区=source_tz or existing.get("来源时区"),
                已确证=True,
                未确证原因=None,
                来源=source,
                来源单据=source_ref,
                补报时间=_now(),
            )
        elif not confirmed and pending_reason and not existing.get("已确证"):
            existing["未确证原因"] = pending_reason
        return existing, False

    voucher = {
        "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
        "序号": max((int(row.get("序号", 0)) for row in rows), default=0) + 1,
        "凭证号": _next_voucher_no(rows),
        "幂等键": arrival_key(vehicle_no, business_date),
        "车辆编号": vehicle_no,
        "业务日期": business_date,
        "原始文字": raw_text,
        "来源时区": source_tz,
        "到场时刻": arrival_at,
        "已确证": confirmed,
        "未确证原因": None if confirmed else pending_reason,
        "来源": source,
        "来源单据": source_ref,
        "被替代为": None,
        "前序凭证": [],
        "迁移时间": _now(),
        "补报时间": None,
    }
    rows.append(voucher)
    return voucher, True


def voucher_for_entry(
    rows: list[dict[str, Any]], vehicle_no: str | None, business_date: str | None
) -> dict | None:
    if not vehicle_no:
        return None
    if business_date:
        return find_by_key(rows, vehicle_no, business_date)
    # 旧记录可能没有业务日期：只有该车恰好一份凭证时才回退，避免张冠李戴。
    matches = [row for row in rows if row.get("车辆编号") == vehicle_no]
    return matches[0] if len(matches) == 1 else None


def state_of(row: dict[str, Any]) -> VoucherState:
    return VoucherState(
        voucher_no=row.get("凭证号", ""),
        vehicle_no=row.get("车辆编号", ""),
        business_date=row.get("业务日期", ""),
        arrival_at=row.get("到场时刻"),
        raw_text=row.get("原始文字", ""),
        confirmed=bool(row.get("已确证")),
        source=row.get("来源", ""),
        superseded_by=row.get("被替代为"),
        predecessors=tuple(row.get("前序凭证") or ()),
        source_tz=row.get("来源时区"),
        source_ref=row.get("来源单据"),
        migrated_at=row.get("迁移时间"),
        supplemented_at=row.get("补报时间"),
        pending_reason=row.get("未确证原因"),
        supplement_location=row.get("补报地点"),
        supplement_timezone=row.get("补报来源时区"),
    )
