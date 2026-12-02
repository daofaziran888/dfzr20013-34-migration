"""调度时刻：自由文字旧值到带时区 ISO 时刻的迁移与补报。

旧「到达时间」字段是自由文字，可能写成 ``09:20``，也可能写成
``北京时间 09:20``。迁移时只有在来源时区已经确认的情况下才允许把文字
换算成正式到站时刻；来源不明时保留原文并标记为未确证，不能凭猜测补
一个时区。迁移和补报都以「车辆编号 + 业务日期」作为同一次到站的幂等键，
重复执行不会产生第二份凭证。

本模块只做纯函数式的解析/比较，不写仓库；落库由领域服务完成。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

# 系统认可的来源时区：只有明确的北京时间（UTC+08:00）才可在无时区字样时换算。
CONFIRMED_SOURCE_TZ = timezone(timedelta(hours=8), name="+08:00")
CONFIRMED_SOURCE_LABEL = "北京时间"


class TimeParseError(ValueError):
    """时刻文字无法按已确认的来源时区解释。"""


@dataclass(frozen=True)
class ParsedArrival:
    """一次到站文字的解析结果。

    ``arrival_at`` 为带时区 ISO 串时表示已确证；为 None 时 ``raw_text``
    保存原文，等待司机补报地点/时区后再换算。
    """

    arrival_at: str | None
    raw_text: str
    source_tz: str | None
    confirmed: bool


_WALL_CLOCK = re.compile(
    r"^\s*(?:(?P<year>\d{4})[-/.年](?P<month>\d{1,2})[-/.月](?P<day>\d{1,2})日?[T\s]*)?"
    r"(?P<hour>\d{1,2})\s*[:：时]\s*(?P<minute>\d{1,2})?\s*(?:分)?"
    r"(?:\s*[:：]\s*(?P<second>\d{1,2}))?\s*$"
)
_DATE_ONLY = re.compile(
    r"^\s*(?P<year>\d{4})[-/.年](?P<month>\d{1,2})[-/.月](?P<day>\d{1,2})日?\s*$"
)
_TZ_TOKEN = re.compile(
    r"(北京时间|UTC\s*\+\s*0?8:?0?0|GMT\s*\+\s*0?8:?0?0|\+\s*0?8:?0?0|Asia/Shanghai|PRC)",
    re.IGNORECASE,
)
_DATE_PREFIX = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})")


def _extract_source(text: str) -> tuple[str, bool]:
    """返回 (去掉时区字样后的文字, 是否明确写了已确认来源)。"""
    if _TZ_TOKEN.search(text):
        return _TZ_TOKEN.sub("", text).strip(), True
    return text.strip(), False


def _build_iso(
    *, year: int, month: int, day: int, hour: int, minute: int,
    second: int = 0, tz: timezone,
) -> str:
    try:
        moment = datetime(year, month, day, hour, minute, second, tzinfo=tz)
    except ValueError as exc:
        raise TimeParseError(f"时刻数值不合法：{exc}") from exc
    return moment.isoformat()


def _try_iso_aware(text: str) -> ParsedArrival | None:
    """已经是带时区的 ISO 时刻时直接采用，绝不按本机时区补全。"""
    candidate = text.replace(" ", "T", 1) if " " in text and "T" not in text else text
    try:
        moment = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None or moment.utcoffset() is None:
        return None
    normalized = moment.astimezone(CONFIRMED_SOURCE_TZ)
    offset = moment.utcoffset()
    label = CONFIRMED_SOURCE_LABEL if offset == timedelta(hours=8) else str(offset)
    return ParsedArrival(
        arrival_at=normalized.isoformat(),
        raw_text=text,
        source_tz=label,
        confirmed=True,
    )


def parse_arrival_text(
    text: str | None,
    *,
    business_date: str | None = None,
    source_confirmed: bool = False,
) -> ParsedArrival:
    """把旧自由文字解析成带时区时刻。

    - 写明「北京时间 / +08:00」：直接按 +08:00 解释，与浏览器/服务器时区无关。
    - 已经带偏移量的 ISO 时刻：沿用原偏移量，再统一序列化为 +08:00。
    - 只有钟点而没有时区字样：只有调用方明确 ``source_confirmed=True``
      （司机补报时确认了来源时区）并且有 ``business_date`` 时，才按
      +08:00 换算；否则一律记为未确证。
    - 只有日期：同样未确证。
    不允许把服务器本地时区当成来源时区。
    """
    raw = (text or "").strip()
    if not raw:
        raise TimeParseError("到达时间为空")

    iso = _try_iso_aware(raw)
    if iso is not None:
        return iso

    body, explicit_tz = _extract_source(raw)
    trusted = explicit_tz or source_confirmed
    tz_label = CONFIRMED_SOURCE_LABEL if trusted else None

    match = _WALL_CLOCK.match(body)
    if match:
        if match.group("year"):
            year, month, day = (
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
            )
        elif business_date:
            parsed_date = date.fromisoformat(business_date)
            year, month, day = parsed_date.year, parsed_date.month, parsed_date.day
        else:
            return ParsedArrival(
                arrival_at=None, raw_text=raw, source_tz=tz_label, confirmed=False
            )
        hour = int(match.group("hour"))
        minute = int(match.group("minute") or 0)
        second = int(match.group("second") or 0)
        if not trusted:
            # 有钟点、无时区、来源未确认：保留原文，等待补报。
            return ParsedArrival(
                arrival_at=None, raw_text=raw, source_tz=None, confirmed=False
            )
        return ParsedArrival(
            arrival_at=_build_iso(
                year=year, month=month, day=day, hour=hour, minute=minute,
                second=second, tz=CONFIRMED_SOURCE_TZ,
            ),
            raw_text=raw,
            source_tz=tz_label,
            confirmed=True,
        )

    date_only = _DATE_ONLY.match(body)
    if date_only:
        # 只有日期没有钟点，不能构成一次到站时刻。
        return ParsedArrival(
            arrival_at=None, raw_text=raw, source_tz=tz_label, confirmed=False
        )

    raise TimeParseError(f"无法识别的到达时间文字：{raw}")


def date_from_text(text: str | None) -> str | None:
    """从旧文字里取出日期部分，供幂等键使用。"""
    match = _DATE_PREFIX.match(text or "")
    if match:
        try:
            return date.fromisoformat(match.group(1)).isoformat()
        except ValueError:
            return None
    return None


def normalize_confirmed_timezone(value: str | None) -> str | None:
    """司机补报时确认的来源时区。只接受已确认来源，避免事后猜时区。"""
    text = (value or "").strip()
    if not text:
        return None
    if _TZ_TOKEN.search(text):
        return CONFIRMED_SOURCE_LABEL
    return None


def normalize_arrival_at(value: str | None) -> str | None:
    """校验一个已经带时区的正式到站时刻，统一序列化为 +08:00。"""
    text = (value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TimeParseError(f"到站时刻不是合法 ISO 时间：{text}") from exc
    if moment.tzinfo is None:
        raise TimeParseError("到站时刻必须带时区，不能按本机时区补全")
    return moment.astimezone(CONFIRMED_SOURCE_TZ).isoformat()


def arrival_key(vehicle_no: str | None, business_date: str | None) -> str:
    """同一次到站的幂等键：车辆编号 + 业务日期。"""
    vehicle = (vehicle_no or "").strip()
    if not vehicle:
        raise TimeParseError("缺少车辆编号，无法确定到站凭证归属")
    return f"{vehicle}|{(business_date or '').strip()}"


def legacy_rows_to_migrate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """筛出还没有迁移凭证、但仍带着旧到达文字/到场时刻的记录。

    已有凭证的记录（含重跑迁移刚处理过的）不再重复处理；凭证是判断是否
    已迁移的唯一依据，避免只凭字段是否存在而漏给新车补凭证。
    """
    return [
        row
        for row in rows
        if not row.get("到场时刻凭证号")
        and (
            str(row.get("到达时间") or "").strip()
            or str(row.get("到场时刻") or "").strip()
        )
    ]
