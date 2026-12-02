"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        with self.edit_many([module]) as records:
            yield records[module]

    @contextmanager
    def edit_many(self, modules):
        """原子编辑多个模块；跨模块凭证和车辆记录必须一起提交。"""
        names = tuple(dict.fromkeys(modules))
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = {name: self.read(db, name) for name in names}
            token = self.active.set((db, names, records))
            try:
                yield records
                for name in names:
                    db.execute(
                        "INSERT INTO modules(name, records) VALUES (?,?) "
                        "ON CONFLICT(name) DO UPDATE SET records=excluded.records",
                        (name, json.dumps(records[name], ensure_ascii=False)),
                    )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def optional_module_names(self):
        """非种子模块（如迁移凭证）也允许注册，路由据此分派。"""
        with closing(self.connect()) as db:
            names = [row[0] for row in db.execute("SELECT name FROM modules")]
        return sorted(set(names))

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records = active
            if isinstance(current, tuple):
                if module not in records and self.read(db, module):
                    records[module] = self.read(db, module)
                return records.get(module, [])
            return records if module == current else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()


def ensure_arrival_baseline() -> None:
    """旧库升级：给已有车辆补上迁移所需的稳定身份，不覆盖任何时间原文。

    只在字段缺失时写入，保证旧环境接续后同一辆车的迁移凭证幂等键稳定；
    迁移本身仍需显式触发，不会在启动时偷偷改写到站时间。
    """
    from app.domain.arrival_time import date_from_text

    with store.edit("transport") as rows:
        for row in rows:
            if not row.get("车辆编号"):
                row["车辆编号"] = (
                    str(row.get("登记编号") or "").strip() or f"record-{row.get('id')}"
                )
            if not row.get("用车日期"):
                row["用车日期"] = date_from_text(str(row.get("到达时间") or "")) or ""


ensure_arrival_baseline()
