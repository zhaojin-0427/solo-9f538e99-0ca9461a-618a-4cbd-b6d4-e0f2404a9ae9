"""检修演练核心与持久化的单元测试（仅用标准库，python3 -I -m unittest 运行）。

覆盖重点（交付自测项）：
* 双向连通供水判断、带阀管段仅在开阀时连通；
* 可拆检三条件：保供通泵、接头隔绝、单阀失效仍隔绝；
* 单阀失效场景：只有一道关闭阀时判不可拆检，并能给出最少改阀建议；
* 卡阀场景：卡住的阀在建议中不动，卡死成无解时给出原因且保留登记状态；
* 最少改阀枚举的最优性与可复现性；
* 持久化：重开连接后续跑、清空灌溉轮次联动清除演练。
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drill import (  # noqa: E402
    DrillValidationError,
    build_adjacency,
    connected,
    evaluate,
    min_valve_cost,
    recommend,
    validate_drill_setup,
)
import engine  # noqa: E402


def seg(sid, a, b, valve=False):
    return {"id": sid, "node_a": a, "node_b": b, "has_valve": 1 if valve else 0}


def binding(zid, name, node, must=1):
    return {"zone_id": zid, "zone_name": name, "node": node, "must_supply": must}


# 标准演练管网（无向，文字示意）：
#   P --(v1)-- A --(v2)-- J --(管段4,无阀)-- C
#   |
#  (v3)
#   |
#   B（苗床分区取水点，独立挂在泵下，与接头侧不相连）
#
# 接头 J 的每条来路都必须经过 v1 与 v2 两道串联阀；苗床分区绑在 B，
# 经 v3 直连水泵，因此关 v1/v2 隔离接头时保供不断。
STANDARD_SEGMENTS = [
    seg(1, "P", "A", True),
    seg(2, "A", "J", True),
    seg(3, "P", "B", True),
    seg(4, "J", "C", False),
]
STANDARD_BINDINGS = [binding(1, "苗床1", "B")]
ALL_OPEN = {1: 1, 2: 1, 3: 1}
NONE_STUCK = {1: 0, 2: 0, 3: 0}


class ConnectivityTests(unittest.TestCase):
    def test_valved_edge_only_open_when_valve_open(self):
        segments = [seg(1, "P", "A", True), seg(2, "A", "J", True)]
        adj = build_adjacency(segments, {1: 1, 2: 1})
        self.assertTrue(connected(adj, "P", "J"))
        adj = build_adjacency(segments, {1: 1, 2: 0})
        self.assertFalse(connected(adj, "P", "J"))
        # 关闭阀仍计入“最短关闭阀路径”的代价。
        self.assertEqual(min_valve_cost(adj, "P", "J"), 1)

    def test_bidirectional_undirected(self):
        segments = [seg(1, "P", "A", True)]
        adj = build_adjacency(segments, {1: 1})
        self.assertEqual(connected(adj, "P", "A"), connected(adj, "A", "P"))
        adj = build_adjacency(segments, {1: 0})
        self.assertFalse(connected(adj, "A", "P"))

    def test_disconnected_components_inf(self):
        segments = [seg(1, "P", "A"), seg(2, "X", "Y")]
        adj = build_adjacency(segments)
        self.assertEqual(min_valve_cost(adj, "P", "X"), 10 ** 6)


class EvaluationTests(unittest.TestCase):
    def test_feasible_requires_two_closed_valves_on_every_path(self):
        # 只关 v2：接头被单阀隔绝，但 v2 一旦误开（单阀失效）即通泵。
        states = {1: 1, 2: 0, 3: 1}
        r = evaluate(STANDARD_SEGMENTS, states, "P", "J", STANDARD_BINDINGS)
        self.assertTrue(r["supply_ok"])          # B 经 v3 仍通泵
        self.assertTrue(r["isolation_ok"])
        self.assertEqual(r["min_closed_valve_path"], 1)
        self.assertFalse(r["single_failure_ok"])
        self.assertEqual(r["critical_valves"], [2])
        self.assertFalse(r["feasible"])

        # v1、v2 同时关闭：J 的每条来路都隔着两道关闭阀；
        # B 经 v3 保供 -> 全部合格。
        states = {1: 0, 2: 0, 3: 1}
        r = evaluate(STANDARD_SEGMENTS, states, "P", "J", STANDARD_BINDINGS)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["min_closed_valve_path"], 2)
        self.assertEqual(r["critical_valves"], [])
        self.assertIn("B", r["reachable_nodes"])
        self.assertNotIn("J", r["reachable_nodes"])

    def test_single_failure_literal_recheck_opening_each_closed_valve(self):
        # v1/v2 关闭、v3 打开：逐只“误开”复核——开 v1 或 v2 都会让 J
        # 通泵（各剩一道关闭阀）；v3 打开与否不影响接头侧。
        states = {1: 0, 2: 0, 3: 1}
        r = evaluate(STANDARD_SEGMENTS, states, "P", "J", STANDARD_BINDINGS)
        self.assertTrue(r["feasible"])
        for sid in (1, 2):
            trial = dict(states)
            trial[sid] = 1
            trial_eval = evaluate(
                STANDARD_SEGMENTS, trial, "P", "J", STANDARD_BINDINGS
            )
            # 单阀失效后仍有一道关闭阀挡着：接头依旧隔绝，但安全条件已不满足。
            self.assertFalse(trial_eval["feasible"])
            self.assertTrue(trial_eval["isolation_ok"])
            self.assertFalse(trial_eval["single_failure_ok"])
            self.assertEqual(trial_eval["min_closed_valve_path"], 1)
        trial = dict(states)
        trial[3] = 1
        self.assertTrue(
            evaluate(
                STANDARD_SEGMENTS, trial, "P", "J", STANDARD_BINDINGS
            )["isolation_ok"]
        )

    def test_supply_failure_when_protected_zone_cut_off(self):
        # v3 关闭：B 与泵断连，保供失败。
        states = {1: 0, 2: 0, 3: 0}
        r = evaluate(STANDARD_SEGMENTS, states, "P", "J", STANDARD_BINDINGS)
        self.assertFalse(r["supply_ok"])
        self.assertEqual(r["unreachable_zones"][0]["zone_name"], "苗床1")
        self.assertFalse(r["feasible"])

    def test_joint_reachable_is_immediately_infeasible(self):
        r = evaluate(STANDARD_SEGMENTS, ALL_OPEN, "P", "J", STANDARD_BINDINGS)
        self.assertTrue(r["joint_reachable"])
        self.assertFalse(r["isolation_ok"])
        self.assertFalse(r["single_failure_ok"])
        self.assertFalse(r["feasible"])

    def test_no_valve_path_to_joint_cannot_isolate(self):
        # 泵与接头之间只有无阀管段：永远通泵。
        segments = [seg(1, "P", "J", False), seg(2, "P", "B", True)]
        r = evaluate(segments, {2: 1}, "P", "J", [binding(1, "Z", "B")])
        self.assertTrue(r["joint_reachable"])
        self.assertFalse(r["feasible"])


class RecommendTests(unittest.TestCase):
    def test_min_changes_closes_two_series_valves(self):
        # 现场全部打开：只关一只阀不可能形成双阀隔绝，最少需关 v1、v2 两只，
        # 保供阀 v3 保持打开。
        rec = recommend(
            STANDARD_SEGMENTS, ALL_OPEN, NONE_STUCK,
            "P", "J", STANDARD_BINDINGS,
        )
        self.assertTrue(rec["solvable"])
        self.assertEqual(rec["changes"], 2)
        self.assertEqual(sorted(rec["changed_segments"]), [1, 2])
        suggested = rec["suggested_states"]
        self.assertEqual(suggested[1], 0)
        self.assertEqual(suggested[2], 0)
        self.assertEqual(suggested[3], 1)
        # 建议阀位复核必须合格。
        self.assertTrue(
            evaluate(
                STANDARD_SEGMENTS, suggested, "P", "J", STANDARD_BINDINGS
            )["feasible"]
        )

    def test_one_change_is_never_enough_for_single_failure_safety(self):
        # 暴力确认：相对全现场只动 1 只阀的所有阀位都不合格。
        for close_sid in (1, 2, 3):
            states = dict(ALL_OPEN)
            states[close_sid] = 0
            self.assertFalse(
                evaluate(
                    STANDARD_SEGMENTS, states, "P", "J", STANDARD_BINDINGS
                )["feasible"]
            )

    def test_zero_changes_when_already_feasible(self):
        states = {1: 0, 2: 0, 3: 1}
        rec = recommend(
            STANDARD_SEGMENTS, states, NONE_STUCK,
            "P", "J", STANDARD_BINDINGS,
        )
        self.assertTrue(rec["solvable"])
        self.assertEqual(rec["changes"], 0)
        self.assertEqual(rec["changed_segments"], [])

    def test_stuck_valves_are_never_moved(self):
        # v3 卡在关闭位不影响接头侧；建议关 v1+v2 即合格（B 虽断供？
        # 不——v3 卡住关闭会让 B 断供）。改用：v3 卡在打开位，
        # 建议仍应只关 v1/v2，且 v3 不在改动清单里。
        stuck = {1: 0, 2: 0, 3: 1}
        rec = recommend(
            STANDARD_SEGMENTS, ALL_OPEN, stuck,
            "P", "J", STANDARD_BINDINGS,
        )
        self.assertTrue(rec["solvable"])
        self.assertEqual(rec["suggested_states"][3], 1)  # 卡阀保持打开
        self.assertNotIn(3, rec["changed_segments"])
        self.assertTrue(
            evaluate(
                STANDARD_SEGMENTS, rec["suggested_states"], "P", "J",
                STANDARD_BINDINGS,
            )["feasible"]
        )

    def test_stuck_open_valve_on_only_entry_blocks_single_failure_safety(self):
        # v2 卡在打开：v1 关闭虽能隔绝 J，但泵→J 只剩一道可依赖的关闭阀，
        # 单阀失效安全条件无法满足（v2 打不开、没有第二条带阀支路）。
        segments = [seg(1, "P", "A", True), seg(2, "A", "J", True),
                    seg(3, "P", "B", True)]
        stuck = {1: 0, 2: 1, 3: 0}
        rec = recommend(
            segments, ALL_OPEN, stuck, "P", "J", [binding(1, "Z", "B")]
        )
        self.assertFalse(rec["solvable"])
        self.assertTrue(rec["reasons"])
        self.assertTrue(
            any("单阀失效" in r or "第二道" in r for r in rec["reasons"])
        )

    def test_valveless_direct_path_cannot_isolate_with_reason(self):
        # 泵与接头之间是无阀直管：任何阀位都隔绝不了。
        segments = [seg(1, "P", "J", False), seg(2, "P", "B", True)]
        rec = recommend(
            segments, {2: 1}, {2: 0}, "P", "J", [binding(1, "Z", "B")]
        )
        self.assertFalse(rec["solvable"])
        self.assertTrue(
            any("隔绝" in r or "通路" in r for r in rec["reasons"])
        )

    def test_stuck_all_valves_single_closed_no_solution_with_reason(self):
        # 唯一能隔绝 J 的 v1 卡在关闭位，单阀失效条件永远满足不了，
        # 且没有可动阀可以补救。
        segments = [seg(1, "P", "J", True), seg(2, "P", "B", True)]
        states = {1: 0, 2: 1}
        stuck = {1: 1, 2: 1}
        rec = recommend(
            segments, states, stuck, "P", "J", [binding(1, "Z", "B")]
        )
        self.assertFalse(rec["solvable"])
        self.assertTrue(
            any("单阀失效" in r or "第二道" in r or "卡住" in r
                for r in rec["reasons"])
        )

    def test_topology_makes_protected_zone_unreachable(self):
        # 须保供节点 B 与整个管网不连通。
        segments = [seg(1, "P", "A", True), seg(2, "A", "J", True),
                    seg(3, "X", "B", True)]
        rec = recommend(
            segments, {1: 1, 2: 1, 3: 1}, {1: 0, 2: 0, 3: 0},
            "P", "J", [binding(1, "Z", "B")],
        )
        self.assertFalse(rec["solvable"])
        self.assertTrue(any("连通路径" in r for r in rec["reasons"]))

    def test_recommendation_is_deterministic(self):
        kwargs = dict(
            segments=STANDARD_SEGMENTS, valve_states=ALL_OPEN,
            stuck_flags=NONE_STUCK,
            pump_node="P", joint_node="J", zone_bindings=STANDARD_BINDINGS,
        )
        r1 = recommend(**kwargs)
        r2 = recommend(**kwargs)
        self.assertEqual(r1["suggested_states"], r2["suggested_states"])
        self.assertEqual(r1["changes"], r2["changes"])


class ValidationTests(unittest.TestCase):
    def test_limits_and_required_fields(self):
        bindings = [binding(1, "Z", "B")]
        with self.assertRaises(DrillValidationError):
            validate_drill_setup("", "J", STANDARD_SEGMENTS, bindings)
        with self.assertRaises(DrillValidationError):
            validate_drill_setup("P", "P", STANDARD_SEGMENTS, bindings)
        too_many = [seg(i, f"N{i}", f"N{i+1}") for i in range(1, 26)]
        with self.assertRaises(DrillValidationError):
            validate_drill_setup("N1", "N25", too_many, [])
        too_many_valves = [seg(i, f"N{i}", f"N{i+1}", True) for i in range(1, 14)]
        with self.assertRaises(DrillValidationError):
            validate_drill_setup("N1", "N14", too_many_valves, [])
        with self.assertRaises(DrillValidationError):
            validate_drill_setup("P", "J", [], [])

    def test_unknown_nodes_rejected(self):
        with self.assertRaises(DrillValidationError):
            validate_drill_setup(
                "P", "ZZ", STANDARD_SEGMENTS, STANDARD_BINDINGS
            )
        with self.assertRaises(DrillValidationError):
            validate_drill_setup(
                "P", "J", STANDARD_SEGMENTS, [binding(1, "Z", "QQ")]
            )

    def test_self_loop_rejected(self):
        with self.assertRaises(DrillValidationError):
            validate_drill_setup(
                "P", "J", [seg(1, "P", "P"), seg(2, "A", "J")], []
            )


class DrillPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.conn = engine.get_db(self.tmp.name)
        engine.init_db(self.conn)
        zones = [
            {"name": "苗床1", "target": 20, "flow": 10, "window_start": 0,
             "window_end": 9, "priority": 1},
            {"name": "苗床2", "target": 20, "flow": 10, "window_start": 0,
             "window_end": 9, "priority": 2},
        ]
        engine.save_configuration(self.conn, 30, 9, zones)

    def tearDown(self):
        self.conn.close()
        os.unlink(self.tmp.name)

    def _save_standard(self):
        engine.save_drill_setup(
            self.conn, "P", "J", STANDARD_SEGMENTS,
            [
                {"zone_id": 1, "node": "B", "must_supply": 1},
                {"zone_id": 2, "node": "", "must_supply": 0},
            ],
        )

    def test_dashboard_includes_drill_and_recheck_after_registration(self):
        self._save_standard()
        d = engine.get_dashboard(self.conn)
        self.assertIsNotNone(d["drill"])
        # 新阀默认全开：接头通泵，不可拆检。
        self.assertFalse(d["drill"]["evaluation"]["feasible"])

        # 登记 v1/v2 关闭、v3 打开 -> 合格。
        engine.register_valves(
            self.conn,
            [
                {"segment_id": 1, "is_open": 0, "stuck": 0},
                {"segment_id": 2, "is_open": 0, "stuck": 0},
                {"segment_id": 3, "is_open": 1, "stuck": 0},
            ],
        )
        d = engine.get_dashboard(self.conn)
        self.assertTrue(d["drill"]["evaluation"]["feasible"])

        # 单阀失效复核：把 v1 重新打开（模拟误开），只剩 v2 一道关闭阀，
        # 应判不合格且 v2 成为关键阀。
        engine.register_valves(
            self.conn, [{"segment_id": 1, "is_open": 1, "stuck": 0}]
        )
        d = engine.get_dashboard(self.conn)
        ev = d["drill"]["evaluation"]
        self.assertFalse(ev["feasible"])
        self.assertFalse(ev["single_failure_ok"])
        self.assertEqual(ev["critical_valves"], [2])

    def test_stuck_valve_cannot_change_position_but_can_unstick(self):
        self._save_standard()
        # v1 卡在关闭位。
        engine.register_valves(
            self.conn, [{"segment_id": 1, "is_open": 0, "stuck": 1}]
        )
        # 卡住状态下扳动 -> 报错且状态保留。
        with self.assertRaises(DrillValidationError):
            engine.register_valves(
                self.conn, [{"segment_id": 1, "is_open": 1, "stuck": 1}]
            )
        row = self.conn.execute(
            "SELECT * FROM drill_valve_states WHERE segment_id = 1"
        ).fetchone()
        self.assertEqual(row["is_open"], 0)
        self.assertEqual(row["stuck"], 1)
        # 仅重复登记卡死位置 -> 允许（幂等）。
        engine.register_valves(
            self.conn, [{"segment_id": 1, "is_open": 0, "stuck": 1}]
        )
        # 同一次提交解除卡住并改阀位 -> 允许（现场先解卡再操作）。
        engine.register_valves(
            self.conn, [{"segment_id": 1, "is_open": 1, "stuck": 0}]
        )
        row = self.conn.execute(
            "SELECT * FROM drill_valve_states WHERE segment_id = 1"
        ).fetchone()
        self.assertEqual(row["is_open"], 1)
        self.assertEqual(row["stuck"], 0)

    def test_apply_advice_changes_only_movable_valves(self):
        self._save_standard()
        # v2 卡在关闭；当前 v1 开 -> 单阀隔绝不合格，建议需再关 v1。
        engine.register_valves(
            self.conn, [
                {"segment_id": 1, "is_open": 1, "stuck": 0},
                {"segment_id": 2, "is_open": 0, "stuck": 1},
                {"segment_id": 3, "is_open": 1, "stuck": 0},
            ]
        )
        summary = engine.apply_drill_advice(self.conn)
        self.assertNotIn(2, summary["applied"])  # 卡阀不动
        self.assertIn(1, summary["applied"])
        d = engine.get_dashboard(self.conn)
        self.assertTrue(d["drill"]["evaluation"]["feasible"])

    def test_no_solution_keeps_registered_state(self):
        # 无阀通路 P-J：任何阀位都无法隔绝。
        engine.save_drill_setup(
            self.conn, "P", "J",
            [seg(1, "P", "J", False), seg(2, "P", "B", True)],
            [{"zone_id": 1, "node": "B", "must_supply": 1},
             {"zone_id": 2, "node": "", "must_supply": 0}],
        )
        before = [
            dict(r) for r in self.conn.execute(
                "SELECT * FROM drill_valve_states ORDER BY segment_id"
            )
        ]
        d = engine.get_dashboard(self.conn)
        self.assertFalse(d["drill"]["advice"]["solvable"])
        self.assertTrue(d["drill"]["advice"]["reasons"])
        after = [
            dict(r) for r in self.conn.execute(
                "SELECT * FROM drill_valve_states ORDER BY segment_id"
            )
        ]
        self.assertEqual(before, after)  # 已登记状态原样保留

    def test_persistence_restart_keeps_drill(self):
        self._save_standard()
        engine.register_valves(
            self.conn, [
                {"segment_id": 1, "is_open": 0, "stuck": 1},
                {"segment_id": 2, "is_open": 0, "stuck": 0},
            ]
        )
        self.conn.close()
        conn2 = engine.get_db(self.tmp.name)
        engine.init_db(conn2)
        d = engine.get_dashboard(conn2)
        self.assertIsNotNone(d["drill"])
        seg1 = next(s for s in d["drill"]["segments"] if s["id"] == 1)
        self.assertEqual((seg1["is_open"], seg1["stuck"]), (0, 1))
        conn2.close()

    def test_reset_and_reconfigure_clear_drill(self):
        self._save_standard()
        engine.reset(self.conn)
        d = engine.get_dashboard(self.conn)
        self.assertIsNone(d["drill"])
        # 重新录入配置后演练仍为空，需要重新建演练。
        zones = [{"name": "苗床1", "target": 20, "flow": 10,
                  "window_start": 0, "window_end": 9, "priority": 1}]
        engine.save_configuration(self.conn, 30, 9, zones)
        d = engine.get_dashboard(self.conn)
        self.assertIsNone(d["drill"])

    def test_resave_preserves_valve_registration_by_slot(self):
        self._save_standard()
        engine.register_valves(
            self.conn, [{"segment_id": 2, "is_open": 0, "stuck": 1}]
        )
        # 重新保存（管网不变），v2 的登记应沿用。
        self._save_standard()
        d = engine.get_dashboard(self.conn)
        seg2 = next(s for s in d["drill"]["segments"] if s["id"] == 2)
        self.assertEqual((seg2["is_open"], seg2["stuck"]), (0, 1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
