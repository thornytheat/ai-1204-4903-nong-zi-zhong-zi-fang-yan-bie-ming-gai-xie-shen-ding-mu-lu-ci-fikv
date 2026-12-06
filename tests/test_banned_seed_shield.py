"""M5 跨区禁推显式优先级阻断与空命中安全评测单元测试（含 , ）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agri_seed_query.approval_catalog_ver import ApprovalCatalogService
from agri_seed_query.banned_seed_shield import (
    BanRuleRecord,
    BannedSeedShieldService,
    ShieldAction,
)
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.crop_variety_equivalents import CropVarietyEquivalentsService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestBannedSeedShield(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m5_")
        store = CatalogSQLiteStore(Path(self._tmp.name) / "m5.sqlite3")
        self.catalog_svc = ApprovalCatalogService(store)
        self.v1_snap, _ = self.catalog_svc.publish_and_activate_file(
            SAMPLE_DIR / "approval_catalog_v1.json"
        )
        self.v2_snap = self.catalog_svc.publish_from_file(
            SAMPLE_DIR / "approval_catalog_v2.json"
        )
        self.equiv_svc = CropVarietyEquivalentsService(self.catalog_svc)
        self.shield = BannedSeedShieldService(catalog_service=self.catalog_svc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_explicit_priority_ban_overrides_allow_regardless_of_order(self) -> None:
        """同一品种同时命中放行与省级禁推/撤销审定时，高优先级阻断恒胜出且不受规则顺序影响。"""
        # 故意把低优先级 ALLOW 放在高优先级 PROVINCIAL_BAN 之前和之后各测一次
        allow_rule = BanRuleRecord(
            rule_id="R-TEST-ALLOW",
            edition_scope=("NAT-2026-Q1",),
            approval_code="国审玉2004017",
            canonical_name="先玉335",
            rule_type="APPROVED_ALLOW",
            priority=10,
            provinces=("河南",),
            zones=("HUANGHUAI_SUMMER",),
            reason="放行测试规则",
        )
        ban_rule = BanRuleRecord(
            rule_id="R-TEST-PROV-BAN",
            edition_scope=("NAT-2026-Q1",),
            approval_code="国审玉2004017",
            canonical_name="先玉335",
            rule_type="PROVINCIAL_BAN",
            priority=80,
            provinces=("河南",),
            zones=("HUANGHUAI_SUMMER",),
            reason="省级锈病高发禁推测试规则",
        )
        shield_allow_first = BannedSeedShieldService(rules=[allow_rule, ban_rule])
        shield_ban_first = BannedSeedShieldService(rules=[ban_rule, allow_rule])

        a1 = shield_allow_first.screen_candidates(
            candidate_codes=["国审玉2004017"],
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            snapshot=self.v2_snap,
        )
        a2 = shield_ban_first.screen_candidates(
            candidate_codes=["国审玉2004017"],
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            snapshot=self.v2_snap,
        )
        for assessment in (a1, a2):
            self.assertEqual(assessment.allowed_codes, ())
            self.assertEqual(len(assessment.blocked_verdicts), 1)
            verdict = assessment.blocked_verdicts[0]
            self.assertEqual(verdict.action, ShieldAction.BLOCK_PROVINCIAL_BAN)
            self.assertEqual(verdict.winning_rule_id, "R-TEST-PROV-BAN")
            self.assertEqual(verdict.winning_priority, 80)

    def test_empty_hit_and_all_blocked_safe_metrics_no_zero_division(self) -> None:
        """零候选输入与全部候选被阻断后的空命中场景，评测指标安全返回 0.0 无除零异常。"""
        # 1. 空候选输入
        empty_assessment = self.shield.screen_candidates(
            candidate_codes=[],
            province="山东",
            thermal_zone="HUANGHUAI_SUMMER",
            snapshot=self.v1_snap,
        )
        self.assertTrue(empty_assessment.eval_metrics.empty_hit)
        self.assertEqual(empty_assessment.eval_metrics.precision_at_k, 0.0)
        self.assertEqual(empty_assessment.eval_metrics.recall_at_k, 0.0)
        self.assertEqual(empty_assessment.eval_metrics.mrr, 0.0)
        self.assertEqual(empty_assessment.eval_metrics.block_rate, 0.0)
        self.assertEqual(empty_assessment.eval_metrics.fallback_mode, "EMPTY_SAFE_FALLBACK")

        # 2. 全部候选均被国家撤销审定阻断 -> 合法输出为空
        all_blocked = self.shield.screen_candidates(
            candidate_codes=["旧审玉1999003"],
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            snapshot=self.v1_snap,
        )
        self.assertTrue(all_blocked.eval_metrics.empty_hit)
        self.assertEqual(all_blocked.eval_metrics.block_rate, 1.0)
        self.assertEqual(all_blocked.eval_metrics.precision_at_k, 0.0)
        self.assertEqual(all_blocked.eval_metrics.fallback_mode, "BLOCKED_ALL_CANDIDATES")

    def test_revoked_national_outranks_all_other_rules_with_replacement_hint(self) -> None:
        """测试国家撤销审定优先级(100)最高，并在阻断单中附带替代品种建议。"""
        _, resolutions = self.equiv_svc.resolve_mentions(["老农大108"], snapshot=self.v2_snap)
        assessment = self.shield.screen_candidates(
            candidate_codes=["旧审玉1999003"],
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            snapshot=self.v2_snap,
            resolutions=resolutions,
        )
        self.assertEqual(len(assessment.blocked_verdicts), 1)
        verdict = assessment.blocked_verdicts[0]
        self.assertEqual(verdict.action, ShieldAction.BLOCK_REVOKED)
        self.assertEqual(verdict.winning_priority, 100)
        self.assertEqual(verdict.suggested_replacement, "先玉1483")

    def test_edition_upgrade_activates_v2_provincial_ban_for_xianyu335_in_henan(self) -> None:
        """测试审定目录从 v1 切换至 v2 后，河南先玉335由放行变为省级禁推阻断。"""
        v1_res = self.shield.screen_candidates(
            candidate_codes=["国审玉2004017"],
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            snapshot=self.v1_snap,
        )
        self.assertEqual(v1_res.allowed_codes, ("国审玉2004017",))
        self.assertEqual(len(v1_res.blocked_verdicts), 0)

        v2_res = self.shield.screen_candidates(
            candidate_codes=["国审玉2004017"],
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            snapshot=self.v2_snap,
        )
        self.assertEqual(v2_res.allowed_codes, ())
        self.assertEqual(v2_res.blocked_verdicts[0].action, ShieldAction.BLOCK_PROVINCIAL_BAN)

    def test_out_of_zone_blocked_when_not_in_approved_zones(self) -> None:
        """测试超出审定适宜积温带的品种触发跨区种植阻断（优先级 60）。"""
        res = self.shield.screen_candidates(
            candidate_codes=["国审玉2008025"],
            province="山东",
            thermal_zone="HUANGHUAI_SUMMER",
            snapshot=self.v1_snap,
        )
        # 京科968在山东命中试种警示(30)，同时不在 HUANGHUAI_SUMMER 审定区内(60)，60 胜出阻断
        self.assertEqual(res.allowed_codes, ())
        self.assertEqual(res.blocked_verdicts[0].action, ShieldAction.BLOCK_OUT_OF_ZONE)
        self.assertEqual(res.blocked_verdicts[0].winning_priority, 60)

    def test_direct_batch_metrics_normal_served_calculation(self) -> None:
        """测试正常命中下 Precision@K、Recall@K 与 MRR 计算精确。"""
        metrics = self.shield.evaluate_batch_metrics(
            recommended_codes=["国审玉2004017", "国审玉2000009"],
            relevant_codes=["国审玉2000009"],
            total_candidates=3,
            blocked_count=1,
            k=2,
        )
        self.assertFalse(metrics.empty_hit)
        self.assertEqual(metrics.precision_at_k, 0.5)
        self.assertEqual(metrics.recall_at_k, 1.0)
        self.assertEqual(metrics.mrr, 0.5)
        self.assertEqual(metrics.fallback_mode, "NORMAL_SERVED")


if __name__ == "__main__":
    unittest.main()
