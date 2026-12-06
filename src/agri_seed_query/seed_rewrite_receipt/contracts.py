"""M7 改写与跨区禁推阻断凭证台账契约数据模型。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class ReceiptVerdictStatus(str, Enum):
    """整条农资方言改写链路的最终处置凭证状态。"""

    REWRITTEN_APPROVED = "REWRITTEN_APPROVED"
    BLOCKED_REGULATORY = "BLOCKED_REGULATORY"
    REJECTED_OOD = "REJECTED_OOD"
    EMPTY_SAFE_FALLBACK = "EMPTY_SAFE_FALLBACK"
    QUARANTINED_CYCLE = "QUARANTINED_CYCLE"


@dataclass(frozen=True)
class ReceiptQueryFilter:
    """台账审计检索过滤条件。"""

    edition_id: str | None = None
    province: str | None = None
    verdict_status: str | None = None
    limit: int = 20

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReceiptLedgerStats:
    """台账聚合统计摘要。"""

    total_receipts: int
    by_status: dict[str, int]
    by_edition: dict[str, int]
    total_blocked_items: int
    total_expansions: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SeedRewriteReceipt:
    """可落盘、可回溯的审定标准品种改写方案与跨区禁推品种阻断单凭证。"""

    receipt_id: str
    query_id: str
    raw_query: str
    cleaned_query: str
    province: str
    thermal_zone: str
    edition_id: str
    edition_fingerprint: str
    verdict_status: ReceiptVerdictStatus
    span_evidence: tuple[dict[str, Any], ...]
    alias_resolutions: tuple[dict[str, Any], ...]
    routing_summary: dict[str, Any]
    shield_summary: dict[str, Any]
    expansions: tuple[dict[str, Any], ...]
    blocking_notice: str
    created_at: str
    audit_tags: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "query_id": self.query_id,
            "raw_query": self.raw_query,
            "cleaned_query": self.cleaned_query,
            "province": self.province,
            "thermal_zone": self.thermal_zone,
            "edition_id": self.edition_id,
            "edition_fingerprint": self.edition_fingerprint,
            "verdict_status": self.verdict_status.value,
            "span_evidence": list(self.span_evidence),
            "alias_resolutions": list(self.alias_resolutions),
            "routing_summary": self.routing_summary,
            "shield_summary": self.shield_summary,
            "expansions": list(self.expansions),
            "blocking_notice": self.blocking_notice,
            "created_at": self.created_at,
            "audit_tags": list(self.audit_tags),
        }
