"""M6 农资改写束搜索服务（目录版本指纹缓存失效 + 禁推变更范围裁定失效）。

缓存键在原 ``(cleaned_query, province, zone, allowed_codes, alpha)`` 基础上追加
``edition_id``，使灰度期间主版本与灰度版本的改写缓存命名空间隔离、互不串用；
目录代际切换仍保留原有失效计数与原因 telemetry。禁推口径热更新时，由
``CacheScopeAdjudicator`` 调用 :meth:`invalidate_matching` 做别名闭包级定向
清退，或在范围不可裁定/强制保守时调用 :meth:`invalidate_all` 全量清空。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.banned_seed_shield.contracts import ShieldAssessment
from agri_seed_query.climate_zone_router.contracts import ClimateRoutingDecision
from agri_seed_query.core import load_policy_config
from agri_seed_query.dialect_token_mapper.contracts import NormalizedQueryView

from .beam_rewriter import AgronomyBeamRewriter, normalized_beam_score, violates_no_repeat_ngram
from .cache_scope import InvalidationScope
from .contracts import CacheTelemetry, QueryExpansionPlan

# 缓存键：标准化查询、省份、生效积温带、合规允许审定号集合、长度惩罚系数、目录版本
CacheKey = tuple[str, str, str, tuple[str, ...], float, str]


@dataclass(frozen=True)
class _CachedPlanEntry:
    """单条缓存改写方案及其作用域元数据（供范围裁定匹配与审计）。"""

    plan: QueryExpansionPlan
    edition_id: str
    allowed_codes: tuple[str, ...]


class AgronomyQueryExpanderService:
    """对外提供带长度归一化束搜索、n-gram 去重与多级缓存失效的改写扩展服务。"""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        resolved_policy = policy if policy is not None else load_policy_config()
        self._rewriter = AgronomyBeamRewriter(resolved_policy)
        self._cache_capacity = int(resolved_policy.get("beam_search", {}).get("cache_capacity", 256))
        self._cache: OrderedDict[CacheKey, _CachedPlanEntry] = OrderedDict()
        self._cache_lock = threading.RLock()
        self._bound_fingerprint: str | None = None
        self._bound_edition_id: str | None = None
        self._invalidations: int = 0
        self._policy_invalidation_rounds: int = 0
        self._evicted_entry_total: int = 0
        self._last_invalidation_reason: str = ""

    @property
    def invalidation_count(self) -> int:
        """累计缓存失效轮次（目录代际切换 + 禁推范围裁定执行）。"""
        return self._invalidations

    @property
    def policy_invalidation_rounds(self) -> int:
        return self._policy_invalidation_rounds

    @property
    def evicted_entry_total(self) -> int:
        return self._evicted_entry_total

    @property
    def cache_size(self) -> int:
        with self._cache_lock:
            return len(self._cache)

    # ------------------------------------------------------------------ 版本同步

    def _sync_edition_cache(self, snapshot: CatalogEditionSnapshot) -> None:
        """检测目录版本指纹是否切换并记录代际失效事件。

        缓存键已包含 ``edition_id``，旧版本命名空间的条目不可能被新版本请求
        命中，因此代际切换不再物理清空全部缓存——旧版条目保留至 LRU 淘汰或由
        显式 :meth:`invalidate_edition` / 禁推范围裁定清退，这正是灰度期间
        “旧版查单缓存不被误伤”的基础。失效计数与原因 telemetry 保持原有契约。
        """
        with self._cache_lock:
            if self._bound_fingerprint is None:
                self._bound_fingerprint = snapshot.config_fingerprint
                self._bound_edition_id = snapshot.edition_id
                return
            if self._bound_fingerprint != snapshot.config_fingerprint:
                old_edition = self._bound_edition_id or "unknown"
                old_fp = self._bound_fingerprint[:12]
                self._invalidations += 1
                self._last_invalidation_reason = (
                    f"目录版本由 {old_edition}({old_fp}) 切换至 "
                    f"{snapshot.edition_id}({snapshot.config_fingerprint[:12]})，"
                    f"缓存按版本命名空间隔离，旧版 {old_edition} 条目保留待裁定/LRU 回收"
                )
                self._bound_fingerprint = snapshot.config_fingerprint
                self._bound_edition_id = snapshot.edition_id

    def _evict_edition_namespace_locked(self, edition_id: str) -> int:
        victims = [key for key in self._cache if key[-1] == edition_id]
        for key in victims:
            self._cache.pop(key, None)
        self._evicted_entry_total += len(victims)
        return len(victims)

    def invalidate_edition(self, edition_id: str, reason: str = "") -> int:
        """显式失效某目录版本命名空间的全部缓存（目录隔离/回滚恢复后调用）。"""
        with self._cache_lock:
            removed = self._evict_edition_namespace_locked(edition_id)
            if removed:
                self._invalidations += 1
            self._last_invalidation_reason = reason or (
                f"目录版本 {edition_id} 已隔离/切换，失效其命名空间缓存 {removed} 条"
            )
            return removed

    # ------------------------------------------------------------------ 范围裁定失效

    @staticmethod
    def _key_matches_scope(key: CacheKey, scope: InvalidationScope) -> bool:
        cleaned_query, province, zone, allowed_codes, _alpha, edition_id = key

        # 1) 版本边界：声明版本严格匹配；scope 含 "*" 哨兵表示全版本（含未来版本）。
        if scope.edition_ids and "*" not in scope.edition_ids:
            if edition_id not in scope.edition_ids:
                return False

        # 2) 管控上下文边界：规则限定省份/积温带时，仅清退同上下文缓存（跨区不受影响）。
        if scope.provinces and "*" not in scope.provinces:
            if province not in scope.provinces:
                return False
        if scope.zones and "*" not in scope.zones:
            if zone not in scope.zones:
                return False

        # 3) 精确通道：缓存条目当时的合规允许审定号与受影响品种闭包相交。
        if set(allowed_codes) & set(scope.approval_codes):
            return True

        # 4) 别名词面通道：cleaned_query 包含闭包内任一方言别名/标准名
        #    （casefold 兼容 XY335 等 ASCII 别名大小写差异），兜住别名入口漏网。
        if scope.alias_terms:
            haystack = cleaned_query.casefold()
            for term in scope.alias_terms:
                term_text = str(term).strip()
                if term_text and term_text.casefold() in haystack:
                    return True
        return False

    @staticmethod
    def _key_summary(key: CacheKey) -> dict[str, Any]:
        cleaned_query, province, zone, allowed_codes, alpha, edition_id = key
        return {
            "edition_id": edition_id,
            "cleaned_query": cleaned_query,
            "province": province,
            "thermal_zone": zone,
            "allowed_codes": list(allowed_codes),
            "alpha": alpha,
        }

    def invalidate_matching(self, scope: InvalidationScope) -> tuple[int, list[dict[str, Any]]]:
        """按裁定范围定向清退缓存，返回 ``(清退条数, 被清退条目摘要)``。"""
        with self._cache_lock:
            victims = [key for key in self._cache if self._key_matches_scope(key, scope)]
            summaries = [self._key_summary(key) for key in victims]
            for key in victims:
                self._cache.pop(key, None)
            if victims:
                self._invalidations += 1
                self._policy_invalidation_rounds += 1
                self._evicted_entry_total += len(victims)
                self._last_invalidation_reason = (
                    f"禁推口径变更裁定定向失效 {len(victims)} 条缓存：{scope.reason}"
                )
            return len(victims), summaries

    def invalidate_all(self, reason: str = "") -> tuple[int, list[dict[str, Any]]]:
        """全量清空缓存（范围不可裁定或策略强制保守时的兜底）。"""
        with self._cache_lock:
            keys = list(self._cache.keys())
            summaries = [self._key_summary(key) for key in keys]
            removed = len(keys)
            self._cache.clear()
            self._invalidations += 1
            self._policy_invalidation_rounds += 1
            self._evicted_entry_total += removed
            self._last_invalidation_reason = reason or "禁推口径变更范围不可裁定，已全量作废改写缓存"
            return removed, summaries

    def cache_entries_summary(self) -> list[dict[str, Any]]:
        """导出当前缓存条目作用域摘要，供测试、健康探针与失效审计核验。"""
        with self._cache_lock:
            return [self._key_summary(key) for key in self._cache]

    def cache_keys(self) -> tuple[CacheKey, ...]:
        with self._cache_lock:
            return tuple(self._cache.keys())

    # ------------------------------------------------------------------ 改写主流程

    def expand_query(
        self,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        routing: ClimateRoutingDecision,
        shield: ShieldAssessment,
        alpha_override: float | None = None,
    ) -> QueryExpansionPlan:
        """执行改写扩展；命中同版本同口径缓存则复用，版本/管控变更按裁定失效重算。"""
        self._sync_edition_cache(snapshot)
        alpha = self._rewriter.length_penalty_alpha if alpha_override is None else float(alpha_override)
        cache_key: CacheKey = (
            query_view.cleaned_query,
            routing.province,
            routing.resolved_zone_id,
            shield.allowed_codes,
            round(alpha, 4),
            snapshot.edition_id,
        )

        with self._cache_lock:
            cached_entry = self._cache.get(cache_key)
            if cached_entry is not None:
                self._cache.move_to_end(cache_key)
                cached = cached_entry.plan
                telemetry = CacheTelemetry(
                    active_edition_id=snapshot.edition_id,
                    active_fingerprint=snapshot.config_fingerprint,
                    cache_hit=True,
                    cache_size=len(self._cache),
                    total_invalidations=self._invalidations,
                    last_invalidation_reason=self._last_invalidation_reason,
                )
                return self._wrap_plan(cached, telemetry)

        plan = self._rewriter.expand(
            query_view=query_view,
            snapshot=snapshot,
            routing=routing,
            shield=shield,
            alpha_override=alpha,
        )
        with self._cache_lock:
            self._cache[cache_key] = _CachedPlanEntry(
                plan=plan,
                edition_id=snapshot.edition_id,
                allowed_codes=shield.allowed_codes,
            )
            while len(self._cache) > self._cache_capacity:
                self._cache.popitem(last=False)
            cache_size = len(self._cache)

        telemetry = CacheTelemetry(
            active_edition_id=snapshot.edition_id,
            active_fingerprint=snapshot.config_fingerprint,
            cache_hit=False,
            cache_size=cache_size,
            total_invalidations=self._invalidations,
            last_invalidation_reason=self._last_invalidation_reason,
        )
        return self._wrap_plan(plan, telemetry)

    @staticmethod
    def _wrap_plan(plan: QueryExpansionPlan, telemetry: CacheTelemetry) -> QueryExpansionPlan:
        """用本次请求的最新 telemetry 包装不可变计划（缓存命中时不携带旧统计）。"""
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
