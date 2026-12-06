"""M3 审定目录词典版本发布、灰度切换与配置指纹校验单元测试（含 ）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agri_seed_query.approval_catalog_ver import (
    ApprovalCatalogService,
    EditionState,
    FingerprintMismatchError,
)
from agri_seed_query.core import CatalogSQLiteStore

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestApprovalCatalogVer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m3_")
        self.db_path = Path(self._tmp.name) / "m3.sqlite3"
        self.store = CatalogSQLiteStore(self.db_path)
        self.service = ApprovalCatalogService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_tampered_catalog_fingerprint_rejected_and_quarantined(self) -> None:
        """持久化目录载荷若被外部篡改导致与 SHA-256 指纹不符，拒绝加载并隔离。"""
        snap = self.service.publish_from_file(SAMPLE_DIR / "approval_catalog_v1.json")
        self.assertTrue(self.service.verify_fingerprint(snap.edition_id).valid)

        # 模拟离线/外部直接修改 SQLite 中的 payload_json 而不更新 config_fingerprint
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM catalog_editions WHERE edition_id = ?",
                (snap.edition_id,),
            ).fetchone()
            tampered = json.loads(str(row["payload_json"]))
            tampered["varieties"][0]["status"] = "REVOKED"
            conn.execute(
                "UPDATE catalog_editions SET payload_json = ? WHERE edition_id = ?",
                (json.dumps(tampered, ensure_ascii=False), snap.edition_id),
            )

        report = self.service.verify_fingerprint(snap.edition_id)
        self.assertFalse(report.valid)
        self.assertNotEqual(report.expected_fingerprint, report.computed_fingerprint)

        with self.assertRaises(FingerprintMismatchError):
            self.service.activate(snap.edition_id, canary_ratio=1.0)

        # 确认被隔离为 QUARANTINED
        editions = {e["edition_id"]: e for e in self.service.list_editions()}
        self.assertEqual(editions[snap.edition_id]["state"], EditionState.QUARANTINED.value)

    def test_publish_rejects_mismatched_expected_fingerprint(self) -> None:
        """测试发布阶段传入错误期望指纹时即刻拒绝，不污染版本库。"""
        with self.assertRaises(FingerprintMismatchError):
            self.service.publish_from_file(
                SAMPLE_DIR / "approval_catalog_v1.json",
                expected_fingerprint="0" * 64,
            )

    def test_full_activation_and_sqlite_wal_persistence(self) -> None:
        """测试全量激活写入 SQLite WAL 且重新实例化服务后仍保持生效版本。"""
        snap, receipt = self.service.publish_and_activate_file(
            SAMPLE_DIR / "approval_catalog_v1.json"
        )
        self.assertEqual(self.store.journal_mode(), "wal")
        self.assertEqual(receipt.action, "ACTIVATE_FULL")
        self.assertEqual(snap.state, EditionState.ACTIVE)

        reloaded = ApprovalCatalogService(CatalogSQLiteStore(self.db_path))
        active = reloaded.get_active_edition()
        self.assertEqual(active.edition_id, "NAT-2025-Q4")
        self.assertEqual(active.config_fingerprint, snap.config_fingerprint)

    def test_canary_routing_deterministic_split(self) -> None:
        """测试灰度切流按 routing_key 确定性哈希分桶，同一键稳定命中同一版本。"""
        self.service.publish_and_activate_file(SAMPLE_DIR / "approval_catalog_v1.json")
        self.service.publish_from_file(SAMPLE_DIR / "approval_catalog_v2.json")
        receipt = self.service.activate("NAT-2026-Q1", canary_ratio=0.5)
        self.assertEqual(receipt.action, "ACTIVATE_CANARY")
        self.assertEqual(receipt.active_edition_id, "NAT-2025-Q4")
        self.assertEqual(receipt.canary_edition_id, "NAT-2026-Q1")

        hit_editions = {
            self.service.get_active_edition(routing_key=f"farmer-{i}").edition_id
            for i in range(40)
        }
        self.assertEqual(hit_editions, {"NAT-2025-Q4", "NAT-2026-Q1"})
        # 同一 routing_key 两次路由结果一致
        first = self.service.get_active_edition(routing_key="farmer-7").edition_id
        second = self.service.get_active_edition(routing_key="farmer-7").edition_id
        self.assertEqual(first, second)

    def test_upgrade_and_rollback_sequence(self) -> None:
        """测试从 v1 升级 v2 后再回滚至 v1，指纹与生效槽位准确恢复。"""
        v1, _ = self.service.publish_and_activate_file(SAMPLE_DIR / "approval_catalog_v1.json")
        v2, _ = self.service.publish_and_activate_file(SAMPLE_DIR / "approval_catalog_v2.json")
        self.assertEqual(self.service.get_active_edition().edition_id, v2.edition_id)

        rb = self.service.rollback(v1.edition_id)
        self.assertEqual(rb.action, "ROLLBACK")
        self.assertEqual(rb.active_edition_id, v1.edition_id)
        self.assertEqual(self.service.get_active_edition().config_fingerprint, v1.config_fingerprint)

    def test_idempotent_republish_and_invalid_canary_ratio(self) -> None:
        """测试相同内容幂等重发保持原序列号，非法灰度比例抛出 ValueError。"""
        s1 = self.service.publish_from_file(SAMPLE_DIR / "approval_catalog_v1.json")
        s2 = self.service.publish_from_file(SAMPLE_DIR / "approval_catalog_v1.json")
        self.assertEqual(s1.edition_seq, s2.edition_seq)
        self.assertEqual(s1.config_fingerprint, s2.config_fingerprint)

        with self.assertRaises(ValueError):
            self.service.activate(s1.edition_id, canary_ratio=0.0)


if __name__ == "__main__":
    unittest.main()
