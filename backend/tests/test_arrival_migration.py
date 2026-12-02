"""端到端回归：旧库迁移、时区、凭证幂等、排期启动条件。

用标准库 unittest 直接驱动领域服务，测试库放在临时目录，不碰运行库。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TEMP_ROOT = tempfile.mkdtemp(prefix="workbench-tests-")
os.environ["WORKBENCH_DB"] = str(Path(TEMP_ROOT) / "workbench.sqlite3")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import service_for  # noqa: E402
from app.store import store  # noqa: E402


def tearDownModule() -> None:
    shutil.rmtree(TEMP_ROOT, ignore_errors=True)


class ArrivalMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        # 每条用例回到「部署前旧库」的初始快照：迁移尚未执行。
        with store.edit_many(["transport", "rehearsal_schedule", "arrival_voucher"]) as records:
            records["transport"][:] = [
                {
                    "id": 1, "status": "已确认", "pending": False, "abnormal": False,
                    "车辆型号": "黑色奔驰", "司机安排": "王师傅", "接送路线": "A→B",
                    "车辆编号": "CAR-A01", "用车日期": "2026-09-01", "到达时间": "09:20",
                },
                {
                    "id": 2, "status": "待确认", "pending": True, "abnormal": True,
                    "车辆型号": "白色宝马", "司机安排": "李师傅", "接送路线": "酒店→会场",
                    "车辆编号": "CAR-B02", "用车日期": "2026-09-01",
                    "到达时间": "北京时间 09:20",
                },
                {
                    "id": 3, "status": "已确认", "pending": False, "abnormal": False,
                    "车辆型号": "红色奥迪", "司机安排": "赵师傅", "接送路线": "C→D",
                    "车辆编号": "CAR-C03", "用车日期": "2026-09-01",
                    "到场时刻": "2026-09-01T09:20:00+08:00", "到场核实": "已确证",
                    "到达时间": "2026-09-01T09:20:00+08:00",
                    "到场时刻凭证号": "ARR-000001",
                },
            ]
            records["arrival_voucher"][:] = [
                {
                    "id": 1, "序号": 1, "凭证号": "ARR-000001",
                    "幂等键": "CAR-C03|2026-09-01", "车辆编号": "CAR-C03",
                    "业务日期": "2026-09-01",
                    "原始文字": "2026-09-01T09:20:00+08:00",
                    "到场时刻": "2026-09-01T09:20:00+08:00", "已确证": True,
                    "来源": "新车登记", "来源单据": "transport#3",
                    "被替代为": None, "前序凭证": [],
                },
            ]
            records["rehearsal_schedule"][:] = [
                {
                    "id": 1, "status": "草稿", "pending": True, "abnormal": False,
                    "任务名称": "迎宾签到（CAR-A01）", "开始时间": "2026-09-01 09:00",
                    "截止时间": "2026-09-01 10:00", "前置依赖": "CAR-A01",
                    "关联车辆编号": "CAR-A01", "用车日期": "2026-09-01",
                },
                {
                    "id": 2, "status": "待确认", "pending": True, "abnormal": True,
                    "任务名称": "迎宾签到（CAR-B02）", "开始时间": "2026-09-01 09:00",
                    "截止时间": "2026-09-01 10:00", "前置依赖": "CAR-B02",
                    "关联车辆编号": "CAR-B02", "用车日期": "2026-09-01",
                },
            ]

    def services(self):
        return service_for("transport"), service_for("rehearsal_schedule")

    def voucher_rows(self):
        return service_for("arrival_voucher").list_entries(size=100)[0]

    def test_migration_keeps_raw_text_and_confirms_only_explicit_source(self):
        transport, _ = self.services()
        result = transport.migrate_arrivals()
        self.assertEqual(result["migrated"], 2)
        self.assertEqual(result["confirmed"], 1)
        self.assertEqual(result["pending"], 1)

        a = transport.get_entry(1)
        self.assertEqual(a["到达时间"], "09:20")
        self.assertIsNone(a["到场时刻"])
        self.assertEqual(a["到场核实"], "未确证")

        b = transport.get_entry(2)
        self.assertEqual(b["到达时间"], "北京时间 09:20")
        self.assertEqual(b["到场时刻"], "2026-09-01T09:20:00+08:00")
        self.assertEqual(b["时区"], "北京时间")
        # 明确的北京时间不能被浏览器/服务器时区挪成 01:20Z 之类的值。
        self.assertNotIn("01:20", b["到场时刻"])

    def test_rerun_migration_does_not_create_second_usable_voucher(self):
        transport, _ = self.services()
        transport.migrate_arrivals()
        vouchers_after_first = len(self.voucher_rows())
        voucher_b = next(
            v for v in self.voucher_rows() if v["车辆编号"] == "CAR-B02"
        )

        result = transport.migrate_arrivals()
        self.assertEqual(result["migrated"], 0)
        self.assertEqual(len(self.voucher_rows()), vouchers_after_first)
        again = next(
            v for v in self.voucher_rows() if v["车辆编号"] == "CAR-B02"
        )
        self.assertEqual(again["凭证号"], voucher_b["凭证号"])
        self.assertEqual(again["到场时刻"], "2026-09-01T09:20:00+08:00")

    def test_start_blocked_until_voucher_confirmed_then_location_supplement_flow(self):
        transport, schedule = self.services()
        transport.migrate_arrivals()

        blocked_entry, blocked = schedule.run_action(1, "启动迎宾")
        self.assertIsNone(blocked_entry)
        self.assertIn("未确证", blocked)

        ready_entry, _ = schedule.run_action(2, "启动迎宾")
        self.assertIsNotNone(ready_entry)
        self.assertEqual(ready_entry["status"], "迎宾中")
        self.assertEqual(ready_entry["前置到场凭证"], "ARR-000003")
        self.assertEqual(ready_entry["到场原始文字"], "北京时间 09:20")

        # 恢复旧迎宾申请时，操作员先补报地点：仍不能启动，也不能替他确认时区。
        entry, message = transport.run_action(1, "补报地点", {"补报地点": "新娘家门口"})
        self.assertIsNotNone(entry)
        self.assertIn("未确证", message)
        self.assertEqual(entry["补报地点"], "新娘家门口")
        self.assertIsNone(entry["到场时刻"])
        self.assertIn("未确证", schedule.run_action(1, "启动迎宾")[1])

        # 司机补报地点并确认来源时区后，同一份未确证凭证被升级，而不是新开一份。
        count_before = len(self.voucher_rows())
        entry, message = transport.run_action(
            1, "补报到场",
            {"补报地点": "新娘家门口", "来源时区": "北京时间", "到达时间": "09:20"},
        )
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["到场时刻"], "2026-09-01T09:20:00+08:00")
        self.assertEqual(entry["到场核实"], "已确证")
        self.assertEqual(len(self.voucher_rows()), count_before)

        upgraded = next(v for v in self.voucher_rows() if v["车辆编号"] == "CAR-A01")
        self.assertEqual(upgraded["凭证号"], "ARR-000002")
        self.assertEqual(upgraded["原始文字"], "09:20")
        self.assertEqual(upgraded["来源"], "司机补报")
        self.assertEqual(upgraded["补报地点"], "新娘家门口")

        started, _ = schedule.run_action(1, "启动迎宾")
        self.assertIsNotNone(started)
        self.assertEqual(started["status"], "迎宾中")
        self.assertEqual(started["前置到场凭证"], "ARR-000002")
        self.assertEqual(started["到场原始文字"], "09:20")
        self.assertEqual(started["到场凭证来源"], "司机补报")

    def test_supplement_without_timezone_cannot_confirm(self):
        transport, schedule = self.services()
        transport.migrate_arrivals()
        entry, message = transport.run_action(1, "补报到场", {"补报地点": "新娘家"})
        self.assertIsNone(entry)
        self.assertIn("来源时区", message)
        self.assertIn("未确证", schedule.run_action(1, "启动迎宾")[1])

    def test_already_started_keeps_original_evidence_after_more_vouchers(self):
        transport, schedule = self.services()
        transport.migrate_arrivals()
        schedule.run_action(2, "启动迎宾")
        started = schedule.get_entry(2)
        evidence = (started["前置到场凭证"], started["到场原始文字"])

        transport.run_action(
            1, "补报到场", {"来源时区": "北京时间", "到达时间": "09:20"}
        )
        transport.migrate_arrivals()
        after = schedule.get_entry(2)
        self.assertEqual(after["status"], "迎宾中")
        self.assertEqual((after["前置到场凭证"], after["到场原始文字"]), evidence)

    def test_new_car_with_explicit_offset_is_not_shifted(self):
        transport, _ = self.services()
        created, missing = transport.create_entry(
            {
                "车辆型号": "银色商务", "司机安排": "周师傅", "接送路线": "E→F",
                "车辆编号": "CAR-E05", "用车日期": "2026-09-01",
                "到场时刻": "2026-09-01T09:20:00+08:00",
            }
        )
        self.assertIsNotNone(created, missing)
        self.assertEqual(created["到场时刻"], "2026-09-01T09:20:00+08:00")
        self.assertEqual(created["到场核实"], "已确证")
        voucher = next(v for v in self.voucher_rows() if v["车辆编号"] == "CAR-E05")
        self.assertEqual(voucher["到场时刻"], "2026-09-01T09:20:00+08:00")
        self.assertTrue(voucher["已确证"])

    def test_new_car_bare_clock_without_timezone_is_not_guessed(self):
        transport, _ = self.services()
        created, missing = transport.create_entry(
            {
                "车辆型号": "银色商务", "司机安排": "周师傅", "接送路线": "E→F",
                "车辆编号": "CAR-E06", "用车日期": "2026-09-01",
                "到达时间": "09:20",
            }
        )
        self.assertIsNotNone(created, missing)
        self.assertIsNone(created.get("到场时刻"))
        self.assertEqual(created["到场核实"], "未确证")

    def test_new_car_naive_datetime_rejected(self):
        transport, _ = self.services()
        created, missing = transport.create_entry(
            {
                "车辆型号": "银色商务", "司机安排": "周师傅", "接送路线": "E→F",
                "车辆编号": "CAR-E07", "到场时刻": "2026-09-01T09:20:00",
            }
        )
        self.assertIsNone(created)
        self.assertTrue(missing)

    def test_legacy_row_without_date_uses_unique_schedule_day(self):
        """旧库没有用车日期时，可凭排期里唯一确定的日期补齐到站日期。"""
        transport, schedule = self.services()
        with store.edit_many(["transport", "rehearsal_schedule"]) as records:
            records["transport"][1].pop("用车日期")
            records["transport"][1]["用车日期"] = ""
            records["rehearsal_schedule"][1]["用车日期"] = ""
            records["rehearsal_schedule"][1]["开始时间"] = "2026-09-01 09:00"

        transport.migrate_arrivals()
        migrated = transport.get_entry(2)
        self.assertEqual(migrated["用车日期"], "2026-09-01")
        self.assertEqual(migrated["到场时刻"], "2026-09-01T09:20:00+08:00")

        # 日期补出来后再次迁移，仍复用原来那份凭证，不按新键复制。
        before = [v["凭证号"] for v in self.voucher_rows() if v["车辆编号"] == "CAR-B02"]
        transport.migrate_arrivals()
        after = [v["凭证号"] for v in self.voucher_rows() if v["车辆编号"] == "CAR-B02"]
        self.assertEqual(before, after)
        self.assertEqual(len(after), 1)
        started, _ = schedule.run_action(2, "启动迎宾")
        self.assertIsNotNone(started)

    def test_restore_confirmation_can_proceed_then_start_waits_for_voucher(self):
        """恢复旧迎宾确认可以先恢复排期，但启动迎宾仍须确证凭证。"""
        transport, schedule = self.services()
        transport.migrate_arrivals()

        restored, _ = schedule.run_action(1, "恢复迎宾确认")
        self.assertIsNotNone(restored)
        self.assertEqual(restored["status"], "待确认")
        self.assertIsNone(restored.get("启动时间"))
        self.assertEqual(restored["到场核对"], "未确证")
        self.assertIn("未确证", schedule.run_action(1, "启动迎宾")[1])

        transport.run_action(
            1, "补报到场", {"来源时区": "北京时间", "到达时间": "09:20"}
        )
        started, _ = schedule.run_action(1, "启动迎宾")
        self.assertIsNotNone(started)
        self.assertEqual(started["到场原始文字"], "09:20")

    def test_schedule_sync_links_explicit_time_voucher_without_start(self):
        transport, schedule = self.services()
        with store.edit_many(["rehearsal_schedule"]) as records:
            records["rehearsal_schedule"].append(
                {
                    "id": 3, "status": "草稿", "pending": True, "abnormal": False,
                    "任务名称": "迎宾签到（CAR-B02-备份）",
                    "开始时间": "2026-09-01 09:00", "截止时间": "2026-09-01 10:00",
                    "关联车辆编号": "CAR-B02", "用车日期": "2026-09-01",
                }
            )
        transport.migrate_arrivals()
        result = transport.migrate_schedule_links()
        self.assertGreaterEqual(result["synced"], 1)
        synced = schedule.get_entry(3)
        self.assertEqual(synced["前置到场凭证"], "ARR-000003")
        self.assertEqual(synced["到场原始文字"], "北京时间 09:20")
        self.assertEqual(synced["到场核对"], "可启动")
        self.assertIsNone(synced.get("启动时间"))
        # 再同步一次不改变结果。
        transport.migrate_schedule_links()
        self.assertEqual(schedule.get_entry(3)["前置到场凭证"], "ARR-000003")

    def test_ambiguous_schedule_dates_do_not_guess(self):
        """同一辆车出现两个排期日期时不能挑一个来猜。"""
        transport, _ = self.services()
        with store.edit_many(["transport", "rehearsal_schedule"]) as records:
            records["transport"][0]["用车日期"] = ""
            records["rehearsal_schedule"].append(
                {
                    "id": 99, "status": "草稿", "task": "迎宾签到（CAR-A01）",
                    "任务名称": "迎宾签到（CAR-A01）", "开始时间": "2026-09-02 09:00",
                    "截止时间": "2026-09-02 10:00", "前置依赖": "CAR-A01",
                    "关联车辆编号": "CAR-A01", "用车日期": "",
                }
            )
        transport.migrate_arrivals()
        entry = transport.get_entry(1)
        self.assertIsNone(entry["到场时刻"])
        self.assertEqual(entry["到场核实"], "未确证")


if __name__ == "__main__":
    unittest.main()
