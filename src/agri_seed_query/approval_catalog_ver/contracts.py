"""M3 审定目录词典版本契约与异常定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class EditionState(str, Enum):
    """审定目录版本生命周期状态。"""

    STAGED = "STAGED"
    CANARY = "CANARY"
    ACTIVE = "ACTIVE"
    ROLLED_BACK = "ROLLED_BACK"
    QUARANTINED = "QUARANTINED"


class FingerprintMismatchError(ValueError):
    """词典载荷与登记 SHA-256 指纹不一致时抛出的硬阻断异常。"""

    def __init__(self, edition_id: str, expected: str, actual: str) -> None:
        self.edition_id = edition_id
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"审定目录 {edition_id} 配置指纹校验失败：期望 {expected[:12]}，实际 {actual[:12]}"
        )


@dataclass(frozen=True)
class CatalogVarietyRecord:
    """单条国家级或省级审定品种目录记录。"""

    approval_code: str
    canonical_name: str
    crop: str
    approval_level: str
    maturity_days: int
    maturity_tag: str
    gdd_required_c: float
    approved_zones: tuple[str, ...]
    approved_provinces: tuple[str, ...]
    traits: tuple[str, ...]
    aliases: tuple[str, ...]
    parent_replacement: str | None = None
    status: str = "ACTIVE"

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["approved_zones"] = list(self.approved_zones)
        payload["approved_provinces"] = list(self.approved_provinces)
        payload["traits"] = list(self.traits)
        payload["aliases"] = list(self.aliases)
        return payload


@dataclass(frozen=True)
class CatalogEditionSnapshot:
    """向下游模块传播的不可变审定目录版本快照。"""

    edition_id: str
    edition_seq: int
    issuer: str
    effective_date: str
    config_fingerprint: str
    state: EditionState
    canary_ratio: float
    varieties: tuple[CatalogVarietyRecord, ...]
    alias_links: tuple[tuple[str, str], ...]
    replacement_edges: tuple[tuple[str, str], ...]

    def variety_by_code(self) -> dict[str, CatalogVarietyRecord]:
        return {item.approval_code: item for item in self.varieties}

    def variety_by_name(self) -> dict[str, CatalogVarietyRecord]:
        return {item.canonical_name: item for item in self.varieties}

    def to_summary(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "edition_seq": self.edition_seq,
            "issuer": self.issuer,
            "effective_date": self.effective_date,
            "config_fingerprint": self.config_fingerprint,
            "state": self.state.value,
            "canary_ratio": self.canary_ratio,
            "variety_count": len(self.varieties),
            "alias_link_count": len(self.alias_links),
            "replacement_edge_count": len(self.replacement_edges),
        }


@dataclass(frozen=True)
class FingerprintVerificationReport:
    """词典版本完整性指纹校验报告。"""

    edition_id: str
    expected_fingerprint: str
    computed_fingerprint: str
    valid: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EditionActivationReceipt:
    """版本发布、灰度切流或激活回滚操作回执。"""

    action: str
    active_edition_id: str
    canary_edition_id: str | None
    canary_ratio: float
    active_fingerprint: str
    edition_seq: int
    verified: bool
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["notes"] = list(self.notes)
        return payload
