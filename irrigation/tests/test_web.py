"""Flask 网页层冒烟测试：走完整表单流程（需安装 Flask）。

运行：
    PYTHONPATH=/tmp/pylibs/lib/python3.11/site-packages \
    python3 -m unittest tests.test_web -v
"""

import os
import tempfile
import unittest

_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ["IRRIGATION_DB"] = _tmp_db.name

try:
    import app as webapp  # noqa: E402
    import engine  # noqa: E402
    FLASK_AVAILABLE = True
except ModuleNotFoundError as exc:  # 未安装 Flask（如纯标准库 CI）
    FLASK_AVAILABLE = False
    _IMPORT_ERROR = exc


def fresh_conn():
    """测试侧独立连接（与请求侧的线程连接隔离，共享同一 SQLite 文件）。"""
    conn = engine.get_db(_tmp_db.name)
    engine.init_db(conn)
    return conn


@unittest.skipUnless(FLASK_AVAILABLE, "未安装 Flask，跳过网页层测试")
class WebFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        conn = fresh_conn()
        engine.reset(conn)
        conn.close()
        cls.client = webapp.app.test_client()

    def test_01_full_flow_with_fault(self):
        # 1) 录入配置：3 个分区，泵上限 25。
        resp = self.client.post(
            "/configure",
            data={
                "pump_limit": "25",
                "name": ["A区", "B区", "C区", "", "", ""],
                "target": ["20", "30", "40", "", "", ""],
                "flow": ["10", "15", "20", "", "", ""],
                "window_start": ["0", "0", "2", "", "", ""],
                "window_end": ["9", "9", "9", "", "", ""],
                "priority": ["1", "2", "3", "", "", ""],
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("初始计划已生成", resp.get_data(as_text=True))

        # 2) 首页展示计划与状态。
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("A区", html)
        self.assertIn("当前分钟", html)

        # 3) 正常推进 1 分钟。
        resp = self.client.post("/tick", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("已按计划结算", resp.get_data(as_text=True))

        # 4) 找到当前分钟计划中的某个分区，注入故障（实灌 3L）。
        conn = fresh_conn()
        d = engine.get_dashboard(conn)
        self.assertTrue(d["current_plan"])
        zid = d["current_plan"][0]["zone_id"]
        conn.close()
        resp = self.client.post(
            "/fault",
            data={"zone_id": str(zid), "actual_amount": "3"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("故障已按实灌", resp.get_data(as_text=True))

        # 5) 故障分区状态与事件记录可见。
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("阀门故障", html)
        self.assertIn("故障", html)

        # 6) 推进到窗口结束。
        for _ in range(15):
            conn = fresh_conn()
            d = engine.get_dashboard(conn)
            conn.close()
            if d["state"]["finished"]:
                break
            self.client.post("/tick")
        conn = fresh_conn()
        d = engine.get_dashboard(conn)
        self.assertTrue(d["state"]["finished"])

        # 7) 水量守恒。
        for z in d["zones"]:
            self.assertAlmostEqual(z["actual_total"] + z["remaining"], z["target"])
        conn.close()

    def test_02_validation_errors(self):
        conn = fresh_conn()
        engine.reset(conn)
        conn.close()
        # 超过 6 个分区（构造 7 行有值）。
        resp = self.client.post(
            "/configure",
            data={
                "pump_limit": "20",
                "name": [f"Z{i}" for i in range(7)],
                "target": ["10"] * 7,
                "flow": ["5"] * 7,
                "window_start": ["0"] * 7,
                "window_end": ["5"] * 7,
                "priority": ["1"] * 7,
            },
            follow_redirects=True,
        )
        self.assertIn("最多支持 6 个分区", resp.get_data(as_text=True))

        # 空表单。
        resp = self.client.post(
            "/configure",
            data={"pump_limit": "20", "name": [""] * 6, "target": [""] * 6,
                  "flow": [""] * 6, "window_start": [""] * 6,
                  "window_end": [""] * 6, "priority": [""] * 6},
            follow_redirects=True,
        )
        self.assertIn("至少需要录入 1 个分区", resp.get_data(as_text=True))

    def test_03_reset(self):
        conn = fresh_conn()
        engine.reset(conn)
        conn.close()
        self.client.post(
            "/configure",
            data={
                "pump_limit": "20",
                "name": ["A", "", "", "", "", ""],
                "target": ["10", "", "", "", "", ""],
                "flow": ["5", "", "", "", "", ""],
                "window_start": ["0", "", "", "", "", ""],
                "window_end": ["5", "", "", "", "", ""],
                "priority": ["1", "", "", "", "", ""],
            },
        )
        resp = self.client.post("/reset", follow_redirects=True)
        self.assertIn("已清空全部数据", resp.get_data(as_text=True))
        conn = fresh_conn()
        d = engine.get_dashboard(conn)
        self.assertFalse(d["state"]["running"])
        self.assertEqual(d["zones"], [])
        conn.close()

    def test_04_drill_full_flow_single_failure_and_stuck(self):
        # 演练前置：先有一份灌溉配置（2 分区）。
        conn = fresh_conn()
        engine.reset(conn)
        conn.close()
        self.client.post(
            "/configure",
            data={
                "pump_limit": "30",
                "name": ["苗床1", "苗床2", "", "", "", ""],
                "target": ["20", "30", "", "", "", ""],
                "flow": ["10", "15", "", "", "", ""],
                "window_start": ["0", "0", "", "", "", ""],
                "window_end": ["9", "9", "", "", "", ""],
                "priority": ["1", "2", "", "", "", ""],
            },
        )

        # 管网：P-v1-A-v2-J（串联双阀），P-v3-B（苗床1 取水点），
        # J-C 无阀管段。24 行表单只填前 4 行。
        seg_a = ["P", "A", "P", "J"] + [""] * 20
        seg_b = ["A", "J", "B", "C"] + [""] * 20
        seg_v = ["on", "on", "on", ""] + [""] * 20
        resp = self.client.post(
            "/drill/setup",
            data={
                "pump_node": "P",
                "joint_node": "J",
                "seg_node_a": seg_a,
                "seg_node_b": seg_b,
                "seg_has_valve": seg_v,
                "zone_node": ["B", ""],
                "zone_must": ["1"],
            },
            follow_redirects=True,
        )
        self.assertIn("演练配置已保存", resp.get_data(as_text=True))

        # 阀默认全开：接头通泵，判不可拆检。
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("不可拆检", html)

        # 登记 v1/v2 关闭、v3 打开 -> 双阀隔绝 + 保供 -> 可拆检。
        resp = self.client.post(
            "/drill/valves",
            data={
                "segment_id": ["1", "2", "3"],
                "valve_1": ["close"], "valve_2": ["close"],
                "valve_3": ["open"],
            },
            follow_redirects=True,
        )
        self.assertIn("可拆检", resp.get_data(as_text=True))

        # 单阀失效复核：误开 v1 -> 只剩 v2 一道关闭阀，判不可拆检，
        # 且最少改阀建议为再关 1 只（v1）。
        resp = self.client.post(
            "/drill/valves",
            data={
                "segment_id": ["1", "2", "3"],
                "valve_1": ["open"], "valve_2": ["close"],
                "valve_3": ["open"],
            },
            follow_redirects=True,
        )
        html = resp.get_data(as_text=True)
        self.assertIn("不可拆检", html)
        self.assertIn("关键阀", html)
        self.assertIn("改动 1 只阀", html)

        # 套用建议恢复合格。
        self.client.post("/drill/apply", follow_redirects=True)
        conn = fresh_conn()
        self.assertTrue(engine.get_dashboard(conn)["drill"]["evaluation"]["feasible"])
        conn.close()

        # 卡阀：v1 卡在关闭位，复核仍合格且页面只读展示。
        resp = self.client.post(
            "/drill/valves",
            data={
                "segment_id": ["1", "2", "3"],
                "valve_1": ["close"], "valve_2": ["close"],
                "valve_3": ["open"],
                "valve_1_stuck": ["on"],
            },
            follow_redirects=True,
        )
        self.assertIn("卡死", resp.get_data(as_text=True))
        conn = fresh_conn()
        d = engine.get_dashboard(conn)
        seg1 = next(s for s in d["drill"]["segments"] if s["id"] == 1)
        self.assertEqual((seg1["is_open"], seg1["stuck"]), (0, 1))
        self.assertTrue(d["drill"]["evaluation"]["feasible"])
        conn.close()

        # 刷新（新连接读同一库）后演练与卡阀登记仍在。
        conn = fresh_conn()
        d = engine.get_dashboard(conn)
        self.assertIsNotNone(d["drill"])
        self.assertEqual(
            next(s for s in d["drill"]["segments"] if s["id"] == 1)["stuck"], 1
        )
        conn.close()

    def test_05_drill_no_solution_keeps_state_and_reset_clears(self):
        # 无阀直管 P-J：任何阀位都无法隔绝 -> 无解，但登记状态保留。
        conn = fresh_conn()
        engine.reset(conn)
        conn.close()
        self.client.post(
            "/configure",
            data={
                "pump_limit": "20",
                "name": ["A", "", "", "", "", ""],
                "target": ["10", "", "", "", "", ""],
                "flow": ["5", "", "", "", "", ""],
                "window_start": ["0", "", "", "", "", ""],
                "window_end": ["5", "", "", "", "", ""],
                "priority": ["1", "", "", "", "", ""],
            },
        )
        seg_a = ["P", "P"] + [""] * 22
        seg_b = ["J", "B"] + [""] * 22
        seg_v = ["", "on"] + [""] * 22
        self.client.post(
            "/drill/setup",
            data={
                "pump_node": "P", "joint_node": "J",
                "seg_node_a": seg_a, "seg_node_b": seg_b,
                "seg_has_valve": seg_v,
                "zone_node": ["B"], "zone_must": ["1"],
            },
        )
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("无合格阀位", html)
        conn = fresh_conn()
        d = engine.get_dashboard(conn)
        self.assertFalse(d["drill"]["advice"]["solvable"])
        self.assertTrue(d["drill"]["advice"]["reasons"])
        # 管段 2 上的阀默认登记为打开、未卡住，状态原样保留。
        seg2 = next(s for s in d["drill"]["segments"] if s["id"] == 2)
        self.assertEqual((seg2["is_open"], seg2["stuck"]), (1, 0))
        conn.close()

        # 清空灌溉轮次时演练一并清除。
        self.client.post("/reset", follow_redirects=True)
        conn = fresh_conn()
        self.assertIsNone(engine.get_dashboard(conn)["drill"])
        conn.close()

    def test_06_drill_validation_limits(self):
        conn = fresh_conn()
        engine.reset(conn)
        conn.close()
        self.client.post(
            "/configure",
            data={
                "pump_limit": "20",
                "name": ["A", "", "", "", "", ""],
                "target": ["10", "", "", "", "", ""],
                "flow": ["5", "", "", "", "", ""],
                "window_start": ["0", "", "", "", "", ""],
                "window_end": ["5", "", "", "", "", ""],
                "priority": ["1", "", "", "", "", ""],
            },
        )
        # 13 段带阀超过 12 上限。
        seg_a = [f"N{i}" for i in range(24)]
        seg_b = [f"N{i+1}" for i in range(24)]
        seg_v = ["on"] * 13 + [""] * 11
        resp = self.client.post(
            "/drill/setup",
            data={
                "pump_node": "N0", "joint_node": "N24",
                "seg_node_a": seg_a, "seg_node_b": seg_b,
                "seg_has_valve": seg_v, "zone_node": [""],
            },
            follow_redirects=True,
        )
        self.assertIn("带阀管段最多 12 段", resp.get_data(as_text=True))

        # 须保供但未绑定节点。
        resp = self.client.post(
            "/drill/setup",
            data={
                "pump_node": "P", "joint_node": "J",
                "seg_node_a": ["P"] + [""] * 23,
                "seg_node_b": ["J"] + [""] * 23,
                "seg_has_valve": ["on"] + [""] * 23,
                "zone_node": [""], "zone_must": ["1"],
            },
            follow_redirects=True,
        )
        self.assertIn("须保供", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
