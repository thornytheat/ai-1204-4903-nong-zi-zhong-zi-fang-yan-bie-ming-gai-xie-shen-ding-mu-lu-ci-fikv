"""端到端集成测试：跨模块版本传播、CLI demo/degraded 与 HTTP dispatch/server。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from agri_seed_query.api import (
    SeedQueryRuntime,
    dispatch,
    make_http_server,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestE2ESeedQuery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_e2e_")
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.runtime = SeedQueryRuntime(
            db_path=self.db_path,
            bootstrap_catalog=SAMPLE_DIR / "approval_catalog_v1.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cross_module_edition_propagation_v1_to_v2(self) -> None:
        """端到端验证 M3 激活新版本后，M2 索引重建、M5 禁推切换、M6 缓存失效与 M7 凭证记录联动。"""
        # v1 下河南查大棒335（先玉335）允许改写
        res_v1 = self.runtime.rewrite_query(
            raw_query="大棒335 耐密",
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            query_id="E2E-01",
        )
        self.assertEqual(res_v1["receipt"]["verdict_status"], "REWRITTEN_APPROVED")
        self.assertEqual(res_v1["edition"]["edition_id"], "NAT-2025-Q4")

        # 激活 v2 审定目录：河南先玉335触发省级禁推，M6 缓存失效计数递增
        self.runtime.activate_catalog(catalog_path=SAMPLE_DIR / "approval_catalog_v2.json")
        res_v2 = self.runtime.rewrite_query(
            raw_query="大棒335 耐密",
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            query_id="E2E-02",
        )
        self.assertEqual(res_v2["receipt"]["verdict_status"], "BLOCKED_REGULATORY")
        self.assertEqual(res_v2["edition"]["edition_id"], "NAT-2026-Q1")
        self.assertGreaterEqual(self.runtime.query_expander.invalidation_count, 1)
        self.assertEqual(self.runtime.equivalents_service.rebuild_count, 2)

        # v2 新增品种 新先玉 -> 先玉1483 在河南放行改写
        res_new = self.runtime.rewrite_query(
            raw_query="新先玉 抗茎腐",
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            query_id="E2E-03",
        )
        self.assertEqual(res_new["receipt"]["verdict_status"], "REWRITTEN_APPROVED")
        self.assertIn("先玉1483", res_new["receipt"]["expansions"][0]["rewritten_query"])

    def test_http_dispatch_healthz_routes_and_domain_endpoints(self) -> None:
        """测试无网络纯函数 dispatch 覆盖 /healthz、/routes、/api/editions、/api/rewrite 与 /api/receipts。"""
        code, health = dispatch("GET", "/healthz", runtime=self.runtime)
        self.assertEqual(code, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["sqlite_journal_mode"], "wal")

        code, routes = dispatch("GET", "/routes", runtime=self.runtime)
        self.assertEqual(code, 200)
        route_paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/rewrite", route_paths)
        self.assertIn("/api/editions/activate", route_paths)

        code, rw = dispatch(
            "POST",
            "/api/rewrite",
            payload={"raw_query": "先育三三五耐密", "province": "吉林", "thermal_zone": "NORTHEAST_COLD"},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200)
        receipt_id = rw["receipt"]["receipt_id"]
        self.assertEqual(rw["receipt"]["verdict_status"], "REWRITTEN_APPROVED")

        code, rcpt_detail = dispatch("GET", f"/api/receipts/{receipt_id}", runtime=self.runtime)
        self.assertEqual(code, 200)
        self.assertEqual(rcpt_detail["receipt"]["receipt_id"], receipt_id)

        code, list_resp = dispatch("GET", "/api/receipts?province=吉林&limit=5", runtime=self.runtime)
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(list_resp["receipts"]), 1)

    def test_http_dispatch_validation_and_edition_activation(self) -> None:
        """测试 HTTP 接口参数校验与在线激活/回滚审定目录。"""
        code, err = dispatch("POST", "/api/rewrite", payload={"raw_query": ""}, runtime=self.runtime)
        self.assertEqual(code, 400)
        self.assertIn("error", err)

        code, act = dispatch(
            "POST",
            "/api/editions/activate",
            payload={"catalog_path": str(SAMPLE_DIR / "approval_catalog_v2.json"), "canary_ratio": 1.0},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200)
        self.assertEqual(act["edition"]["edition_id"], "NAT-2026-Q1")

        code, rb = dispatch(
            "POST",
            "/api/editions/rollback",
            payload={"edition_id": "NAT-2025-Q4"},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200)
        self.assertEqual(rb["rollback"]["active_edition_id"], "NAT-2025-Q4")

    def test_real_threading_http_server_roundtrip(self) -> None:
        """测试 ThreadingHTTPServer 真实监听端口响应 /healthz 与 POST /api/rewrite。"""
        server = make_http_server(host="127.0.0.1", port=0, runtime=self.runtime)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["status"], "ok")

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/rewrite",
                data=json.dumps({"raw_query": "郑丹九五八抗倒", "province": "河南"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["receipt"]["verdict_status"], "REWRITTEN_APPROVED")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_demo_and_degraded_emit_valid_json(self) -> None:
        """测试 CLI demo 与 degraded 子命令进程级执行并输出合法结构化 JSON。"""
        env = {"PYTHONPATH": str(PROJECT_ROOT / "src")}
        for subcmd in ("demo", "degraded"):
            proc = subprocess.run(
                [sys.executable, "-m", "agri_seed_query.cli", subcmd],
                cwd=str(PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["mode"], subcmd)
            if subcmd == "demo":
                self.assertEqual(len(payload["processed"]), 5)
            else:
                self.assertEqual(payload["v1_warmup_verdict"], "REWRITTEN_APPROVED")
                self.assertGreaterEqual(payload["cache_invalidations_after_v2"], 1)
                self.assertEqual(len(payload["degraded_cases"]), 6)


if __name__ == "__main__":
    unittest.main()
