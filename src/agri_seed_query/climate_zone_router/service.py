"""M4 积温带路由与温度校准置信拒识服务接口。"""

from __future__ import annotations

from typing import Any, Sequence

from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.core import load_policy_config
from agri_seed_query.dialect_token_mapper.contracts import NormalizedQueryView

from .contracts import ClimateRoutingDecision, ThermalZoneSpec
from .thermal_calibrator import (
    ThermalCalibratorEngine,
    shannon_entropy,
    temperature_scaled_softmax,
)


class ClimateZoneRouterService:
    """对外提供农艺积温带路由、温度缩放校准及 OOD 拒识服务。"""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        resolved_policy = policy if policy is not None else load_policy_config()
        self._engine = ThermalCalibratorEngine(resolved_policy)

    @property
    def default_temperature(self) -> float:
        return self._engine.temperature

    def list_zones(self) -> list[ThermalZoneSpec]:
        """返回已配置的全部农艺积温带规格。"""
        return list(self._engine.zones.values())

    def resolve_zone(self, province: str, requested_zone: str | None = None) -> ThermalZoneSpec:
        """解析目标省份或显式代码对应的积温带。"""
        return self._engine.resolve_zone(province=province, requested_zone=requested_zone)

    def route_and_calibrate(
        self,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        province: str,
        requested_zone: str | None = None,
        matched_approval_codes: Sequence[str] = (),
        temperature_override: float | None = None,
    ) -> ClimateRoutingDecision:
        """计算候选品种在目标种植区的温度校准概率并给出 OOD 拒识结论。"""
        return self._engine.evaluate_routing(
            query_view=query_view,
            snapshot=snapshot,
            province=province,
            requested_zone=requested_zone,
            matched_approval_codes=matched_approval_codes,
            temperature_override=temperature_override,
        )

    def calibrate_raw_logits(
        self,
        logits: Sequence[float],
        temperature: float | None = None,
    ) -> list[float]:
        """对任意未校准 logit 列表执行温度缩放校准，便于对比校准前后峰值置信度。"""
        temp = self._engine.temperature if temperature is None else temperature
        return temperature_scaled_softmax(logits, temperature=temp)

    def compare_temperature_calibration(
        self,
        logits: Sequence[float],
        calibrated_temperature: float | None = None,
    ) -> dict[str, Any]:
        """对比未校准 (T=1.0) 与温度缩放后的峰值置信度及分布熵变化（ 诊断）。"""
        temp = self._engine.temperature if calibrated_temperature is None else calibrated_temperature
        raw_probs = temperature_scaled_softmax(logits, temperature=1.0)
        cal_probs = temperature_scaled_softmax(logits, temperature=temp)
        return {
            "temperature": temp,
            "raw_top_prob": round(max(raw_probs) if raw_probs else 0.0, 4),
            "calibrated_top_prob": round(max(cal_probs) if cal_probs else 0.0, 4),
            "raw_entropy": round(shannon_entropy(raw_probs), 4),
            "calibrated_entropy": round(shannon_entropy(cal_probs), 4),
        }

    def inspect_zone_coverage(
        self,
        snapshot: CatalogEditionSnapshot,
        zone_id: str,
    ) -> list[str]:
        """列出当前审定目录在指定积温带内允许推广的审定品种编号。"""
        return [
            item.approval_code
            for item in snapshot.varieties
            if item.status == "ACTIVE" and zone_id in item.approved_zones
        ]
