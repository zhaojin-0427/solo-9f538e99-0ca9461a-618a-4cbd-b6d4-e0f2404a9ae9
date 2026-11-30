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


if __name__ == "__main__":
    unittest.main(verbosity=2)
