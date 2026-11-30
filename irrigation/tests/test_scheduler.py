"""调度核心与持久化引擎的单元测试（仅用标准库，python3 -I -m unittest 运行）。"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scheduler import plan_all  # noqa: E402
import engine  # noqa: E402


def make_zone(zid, target, flow, ws, we, pri, remaining=None, status="active"):
    return {
        "id": zid,
        "name": f"Z{zid}",
        "target": float(target),
        "flow": float(flow),
        "window_start": ws,
        "window_end": we,
        "priority": pri,
        "remaining": float(target if remaining is None else remaining),
        "status": status,
        "last_delivered_minute": None,
    }


class SchedulerTests(unittest.TestCase):
    def test_respects_pump_limit_and_window(self):
        # 泵 20：两个 15 L/min 分区不能同时开。
        zones = [
            make_zone(1, 30, 15, 0, 3, 1),
            make_zone(2, 30, 15, 0, 3, 2),
        ]
        res = plan_all(zones, 20)
        for minute, entries in res["plan"].items():
            total = sum(e["flow"] for e in entries)
            self.assertLessEqual(total, 20)
            for e in entries:
                z = zones[e["zone_id"] - 1]
                self.assertTrue(z["window_start"] <= minute <= z["window_end"])
        # 4 个窗口分钟、每分钟只能开一个 15：共 4 个分钟位，需要 4 个 -> 刚好。
        self.assertEqual(res["per_zone"][1]["remaining_after"], 0)
        self.assertEqual(res["per_zone"][2]["remaining_after"], 0)

    def test_priority_lexicographic_completion(self):
        # 窗口只有 3 分钟，泵只能同时开一个 10 流量阀；两个分区各需 3 分钟。
        zones = [
            make_zone(1, 30, 10, 0, 2, 2),  # 低优先级
            make_zone(2, 30, 10, 0, 2, 1),  # 高优先级
        ]
        res = plan_all(zones, 10)
        self.assertEqual(res["per_zone"][2]["remaining_after"], 0)
        self.assertEqual(res["per_zone"][1]["remaining_after"], 30)
        self.assertFalse(res["per_zone"][1]["feasible"])
        self.assertIn("水泵", res["per_zone"][1]["reason"])

    def test_min_blocks_minimizes_starts_stops(self):
        # 高优先级占用中间分钟，低优先级应取两侧最长连续段 -> 段数最少。
        zones = [
            make_zone(1, 20, 10, 2, 2, 1),  # 仅第 2 分钟
            make_zone(2, 30, 10, 0, 6, 2),  # 需要 3 分钟
        ]
        res = plan_all(zones, 10)
        minutes = res["per_zone"][2]["scheduled_minutes"]
        # 可行分钟 0,1,3,4,5,6；最长连续段 3-4-5-6，取 3 个连续分钟。
        self.assertEqual(minutes, [3, 4, 5])

    def test_last_minute_partial_amount_no_overdeliver(self):
        zones = [make_zone(1, 25, 10, 0, 5, 1)]
        res = plan_all(zones, 10)
        amounts = [e["amount"] for entries in res["plan"].values() for e in entries]
        self.assertEqual(sum(amounts), 25)
        self.assertIn(5, amounts)

    def test_non_divisible_remaining_rounds_minutes_up(self):
        # 24L / 10L/min 必须排 3 个分钟（10+10+4），不能被 round 成 2 分钟。
        zones = [make_zone(1, 24, 10, 0, 5, 1, remaining=24)]
        res = plan_all(zones, 10)
        self.assertEqual(res["per_zone"][1]["scheduled_minutes"], [0, 1, 2])
        self.assertEqual(res["per_zone"][1]["remaining_after"], 0)
        amounts = sorted(
            e["amount"] for entries in res["plan"].values() for e in entries
        )
        self.assertEqual(amounts, [4, 10, 10])

    def test_flow_exceeding_pump_is_infeasible(self):
        zones = [make_zone(1, 10, 40, 0, 5, 1)]
        res = plan_all(zones, 30)
        self.assertFalse(res["per_zone"][1]["feasible"])
        self.assertIn("超过水泵上限", res["per_zone"][1]["reason"])
        self.assertEqual(res["plan"], {})

    def test_window_too_short_reason(self):
        zones = [make_zone(1, 100, 10, 0, 2, 1)]  # 3 分钟最多 30L
        res = plan_all(zones, 100)
        self.assertFalse(res["per_zone"][1]["feasible"])
        self.assertIn("窗口不足", res["per_zone"][1]["reason"])

    def test_faulted_zone_excluded(self):
        zones = [make_zone(1, 30, 10, 0, 4, 1, status="faulted")]
        res = plan_all(zones, 100)
        self.assertEqual(res["plan"], {})
        self.assertIn("故障", res["per_zone"][1]["reason"])

    def test_frozen_minutes_are_never_scheduled(self):
        zones = [make_zone(1, 30, 10, 0, 4, 1)]
        res = plan_all(zones, 100, frozen_minutes={0, 1})
        minutes = res["per_zone"][1]["scheduled_minutes"]
        self.assertEqual(minutes, [2, 3, 4])

    def test_frozen_minutes_with_capacity_gap_not_reused(self):
        # 第 0 分钟故障只用了 5L（上限 20），剩余能力也不得在该分钟补排。
        zones = [
            make_zone(1, 10, 10, 0, 0, 1, remaining=5, status="faulted"),
            make_zone(2, 20, 10, 0, 3, 2),
        ]
        res = plan_all(
            zones, 20, pre_occupied={0: 5.0}, frozen_minutes={0}
        )
        self.assertEqual(res["per_zone"][2]["scheduled_minutes"], [1, 2])


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.conn = engine.get_db(self.tmp.name)
        engine.init_db(self.conn)
        self.zones = [
            {"name": "A", "target": 30, "flow": 15, "window_start": 0,
             "window_end": 3, "priority": 1},
            {"name": "B", "target": 30, "flow": 15, "window_start": 0,
             "window_end": 3, "priority": 2},
        ]
        engine.save_configuration(self.conn, 20, 3, self.zones)

    def tearDown(self):
        self.conn.close()
        os.unlink(self.tmp.name)

    def _planned_minutes(self, zone_id, include_settled=True):
        rows = self.conn.execute(
            "SELECT minute FROM plan_entries WHERE zone_id = ? ORDER BY minute",
            (zone_id,),
        ).fetchall()
        return [r["minute"] for r in rows]

    def test_initial_plan_and_normal_ticks(self):
        d = engine.get_dashboard(self.conn)
        self.assertTrue(d["state"]["running"])
        # 每分钟至多一个阀门（15+15 > 20）。
        for row in self.conn.execute(
            "SELECT minute, SUM(flow) AS f FROM plan_entries GROUP BY minute"
        ):
            self.assertLessEqual(row["f"], 20)

        for _ in range(4):
            r = engine.advance(self.conn)
            self.assertTrue(r["ok"], r)

        d = engine.get_dashboard(self.conn)
        # 两个分区各 30L，4 个分钟位刚好。
        totals = {z["id"]: z["actual_total"] for z in d["zones"]}
        self.assertEqual(totals, {1: 30.0, 2: 30.0})
        self.assertTrue(d["state"]["finished"])

    def test_fault_settles_actual_and_replans_remaining(self):
        # 初始：分钟 0 应为高优先级 A。
        cur = engine.get_dashboard(self.conn)["current_plan"]
        self.assertEqual([e["zone_id"] for e in cur], [1])

        # A 在分钟 0 故障，实际只灌了 6L（额定 15）。
        r = engine.advance(self.conn, faults={1: 6})
        self.assertTrue(r["ok"], r)

        log = self.conn.execute(
            "SELECT * FROM minute_logs WHERE minute = 0 AND zone_id = 1"
        ).fetchone()
        self.assertEqual(log["actual_amount"], 6)
        self.assertEqual(log["settled"], 1)
        self.assertEqual(log["faulted"], 1)

        zone = self.conn.execute("SELECT * FROM zones WHERE id = 1").fetchone()
        self.assertEqual(zone["status"], "faulted")
        self.assertEqual(zone["remaining"], 24)  # 30 - 6，未完成水量保留且不重复
        self.assertEqual(zone["last_delivered_minute"], 0)

        # 已结算的分钟 0 计划条目仍在且 settled=1，重排没有改动它。
        settled = self.conn.execute(
            "SELECT * FROM plan_entries WHERE minute = 0"
        ).fetchall()
        self.assertEqual(len(settled), 1)
        self.assertTrue(all(r["settled"] for r in settled))

        # 故障分区不再出现在未来计划中；B 独享剩余窗口。
        future_a = self.conn.execute(
            "SELECT COUNT(*) AS c FROM plan_entries WHERE zone_id = 1 AND settled = 0"
        ).fetchone()["c"]
        self.assertEqual(future_a, 0)
        future_b = self._planned_minutes(2)
        self.assertTrue(all(m >= 1 for m in future_b))

        # B 跑完后运行结束，A 的未完成原因被记录。
        for _ in range(5):
            engine.advance(self.conn)
        d = engine.get_dashboard(self.conn)
        self.assertTrue(d["state"]["finished"])
        a = next(z for z in d["zones"] if z["id"] == 1)
        self.assertFalse(a["plan_feasible"])
        self.assertIn("故障", a["plan_reason"])
        b = next(z for z in d["zones"] if z["id"] == 2)
        self.assertEqual(b["actual_total"], 30)

    def test_settled_minutes_never_recomputed(self):
        engine.advance(self.conn)  # 分钟 0 正常结算
        before = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM minute_logs ORDER BY minute, zone_id"
            )
        ]
        # 分钟 1 对 B 注入故障，触发重排。
        cur = engine.get_dashboard(self.conn)["current_plan"]
        if cur:
            engine.advance(self.conn, faults={cur[0]["zone_id"]: 0})
        after = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM minute_logs ORDER BY minute, zone_id"
            )
        ]
        self.assertEqual(before, after[: len(before)])

    def test_fault_actual_bounded_by_valve_flow(self):
        bad = engine.advance(self.conn, faults={1: 999})
        self.assertFalse(bad["ok"])
        # 校验失败不得推进时钟。
        state = self.conn.execute("SELECT * FROM state WHERE id=1").fetchone()
        self.assertEqual(state["current_minute"], 0)

    def test_mid_window_fault_reschedules_remaining_zones(self):
        # 三分区，泵 30：A/B 可并行（各 10），C 20 与任一不能并行。
        zones = [
            {"name": "A", "target": 20, "flow": 10, "window_start": 0,
             "window_end": 9, "priority": 1},
            {"name": "B", "target": 20, "flow": 10, "window_start": 0,
             "window_end": 9, "priority": 2},
            {"name": "C", "target": 20, "flow": 20, "window_start": 0,
             "window_end": 9, "priority": 3},
        ]
        engine.save_configuration(self.conn, 30, 9, zones)

        # 第 0 分钟：对当前计划中的 A 注入故障，实灌 4L。
        cur = engine.get_dashboard(self.conn)["current_plan"]
        self.assertIn(1, [e["zone_id"] for e in cur])
        self.assertTrue(engine.advance(self.conn, faults={1: 4})["ok"])

        # 故障后 A 退出排程，剩余 16L 不再重复安排。
        a = self.conn.execute("SELECT * FROM zones WHERE id = 1").fetchone()
        self.assertEqual(a["status"], "faulted")
        self.assertEqual(a["remaining"], 16)
        future_a = self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM plan_entries"
            " WHERE zone_id = 1 AND settled = 0"
        ).fetchone()["s"]
        self.assertEqual(future_a, 0)

        # 把剩余分钟跑完。
        for _ in range(12):
            d = engine.get_dashboard(self.conn)
            if d["state"]["finished"]:
                break
            self.assertTrue(engine.advance(self.conn)["ok"])

        d = engine.get_dashboard(self.conn)
        self.assertTrue(d["state"]["finished"])
        b = next(z for z in d["zones"] if z["id"] == 2)
        c = next(z for z in d["zones"] if z["id"] == 3)
        self.assertEqual(b["actual_total"], 20)
        self.assertEqual(c["actual_total"], 20)

        # 全局水量守恒：每个分区 实灌 + 剩余 = 目标。
        for z in d["zones"]:
            self.assertAlmostEqual(z["actual_total"] + z["remaining"], z["target"])
        # 每个已结算分钟的总实际流量不超过泵上限。
        for row in self.conn.execute(
            "SELECT minute, SUM(flow) AS f FROM minute_logs GROUP BY minute"
        ):
            self.assertLessEqual(row["f"], 30)

    def test_infeasible_zone_finishes_with_reason_after_window(self):
        # 泵 10，两个分区窗口同为 0..1 且各需 3 分钟：高优先级占满窗口，
        # 低优先级无法完成，时钟越过窗口后结束并给出原因。
        zones = [
            {"name": "Hi", "target": 30, "flow": 10, "window_start": 0,
             "window_end": 2, "priority": 1},
            {"name": "Lo", "target": 30, "flow": 10, "window_start": 0,
             "window_end": 2, "priority": 2},
        ]
        engine.save_configuration(self.conn, 10, 2, zones)
        for _ in range(6):
            d = engine.get_dashboard(self.conn)
            if d["state"]["finished"]:
                break
            self.assertTrue(engine.advance(self.conn)["ok"])
        d = engine.get_dashboard(self.conn)
        self.assertTrue(d["state"]["finished"])
        lo = next(z for z in d["zones"] if z["name"] == "Lo")
        self.assertEqual(lo["actual_total"], 0)
        self.assertFalse(lo["plan_feasible"])
        self.assertTrue(lo["plan_reason"])
        self.assertIn("Lo", d["state"]["note"])

    def test_persistence_restart_continues(self):
        engine.advance(self.conn)
        engine.advance(self.conn)
        self.conn.close()

        conn2 = engine.get_db(self.tmp.name)
        engine.init_db(conn2)
        d = engine.get_dashboard(conn2)
        self.assertEqual(d["state"]["current_minute"], 2)
        self.assertTrue(d["state"]["running"])
        logs = conn2.execute("SELECT COUNT(*) AS c FROM minute_logs").fetchone()["c"]
        self.assertGreaterEqual(logs, 1)
        # 重启后仍可继续推进。
        r = engine.advance(conn2)
        self.assertTrue(r["ok"])
        conn2.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
