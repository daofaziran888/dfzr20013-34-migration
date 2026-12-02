"""到场时刻迁移凭证模块：只读查询，供排期统筹和核对页使用。"""
from __future__ import annotations

from app.domain.arrival_voucher import VOUCHER_MODULE, state_of
from app.services.base import BaseModuleService


class ArrivalVoucherService(BaseModuleService):
    MODULE = VOUCHER_MODULE
    ENTITY = "到场时刻凭证"
    LIST_FIELDS = [
        "凭证号", "车辆编号", "业务日期", "原始文字", "来源时区",
        "到场时刻", "来源", "来源单据", "补报地点", "未确证原因",
        "被替代为", "迁移时间", "补报时间",
    ]
    REQUIRED_FIELDS = []
    STATUS_ORDER = ["已确证", "未确证"]
    ACTION_RULES = {}
    NEGATIVE_ACTIONS = []

    def list_entries(self, **kwargs):
        rows, total = super().list_entries(**kwargs)
        return [dict(row, **self._verification(row)) for row in rows], total

    def get_entry(self, entry_id: int):
        entry = super().get_entry(entry_id)
        return dict(entry, **self._verification(entry)) if entry else None

    @staticmethod
    def _verification(row: dict) -> dict:
        state = state_of(row)
        if state.superseded_by:
            label = f"已被 {state.superseded_by} 替代"
        elif state.confirmed:
            label = "已确证"
        else:
            label = "未确证"
        return {"到场核实": label}
