"""带长度惩罚归一化与 n-gram 重复阻塞的农资查询改写束搜索引擎。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

from agri_seed_query.approval_catalog_ver.contracts import (
    CatalogEditionSnapshot,
    CatalogVarietyRecord,
)
from agri_seed_query.banned_seed_shield.contracts import ShieldAssessment
from agri_seed_query.climate_zone_router.contracts import ClimateRoutingDecision
from agri_seed_query.dialect_token_mapper.contracts import NormalizedQueryView

from .contracts import BeamExpansionCandidate, QueryExpansionPlan


def wu_length_penalty(seq_len: int, alpha: float) -> float:
    """Google NMT (Wu et al.) 长度惩罚因子 ((5 + L) / 6)^alpha。"""
    effective_len = max(1, seq_len)
    return math.pow((5.0 + float(effective_len)) / 6.0, alpha)


def normalized_beam_score(raw_log_prob: float, seq_len: int, alpha: float) -> tuple[float, float]:
    """对累加负对数概率执行长度惩罚归一化，消除短序列天然偏置。

    当 raw_log_prob <= 0 时，除以 ((5 + L)/6)^alpha 会减轻较长信息完整改写的累加惩罚；
    同时在 alpha > 0 下，更完整且高置信的改写不会因为词片更长而被短残缺词压制。
    """
    penalty = wu_length_penalty(seq_len, alpha)
    # 负对数概率除以 >1 的长度惩罚会使数值更接近 0（更高分），从而补偿长序列的多步累加损耗
    return raw_log_prob / penalty, penalty


def violates_no_repeat_ngram(tokens: Sequence[str], next_token: str, n: int) -> bool:
    """检测追加 next_token 后是否产生重复词或重复 n-gram。"""
    if next_token in tokens:
        return True
    if n <= 1 or len(tokens) < n - 1:
        return False
    candidate_seq = list(tokens) + [next_token]
    seen_ngrams: set[tuple[str, ...]] = set()
    for idx in range(len(candidate_seq) - n + 1):
        gram = tuple(candidate_seq[idx : idx + n])
        if gram in seen_ngrams:
            return True
        seen_ngrams.add(gram)
    return False


@dataclass(frozen=True)
class _PartialBeam:
    tokens: tuple[str, ...]
    raw_log_prob: float
    approval_code: str
    canonical_name: str
    ngram_blocked: int


class AgronomyBeamRewriter:
    """面向农资审定品种的多槽位束搜索改写器（长度归一化 + n-gram 阻塞，）。"""

    def __init__(self, policy: dict[str, Any]) -> None:
        cfg = policy.get("beam_search", {})
        self.beam_width = int(cfg.get("beam_width", 4))
        self.max_expansions = int(cfg.get("max_expansions", 5))
        self.length_penalty_alpha = float(cfg.get("length_penalty_alpha", 0.72))
        self.no_repeat_ngram_size = int(cfg.get("no_repeat_ngram_size", 2))

    def _slot_transitions(
        self,
        variety: CatalogVarietyRecord,
        query_view: NormalizedQueryView,
        zone_id: str,
        province: str,
    ) -> list[list[tuple[str, float]]]:
        """构造单个合法审定品种的多阶段改写槽位转移概率表（返回对数概率）。"""
        stage_crop = [(variety.crop, -0.12)]
        if variety.maturity_tag:
            maturity_lp = -0.15 if variety.maturity_tag in query_view.maturity_hints else -0.26
            stage_maturity = [(variety.maturity_tag, maturity_lp), ("<STOP>", -0.95)]
        else:
            stage_maturity = [("<STOP>", -0.45)]

        trait_candidates: list[tuple[str, float]] = []
        query_traits = set(query_view.trait_hints)
        for trait in variety.traits[:3]:
            lp = -0.14 if trait in query_traits else -0.28
            trait_candidates.append((trait, lp))
        # 故意注入一个可能造成重复的候选词，用于验证 n-gram 去重阻塞机制有效拦截
        trait_candidates.append((variety.canonical_name, -0.05))
        trait_candidates.append(("<STOP>", -0.68))

        zone_tag = f"{province}适种" if province in variety.approved_provinces else f"{zone_id}适种"
        stage_context = [
            (variety.approval_code, -0.18),
            (zone_tag, -0.24),
            ("<STOP>", -0.60),
        ]
        return [stage_crop, stage_maturity, trait_candidates, stage_context]

    def expand(
        self,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        routing: ClimateRoutingDecision,
        shield: ShieldAssessment,
        alpha_override: float | None = None,
    ) -> QueryExpansionPlan:
        """仅对通过积温带路由与禁推阻断的合法审定品种执行束搜索改写扩展。"""
        alpha = self.length_penalty_alpha if alpha_override is None else float(alpha_override)

        if routing.is_ood or not shield.allowed_codes:
            return QueryExpansionPlan(
                edition_id=snapshot.edition_id,
                edition_fingerprint=snapshot.config_fingerprint,
                beam_width=self.beam_width,
                length_penalty_alpha=alpha,
                no_repeat_ngram_size=self.no_repeat_ngram_size,
                candidates=(),
                deduped_suppressed=0,
                ngram_suppressed=0,
            )

        variety_map = snapshot.variety_by_code()
        prob_by_code = {
            cand.approval_code: cand.calibrated_prob for cand in routing.ranked_candidates
        }

        completed: list[BeamExpansionCandidate] = []
        total_ngram_suppressed = 0
        total_deduped_suppressed = 0

        for code in shield.allowed_codes:
            variety = variety_map.get(code)
            if variety is None:
                continue

            base_prob = max(prob_by_code.get(code, 0.55), 0.05)
            seed_lp = math.log(base_prob)
            beams: list[_PartialBeam] = [
                _PartialBeam(
                    tokens=(variety.canonical_name,),
                    raw_log_prob=seed_lp,
                    approval_code=variety.approval_code,
                    canonical_name=variety.canonical_name,
                    ngram_blocked=0,
                )
            ]

            stages = self._slot_transitions(
                variety=variety,
                query_view=query_view,
                zone_id=routing.resolved_zone_id,
                province=routing.province,
            )

            finished_for_variety: list[_PartialBeam] = []
            for stage_options in stages:
                next_beams: list[_PartialBeam] = []
                for beam in beams:
                    for tok, step_lp in stage_options:
                        if tok == "<STOP>":
                            finished_for_variety.append(
                                _PartialBeam(
                                    tokens=beam.tokens,
                                    raw_log_prob=beam.raw_log_prob + step_lp,
                                    approval_code=beam.approval_code,
                                    canonical_name=beam.canonical_name,
                                    ngram_blocked=beam.ngram_blocked,
                                )
                            )
                            continue
                        if violates_no_repeat_ngram(beam.tokens, tok, self.no_repeat_ngram_size):
                            total_ngram_suppressed += 1
                            continue
                        next_beams.append(
                            _PartialBeam(
                                tokens=beam.tokens + (tok,),
                                raw_log_prob=beam.raw_log_prob + step_lp,
                                approval_code=beam.approval_code,
                                canonical_name=beam.canonical_name,
                                ngram_blocked=beam.ngram_blocked,
                            )
                        )
                next_beams.sort(
                    key=lambda b: (
                        -normalized_beam_score(b.raw_log_prob, len(b.tokens), alpha)[0],
                        b.tokens,
                    )
                )
                beams = next_beams[: self.beam_width]

            finished_for_variety.extend(beams)
            for item in finished_for_variety:
                norm_score, penalty = normalized_beam_score(
                    item.raw_log_prob,
                    len(item.tokens),
                    alpha,
                )
                completed.append(
                    BeamExpansionCandidate(
                        rewritten_query=" ".join(item.tokens),
                        tokens=item.tokens,
                        approval_code=item.approval_code,
                        canonical_name=item.canonical_name,
                        raw_log_prob=round(item.raw_log_prob, 4),
                        length_penalty=round(penalty, 4),
                        normalized_score=round(norm_score, 4),
                        ngram_blocked_count=item.ngram_blocked,
                    )
                )

        # 全局按长度归一化分值排序并做文本级去重
        completed.sort(key=lambda c: (-c.normalized_score, -len(c.tokens), c.rewritten_query))
        deduped: list[BeamExpansionCandidate] = []
        seen_queries: set[str] = set()
        for cand in completed:
            if cand.rewritten_query in seen_queries:
                total_deduped_suppressed += 1
                continue
            seen_queries.add(cand.rewritten_query)
            deduped.append(cand)
            if len(deduped) >= self.max_expansions:
                break

        return QueryExpansionPlan(
            edition_id=snapshot.edition_id,
            edition_fingerprint=snapshot.config_fingerprint,
            beam_width=self.beam_width,
            length_penalty_alpha=alpha,
            no_repeat_ngram_size=self.no_repeat_ngram_size,
            candidates=tuple(deduped),
            deduped_suppressed=total_deduped_suppressed,
            ngram_suppressed=total_ngram_suppressed,
        )
