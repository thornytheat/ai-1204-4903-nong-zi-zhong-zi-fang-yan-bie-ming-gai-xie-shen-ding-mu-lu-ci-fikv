"""M4 积温带路由、温度缩放校准与 OOD 拒识契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class RoutingStatus(str, Enum):
    """积温带路由与置信拒识结论。"""

    ROUTED_IN_DISTRIBUTION = "ROUTED_IN_DISTRIBUTION"
    OOD_REJECTED_LOW_CONFIDENCE = "OOD_REJECTED_LOW_CONFIDENCE"
    OOD_REJECTED_CLIMATE_MISMATCH = "OOD_REJECTED_CLIMATE_MISMATCH"
    OOD_REJECTED_UNKNOWN_QUERY = "OOD_REJECTED_UNKNOWN_QUERY"


@dataclass(frozen=True)
class ThermalZoneSpec:
    """农艺积温带参数定义。"""

    zone_id: str
    label: str
    provinces: tuple[str, ...]
    gdd_min_c: float
    gdd_max_c: float

    @property
    def gdd_midpoint_c(self) -> float:
        return (self.gdd_min_c + self.gdd_max_c) / 2.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "label": self.label,
            "provinces": list(self.provinces),
            "gdd_range_c": [self.gdd_min_c, self.gdd_max_c],
        }


@dataclass(frozen=True)
class CalibratedCandidateScore:
    """经过温度缩放后的候选审定品种适宜度得分。"""

    approval_code: str
    canonical_name: str
    raw_logit: float
    calibrated_prob: float
    gdd_gap_c: float
    zone_compatible: bool
    province_compatible: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ClimateRoutingDecision:
    """M4 输出的积温带路由与 OOD 拒识决策报告。"""

    resolved_zone_id: str
    province: str
    status: RoutingStatus
    is_ood: bool
    temperature: float
    top_calibrated_confidence: float
    predictive_entropy: float
    max_gdd_gap_c: float
    ranked_candidates: tuple[CalibratedCandidateScore, ...] = field(default_factory=tuple)
    rejection_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "resolved_zone_id": self.resolved_zone_id,
            "province": self.province,
            "status": self.status.value,
            "is_ood": self.is_ood,
            "temperature": round(self.temperature, 4),
            "top_calibrated_confidence": round(self.top_calibrated_confidence, 4),
            "predictive_entropy": round(self.predictive_entropy, 4),
            "max_gdd_gap_c": round(self.max_gdd_gap_c, 2),
            "ranked_candidates": [c.to_dict() for c in self.ranked_candidates],
            "rejection_reasons": list(self.rejection_reasons),
        }
