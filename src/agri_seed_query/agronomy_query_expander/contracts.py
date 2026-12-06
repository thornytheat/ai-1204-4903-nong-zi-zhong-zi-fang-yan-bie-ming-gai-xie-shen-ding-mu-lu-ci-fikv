"""M6 农资改写束搜索扩展器契约数据模型。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class BeamExpansionCandidate:
    """单条束搜索产出的标准化农资改写候选序列。"""

    rewritten_query: str
    tokens: tuple[str, ...]
    approval_code: str
    canonical_name: str
    raw_log_prob: float
    length_penalty: float
    normalized_score: float
    ngram_blocked_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["tokens"] = list(self.tokens)
        return payload


@dataclass(frozen=True)
class CacheTelemetry:
    """改写缓存命中与版本指纹变更失效统计。"""

    active_edition_id: str
    active_fingerprint: str
    cache_hit: bool
    cache_size: int
    total_invalidations: int
    last_invalidation_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class QueryExpansionPlan:
    """M6 输出的完整审定品种改写方案与长度归一化诊断信息。"""

    edition_id: str
    edition_fingerprint: str
    beam_width: int
    length_penalty_alpha: float
    no_repeat_ngram_size: int
    candidates: tuple[BeamExpansionCandidate, ...] = field(default_factory=tuple)
    deduped_suppressed: int = 0
    ngram_suppressed: int = 0
    cache_telemetry: CacheTelemetry | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "edition_fingerprint": self.edition_fingerprint,
            "beam_width": self.beam_width,
            "length_penalty_alpha": self.length_penalty_alpha,
            "no_repeat_ngram_size": self.no_repeat_ngram_size,
            "candidates": [c.to_dict() for c in self.candidates],
            "deduped_suppressed": self.deduped_suppressed,
            "ngram_suppressed": self.ngram_suppressed,
            "cache_telemetry": self.cache_telemetry.to_dict() if self.cache_telemetry else None,
        }
