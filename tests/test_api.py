"""Flask 路由冒烟测试。

Flask 未安装时（核心引擎/终端模块的纯标准库自测环境）自动跳过；
Docker 镜像与安装了 requirements.txt 的环境中会实际跑 HTTP 层。
"""

import importlib.util
import os
import sys
import unittest

APP_DIR = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, os.path.abspath(APP_DIR))

flask_available = importlib.util.find_spec("flask") is not None


def _load_app():
    spec = importlib.util.spec_from_file_location(
        "dfs_flask_app", os.path.join(APP_DIR, "app.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dfs_flask_app"] = mod  # 让 Flask 能按 __file__ 定位 templates/
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod.create_app()


@unittest.skipUnless(flask_available, "未安装 Flask，跳过 HTTP 层测试")
class TestApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _load_app()
        cls.client = cls.app.test_client()

    def test_health_and_index(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "ok")
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("终端跟频演练", html)
        self.assertIn("termThreshold", html)
        self.assertIn("presetCsaMiss", html)

    def test_default_endpoint_includes_terminal_defaults(self):
        r = self.client.get("/api/default")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertIn("terminal", data)
        self.assertEqual(data["terminal"]["scan_threshold"], 3)
        self.assertEqual(data["terminal"]["scan_mode"], "per_beat")

    def test_plan_endpoint_still_works(self):
        from engine import default_config
        r = self.client.post("/api/plan", json=default_config())
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["result"]["feasible"])

    def test_terminal_endpoint_csa_miss_scenario(self):
        from engine import default_config
        p = default_config()
        p["channels"] = [
            {"name": "DFS-A", "is_dfs": True, "cap": 25},
            {"name": "DFS-B", "is_dfs": True, "cap": 60},
            {"name": "BAK", "is_dfs": False, "cap": 25},
        ]
        p["radar_beats"] = {"0": [], "1": []}
        p["terminal"] = {"miss_beats": [3], "scan_threshold": 2,
                         "scan_mode": "per_beat"}
        r = self.client.post("/api/terminal", json=p)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        self.assertTrue(data["ok"], data)
        s = data["terminal"]["summary"]
        self.assertEqual(s["csa_sent"], 1)
        self.assertEqual(s["csa_received"], 0)
        self.assertEqual(s["recovery_beats"], [6])
        self.assertEqual(s["longest_miss"], 3)
        self.assertTrue(s["recovered_at_end"])
        self.assertEqual(len(data["terminal"]["rows"]), 24)

    def test_terminal_endpoint_radar_scenario(self):
        from engine import default_config
        p = default_config()
        p["terminal"] = {"miss_beats": [], "scan_threshold": 3,
                         "scan_mode": "per_beat"}
        r = self.client.post("/api/terminal", json=p)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        s = r.get_json()["terminal"]["summary"]
        self.assertEqual(s["csa_sent"], 0)
        self.assertEqual(s["recovery_beats"], [10, 17])

    def test_terminal_validation_error_400(self):
        from engine import default_config
        p = default_config()
        p["terminal"] = {"miss_beats": [99], "scan_threshold": 0,
                         "scan_mode": "weird"}
        r = self.client.post("/api/terminal", json=p)
        self.assertEqual(r.status_code, 400)
        data = r.get_json()
        self.assertFalse(data["ok"])
        self.assertTrue(data["errors"])

    def test_terminal_on_infeasible_ap_returns_409(self):
        from engine import default_config
        p = default_config()
        p["max_consecutive_idle"] = 0
        p["radar_beats"] = {"0": [5], "1": []}
        p["terminal"] = {"miss_beats": [], "scan_threshold": 3,
                         "scan_mode": "per_beat"}
        r = self.client.post("/api/terminal", json=p)
        self.assertEqual(r.status_code, 409)
        self.assertFalse(r.get_json()["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
