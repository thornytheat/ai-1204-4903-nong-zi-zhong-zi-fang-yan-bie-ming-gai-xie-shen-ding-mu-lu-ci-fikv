"""M1 方言切分与字符偏移契约数据模型。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class TokenCategory(str, Enum):
    """农资查询词片语义类别。"""

    VARIETY_HINT = "VARIETY_HINT"
    CROP = "CROP"
    MATURITY = "MATURITY"
    TRAIT = "TRAIT"
    MODIFIER = "MODIFIER"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class DialectSpanToken:
    """单个标准化词片及其精确原文字符闭开区间 [orig_start, orig_end)。"""

    raw_surface: str
    normalized_text: str
    category: TokenCategory
    orig_start: int
    orig_end: int
    applied_rules: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["category"] = self.category.value
        payload["applied_rules"] = list(self.applied_rules)
        return payload


@dataclass(frozen=True)
class SpanAlignmentCheck:
    """字符偏移一致性校对摘要（用于  回归核验）。"""

    total_tokens: int
    aligned_tokens: int
    zero_width_removed: int
    fullwidth_folded: int
    all_spans_valid: bool
    mismatches: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["mismatches"] = list(self.mismatches)
        return payload


@dataclass(frozen=True)
class NormalizedQueryView:
    """M1 输出给下游模块的标准化查询与字符溯源视图。"""

    raw_query: str
    cleaned_query: str
    tokens: tuple[DialectSpanToken, ...]
    variety_mentions: tuple[str, ...]
    crop_hints: tuple[str, ...]
    maturity_hints: tuple[str, ...]
    trait_hints: tuple[str, ...]
    alignment: SpanAlignmentCheck

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "cleaned_query": self.cleaned_query,
            "tokens": [tok.to_dict() for tok in self.tokens],
            "variety_mentions": list(self.variety_mentions),
            "crop_hints": list(self.crop_hints),
            "maturity_hints": list(self.maturity_hints),
            "trait_hints": list(self.trait_hints),
            "alignment": self.alignment.to_dict(),
        }
