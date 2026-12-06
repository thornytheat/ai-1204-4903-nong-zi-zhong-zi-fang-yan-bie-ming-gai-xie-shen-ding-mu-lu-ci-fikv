"""M6 农资改写束搜索服务（含目录版本指纹变更自动缓存失效）。"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.banned_seed_shield.contracts import ShieldAssessment
from agri_seed_query.climate_zone_router.contracts import ClimateRoutingDecision
from agri_seed_query.core import load_policy_config
from agri_seed_query.dialect_token_mapper.contracts import NormalizedQueryView

from .beam_rewriter import AgronomyBeamRewriter, normalized_beam_score, violates_no_repeat_ngram
from .contracts import CacheTelemetry, QueryExpansionPlan


class AgronomyQueryExpanderService:
    """对外提供带长度归一化束搜索、n-gram 去重与目录版本缓存失效的改写扩展服务。"""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        resolved_policy = policy if policy is not None else load_policy_config()
        self._rewriter = AgronomyBeamRewriter(resolved_policy)
        self._cache_capacity = int(resolved_policy.get("beam_search", {}).get("cache_capacity", 256))
        self._cache: OrderedDict[tuple[str, str, str, tuple[str, ...], float], QueryExpansionPlan] = OrderedDict()
        self._bound_fingerprint: str | None = None
        self._bound_edition_id: str | None = None
        self._invalidations: int = 0
        self._last_invalidation_reason: str = ""

    @property
    def invalidation_count(self) -> int:
        return self._invalidations

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    def _sync_edition_cache(self, snapshot: CatalogEditionSnapshot) -> None:
        """检测审定目录版本指纹是否切换；一旦变更立即清空全部旧版改写缓存。"""
        if self._bound_fingerprint is None:
            self._bound_fingerprint = snapshot.config_fingerprint
            self._bound_edition_id = snapshot.edition_id
            return
        if self._bound_fingerprint != snapshot.config_fingerprint:
            old_edition = self._bound_edition_id or "unknown"
            old_fp = self._bound_fingerprint[:12]
            self._cache.clear()
            self._invalidations += 1
            self._last_invalidation_reason = (
                f"目录版本由 {old_edition}({old_fp}) 切换至 "
                f"{snapshot.edition_id}({snapshot.config_fingerprint[:12]})，已失效旧缓存"
            )
            self._bound_fingerprint = snapshot.config_fingerprint
            self._bound_edition_id = snapshot.edition_id

    def expand_query(
        self,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        routing: ClimateRoutingDecision,
        shield: ShieldAssessment,
        alpha_override: float | None = None,
    ) -> QueryExpansionPlan:
        """执行改写扩展；命中同指纹缓存则复用，目录版本变更自动失效重算。"""
        self._sync_edition_cache(snapshot)
        alpha = self._rewriter.length_penalty_alpha if alpha_override is None else float(alpha_override)
        cache_key = (
            query_view.cleaned_query,
            routing.province,
            routing.resolved_zone_id,
            shield.allowed_codes,
            round(alpha, 4),
        )

        if cache_key in self._cache:
            cached = self._cache.pop(cache_key)
            self._cache[cache_key] = cached
            telemetry = CacheTelemetry(
                active_edition_id=snapshot.edition_id,
                active_fingerprint=snapshot.config_fingerprint,
                cache_hit=True,
                cache_size=len(self._cache),
                total_invalidations=self._invalidations,
                last_invalidation_reason=self._last_invalidation_reason,
            )
            return QueryExpansionPlan(
                edition_id=cached.edition_id,
                edition_fingerprint=cached.edition_fingerprint,
                beam_width=cached.beam_width,
                length_penalty_alpha=cached.length_penalty_alpha,
                no_repeat_ngram_size=cached.no_repeat_ngram_size,
                candidates=cached.candidates,
                deduped_suppressed=cached.deduped_suppressed,
                ngram_suppressed=cached.ngram_suppressed,
                cache_telemetry=telemetry,
            )

        plan = self._rewriter.expand(
            query_view=query_view,
            snapshot=snapshot,
            routing=routing,
            shield=shield,
            alpha_override=alpha,
        )
        self._cache[cache_key] = plan
        while len(self._cache) > self._cache_capacity:
            self._cache.popitem(last=False)

        telemetry = CacheTelemetry(
            active_edition_id=snapshot.edition_id,
            active_fingerprint=snapshot.config_fingerprint,
            cache_hit=False,
            cache_size=len(self._cache),
            total_invalidations=self._invalidations,
            last_invalidation_reason=self._last_invalidation_reason,
        )
        return QueryExpansionPlan(
            edition_id=plan.edition_id,
            edition_fingerprint=plan.edition_fingerprint,
            beam_width=plan.beam_width,
            length_penalty_alpha=plan.length_penalty_alpha,
            no_repeat_ngram_size=plan.no_repeat_ngram_size,
            candidates=plan.candidates,
            deduped_suppressed=plan.deduped_suppressed,
            ngram_suppressed=plan.ngram_suppressed,
            cache_telemetry=telemetry,
        )

    @staticmethod
    def score_sequence(raw_log_prob: float, seq_len: int, alpha: float) -> tuple[float, float]:
        """暴露长度惩罚归一化打分函数用于单测直接验证短句偏置消除。"""
        return normalized_beam_score(raw_log_prob, seq_len, alpha)

    @staticmethod
    def check_ngram_blocked(tokens: tuple[str, ...], next_token: str, n: int = 2) -> bool:
        """暴露 n-gram 重复检测函数用于单测验证阻塞边界。"""
        return violates_no_repeat_ngram(tokens, next_token, n)
