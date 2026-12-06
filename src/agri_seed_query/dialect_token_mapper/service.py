"""M1 农户方言切分与偏移标准化服务接口。"""

from __future__ import annotations

from typing import Sequence

from .contracts import DialectSpanToken, NormalizedQueryView, TokenCategory
from .span_normalizer import DialectSpanNormalizer


class DialectTokenMapperService:
    """对外提供农户搜索词规范化、槽位抽取与原文字符偏移溯源服务。"""

    def __init__(self, normalizer: DialectSpanNormalizer | None = None) -> None:
        self._normalizer = normalizer or DialectSpanNormalizer()

    def parse_query(self, raw_query: str) -> NormalizedQueryView:
        """将原始方言查询解析为带精确原文偏移的结构化视图。"""
        if not isinstance(raw_query, str):
            raise TypeError("raw_query 必须为字符串类型")
        cleaned, tokens, alignment = self._normalizer.segment_tokens(raw_query)

        variety_mentions: list[str] = []
        crop_hints: list[str] = []
        maturity_hints: list[str] = []
        trait_hints: list[str] = []

        for tok in tokens:
            if tok.category == TokenCategory.VARIETY_HINT:
                self._append_unique(variety_mentions, tok.normalized_text)
            elif tok.category == TokenCategory.CROP:
                self._append_unique(crop_hints, tok.normalized_text)
            elif tok.category == TokenCategory.MATURITY:
                self._append_unique(maturity_hints, tok.normalized_text)
            elif tok.category == TokenCategory.TRAIT:
                self._append_unique(trait_hints, tok.normalized_text)

        return NormalizedQueryView(
            raw_query=raw_query,
            cleaned_query=cleaned,
            tokens=tuple(tokens),
            variety_mentions=tuple(variety_mentions),
            crop_hints=tuple(crop_hints),
            maturity_hints=tuple(maturity_hints),
            trait_hints=tuple(trait_hints),
            alignment=alignment,
        )

    def parse_batch(self, raw_queries: Sequence[str]) -> list[NormalizedQueryView]:
        """批量解析多条农户方言查询。"""
        return [self.parse_query(item) for item in raw_queries]

    def extract_span_evidence(self, view: NormalizedQueryView) -> list[dict[str, object]]:
        """生成面向审计单的原文偏移对照证据列表。"""
        evidence: list[dict[str, object]] = []
        for tok in view.tokens:
            evidence.append(
                {
                    "raw_slice": view.raw_query[tok.orig_start:tok.orig_end],
                    "normalized": tok.normalized_text,
                    "category": tok.category.value,
                    "span": [tok.orig_start, tok.orig_end],
                    "rules": list(tok.applied_rules),
                }
            )
        return evidence

    @staticmethod
    def _append_unique(bucket: list[str], value: str) -> None:
        if value and value not in bucket:
            bucket.append(value)
