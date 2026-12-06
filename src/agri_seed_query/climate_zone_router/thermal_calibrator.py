"""积温带适宜性评分、温度缩放概率校准与 OOD 拒识引擎。"""

from __future__ import annotations

import math
from typing import Any, Sequence

from agri_seed_query.approval_catalog_ver.contracts import (
    CatalogEditionSnapshot,
    CatalogVarietyRecord,
)
from agri_seed_query.dialect_token_mapper.contracts import NormalizedQueryView

from .contracts import (
    CalibratedCandidateScore,
    ClimateRoutingDecision,
    RoutingStatus,
    ThermalZoneSpec,
)


def parse_thermal_zones(policy: dict[str, Any]) -> dict[str, ThermalZoneSpec]:
    """从策略配置解析积温带参数字典。"""
    zones: dict[str, ThermalZoneSpec] = {}
    for zone_id, cfg in policy.get("thermal_zones", {}).items():
        gdd_range = cfg.get("gdd_range_c", [2400, 3000])
        zones[zone_id] = ThermalZoneSpec(
            zone_id=zone_id,
            label=str(cfg.get("label", zone_id)),
            provinces=tuple(str(p) for p in cfg.get("provinces", ())),
            gdd_min_c=float(gdd_range[0]),
            gdd_max_c=float(gdd_range[1]),
        )
    return zones


def temperature_scaled_softmax(logits: Sequence[float], temperature: float) -> list[float]:
    """执行数值稳定的温度缩放 Softmax 概率校准。"""
    if temperature <= 0.0:
        raise ValueError("temperature 必须为严格正数")
    if not logits:
        return []
    scaled = [val / temperature for val in logits]
    peak = max(scaled)
    exps = [math.exp(val - peak) for val in scaled]
    denom = sum(exps)
    if denom <= 0.0:
        return [1.0 / len(logits)] * len(logits)
    return [val / denom for val in exps]


def shannon_entropy(probs: Sequence[float]) -> float:
    """计算校准后分布的香农熵（nats），高熵表示候选不确定性高。"""
    total = 0.0
    for p in probs:
        if p > 1e-12:
            total -= p * math.log(p)
    return total


class ThermalCalibratorEngine:
    """基于积温带偏差、农艺性状匹配与温度校准置信度的 OOD 拒识路由器。"""

    def __init__(self, policy: dict[str, Any]) -> None:
        temp_cfg = policy.get("temperature_scaling", {})
        self.temperature = float(temp_cfg.get("default_temperature", 1.35))
        self.min_confidence = float(temp_cfg.get("min_calibrated_confidence", 0.48))
        self.max_entropy = float(temp_cfg.get("max_predictive_entropy", 1.25))
        self.max_gdd_mismatch_c = float(temp_cfg.get("max_gdd_mismatch_c", 420.0))
        self.zones = parse_thermal_zones(policy)

    def resolve_zone(self, province: str, requested_zone: str | None = None) -> ThermalZoneSpec:
        """优先按显式积温带查找，缺失时按省份反查最匹配种植区。"""
        if requested_zone and requested_zone in self.zones:
            return self.zones[requested_zone]
        clean_prov = province.strip()
        for spec in self.zones.values():
            if clean_prov in spec.provinces:
                return spec
        # 默认兜底至黄淮海标准带
        return next(iter(self.zones.values()))

    @staticmethod
    def compute_gdd_gap(variety: CatalogVarietyRecord, zone: ThermalZoneSpec) -> float:
        """计算品种所需有效积温与目标种植区积温区间的越界差值（°C·d）。"""
        if zone.gdd_min_c <= variety.gdd_required_c <= zone.gdd_max_c:
            return 0.0
        if variety.gdd_required_c < zone.gdd_min_c:
            return zone.gdd_min_c - variety.gdd_required_c
        return variety.gdd_required_c - zone.gdd_max_c

    def _score_candidate_logit(
        self,
        variety: CatalogVarietyRecord,
        zone: ThermalZoneSpec,
        province: str,
        query_view: NormalizedQueryView,
        explicit_match_codes: set[str],
    ) -> tuple[float, float, bool, bool]:
        """计算单个审定品种在目标积温带下的未校准适宜度 logit。"""
        gdd_gap = self.compute_gdd_gap(variety, zone)
        zone_ok = zone.zone_id in variety.approved_zones
        prov_ok = province.strip() in variety.approved_provinces

        logit = 0.0
        if variety.approval_code in explicit_match_codes:
            logit += 3.6
        if query_view.crop_hints and variety.crop in query_view.crop_hints:
            logit += 0.9
        if query_view.maturity_hints and variety.maturity_tag in query_view.maturity_hints:
            logit += 0.65
        trait_overlap = len(set(query_view.trait_hints) & set(variety.traits))
        logit += 0.45 * trait_overlap

        if zone_ok:
            logit += 1.4
        else:
            logit -= 1.8
        if prov_ok:
            logit += 0.85
        else:
            logit -= 0.45

        # 积温越界惩罚：每超出 100°C·d 扣除 0.65 logit
        if gdd_gap > 0.0:
            logit -= (gdd_gap / 100.0) * 0.65

        return logit, gdd_gap, zone_ok, prov_ok

    def evaluate_routing(
        self,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        province: str,
        requested_zone: str | None,
        matched_approval_codes: Sequence[str],
        temperature_override: float | None = None,
    ) -> ClimateRoutingDecision:
        """执行温度校准评分并判定是否触发 OOD 拒识。"""
        zone = self.resolve_zone(province=province, requested_zone=requested_zone)
        temp = self.temperature if temperature_override is None else float(temperature_override)
        matched_set = set(matched_approval_codes)

        # 既无审定品种命中，又无作物/熟期/性状有效槽位 -> 未知黑话 OOD 拒识
        has_domain_signal = bool(
            matched_set
            or query_view.crop_hints
            or query_view.maturity_hints
            or query_view.trait_hints
        )
        if not has_domain_signal:
            return ClimateRoutingDecision(
                resolved_zone_id=zone.zone_id,
                province=province,
                status=RoutingStatus.OOD_REJECTED_UNKNOWN_QUERY,
                is_ood=True,
                temperature=temp,
                top_calibrated_confidence=0.0,
                predictive_entropy=0.0,
                max_gdd_gap_c=0.0,
                ranked_candidates=(),
                rejection_reasons=("查询未命中任何审定品种或已知农艺性状，触发未知黑话 OOD 拒识",),
            )

        # 若明确命中了某个品种，将其纳入重点候选并连同同作物候选构成校准竞争池
        pool: list[CatalogVarietyRecord] = []
        matched_crops = {
            v.crop for v in snapshot.varieties if v.approval_code in matched_set
        }
        target_crops = matched_crops | set(query_view.crop_hints)
        for v in snapshot.varieties:
            if not target_crops or v.crop in target_crops or v.approval_code in matched_set:
                pool.append(v)

        scored_raw: list[tuple[CatalogVarietyRecord, float, float, bool, bool]] = []
        for variety in pool:
            logit, gdd_gap, zone_ok, prov_ok = self._score_candidate_logit(
                variety=variety,
                zone=zone,
                province=province,
                query_view=query_view,
                explicit_match_codes=matched_set,
            )
            scored_raw.append((variety, logit, gdd_gap, zone_ok, prov_ok))

        # 加入一个 OOD 背景锚点 logit，防止单一候选强行 softmax 出 1.0 虚假高置信
        background_ood_logit = 1.65
        logits = [item[1] for item in scored_raw] + [background_ood_logit]
        probs = temperature_scaled_softmax(logits, temperature=temp)
        candidate_probs = probs[:-1]
        ood_background_prob = probs[-1]
        entropy = shannon_entropy(probs)

        candidates = [
            CalibratedCandidateScore(
                approval_code=rec.approval_code,
                canonical_name=rec.canonical_name,
                raw_logit=round(raw_logit, 4),
                calibrated_prob=round(prob, 4),
                gdd_gap_c=round(gdd_gap, 2),
                zone_compatible=zone_ok,
                province_compatible=prov_ok,
            )
            for (rec, raw_logit, gdd_gap, zone_ok, prov_ok), prob in zip(scored_raw, candidate_probs)
        ]
        candidates.sort(key=lambda item: (-item.calibrated_prob, item.gdd_gap_c, item.approval_code))

        # 若用户明确指名品种，重点核验指名品种是否跨积温带严重失配
        focus_candidates = [c for c in candidates if c.approval_code in matched_set]
        top_cand = focus_candidates[0] if focus_candidates else (candidates[0] if candidates else None)

        if top_cand is None:
            return ClimateRoutingDecision(
                resolved_zone_id=zone.zone_id,
                province=province,
                status=RoutingStatus.OOD_REJECTED_UNKNOWN_QUERY,
                is_ood=True,
                temperature=temp,
                top_calibrated_confidence=0.0,
                predictive_entropy=entropy,
                max_gdd_gap_c=0.0,
                ranked_candidates=(),
                rejection_reasons=("候选池为空，触发 OOD 拒识",),
            )

        reasons: list[str] = []
        if top_cand.gdd_gap_c > self.max_gdd_mismatch_c and not top_cand.zone_compatible:
            reasons.append(
                f"品种 {top_cand.canonical_name} 积温偏差 {top_cand.gdd_gap_c:.0f}°C·d "
                f"超过阈值 {self.max_gdd_mismatch_c:.0f}°C·d，跨积温带 {zone.zone_id} 拒识"
            )
            return ClimateRoutingDecision(
                resolved_zone_id=zone.zone_id,
                province=province,
                status=RoutingStatus.OOD_REJECTED_CLIMATE_MISMATCH,
                is_ood=True,
                temperature=temp,
                top_calibrated_confidence=top_cand.calibrated_prob,
                predictive_entropy=entropy,
                max_gdd_gap_c=top_cand.gdd_gap_c,
                ranked_candidates=tuple(candidates[:5]),
                rejection_reasons=tuple(reasons),
            )

        if (
            top_cand.calibrated_prob < self.min_confidence
            or ood_background_prob > 0.45
            or (entropy > self.max_entropy and not matched_set)
        ):
            reasons.append(
                f"温度校准置信度 {top_cand.calibrated_prob:.3f} < {self.min_confidence:.2f} "
                f"或 OOD 背景概率 {ood_background_prob:.3f} 偏高（熵={entropy:.3f}），拒绝强推"
            )
            return ClimateRoutingDecision(
                resolved_zone_id=zone.zone_id,
                province=province,
                status=RoutingStatus.OOD_REJECTED_LOW_CONFIDENCE,
                is_ood=True,
                temperature=temp,
                top_calibrated_confidence=top_cand.calibrated_prob,
                predictive_entropy=entropy,
                max_gdd_gap_c=top_cand.gdd_gap_c,
                ranked_candidates=tuple(candidates[:5]),
                rejection_reasons=tuple(reasons),
            )

        return ClimateRoutingDecision(
            resolved_zone_id=zone.zone_id,
            province=province,
            status=RoutingStatus.ROUTED_IN_DISTRIBUTION,
            is_ood=False,
            temperature=temp,
            top_calibrated_confidence=top_cand.calibrated_prob,
            predictive_entropy=entropy,
            max_gdd_gap_c=top_cand.gdd_gap_c,
            ranked_candidates=tuple(candidates[:5]),
            rejection_reasons=(),
        )
