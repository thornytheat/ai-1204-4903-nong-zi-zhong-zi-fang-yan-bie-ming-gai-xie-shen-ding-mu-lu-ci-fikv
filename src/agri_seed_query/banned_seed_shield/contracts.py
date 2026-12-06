"""M5 跨区禁推阻断与空命中安全评测契约模型。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class ShieldAction(str, Enum):
    """农资合规阻断处置级别。"""

    BLOCK_REVOKED = "BLOCK_REVOKED"
    BLOCK_PROVINCIAL_BAN = "BLOCK_PROVINCIAL_BAN"
    BLOCK_OUT_OF_ZONE = "BLOCK_OUT_OF_ZONE"
    WARN_TRIAL_ONLY = "WARN_TRIAL_ONLY"
    ALLOW = "ALLOW"


@dataclass(frozen=True)
class BanRuleRecord:
    """单条撤销审定、省级禁推或放行规则记录。"""

    rule_id: str
    edition_scope: tuple[str, ...]
    approval_code: str
    canonical_name: str
    rule_type: str
    priority: int
    provinces: tuple[str, ...]
    zones: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["edition_scope"] = list(self.edition_scope)
        payload["provinces"] = list(self.provinces)
        payload["zones"] = list(self.zones)
        return payload


@dataclass(frozen=True)
class VarietyShieldVerdict:
    """单个候选审定品种经显式优先级仲裁后的放行/阻断结论。"""

    approval_code: str
    canonical_name: str
    action: ShieldAction
    is_blocked: bool
    winning_rule_id: str
    winning_rule_type: str
    winning_priority: int
    matched_rule_ids: tuple[str, ...]
    reason: str
    suggested_replacement: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["action"] = self.action.value
        payload["matched_rule_ids"] = list(self.matched_rule_ids)
        return payload


@dataclass(frozen=True)
class EmptySafeEvalMetrics:
    """支持零命中/全阻断空候选集的无除零评测指标。"""

    total_candidates: int
    allowed_count: int
    blocked_count: int
    empty_hit: bool
    precision_at_k: float
    recall_at_k: float
    mrr: float
    block_rate: float
    fallback_mode: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ShieldAssessment:
    """M5 输出的整条查询跨区禁推阻断单与安全评测结果。"""

    edition_id: str
    province: str
    thermal_zone: str
    allowed_codes: tuple[str, ...]
    blocked_verdicts: tuple[VarietyShieldVerdict, ...]
    warning_verdicts: tuple[VarietyShieldVerdict, ...]
    all_verdicts: tuple[VarietyShieldVerdict, ...]
    eval_metrics: EmptySafeEvalMetrics
    advisory_message: str = ""
    # 本次裁决所使用的运行期禁推口径版本（热更新修订号与确定性指纹），
    # 使方言改写回执可回溯到“最新管控口径”。
    policy_revision: int = 0
    policy_fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "province": self.province,
            "thermal_zone": self.thermal_zone,
            "allowed_codes": list(self.allowed_codes),
            "blocked_verdicts": [v.to_dict() for v in self.blocked_verdicts],
            "warning_verdicts": [v.to_dict() for v in self.warning_verdicts],
            "all_verdicts": [v.to_dict() for v in self.all_verdicts],
            "eval_metrics": self.eval_metrics.to_dict(),
            "advisory_message": self.advisory_message,
            "policy_revision": self.policy_revision,
            "policy_fingerprint": self.policy_fingerprint,
        }
