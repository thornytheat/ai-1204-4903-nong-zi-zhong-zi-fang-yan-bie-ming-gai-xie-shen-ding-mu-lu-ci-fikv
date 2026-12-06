"""M7 审定品种改写与跨区禁推阻断凭证台账服务门面。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from agri_seed_query.agronomy_query_expander.contracts import QueryExpansionPlan
from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.banned_seed_shield.contracts import ShieldAssessment
from agri_seed_query.climate_zone_router.contracts import ClimateRoutingDecision
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.crop_variety_equivalents.contracts import AliasResolutionResult
from agri_seed_query.dialect_token_mapper.contracts import NormalizedQueryView

from .contracts import (
    ReceiptLedgerStats,
    ReceiptQueryFilter,
    ReceiptVerdictStatus,
    SeedRewriteReceipt,
)
from .ledger_store import ReceiptLedgerStore, make_receipt_id


class SeedRewriteReceiptService:
    """将全链路改写方案与禁推阻断结果合成凭证，落盘 SQLite WAL 并支持原子导出。"""

    def __init__(self, store: CatalogSQLiteStore) -> None:
        self._store = store
        self._ledger = ReceiptLedgerStore(store)

    def issue_and_record_receipt(
        self,
        query_id: str,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        resolutions: Sequence[AliasResolutionResult],
        routing: ClimateRoutingDecision,
        shield: ShieldAssessment,
        expansion: QueryExpansionPlan,
        span_evidence: Sequence[dict[str, Any]] = (),
    ) -> SeedRewriteReceipt:
        """根据各模块契约结果确定最终处置状态并持久化台账凭证。"""
        has_cycle = any(item.cycle_detected for item in resolutions)
        tags: list[str] = [f"edition:{snapshot.edition_id}", f"zone:{routing.resolved_zone_id}"]

        if has_cycle and not shield.allowed_codes:
            status = ReceiptVerdictStatus.QUARANTINED_CYCLE
            blocking_notice = "亲本或别名替代链存在有向环，已隔离环状品种并拒绝自动改写。"
            tags.append("cycle_quarantined")
        elif shield.blocked_verdicts and not shield.allowed_codes:
            status = ReceiptVerdictStatus.BLOCKED_REGULATORY
            reasons = "；".join(v.reason for v in shield.blocked_verdicts[:2])
            blocking_notice = f"跨区禁推阻断单生效：{reasons}"
            tags.append("regulatory_blocked")
        elif routing.is_ood:
            status = ReceiptVerdictStatus.REJECTED_OOD
            blocking_notice = "；".join(routing.rejection_reasons) or "触发 OOD 置信拒识，不输出品种改写。"
            tags.append(routing.status.value.lower())
        elif not expansion.candidates:
            status = ReceiptVerdictStatus.EMPTY_SAFE_FALLBACK
            blocking_notice = shield.advisory_message or "未命中可用审定品种，已安全降级为空结果。"
            tags.append("empty_hit")
        else:
            status = ReceiptVerdictStatus.REWRITTEN_APPROVED
            blocking_notice = shield.advisory_message
            tags.append("approved_rewrite")

        if shield.warning_verdicts:
            tags.append("trial_warning")

        # 回执溯源：记录本单裁决使用的运行期禁推口径修订号，
        # 使突发禁推令后的回执可明确对应最新管控口径。
        policy_revision = int(getattr(shield, "policy_revision", 0) or 0)
        if policy_revision > 0:
            tags.append(f"ban_policy_rev:{policy_revision}")

        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        receipt_id = make_receipt_id(
            query_id=query_id,
            raw_query=query_view.raw_query,
            edition_fingerprint=snapshot.config_fingerprint,
            province=routing.province,
            thermal_zone=routing.resolved_zone_id,
            created_at=created_at,
        )

        receipt = SeedRewriteReceipt(
            receipt_id=receipt_id,
            query_id=query_id,
            raw_query=query_view.raw_query,
            cleaned_query=query_view.cleaned_query,
            province=routing.province,
            thermal_zone=routing.resolved_zone_id,
            edition_id=snapshot.edition_id,
            edition_fingerprint=snapshot.config_fingerprint,
            verdict_status=status,
            span_evidence=tuple(span_evidence),
            alias_resolutions=tuple(r.to_dict() for r in resolutions),
            routing_summary=routing.to_dict(),
            shield_summary=shield.to_dict(),
            expansions=tuple(c.to_dict() for c in expansion.candidates),
            blocking_notice=blocking_notice,
            created_at=created_at,
            audit_tags=tuple(tags),
        )
        return self._ledger.save_receipt(receipt)

    def get_receipt(self, receipt_id: str) -> SeedRewriteReceipt | None:
        return self._ledger.get_receipt(receipt_id)

    def list_receipts(
        self,
        edition_id: str | None = None,
        province: str | None = None,
        verdict_status: str | None = None,
        limit: int = 20,
    ) -> list[SeedRewriteReceipt]:
        flt = ReceiptQueryFilter(
            edition_id=edition_id,
            province=province,
            verdict_status=verdict_status,
            limit=limit,
        )
        return self._ledger.query_receipts(flt)

    def ledger_stats(self) -> ReceiptLedgerStats:
        return self._ledger.compute_stats()

    def export_audit_json(
        self,
        target_path: str | Path,
        edition_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        flt = ReceiptQueryFilter(edition_id=edition_id, limit=limit)
        return self._ledger.export_audit_snapshot(target_path, flt)
