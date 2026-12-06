"""农户方言、错别字与熟期缩写带原文字符偏移的切分与标准化引擎。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .contracts import DialectSpanToken, SpanAlignmentCheck, TokenCategory

ZERO_WIDTH_CHARS = frozenset({
    "\u200b", "\u200c", "\u200d", "\ufeff", "\u2060", "\u00ad",
})

PUNCT_SEPARATORS = frozenset({
    " ", "\t", "\n", "\r", "\u3000", "-", "－", "—", "_", "/", ",", "，", "、", "|", "+",
})

CN_DIGIT_MAP: dict[str, str] = {
    "零": "0",
    "〇": "0",
    "一": "1",
    "二": "2",
    "两": "2",
    "三": "3",
    "四": "4",
    "五": "5",
    "六": "6",
    "七": "7",
    "八": "8",
    "九": "9",
}

TYPO_REWRITE_RULES: tuple[tuple[str, str, str], ...] = (
    ("先育", "先玉", "typo:先育->先玉"),
    ("鲜玉", "先玉", "typo:鲜玉->先玉"),
    ("郑丹", "郑单", "typo:郑丹->郑单"),
    ("正单", "郑单", "typo:正单->郑单"),
    ("登海陆", "登海6", "typo:登海陆->登海6"),
    ("华站", "华占", "typo:华站->华占"),
    ("晶两优华站", "晶两优华占", "typo:华站->华占"),
    ("济卖", "济麦", "typo:济卖->济麦"),
    ("得美亚", "德美亚", "typo:得美亚->德美亚"),
    ("农达", "农大", "typo:农达->农大"),
)

MATURITY_ABBREV_MAP: dict[str, str] = {
    "极早": "极早熟",
    "极早熟": "极早熟",
    "早熟": "早熟",
    "中早": "中早熟",
    "中早熟": "中早熟",
    "中熟": "中熟",
    "中晚": "中晚熟",
    "中晚熟": "中晚熟",
    "晚熟": "晚熟",
    "半冬": "半冬性",
    "半冬性": "半冬性",
    "中稻": "中稻",
    "晚稻": "晚稻",
}

TRAIT_LEXICON: dict[str, str] = {
    "耐密": "耐密",
    "密植": "耐密",
    "抗倒": "抗倒",
    "抗倒伏": "抗倒",
    "高产": "高产",
    "稳产": "稳产",
    "抗瘟": "抗瘟",
    "抗稻瘟": "抗瘟",
    "抗锈": "抗锈",
    "抗茎腐": "抗茎腐",
    "抗寒": "抗寒",
    "耐低温": "耐低温",
    "脱水快": "脱水快",
    "机收": "机收",
    "大穗": "大穗",
    "香稻": "香稻",
    "优质": "优质",
    "抗丝黑穗": "抗丝黑穗",
}

CROP_LEXICON: dict[str, str] = {
    "玉米种": "玉米",
    "玉米": "玉米",
    "包谷": "玉米",
    "棒子": "玉米",
    "水稻": "水稻",
    "稻谷": "水稻",
    "小麦": "小麦",
    "麦种": "小麦",
    "大豆": "大豆",
}

VARIETY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:先玉|郑单|登海|京科|济麦|农大)\d{2,4}号?"),
    re.compile(r"(?:德美亚)\d+号?"),
    re.compile(r"(?:老先玉|新先玉|大棒335|老958|白轴958|红轴605|小德美亚|老济麦|老农大108|海南晚占|琼香晚占|晶两优华占|华占稻|晶两优)"),
    re.compile(r"(?:环测玉[A-Z])"),
    re.compile(r"(?:XY|ZD|DH|JM|JK|ND|DMY)\d{1,4}", re.IGNORECASE),
    re.compile(r"(?:JLYHZ|QXWZ)", re.IGNORECASE),
)

CN_NUMBER_SEQ_RE = re.compile(r"[零〇一二三四五六七八九]{2,4}")
CN_SINGLE_UNIT_RE = re.compile(r"(?<=德美亚)[一二三四五六七八九](?=号?)")


@dataclass(frozen=True)
class IndexedChar:
    """记录单个归一化字符对应的原始字符串起止偏移。"""

    char: str
    orig_start: int
    orig_end: int
    folded_fullwidth: bool


class DialectSpanNormalizer:
    """保留精确原文偏移的农资方言归一化与词片切分器。"""

    def __init__(self) -> None:
        self._ordered_lexemes: list[tuple[str, str, TokenCategory]] = []
        for surface, canon in sorted(MATURITY_ABBREV_MAP.items(), key=lambda item: -len(item[0])):
            self._ordered_lexemes.append((surface, canon, TokenCategory.MATURITY))
        for surface, canon in sorted(TRAIT_LEXICON.items(), key=lambda item: -len(item[0])):
            self._ordered_lexemes.append((surface, canon, TokenCategory.TRAIT))
        for surface, canon in sorted(CROP_LEXICON.items(), key=lambda item: -len(item[0])):
            self._ordered_lexemes.append((surface, canon, TokenCategory.CROP))

    def normalize_with_offsets(self, raw_query: str) -> tuple[list[IndexedChar], int, int]:
        """逐字符执行零宽清理与 NFKC 全半角折叠，同时保留每个输出字符的原文偏移区间。"""
        indexed: list[IndexedChar] = []
        zero_width_removed = 0
        fullwidth_folded = 0

        for idx, ch in enumerate(raw_query):
            if ch in ZERO_WIDTH_CHARS:
                zero_width_removed += 1
                continue
            folded = unicodedata.normalize("NFKC", ch)
            was_fullwidth = folded != ch
            if was_fullwidth:
                fullwidth_folded += 1
            for out_ch in folded:
                indexed.append(
                    IndexedChar(
                        char=out_ch,
                        orig_start=idx,
                        orig_end=idx + 1,
                        folded_fullwidth=was_fullwidth,
                    )
                )
        return indexed, zero_width_removed, fullwidth_folded

    def _apply_span_preserving_rewrites(
        self,
        indexed: list[IndexedChar],
    ) -> tuple[list[IndexedChar], list[str]]:
        """在字符级索引序列上执行错别字修正与中文数字转换，不丢失原始偏移边界。"""
        current = list(indexed)
        applied_global: list[str] = []

        for wrong, right, rule_tag in TYPO_REWRITE_RULES:
            text = "".join(item.char for item in current)
            pos = text.find(wrong)
            while pos != -1:
                end_pos = pos + len(wrong)
                span_start = current[pos].orig_start
                span_end = current[end_pos - 1].orig_end
                replacement = [
                    IndexedChar(char=ch, orig_start=span_start, orig_end=span_end, folded_fullwidth=False)
                    for ch in right
                ]
                current = current[:pos] + replacement + current[end_pos:]
                applied_global.append(rule_tag)
                text = "".join(item.char for item in current)
                pos = text.find(wrong, pos + len(right))

        text = "".join(item.char for item in current)
        for match in list(CN_NUMBER_SEQ_RE.finditer(text)):
            start_i, end_i = match.span()
            orig_span_chars = current[start_i:end_i]
            converted = "".join(CN_DIGIT_MAP.get(ch.char, ch.char) for ch in orig_span_chars)
            for offset, digit_ch in enumerate(converted):
                src = current[start_i + offset]
                current[start_i + offset] = IndexedChar(
                    char=digit_ch,
                    orig_start=src.orig_start,
                    orig_end=src.orig_end,
                    folded_fullwidth=src.folded_fullwidth,
                )
            applied_global.append(f"cn_digits:{match.group(0)}->{converted}")

        text = "".join(item.char for item in current)
        for match in list(CN_SINGLE_UNIT_RE.finditer(text)):
            idx_i = match.start()
            src = current[idx_i]
            digit = CN_DIGIT_MAP.get(src.char, src.char)
            current[idx_i] = IndexedChar(
                char=digit,
                orig_start=src.orig_start,
                orig_end=src.orig_end,
                folded_fullwidth=src.folded_fullwidth,
            )
            applied_global.append(f"cn_unit:{src.char}->{digit}")

        return current, applied_global

    def _span_bounds(self, indexed: list[IndexedChar], start_i: int, end_i: int) -> tuple[int, int]:
        """根据归一化切片 [start_i, end_i) 聚合出最外层原始字符闭开区间。"""
        slice_chars = indexed[start_i:end_i]
        return min(c.orig_start for c in slice_chars), max(c.orig_end for c in slice_chars)

    def segment_tokens(
        self,
        raw_query: str,
    ) -> tuple[str, list[DialectSpanToken], SpanAlignmentCheck]:
        """执行规范化、词片切分并附带逐 token 原文切片一致性核验。"""
        indexed_raw, zero_width_removed, fullwidth_folded = self.normalize_with_offsets(raw_query)
        indexed, global_rules = self._apply_span_preserving_rewrites(indexed_raw)
        cleaned_text = "".join(item.char for item in indexed)

        tokens: list[DialectSpanToken] = []
        cursor = 0
        length = len(cleaned_text)

        while cursor < length:
            if cleaned_text[cursor] in PUNCT_SEPARATORS:
                cursor += 1
                continue

            matched = False
            for pattern in VARIETY_PATTERNS:
                m = pattern.match(cleaned_text, cursor)
                if m:
                    s_i, e_i = m.span()
                    orig_s, orig_e = self._span_bounds(indexed, s_i, e_i)
                    norm_val = m.group(0).upper() if m.group(0).isascii() else m.group(0)
                    token_rules = tuple(r for r in global_rules if r.startswith(("typo:", "cn_")))
                    tokens.append(
                        DialectSpanToken(
                            raw_surface=raw_query[orig_s:orig_e],
                            normalized_text=norm_val,
                            category=TokenCategory.VARIETY_HINT,
                            orig_start=orig_s,
                            orig_end=orig_e,
                            applied_rules=token_rules,
                        )
                    )
                    cursor = e_i
                    matched = True
                    break
            if matched:
                continue

            for surface, canon, category in self._ordered_lexemes:
                if cleaned_text.startswith(surface, cursor):
                    e_i = cursor + len(surface)
                    orig_s, orig_e = self._span_bounds(indexed, cursor, e_i)
                    rules = (f"abbrev:{surface}->{canon}",) if surface != canon else ()
                    tokens.append(
                        DialectSpanToken(
                            raw_surface=raw_query[orig_s:orig_e],
                            normalized_text=canon,
                            category=category,
                            orig_start=orig_s,
                            orig_end=orig_e,
                            applied_rules=rules,
                        )
                    )
                    cursor = e_i
                    matched = True
                    break
            if matched:
                continue

            # 未知词片：连续吸收直到分隔符或已知词头
            end_i = cursor + 1
            while end_i < length and cleaned_text[end_i] not in PUNCT_SEPARATORS:
                if any(p.match(cleaned_text, end_i) for p in VARIETY_PATTERNS):
                    break
                if any(cleaned_text.startswith(surf, end_i) for surf, _, _ in self._ordered_lexemes):
                    break
                end_i += 1
            orig_s, orig_e = self._span_bounds(indexed, cursor, end_i)
            tokens.append(
                DialectSpanToken(
                    raw_surface=raw_query[orig_s:orig_e],
                    normalized_text=cleaned_text[cursor:end_i],
                    category=TokenCategory.UNKNOWN,
                    orig_start=orig_s,
                    orig_end=orig_e,
                    applied_rules=(),
                )
            )
            cursor = end_i

        mismatches: list[str] = []
        aligned_count = 0
        for tok in tokens:
            if not (0 <= tok.orig_start < tok.orig_end <= len(raw_query)):
                mismatches.append(f"越界偏移:{tok.normalized_text}[{tok.orig_start},{tok.orig_end})")
                continue
            if raw_query[tok.orig_start:tok.orig_end] != tok.raw_surface:
                mismatches.append(f"原文切片不一致:{tok.raw_surface}")
                continue
            aligned_count += 1

        check = SpanAlignmentCheck(
            total_tokens=len(tokens),
            aligned_tokens=aligned_count,
            zero_width_removed=zero_width_removed,
            fullwidth_folded=fullwidth_folded,
            all_spans_valid=(len(mismatches) == 0),
            mismatches=tuple(mismatches),
        )
        return cleaned_text.strip(), tokens, check
