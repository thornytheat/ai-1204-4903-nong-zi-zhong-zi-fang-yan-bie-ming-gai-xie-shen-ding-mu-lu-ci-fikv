"""审定品种改写与跨区禁推阻断凭证 SQLite WAL 台账与原子 JSON 快照引擎。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agri_seed_query.core import CatalogSQLiteStore, atomic_write_json

from .contracts import (
    ReceiptLedgerStats,
    ReceiptQueryFilter,
    ReceiptVerdictStatus,
    SeedRewriteReceipt,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_receipt_id(
    query_id: str,
    raw_query: str,
    edition_fingerprint: str,
    province: str,
    thermal_zone: str,
    created_at: str,
) -> str:
    """生成带时间与指纹熵的确定性前缀凭证编号。"""
    seed = f"{query_id}|{raw_query}|{edition_fingerprint}|{province}|{thermal_zone}|{created_at}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12].upper()
    return f"RCPT-{digest}"


class ReceiptLedgerStore:
    """将改写方案与禁推阻断凭证写入 SQLite WAL，并支持原子 JSON 审计导出。"""

    def __init__(self, store: CatalogSQLiteStore) -> None:
        self._store = store

    def save_receipt(self, receipt: SeedRewriteReceipt) -> SeedRewriteReceipt:
        """持久化单条凭证至 SQLite WAL 表。"""
        payload = receipt.to_dict()
        blocked_count = len(receipt.shield_summary.get("blocked_verdicts", []))
        expansion_count = len(receipt.expansions)
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)

        with self._store.connect() as conn:
            conn.execute(
                """
                INSERT INTO seed_rewrite_receipts (
                    receipt_id, query_id, raw_query, province, thermal_zone,
                    edition_id, edition_fingerprint, verdict_status,
                    blocked_count, expansion_count, receipt_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(receipt_id) DO UPDATE SET
                    verdict_status = excluded.verdict_status,
                    blocked_count = excluded.blocked_count,
                    expansion_count = excluded.expansion_count,
                    receipt_json = excluded.receipt_json
                """,
                (
                    receipt.receipt_id,
                    receipt.query_id,
                    receipt.raw_query,
                    receipt.province,
                    receipt.thermal_zone,
                    receipt.edition_id,
                    receipt.edition_fingerprint,
                    receipt.verdict_status.value,
                    blocked_count,
                    expansion_count,
                    serialized,
                    receipt.created_at,
                ),
            )
        return receipt

    def get_receipt(self, receipt_id: str) -> SeedRewriteReceipt | None:
        """按凭证编号精确查询单条审计凭证。"""
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM seed_rewrite_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        if row is None:
            return None
        return self._deserialize_receipt(json.loads(str(row["receipt_json"])))

    def query_receipts(self, query_filter: ReceiptQueryFilter) -> list[SeedRewriteReceipt]:
        """按审定版本、省份或最终状态多条件分页检索台账凭证。"""
        clauses: list[str] = []
        params: list[Any] = []
        if query_filter.edition_id:
            clauses.append("edition_id = ?")
            params.append(query_filter.edition_id)
        if query_filter.province:
            clauses.append("province = ?")
            params.append(query_filter.province)
        if query_filter.verdict_status:
            clauses.append("verdict_status = ?")
            params.append(query_filter.verdict_status)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_val = max(1, min(int(query_filter.limit), 200))
        params.append(limit_val)

        sql = (
            "SELECT receipt_json FROM seed_rewrite_receipts "
            f"{where_sql} ORDER BY created_at DESC, rowid DESC LIMIT ?"
        )
        with self._store.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._deserialize_receipt(json.loads(str(r["receipt_json"]))) for r in rows]

    def compute_stats(self) -> ReceiptLedgerStats:
        """统计台账中各类处置状态、各审定版本及拦截条目汇总。"""
        with self._store.connect() as conn:
            total_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(blocked_count), 0) AS blk,
                       COALESCE(SUM(expansion_count), 0) AS exp
                FROM seed_rewrite_receipts
                """
            ).fetchone()
            status_rows = conn.execute(
                "SELECT verdict_status, COUNT(*) AS cnt FROM seed_rewrite_receipts GROUP BY verdict_status"
            ).fetchall()
            edition_rows = conn.execute(
                "SELECT edition_id, COUNT(*) AS cnt FROM seed_rewrite_receipts GROUP BY edition_id"
            ).fetchall()

        return ReceiptLedgerStats(
            total_receipts=int(total_row["cnt"]) if total_row else 0,
            by_status={str(r["verdict_status"]): int(r["cnt"]) for r in status_rows},
            by_edition={str(r["edition_id"]): int(r["cnt"]) for r in edition_rows},
            total_blocked_items=int(total_row["blk"]) if total_row else 0,
            total_expansions=int(total_row["exp"]) if total_row else 0,
        )

    def export_audit_snapshot(
        self,
        target_path: str | Path,
        query_filter: ReceiptQueryFilter | None = None,
    ) -> dict[str, Any]:
        """以原子写入方式导出带统计摘要的 JSON 审计台账快照。"""
        flt = query_filter or ReceiptQueryFilter(limit=200)
        receipts = self.query_receipts(flt)
        stats = self.compute_stats()
        snapshot_payload = {
            "exported_at": _utc_now_iso(),
            "filter": flt.to_dict(),
            "stats": stats.to_dict(),
            "receipts": [r.to_dict() for r in receipts],
        }
        written = atomic_write_json(target_path, snapshot_payload)
        return {
            "path": str(written),
            "exported_count": len(receipts),
            "stats": stats.to_dict(),
        }

    @staticmethod
    def _deserialize_receipt(raw: dict[str, Any]) -> SeedRewriteReceipt:
        return SeedRewriteReceipt(
            receipt_id=str(raw["receipt_id"]),
            query_id=str(raw["query_id"]),
            raw_query=str(raw["raw_query"]),
            cleaned_query=str(raw["cleaned_query"]),
            province=str(raw["province"]),
            thermal_zone=str(raw["thermal_zone"]),
            edition_id=str(raw["edition_id"]),
            edition_fingerprint=str(raw["edition_fingerprint"]),
            verdict_status=ReceiptVerdictStatus(str(raw["verdict_status"])),
            span_evidence=tuple(raw.get("span_evidence", ())),
            alias_resolutions=tuple(raw.get("alias_resolutions", ())),
            routing_summary=dict(raw.get("routing_summary", {})),
            shield_summary=dict(raw.get("shield_summary", {})),
            expansions=tuple(raw.get("expansions", ())),
            blocking_notice=str(raw.get("blocking_notice", "")),
            created_at=str(raw["created_at"]),
            audit_tags=tuple(str(t) for t in raw.get("audit_tags", ())),
        )
