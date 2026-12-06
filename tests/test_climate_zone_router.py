"""M4 积温带路由与温度校准 OOD 拒识单元测试（含 ）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agri_seed_query.approval_catalog_ver import ApprovalCatalogService
from agri_seed_query.climate_zone_router import (
    ClimateZoneRouterService,
    RoutingStatus,
)
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.dialect_token_mapper import DialectTokenMapperService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestClimateZoneRouter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m4_")
        store = CatalogSQLiteStore(Path(self._tmp.name) / "m4.sqlite3")
        catalog_svc = ApprovalCatalogService(store)
        self.v1_snap, _ = catalog_svc.publish_and_activate_file(
            SAMPLE_DIR / "approval_catalog_v1.json"
        )
        self.mapper = DialectTokenMapperService()
        self.router = ClimateZoneRouterService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_temperature_calibrated_ood_rejection_for_cross_zone_and_slang(self) -> None:
        """跨积温带明显失配（东北查海南热带晚熟稻）与未知黑话均触发温度校准 OOD 拒识。"""
        # 1. 跨积温带失配：黑龙江查 琼香晚占（需 4520°C·d，东北冷凉带上限 2750°C·d）
        cross_view = self.mapper.parse_query("海南晚占 香稻")
        cross_decision = self.router.route_and_calibrate(
            query_view=cross_view,
            snapshot=self.v1_snap,
            province="黑龙江",
            requested_zone="NORTHEAST_COLD",
            matched_approval_codes=["琼审稻2019004"],
        )
        self.assertTrue(cross_decision.is_ood)
        self.assertEqual(cross_decision.status, RoutingStatus.OOD_REJECTED_CLIMATE_MISMATCH)
        self.assertGreater(cross_decision.max_gdd_gap_c, 1500.0)
        self.assertTrue(len(cross_decision.rejection_reasons) >= 1)

        # 2. 纯未知黑话（无品种/作物/性状命中）
        slang_view = self.mapper.parse_query("太空霸王龙九号神仙")
        slang_decision = self.router.route_and_calibrate(
            query_view=slang_view,
            snapshot=self.v1_snap,
            province="山东",
            requested_zone="HUANGHUAI_SUMMER",
            matched_approval_codes=[],
        )
        self.assertTrue(slang_decision.is_ood)
        self.assertEqual(slang_decision.status, RoutingStatus.OOD_REJECTED_UNKNOWN_QUERY)

    def test_in_distribution_match_routes_with_high_calibrated_confidence(self) -> None:
        """测试本积温带适种品种路由成功且校准置信度达到放行阈值。"""
        view = self.mapper.parse_query("先育三三五耐密高产")
        decision = self.router.route_and_calibrate(
            query_view=view,
            snapshot=self.v1_snap,
            province="吉林",
            requested_zone="NORTHEAST_COLD",
            matched_approval_codes=["国审玉2004017"],
        )
        self.assertFalse(decision.is_ood)
        self.assertEqual(decision.status, RoutingStatus.ROUTED_IN_DISTRIBUTION)
        self.assertGreaterEqual(decision.top_calibrated_confidence, 0.48)
        self.assertEqual(decision.ranked_candidates[0].approval_code, "国审玉2004017")
        self.assertEqual(decision.ranked_candidates[0].gdd_gap_c, 0.0)

    def test_temperature_scaling_dampens_overconfident_raw_softmax(self) -> None:
        """测试温度参数 T > 1.0 能有效压低未校准 Softmax 的过拟合峰值并提高分布熵。"""
        comparison = self.router.compare_temperature_calibration([4.2, 1.4, 0.8], calibrated_temperature=1.8)
        self.assertLess(comparison["calibrated_top_prob"], comparison["raw_top_prob"])
        self.assertGreater(comparison["calibrated_entropy"], comparison["raw_entropy"])

    def test_low_confidence_high_temperature_triggers_ood(self) -> None:
        """测试极高温度导致校准置信度跌破阈值时，显式返回低置信 OOD 拒识。"""
        view = self.mapper.parse_query("玉米")
        decision = self.router.route_and_calibrate(
            query_view=view,
            snapshot=self.v1_snap,
            province="河南",
            requested_zone="HUANGHUAI_SUMMER",
            matched_approval_codes=[],
            temperature_override=3.5,
        )
        self.assertTrue(decision.is_ood)
        self.assertEqual(decision.status, RoutingStatus.OOD_REJECTED_LOW_CONFIDENCE)

    def test_province_infers_thermal_zone_when_omitted(self) -> None:
        """测试未显式传入积温带代码时，按省份自动反查所属农艺种植区。"""
        zone = self.router.resolve_zone(province="湖南", requested_zone=None)
        self.assertEqual(zone.zone_id, "YANGTZE_DOUBLE")
        self.assertGreaterEqual(len(self.router.list_zones()), 5)

    def test_inspect_zone_coverage_and_invalid_temperature(self) -> None:
        """测试积温带适种品种清单查询以及非法非正温度参数校验。"""
        northeast_codes = self.router.inspect_zone_coverage(self.v1_snap, "NORTHEAST_COLD")
        self.assertIn("国审玉2004017", northeast_codes)
        self.assertIn("黑审玉2016012", northeast_codes)
        self.assertNotIn("琼审稻2019004", northeast_codes)

        with self.assertRaises(ValueError):
            self.router.calibrate_raw_logits([1.0, 2.0], temperature=0.0)


if __name__ == "__main__":
    unittest.main()
