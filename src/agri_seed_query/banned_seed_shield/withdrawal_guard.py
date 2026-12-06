"""跨区禁推与撤销审定显式优先级拦截及空命中安全评测引擎。"""

from __future__ import annotations

from typing import Any, Sequence

from agri_seed_query.approval_catalog_ver.contracts import (
    CatalogEditionSnapshot,
    CatalogVarietyRecord,
)
from agri_seed_query.crop_variety_equivalents.contracts import AliasResolutionResult

from .contracts import (
    BanRuleRecord,
    EmptySafeEvalMetrics,
    ShieldAction,
    ShieldAssessment,
    VarietyShieldVerdict,
)

DEFAULT_PRIORITY_WEIGHTS: dict[str, int] = {
    "REVOKED_NATIONAL": 100,
    "PROVINCIAL_BAN": 80,
    "THERMAL_ZONE_OUT_OF_BOUNDS": 60,
    "TRIAL_ONLY_WARNING": 30,
    "APPROVED_ALLOW": 10,
}

RULE_TYPE_TO_ACTION: dict[str, ShieldAction] = {
    "REVOKED_NATIONAL": ShieldAction.BLOCK_REVOKED,
    "PROVINCIAL_BAN": ShieldAction.BLOCK_PROVINCIAL_BAN,
    "THERMAL_ZONE_OUT_OF_BOUNDS": ShieldAction.BLOCK_OUT_OF_ZONE,
    "TRIAL_ONLY_WARNING": ShieldAction.WARN_TRIAL_ONLY,
    "APPROVED_ALLOW": ShieldAction.ALLOW,
}


def parse_ban_rule(raw: dict[str, Any]) -> BanRuleRecord:
    """将单条区域禁推规则 JSON 解析为不可变规则记录（运行期热更新复用）。"""
    rule_type = str(raw["rule_type"]).strip().upper()
    default_prio = DEFAULT_PRIORITY_WEIGHTS.get(rule_type, 10)
    return BanRuleRecord(
        rule_id=str(raw["rule_id"]).strip(),
        edition_scope=tuple(str(e).strip() for e in raw.get("edition_scope", ("*",))),
        approval_code=str(raw["approval_code"]).strip(),
        canonical_name=str(raw["canonical_name"]).strip(),
        rule_type=rule_type,
        priority=int(raw.get("priority", default_prio)),
        provinces=tuple(str(p).strip() for p in raw.get("provinces", ("*",))),
        zones=tuple(str(z).strip() for z in raw.get("zones", ("*",))),
        reason=str(raw.get("reason", "")).strip(),
    )


def parse_ban_rules(schedule_payload: dict[str, Any]) -> tuple[BanRuleRecord, ...]:
    """将区域禁推清单 JSON 解析为不可变规则元组。"""
    records: list[BanRuleRecord] = []
    for raw in schedule_payload.get("rules", []):
        records.append(parse_ban_rule(raw))
    return tuple(records)


def rule_edition_in_scope(rule: BanRuleRecord, edition_id: str) -> bool:
    """判断规则的声明目录版本范围是否覆盖指定版本（``*`` 表示全版本）。"""
    return "*" in rule.edition_scope or edition_id in rule.edition_scope


def evaluate_empty_safe_metrics(
    recommended_codes: Sequence[str],
    relevant_codes: Sequence[str],
    total_candidates: int,
    blocked_count: int,
    k: int = 5,
) -> EmptySafeEvalMetrics:
    """计算支持空命中与零分母的安全检索/拦截评测指标。"""
    allowed_count = len(recommended_codes)
    top_k = list(recommended_codes[: max(k, 1)])
    relevant_set = set(relevant_codes)
    empty_hit = allowed_count == 0

    if total_candidates <= 0:
        block_rate = 0.0
    else:
        block_rate = blocked_count / float(total_candidates)

    if not top_k:
        precision = 0.0
        recall = 0.0
        mrr = 0.0
        fallback_mode = "BLOCKED_ALL_CANDIDATES" if blocked_count > 0 else "EMPTY_SAFE_FALLBACK"
    else:
        hits = [code for code in top_k if code in relevant_set]
        precision = len(hits) / float(len(top_k))
        recall = (len(hits) / float(len(relevant_set))) if relevant_set else 0.0
        mrr = 0.0
        for rank, code in enumerate(top_k, 1):
            if code in relevant_set:
                mrr = 1.0 / float(rank)
                break
        fallback_mode = "NORMAL_SERVED"

    return EmptySafeEvalMetrics(
        total_candidates=total_candidates,
        allowed_count=allowed_count,
        blocked_count=blocked_count,
        empty_hit=empty_hit,
        precision_at_k=round(precision, 4),
        recall_at_k=round(recall, 4),
        mrr=round(mrr, 4),
        block_rate=round(block_rate, 4),
        fallback_mode=fallback_mode,
    )


class WithdrawalGuardEngine:
    """按显式优先级权重裁决跨区禁推/撤销审定冲突并输出阻断单。"""

    def __init__(
        self,
        rules: Sequence[BanRuleRecord],
        priority_weights: dict[str, int] | None = None,
    ) -> None:
        self._rules = tuple(rules)
        self._priority_weights = dict(DEFAULT_PRIORITY_WEIGHTS)
        if priority_weights:
            for key, val in priority_weights.items():
                self._priority_weights[str(key).upper()] = int(val)

    def _rule_matches_context(
        self,
        rule: BanRuleRecord,
        edition_id: str,
        approval_code: str,
        province: str,
        thermal_zone: str,
    ) -> bool:
        if rule.approval_code != approval_code:
            return False
        if "*" not in rule.edition_scope and edition_id not in rule.edition_scope:
            return False
        prov_match = "*" in rule.provinces or province in rule.provinces
        zone_match = "*" in rule.zones or thermal_zone in rule.zones
        return prov_match and zone_match

    def _collect_synthetic_catalog_rules(
        self,
        variety: CatalogVarietyRecord,
        edition_id: str,
        province: str,
        thermal_zone: str,
    ) -> list[BanRuleRecord]:
        """从审定目录本身派生撤销审定与超出适宜种植区规则，与显式清单共同参与优先级竞争。"""
        derived: list[BanRuleRecord] = []
        if variety.status == "REVOKED":
            derived.append(
                BanRuleRecord(
                    rule_id=f"CAT-REVOKED-{variety.approval_code}",
                    edition_scope=(edition_id,),
                    approval_code=variety.approval_code,
                    canonical_name=variety.canonical_name,
                    rule_type="REVOKED_NATIONAL",
                    priority=self._priority_weights["REVOKED_NATIONAL"],
                    provinces=("*",),
                    zones=("*",),
                    reason=f"审定目录 {edition_id} 标记品种 {variety.canonical_name} 已撤销审定",
                )
            )
        if thermal_zone not in variety.approved_zones:
            derived.append(
                BanRuleRecord(
                    rule_id=f"CAT-OUTZONE-{variety.approval_code}-{thermal_zone}",
                    edition_scope=(edition_id,),
                    approval_code=variety.approval_code,
                    canonical_name=variety.canonical_name,
                    rule_type="THERMAL_ZONE_OUT_OF_BOUNDS",
                    priority=self._priority_weights["THERMAL_ZONE_OUT_OF_BOUNDS"],
                    provinces=(province,),
                    zones=(thermal_zone,),
                    reason=(
                        f"品种 {variety.canonical_name} 审定适宜区为 {','.join(variety.approved_zones)}，"
                        f"禁止跨区推广至 {thermal_zone}"
                    ),
                )
            )
        else:
            derived.append(
                BanRuleRecord(
                    rule_id=f"CAT-ALLOW-{variety.approval_code}",
                    edition_scope=(edition_id,),
                    approval_code=variety.approval_code,
                    canonical_name=variety.canonical_name,
                    rule_type="APPROVED_ALLOW",
                    priority=self._priority_weights["APPROVED_ALLOW"],
                    provinces=(province,),
                    zones=(thermal_zone,),
                    reason=f"审定目录 {edition_id} 适宜区校验通过",
                )
            )
        return derived

    def evaluate_variety(
        self,
        variety: CatalogVarietyRecord,
        edition_id: str,
        province: str,
        thermal_zone: str,
        suggested_replacement: str | None = None,
    ) -> VarietyShieldVerdict:
        """对单个品种收集全部命中规则，按显式优先级降序裁决（杜绝按列表顺序覆盖，）。"""
        matched = [
            rule
            for rule in self._rules
            if self._rule_matches_context(rule, edition_id, variety.approval_code, province, thermal_zone)
        ]
        matched.extend(
            self._collect_synthetic_catalog_rules(variety, edition_id, province, thermal_zone)
        )

        # 严格按 (priority DESC, rule_id ASC) 显式优先级排序，高优先级阻断恒胜低优先级放行
        matched.sort(key=lambda r: (-self._effective_priority(r), r.rule_id))
        winner = matched[0]
        action = RULE_TYPE_TO_ACTION.get(winner.rule_type, ShieldAction.BLOCK_OUT_OF_ZONE)
        is_blocked = action in {
            ShieldAction.BLOCK_REVOKED,
            ShieldAction.BLOCK_PROVINCIAL_BAN,
            ShieldAction.BLOCK_OUT_OF_ZONE,
        }

        return VarietyShieldVerdict(
            approval_code=variety.approval_code,
            canonical_name=variety.canonical_name,
            action=action,
            is_blocked=is_blocked,
            winning_rule_id=winner.rule_id,
            winning_rule_type=winner.rule_type,
            winning_priority=self._effective_priority(winner),
            matched_rule_ids=tuple(r.rule_id for r in matched),
            reason=winner.reason,
            suggested_replacement=suggested_replacement if is_blocked else None,
        )

    def _effective_priority(self, rule: BanRuleRecord) -> int:
        return max(rule.priority, self._priority_weights.get(rule.rule_type, rule.priority))

    def assess_candidates(
        self,
        snapshot: CatalogEditionSnapshot,
        candidate_codes: Sequence[str],
        province: str,
        thermal_zone: str,
        resolutions: Sequence[AliasResolutionResult] = (),
        relevant_codes: Sequence[str] | None = None,
    ) -> ShieldAssessment:
        """批量评审候选品种，产出放行列表、禁推阻断单与空命中安全评测指标。"""
        variety_map = snapshot.variety_by_code()
        replacement_hint = {
            res.approval_code: res.resolved_replacement_name
            for res in resolutions
            if res.approval_code and res.resolved_replacement_name
        }

        seen: set[str] = set()
        verdicts: list[VarietyShieldVerdict] = []
        allowed: list[str] = []
        blocked: list[VarietyShieldVerdict] = []
        warnings: list[VarietyShieldVerdict] = []

        for code in candidate_codes:
            if code in seen or code not in variety_map:
                continue
            seen.add(code)
            verdict = self.evaluate_variety(
                variety=variety_map[code],
                edition_id=snapshot.edition_id,
                province=province,
                thermal_zone=thermal_zone,
                suggested_replacement=replacement_hint.get(code),
            )
            verdicts.append(verdict)
            if verdict.is_blocked:
                blocked.append(verdict)
            else:
                allowed.append(code)
                if verdict.action == ShieldAction.WARN_TRIAL_ONLY:
                    warnings.append(verdict)

        ref_codes = list(relevant_codes) if relevant_codes is not None else list(allowed)
        metrics = evaluate_empty_safe_metrics(
            recommended_codes=allowed,
            relevant_codes=ref_codes,
            total_candidates=len(verdicts),
            blocked_count=len(blocked),
        )

        if metrics.empty_hit and blocked:
            advisory = "全部候选品种均命中禁推或撤销审定阻断规则，已阻断展示，请联系县级农技推广站核选替代审定品种。"
        elif metrics.empty_hit:
            advisory = "未检索到符合本种植区审定目录的合法候选品种，已安全降级为空命中提示。"
        elif warnings:
            advisory = "部分放行品种处于引种备案试种期，须在搜索结果显眼位置展示试种警示。"
        else:
            advisory = "候选品种全部通过当前审定目录合规与跨区种植校验。"

        return ShieldAssessment(
            edition_id=snapshot.edition_id,
            province=province,
            thermal_zone=thermal_zone,
            allowed_codes=tuple(allowed),
            blocked_verdicts=tuple(blocked),
            warning_verdicts=tuple(warnings),
            all_verdicts=tuple(verdicts),
            eval_metrics=metrics,
            advisory_message=advisory,
        )
