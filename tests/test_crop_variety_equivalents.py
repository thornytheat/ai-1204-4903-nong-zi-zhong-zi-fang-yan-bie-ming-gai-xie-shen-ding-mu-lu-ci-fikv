"""M2 品种别名等价类合并与亲本替代链环检测单元测试（含 , ）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agri_seed_query.approval_catalog_ver import ApprovalCatalogService
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.crop_variety_equivalents import CropVarietyEquivalentsService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestCropVarietyEquivalents(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m2_")
        self.store = CatalogSQLiteStore(Path(self._tmp.name) / "m2.sqlite3")
        self.catalog_service = ApprovalCatalogService(self.store)
        self.v1_snap, _ = self.catalog_service.publish_and_activate_file(
            SAMPLE_DIR / "approval_catalog_v1.json"
        )
        self.v2_snap = self.catalog_service.publish_from_file(
            SAMPLE_DIR / "approval_catalog_v2.json"
        )
        self.equiv_service = CropVarietyEquivalentsService(self.catalog_service)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_transitive_alias_union_and_conflict_arbitration(self) -> None:
        """方言别名传递闭包归并到主审定号，且脏桥接边被拦截并按审定级别仲裁。"""
        index = self.equiv_service.get_index_for_snapshot(
            self.v1_snap,
            extra_alias_links=[
                ("东北大棒子", "大棒335"),
                ("先玉335", "德美亚1号"),
            ],
        )
        # 传递闭包: 东北大棒子 -> 大棒335 -> 老先玉 -> 先玉335 -> 国审玉2004017
        self.assertEqual(index.alias_to_code["东北大棒子"], "国审玉2004017")
        self.assertEqual(index.alias_to_code["老先玉"], "国审玉2004017")
        # 脏别名桥接两个审定品种时，禁止合并并记录冲突仲裁（国审优先于省审）
        self.assertEqual(len(index.conflicts), 1)
        self.assertEqual(index.conflicts[0].winner_code, "国审玉2004017")
        self.assertEqual(index.alias_to_code["先玉335"], "国审玉2004017")
        self.assertEqual(index.alias_to_code["德美亚1号"], "黑审玉2016012")

    def test_cyclic_parent_replacement_chain_broken_safely(self) -> None:
        """亲本/退市替代链出现有向环（A->B->C->A）时，安全截断不发生栈溢出。"""
        index = self.equiv_service.get_index_for_snapshot(self.v2_snap)
        self.assertGreaterEqual(len(index.cycles), 1)
        cycle_nodes = index.cycles[0].cycle_nodes
        self.assertIn("环测玉A", cycle_nodes)
        self.assertIn("环测玉B", cycle_nodes)
        self.assertIn("环测玉C", cycle_nodes)

        _, resolutions = self.equiv_service.resolve_mentions(["环测玉A"], snapshot=self.v2_snap)
        self.assertTrue(resolutions[0].cycle_detected)
        self.assertFalse(resolutions[0].matched)
        self.assertGreaterEqual(len(resolutions[0].cycle_path), 4)

    def test_non_cyclic_revoked_replacement_resolution(self) -> None:
        """测试退市品种无环替代链在 v1 与 v2 版本下分别解析到对应推荐替代品种。"""
        _, res_v1 = self.equiv_service.resolve_mentions(["老农大108"], snapshot=self.v1_snap)
        self.assertTrue(res_v1[0].matched)
        self.assertEqual(res_v1[0].approval_code, "旧审玉1999003")
        self.assertEqual(res_v1[0].resolved_replacement_code, "国审玉2000009")
        self.assertEqual(res_v1[0].resolved_replacement_name, "郑单958")

        _, res_v2 = self.equiv_service.resolve_mentions(["老农大108"], snapshot=self.v2_snap)
        self.assertEqual(res_v2[0].resolved_replacement_code, "国审玉20250088")
        self.assertEqual(res_v2[0].resolved_replacement_name, "先玉1483")

    def test_index_rebuilds_automatically_when_active_edition_changes(self) -> None:
        """测试 M3 审定目录切换后，M2 随目录指纹变化自动重建别名索引。"""
        idx1, _ = self.equiv_service.resolve_mentions(["大棒335"])
        self.assertEqual(idx1.edition_id, "NAT-2025-Q4")
        self.assertEqual(self.equiv_service.rebuild_count, 1)

        # 同版本重复查询命中缓存，不重复重建
        self.equiv_service.resolve_mentions(["老先玉"])
        self.assertEqual(self.equiv_service.rebuild_count, 1)

        # 切换到 v2 后自动重建并识别新增品种 新先玉 -> 先玉1483
        self.catalog_service.activate("NAT-2026-Q1", canary_ratio=1.0)
        idx2, res2 = self.equiv_service.resolve_mentions(["新先玉"])
        self.assertEqual(idx2.edition_id, "NAT-2026-Q1")
        self.assertEqual(self.equiv_service.rebuild_count, 2)
        self.assertTrue(res2[0].matched)
        self.assertEqual(res2[0].canonical_name, "先玉1483")

    def test_unknown_variety_mention_returns_unmatched(self) -> None:
        """测试不在审定目录中的未知品种词安全返回未命中结果。"""
        _, res = self.equiv_service.resolve_mentions(["火星超级玉"], snapshot=self.v1_snap)
        self.assertFalse(res[0].matched)
        self.assertIsNone(res[0].approval_code)
        self.assertFalse(res[0].cycle_detected)

    def test_lineage_health_summary_structure(self) -> None:
        """测试健康体检接口准确返回簇数量、冲突数与环检测详情。"""
        summary = self.equiv_service.inspect_lineage_health(
            snapshot=self.v1_snap,
            extra_replacement_edges=[("环X", "环Y"), ("环Y", "环X")],
        )
        self.assertEqual(summary["edition_id"], "NAT-2025-Q4")
        self.assertGreaterEqual(int(summary["cluster_count"]), 8)
        self.assertEqual(summary["cycle_count"], 1)


if __name__ == "__main__":
    unittest.main()
