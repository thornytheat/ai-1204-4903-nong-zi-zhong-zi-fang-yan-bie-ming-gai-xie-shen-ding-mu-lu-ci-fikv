"""M5 跨区禁推品种阻断与空命中安全评测服务门面。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Sequence

from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.approval_catalog_ver.service import ApprovalCatalogService
from agri_seed_query.core import load_policy_config
from agri_seed_query.crop_variety_equivalents.contracts import AliasResolutionResult

from .contracts import BanRuleRecord, EmptySafeEvalMetrics, ShieldAssessment
from .withdrawal_guard import (
    WithdrawalGuardEngine,
    evaluate_empty_safe_metrics,
    parse_ban_rules,
)

DEFAULT_SCHEDULE_REL = Path("sample_data/regional_ban_schedule.json")


class BannedSeedShieldService:
    """结合当前生效审定目录与区域禁推清单，执行跨区阻断仲裁与空命中安全评测。"""

    def __init__(
        self,
        catalog_service: ApprovalCatalogService | None = None,
        schedule_path: str | Path | None = None,
        rules: Sequence[BanRuleRecord] | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._catalog_service = catalog_service
        resolved_policy = policy if policy is not None else load_policy_config()
        priority_weights = resolved_policy.get("shield_priority")

        if rules is not None:
            loaded_rules = tuple(rules)
        else:
            path = self._resolve_schedule_path(schedule_path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            loaded_rules = parse_ban_rules(payload)

        self._rules = loaded_rules
        self._engine = WithdrawalGuardEngine(
            rules=loaded_rules,
            priority_weights=priority_weights,
        )

    @staticmethod
    def _resolve_schedule_path(schedule_path: str | Path | None) -> Path:
        if schedule_path is not None:
            candidate = Path(schedule_path)
        else:
            env_val = os.environ.get("AGRI_SEED_BAN_SCHEDULE")
            if env_val:
                candidate = Path(env_val)
            else:
                candidate = Path(__file__).resolve().parents[3] / DEFAULT_SCHEDULE_REL
        if not candidate.is_file():
            raise FileNotFoundError(f"区域禁推清单文件不存在：{candidate}")
        return candidate

    @property
    def rules(self) -> tuple[BanRuleRecord, ...]:
        return self._rules

    def screen_candidates(
        self,
        candidate_codes: Sequence[str],
        province: str,
        thermal_zone: str,
        snapshot: CatalogEditionSnapshot | None = None,
        resolutions: Sequence[AliasResolutionResult] = (),
        relevant_codes: Sequence[str] | None = None,
        routing_key: str | None = None,
    ) -> ShieldAssessment:
        """按当前生效审定目录与区域禁推优先级，输出阻断单与允许列表。"""
        active_snapshot = snapshot
        if active_snapshot is None:
            if self._catalog_service is None:
                raise ValueError("未提供 snapshot 且未绑定 ApprovalCatalogService")
            active_snapshot = self._catalog_service.get_active_edition(routing_key=routing_key)

        return self._engine.assess_candidates(
            snapshot=active_snapshot,
            candidate_codes=candidate_codes,
            province=province,
            thermal_zone=thermal_zone,
            resolutions=resolutions,
            relevant_codes=relevant_codes,
        )

    def evaluate_batch_metrics(
        self,
        recommended_codes: Sequence[str],
        relevant_codes: Sequence[str],
        total_candidates: int,
        blocked_count: int,
        k: int = 5,
    ) -> EmptySafeEvalMetrics:
        """显式暴露空命中安全评测接口，用于离线回归测试空候选集指标。"""
        return evaluate_empty_safe_metrics(
            recommended_codes=recommended_codes,
            relevant_codes=relevant_codes,
            total_candidates=total_candidates,
            blocked_count=blocked_count,
            k=k,
        )
