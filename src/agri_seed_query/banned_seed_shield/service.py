"""M5 跨区禁推/退出审定品种显式优先级阻断与空命中安全评测服务门面。"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Sequence

from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.approval_catalog_ver.service import ApprovalCatalogService
from agri_seed_query.core import load_policy_config
from agri_seed_query.crop_variety_equivalents.contracts import AliasResolutionResult

from .contracts import BanRuleRecord, EmptySafeEvalMetrics, ShieldAssessment
from .policy_registry import BanPolicyRegistry
from .withdrawal_guard import (
    WithdrawalGuardEngine,
    evaluate_empty_safe_metrics,
    parse_ban_rules,
)

DEFAULT_SCHEDULE_REL = Path("sample_data/regional_ban_schedule.json")


def resolve_ban_schedule_path(schedule_path: str | Path | None = None) -> Path:
    """解析区域禁推清单路径：显式参数 > ``AGRI_SEED_BAN_SCHEDULE`` 环境变量 > 仓库默认样例。"""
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


RuleProvider = Callable[[], Sequence[BanRuleRecord]]


class BannedSeedShieldService:
    """结合当前生效审定目录与区域禁推清单，执行跨区阻断仲裁与空命中安全评测。

    规则来源优先级：

    1. ``rule_provider``：运行期热更新注册表（:class:`BanPolicyRegistry`）或零参可调用对象，
       每次裁决都读取最新规则，新增/撤销省级禁推即时生效；
    2. ``rules``：调用方直接注入的静态规则元组（单元测试常用）；
    3. ``schedule_path`` / 环境变量指向的 JSON 清单（启动基线）。
    """

    def __init__(
        self,
        catalog_service: ApprovalCatalogService | None = None,
        schedule_path: str | Path | None = None,
        rules: Sequence[BanRuleRecord] | None = None,
        policy: dict[str, Any] | None = None,
        rule_provider: BanPolicyRegistry | RuleProvider | None = None,
    ) -> None:
        self._catalog_service = catalog_service
        resolved_policy = policy if policy is not None else load_policy_config()
        self._priority_weights = resolved_policy.get("shield_priority")

        self._rule_provider: RuleProvider | None = None
        self._registry: BanPolicyRegistry | None = None
        self._static_rules: tuple[BanRuleRecord, ...] | None = None

        if rule_provider is not None:
            if isinstance(rule_provider, BanPolicyRegistry):
                self._registry = rule_provider
                self._rule_provider = lambda: rule_provider.rules
            elif callable(rule_provider):
                self._rule_provider = lambda: tuple(rule_provider())
            else:  # pragma: no cover - 防御性分支
                raise TypeError("rule_provider 必须是 BanPolicyRegistry 或可调用对象")
        elif rules is not None:
            self._static_rules = tuple(rules)
        else:
            path = resolve_ban_schedule_path(schedule_path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self._static_rules = parse_ban_rules(payload)

    def _current_rules(self) -> tuple[BanRuleRecord, ...]:
        if self._rule_provider is not None:
            return tuple(self._rule_provider())
        return self._static_rules or ()

    def _build_engine(self) -> WithdrawalGuardEngine:
        return WithdrawalGuardEngine(
            rules=self._current_rules(),
            priority_weights=self._priority_weights,
        )

    @staticmethod
    def _resolve_schedule_path(schedule_path: str | Path | None) -> Path:
        # 向后兼容旧调用（历史上该静态方法为私有解析入口，测试/脚本可能引用）。
        return resolve_ban_schedule_path(schedule_path)

    @property
    def rules(self) -> tuple[BanRuleRecord, ...]:
        """当前生效规则（热更新注册表场景下反映最新口径）。"""
        return self._current_rules()

    @property
    def policy_revision(self) -> int:
        return int(self._registry.revision) if self._registry is not None else 0

    @property
    def policy_fingerprint(self) -> str:
        return str(self._registry.fingerprint) if self._registry is not None else ""

    @property
    def policy_registry(self) -> BanPolicyRegistry | None:
        """运行期热更新注册表（静态规则构造时为 None）。"""
        return self._registry

    def upsert_rule(
        self,
        rule: BanRuleRecord | dict[str, Any],
        *,
        source: str = "runtime",
    ) -> BanPolicyUpdateReport:
        """通过绑定的热更新注册表新增/更新规则（订阅者会联动缓存失效裁定）。"""
        if self._registry is None:
            raise RuntimeError("当前 Shield 服务使用静态规则或自定义 provider，未绑定 BanPolicyRegistry")
        return self._registry.upsert_rule(rule, source=source)

    def revoke_rule(
        self,
        rule_id: str,
        *,
        missing_ok: bool = False,
        source: str = "runtime",
    ) -> BanPolicyUpdateReport:
        """通过绑定的热更新注册表撤销规则。"""
        if self._registry is None:
            raise RuntimeError("当前 Shield 服务使用静态规则或自定义 provider，未绑定 BanPolicyRegistry")
        return self._registry.revoke_rule(rule_id, missing_ok=missing_ok, source=source)

    def replace_schedule(
        self,
        schedule_payload: dict[str, Any],
        *,
        source: str = "schedule",
    ) -> BanPolicyUpdateReport:
        """通过绑定的热更新注册表整单替换禁推清单。"""
        if self._registry is None:
            raise RuntimeError("当前 Shield 服务使用静态规则或自定义 provider，未绑定 BanPolicyRegistry")
        return self._registry.replace_schedule(schedule_payload, source=source)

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

        assessment = self._build_engine().assess_candidates(
            snapshot=active_snapshot,
            candidate_codes=candidate_codes,
            province=province,
            thermal_zone=thermal_zone,
            resolutions=resolutions,
            relevant_codes=relevant_codes,
        )

        # 加盖本次裁决使用的管控口径版本，使回执可追溯最新禁推口径。
        if self._registry is not None:
            assessment = replace(
                assessment,
                policy_revision=self._registry.revision,
                policy_fingerprint=self._registry.fingerprint,
            )
        return assessment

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
