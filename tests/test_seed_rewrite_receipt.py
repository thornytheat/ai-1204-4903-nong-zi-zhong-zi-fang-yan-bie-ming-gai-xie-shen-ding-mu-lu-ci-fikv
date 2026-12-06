"""M7 改写方案与跨区禁推阻断凭证台账单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agri_seed_query.agronomy_query_expander import AgronomyQueryExpanderService
from agri_seed_query.approval_catalog_ver import ApprovalCatalogService
from agri_seed_query.banned_seed_shield import BannedSeedShieldService
from agri_seed_query.climate_zone_router import ClimateZoneRouterService
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.crop_variety_equivalents import CropVarietyEquivalentsService
from agri_seed_query.dialect_token_mapper import DialectTokenMapperService
from agri_seed_query.seed_rewrite_receipt import (
    ReceiptVerdictStatus,
    SeedRewriteReceiptService,
)

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestSeedRewriteReceipt(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m7_")
        self.db_path = Path(self._tmp.name) / "m7.sqlite3"
        self.store = CatalogSQLiteStore(self.db_path)
        self.catalog_svc = ApprovalCatalogService(self.store)
        self.v1_snap, _ = self.catalog_svc.publish_and_activate_file(
            SAMPLE_DIR / "approval_catalog_v1.json"
        )
        self.v2_snap = self.catalog_svc.publish_from_file(
            SAMPLE_DIR / "approval_catalog_v2.json"
        )
        self.mapper = DialectTokenMapperService()
        self.equiv_svc = CropVarietyEquivalentsService(self.catalog_svc)
        self.router = ClimateZoneRouterService()
        self.shield = BannedSeedShieldService(catalog_service=self.catalog_svc)
        self.expander = AgronomyQueryExpanderService()
        self.receipt_svc = SeedRewriteReceiptService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_and_record(
        self,
        query_id: str,
        raw_query: str,
        province: str,
        zone: str,
        snapshot,
    ):
        view = self.mapper.parse_query(raw_query)
        mentions = list(view.variety_mentions) or [t.normalized_text for t in view.tokens]
        _, resolutions = self.equiv_svc.resolve_mentions(mentions, snapshot=snapshot)
        codes = [r.approval_code for r in resolutions if r.matched and r.approval_code]
        routing = self.router.route_and_calibrate(view, snapshot, province, zone, codes)
        shield_res = self.shield.screen_candidates(codes, province, routing.resolved_zone_id, snapshot, resolutions)
        expansion = self.expander.expand_query(view, snapshot, routing, shield_res)
        return self.receipt_svc.issue_and_record_receipt(
            query_id=query_id,
            query_view=view,
            snapshot=snapshot,
            resolutions=resolutions,
            routing=routing,
            shield=shield_res,
            expansion=expansion,
            span_evidence=self.mapper.extract_span_evidence(view),
        )

    def test_record_and_reload_approved_receipt_from_sqlite_wal(self) -> None:
        """测试正常改写凭证落盘 SQLite WAL，重连数据库后字段无损回读。"""
        rcpt = self._run_and_record("Q-R1", "先育三三五耐密", "吉林", "NORTHEAST_COLD", self.v1_snap)
        self.assertEqual(rcpt.verdict_status, ReceiptVerdictStatus.REWRITTEN_APPROVED)
        self.assertGreaterEqual(len(rcpt.expansions), 1)

        reloaded_svc = SeedRewriteReceiptService(CatalogSQLiteStore(self.db_path))
        fetched = reloaded_svc.get_receipt(rcpt.receipt_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.edition_fingerprint, self.v1_snap.config_fingerprint)
        self.assertEqual(fetched.raw_query, "先育三三五耐密")

    def test_regulatory_block_receipt_classification(self) -> None:
        """测试国家撤销审定品种记录为 BLOCKED_REGULATORY 并包含阻断通知。"""
        rcpt = self._run_and_record("Q-R2", "老农大108", "河南", "HUANGHUAI_SUMMER", self.v1_snap)
        self.assertEqual(rcpt.verdict_status, ReceiptVerdictStatus.BLOCKED_REGULATORY)
        self.assertIn("跨区禁推阻断单生效", rcpt.blocking_notice)
        self.assertEqual(len(rcpt.expansions), 0)

    def test_ood_and_cycle_verdict_classification(self) -> None:
        """测试 OOD 拒识与替代链有向环分别归类为 REJECTED_OOD 和 QUARANTINED_CYCLE。"""
        ood_rcpt = self._run_and_record("Q-R3", "太空霸王龙九号", "山东", "HUANGHUAI_SUMMER", self.v1_snap)
        self.assertEqual(ood_rcpt.verdict_status, ReceiptVerdictStatus.REJECTED_OOD)

        cyc_rcpt = self._run_and_record("Q-R4", "环测玉A", "吉林", "NORTHEAST_COLD", self.v2_snap)
        self.assertEqual(cyc_rcpt.verdict_status, ReceiptVerdictStatus.QUARANTINED_CYCLE)
        self.assertIn("cycle_quarantined", cyc_rcpt.audit_tags)

    def test_filtered_queries_by_edition_province_and_status(self) -> None:
        """测试按审定版本、省份和状态组合过滤检索台账凭证。"""
        self._run_and_record("Q-F1", "先玉335 耐密", "吉林", "NORTHEAST_COLD", self.v1_snap)
        self._run_and_record("Q-F2", "大棒335 耐密", "河南", "HUANGHUAI_SUMMER", self.v2_snap)

        by_v2 = self.receipt_svc.list_receipts(edition_id="NAT-2026-Q1")
        self.assertEqual(len(by_v2), 1)
        self.assertEqual(by_v2[0].verdict_status, ReceiptVerdictStatus.BLOCKED_REGULATORY)

        by_jilin = self.receipt_svc.list_receipts(province="吉林", verdict_status="REWRITTEN_APPROVED")
        self.assertEqual(len(by_jilin), 1)

    def test_ledger_stats_aggregation(self) -> None:
        """测试台账聚合统计（总数、按状态、按版本、阻断项与扩展项计数）。"""
        self._run_and_record("Q-S1", "郑丹九五八抗倒", "河南", "HUANGHUAI_SUMMER", self.v1_snap)
        self._run_and_record("Q-S2", "老农大108", "河南", "HUANGHUAI_SUMMER", self.v1_snap)
        stats = self.receipt_svc.ledger_stats()
        self.assertEqual(stats.total_receipts, 2)
        self.assertEqual(stats.by_status.get("REWRITTEN_APPROVED"), 1)
        self.assertEqual(stats.by_status.get("BLOCKED_REGULATORY"), 1)
        self.assertGreaterEqual(stats.total_blocked_items, 1)
        self.assertGreaterEqual(stats.total_expansions, 1)

    def test_atomic_json_audit_snapshot_export(self) -> None:
        """测试原子 JSON 审计台账导出生成合法 JSON 且无残留临时文件。"""
        self._run_and_record("Q-E1", "小德美亚极早熟", "黑龙江", "NORTHEAST_COLD", self.v1_snap)
        export_path = Path(self._tmp.name) / "audit" / "receipts_snapshot.json"
        meta = self.receipt_svc.export_audit_json(export_path)
        self.assertEqual(meta["exported_count"], 1)
        self.assertTrue(export_path.is_file())

        loaded = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["stats"]["total_receipts"], 1)
        self.assertEqual(len(loaded["receipts"]), 1)
        leftover_tmps = list(export_path.parent.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])


if __name__ == "__main__":
    unittest.main()
