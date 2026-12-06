"""M1 方言切分与原文字符偏移标准化单元测试（含 ）。"""

from __future__ import annotations

import unittest

from agri_seed_query.dialect_token_mapper import (
    DialectTokenMapperService,
    TokenCategory,
)


class TestDialectTokenMapper(unittest.TestCase):
    def setUp(self) -> None:
        self.service = DialectTokenMapperService()

    def test_unicode_zero_width_and_fullwidth_span_alignment(self) -> None:
        """全角数字、全角空格、零宽字符与错别字混杂时，原文字符偏移仍严格对齐。"""
        raw = "　先育\u200b３３５－耐密高产　"
        view = self.service.parse_query(raw)

        self.assertTrue(view.alignment.all_spans_valid)
        self.assertEqual(view.alignment.zero_width_removed, 1)
        self.assertGreaterEqual(view.alignment.fullwidth_folded, 4)
        self.assertIn("先玉335", view.variety_mentions)
        self.assertIn("耐密", view.trait_hints)
        self.assertIn("高产", view.trait_hints)

        for tok in view.tokens:
            self.assertEqual(raw[tok.orig_start:tok.orig_end], tok.raw_surface)
            self.assertGreater(tok.orig_end, tok.orig_start)

        variety_tok = next(t for t in view.tokens if t.category == TokenCategory.VARIETY_HINT)
        self.assertEqual(raw[variety_tok.orig_start:variety_tok.orig_end], "先育\u200b３３５")

    def test_chinese_numerals_and_typo_normalization(self) -> None:
        """测试中文数字品种编号与同音错别字同步归一化并保留偏移。"""
        raw = "郑丹九五八抗倒稳产"
        view = self.service.parse_query(raw)

        self.assertIn("郑单958", view.variety_mentions)
        self.assertEqual(view.trait_hints, ("抗倒", "稳产"))
        self.assertTrue(view.alignment.all_spans_valid)
        first = view.tokens[0]
        self.assertEqual(raw[first.orig_start:first.orig_end], "郑丹九五八")

    def test_maturity_abbreviation_and_crop_dialect(self) -> None:
        """测试熟期缩写（极早/中早/半冬）与方言作物词（包谷/麦种）映射。"""
        raw = "包谷极早抗倒伏"
        view = self.service.parse_query(raw)

        self.assertEqual(view.crop_hints, ("玉米",))
        self.assertEqual(view.maturity_hints, ("极早熟",))
        self.assertEqual(view.trait_hints, ("抗倒",))
        self.assertTrue(view.alignment.all_spans_valid)

    def test_ascii_code_variety_case_folding_and_span(self) -> None:
        """测试英数代号别名（xy335 / jlyhz）大小写折叠与原文偏移一致性。"""
        raw = "xy335 脱水快"
        view = self.service.parse_query(raw)

        self.assertEqual(view.variety_mentions, ("XY335",))
        self.assertEqual(view.trait_hints, ("脱水快",))
        self.assertEqual(raw[view.tokens[0].orig_start:view.tokens[0].orig_end], "xy335")

    def test_unknown_slang_preserved_as_unknown_token(self) -> None:
        """测试未知农资黑话归类为 UNKNOWN 且保留完整切片区间。"""
        raw = "太空霸王龙九号神仙玉米"
        view = self.service.parse_query(raw)

        unknowns = [t for t in view.tokens if t.category == TokenCategory.UNKNOWN]
        self.assertGreaterEqual(len(unknowns), 1)
        self.assertIn("玉米", view.crop_hints)
        self.assertTrue(view.alignment.all_spans_valid)

    def test_extract_span_evidence_and_batch_parse(self) -> None:
        """测试批量解析与审计单原文偏移证据导出结构。"""
        views = self.service.parse_batch(["晶两优华站中稻抗瘟", "德美亚一号机收"])
        self.assertEqual(len(views), 2)
        self.assertIn("晶两优华占", views[0].variety_mentions)
        self.assertIn("德美亚1号", views[1].variety_mentions)

        evidence = self.service.extract_span_evidence(views[0])
        self.assertEqual(evidence[0]["raw_slice"], "晶两优华站")
        self.assertEqual(evidence[0]["normalized"], "晶两优华占")
        self.assertEqual(evidence[0]["span"], [0, 5])

    def test_non_string_input_raises_type_error(self) -> None:
        """测试非法非字符串入参显式抛出 TypeError。"""
        with self.assertRaises(TypeError):
            self.service.parse_query(None)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
