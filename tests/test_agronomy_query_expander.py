"""M6 农资改写束搜索扩展器单元测试（含  与版本指纹缓存失效）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agri_seed_query.agronomy_query_expander import AgronomyQueryExpanderService
from agri_seed_query.approval_catalog_ver import ApprovalCatalogService
from agri_seed_query.banned_seed_shield import BannedSeedShieldService
from agri_seed_query.climate_zone_router import ClimateZoneRouterService
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.dialect_token_mapper import DialectTokenMapperService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestAgronomyQueryExpander(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m6_")
        store = CatalogSQLiteStore(Path(self._tmp.name) / "m6.sqlite3")
        self.catalog_svc = ApprovalCatalogService(store)
        self.v1_snap, _ = self.catalog_svc.publish_and_activate_file(
            SAMPLE_DIR / "approval_catalog_v1.json"
        )
        self.v2_snap = self.catalog_svc.publish_from_file(
            SAMPLE_DIR / "approval_catalog_v2.json"
        )
        self.mapper = DialectTokenMapperService()
        self.router = ClimateZoneRouterService()
        self.shield = BannedSeedShieldService(catalog_service=self.catalog_svc)
        self.expander = AgronomyQueryExpanderService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_length_penalty_normalization_and_ngram_blocking(self) -> None:
        """长度惩罚归一化避免短序列霸榜，同时 n-gram 阻塞杜绝重复词片。"""
        # 1. 验证长度惩罚：短序列 (len=2, raw=-0.80) vs 完整序列 (len=5, raw=-1.05)
        # 无长度归一化时 -0.80 > -1.05（短残缺句霸榜）；开启 alpha=0.85 后完整句胜出
        raw_short, raw_long = -0.80, -1.05
        self.assertLess(raw_long, raw_short)
        short_norm, _ = self.expander.score_sequence(raw_log_prob=raw_short, seq_len=2, alpha=0.85)
        long_norm, _ = self.expander.score_sequence(raw_log_prob=raw_long, seq_len=5, alpha=0.85)
        self.assertGreater(long_norm, short_norm)

        # 2. 验证 n-gram 阻塞拦截重复品种词与重复 bigram
        self.assertTrue(self.expander.check_ngram_blocked(("先玉335", "玉米"), "先玉335", n=2))
        self.assertFalse(self.expander.check_ngram_blocked(("先玉335", "玉米"), "耐密", n=2))

        # 3. 真实束搜索扩展结果无重复词且记录了被拦截的重复候选
        view = self.mapper.parse_query("先育三三五耐密")
        routing = self.router.route_and_calibrate(
            query_view=view,
            snapshot=self.v1_snap,
            province="吉林",
            requested_zone="NORTHEAST_COLD",
            matched_approval_codes=["国审玉2004017"],
        )
        shield_res = self.shield.screen_candidates(
            candidate_codes=["国审玉2004017"],
            province="吉林",
            thermal_zone="NORTHEAST_COLD",
            snapshot=self.v1_snap,
        )
        plan = self.expander.expand_query(view, self.v1_snap, routing, shield_res)
        self.assertGreaterEqual(len(plan.candidates), 2)
        self.assertGreater(plan.ngram_suppressed, 0)
        for cand in plan.candidates:
            self.assertEqual(len(cand.tokens), len(set(cand.tokens)))
            self.assertGreaterEqual(len(cand.tokens), 3)

    def test_cache_hit_within_same_edition_and_invalidation_on_edition_change(self) -> None:
        """测试同目录版本指纹命中缓存，审定目录升级换版后缓存自动失效并重新计算。"""
        view = self.mapper.parse_query("先玉335 耐密")
        routing_v1 = self.router.route_and_calibrate(
            view, self.v1_snap, "吉林", "NORTHEAST_COLD", ["国审玉2004017"]
        )
        shield_v1 = self.shield.screen_candidates(
            ["国审玉2004017"], "吉林", "NORTHEAST_COLD", snapshot=self.v1_snap
        )

        p1 = self.expander.expand_query(view, self.v1_snap, routing_v1, shield_v1)
        self.assertFalse(p1.cache_telemetry.cache_hit)
        self.assertEqual(self.expander.invalidation_count, 0)

        p2 = self.expander.expand_query(view, self.v1_snap, routing_v1, shield_v1)
        self.assertTrue(p2.cache_telemetry.cache_hit)
        self.assertEqual(self.expander.invalidation_count, 0)

        # 切换到 v2 目录快照（指纹改变）-> 触发缓存失效
        routing_v2 = self.router.route_and_calibrate(
            view, self.v2_snap, "吉林", "NORTHEAST_COLD", ["国审玉2004017"]
        )
        shield_v2 = self.shield.screen_candidates(
            ["国审玉2004017"], "吉林", "NORTHEAST_COLD", snapshot=self.v2_snap
        )
        p3 = self.expander.expand_query(view, self.v2_snap, routing_v2, shield_v2)
        self.assertFalse(p3.cache_telemetry.cache_hit)
        self.assertEqual(self.expander.invalidation_count, 1)
        self.assertEqual(p3.edition_id, "NAT-2026-Q1")
        self.assertIn("NAT-2025-Q4", p3.cache_telemetry.last_invalidation_reason)

    def test_ood_routing_produces_empty_expansion_candidates(self) -> None:
        """测试 M4 判定为 OOD 拒识时，M6 不输出任何伪造改写候选。"""
        view = self.mapper.parse_query("太空霸王龙九号")
        routing = self.router.route_and_calibrate(
            view, self.v1_snap, "山东", "HUANGHUAI_SUMMER", []
        )
        shield_res = self.shield.screen_candidates(
            [], "山东", "HUANGHUAI_SUMMER", snapshot=self.v1_snap
        )
        plan = self.expander.expand_query(view, self.v1_snap, routing, shield_res)
        self.assertEqual(plan.candidates, ())

    def test_all_blocked_shield_produces_empty_expansion_candidates(self) -> None:
        """测试 M5 全部拦截时，M6 严格遵守合规结果不生成改写扩展。"""
        view = self.mapper.parse_query("老农大108")
        routing = self.router.route_and_calibrate(
            view, self.v1_snap, "河南", "HUANGHUAI_SUMMER", ["旧审玉1999003"]
        )
        shield_res = self.shield.screen_candidates(
            ["旧审玉1999003"], "河南", "HUANGHUAI_SUMMER", snapshot=self.v1_snap
        )
        plan = self.expander.expand_query(view, self.v1_snap, routing, shield_res)
        self.assertEqual(plan.candidates, ())

    def test_expansions_are_globally_deduped_and_sorted(self) -> None:
        """测试束搜索产出候选按长度归一化分值严格降序且文本去重。"""
        view = self.mapper.parse_query("郑单958 抗倒")
        routing = self.router.route_and_calibrate(
            view, self.v1_snap, "河南", "HUANGHUAI_SUMMER", ["国审玉2000009"]
        )
        shield_res = self.shield.screen_candidates(
            ["国审玉2000009"], "河南", "HUANGHUAI_SUMMER", snapshot=self.v1_snap
        )
        plan = self.expander.expand_query(view, self.v1_snap, routing, shield_res)
        texts = [c.rewritten_query for c in plan.candidates]
        scores = [c.normalized_score for c in plan.candidates]
        self.assertEqual(len(texts), len(set(texts)))
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_alpha_override_changes_length_penalty_value(self) -> None:
        """测试动态调节长度惩罚系数 alpha 时分值与缓存键独立生效。"""
        view = self.mapper.parse_query("济麦22 抗寒")
        routing = self.router.route_and_calibrate(
            view, self.v1_snap, "山东", "HUANGHUAI_SUMMER", ["国审麦20170016"]
        )
        shield_res = self.shield.screen_candidates(
            ["国审麦20170016"], "山东", "HUANGHUAI_SUMMER", snapshot=self.v1_snap
        )
        p_low = self.expander.expand_query(view, self.v1_snap, routing, shield_res, alpha_override=0.1)
        p_high = self.expander.expand_query(view, self.v1_snap, routing, shield_res, alpha_override=1.2)
        self.assertLess(p_low.candidates[0].length_penalty, p_high.candidates[0].length_penalty)


if __name__ == "__main__":
    unittest.main()
