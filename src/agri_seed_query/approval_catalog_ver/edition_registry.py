"""审定目录词典版本注册表、灰度路由与配置指纹防篡改引擎。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from agri_seed_query.core import CatalogSQLiteStore, sha256_canonical

from .contracts import (
    CatalogEditionSnapshot,
    CatalogVarietyRecord,
    EditionActivationReceipt,
    EditionState,
    FingerprintMismatchError,
    FingerprintVerificationReport,
)

DEFAULT_SLOT_KEY = "primary_catalog"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_catalog_fingerprint(payload: dict[str, Any]) -> str:
    """对审定目录核心业务字段计算确定性 SHA-256 指纹（忽略非核心展示键）。"""
    canonical_core = {
        "edition_id": str(payload["edition_id"]),
        "issuer": str(payload.get("issuer", "")),
        "effective_date": str(payload.get("effective_date", "")),
        "varieties": sorted(
            payload.get("varieties", []),
            key=lambda item: str(item.get("approval_code", "")),
        ),
        "alias_links": sorted(
            [list(pair) for pair in payload.get("alias_links", [])],
            key=lambda pair: (str(pair[0]), str(pair[1])),
        ),
        "replacement_edges": sorted(
            [list(pair) for pair in payload.get("replacement_edges", [])],
            key=lambda pair: (str(pair[0]), str(pair[1])),
        ),
    }
    return sha256_canonical(canonical_core)


def parse_variety_record(raw: dict[str, Any]) -> CatalogVarietyRecord:
    """将 JSON 字典校验并转换为强类型审定品种记录。"""
    return CatalogVarietyRecord(
        approval_code=str(raw["approval_code"]).strip(),
        canonical_name=str(raw["canonical_name"]).strip(),
        crop=str(raw["crop"]).strip(),
        approval_level=str(raw.get("approval_level", "PROVINCIAL")).strip().upper(),
        maturity_days=int(raw.get("maturity_days", 120)),
        maturity_tag=str(raw.get("maturity_tag", "中熟")).strip(),
        gdd_required_c=float(raw.get("gdd_required_c", 2600.0)),
        approved_zones=tuple(str(z).strip() for z in raw.get("approved_zones", ())),
        approved_provinces=tuple(str(p).strip() for p in raw.get("approved_provinces", ())),
        traits=tuple(str(t).strip() for t in raw.get("traits", ())),
        aliases=tuple(str(a).strip() for a in raw.get("aliases", ())),
        parent_replacement=(
            str(raw["parent_replacement"]).strip()
            if raw.get("parent_replacement") is not None
            else None
        ),
        status=str(raw.get("status", "ACTIVE")).strip().upper(),
    )


class CatalogEditionRegistry:
    """基于 SQLite WAL 的审定目录版本发布、灰度切换、回滚与指纹校验引擎。"""

    def __init__(self, store: CatalogSQLiteStore) -> None:
        self._store = store

    def publish_edition(
        self,
        payload: dict[str, Any],
        expected_fingerprint: str | None = None,
    ) -> CatalogEditionSnapshot:
        """发布一个审定目录版本到 SQLite WAL，若提供期望指纹则先做防篡改校验。"""
        edition_id = str(payload.get("edition_id", "")).strip()
        if not edition_id:
            raise ValueError("审定目录缺少 edition_id")
        if not payload.get("varieties"):
            raise ValueError(f"审定目录 {edition_id} 品种列表为空")

        computed_fp = compute_catalog_fingerprint(payload)
        if expected_fingerprint is not None and computed_fp != expected_fingerprint:
            raise FingerprintMismatchError(edition_id, expected_fingerprint, computed_fp)

        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        now = _utc_now_iso()

        with self._store.connect() as conn:
            existing = conn.execute(
                "SELECT edition_seq, config_fingerprint, state, canary_ratio FROM catalog_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if existing is not None:
                if existing["config_fingerprint"] != computed_fp:
                    raise FingerprintMismatchError(
                        edition_id,
                        str(existing["config_fingerprint"]),
                        computed_fp,
                    )
                seq = int(existing["edition_seq"])
                state = EditionState(str(existing["state"]))
                canary_ratio = float(existing["canary_ratio"])
            else:
                row = conn.execute("SELECT COALESCE(MAX(edition_seq), 0) AS max_seq FROM catalog_editions").fetchone()
                seq = int(row["max_seq"]) + 1 if row else 1
                state = EditionState.STAGED
                canary_ratio = 0.0
                conn.execute(
                    """
                    INSERT INTO catalog_editions (
                        edition_id, edition_seq, issuer, effective_date,
                        config_fingerprint, payload_json, state, canary_ratio, published_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        edition_id,
                        seq,
                        str(payload.get("issuer", "")),
                        str(payload.get("effective_date", "")),
                        computed_fp,
                        serialized,
                        state.value,
                        canary_ratio,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO catalog_audit_events (edition_id, action, fingerprint, detail, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (edition_id, "PUBLISH", computed_fp, f"发布版本 seq={seq}", now),
                )

        return self._build_snapshot(payload, seq, computed_fp, state, canary_ratio)

    def verify_edition_fingerprint(self, edition_id: str) -> FingerprintVerificationReport:
        """重新计算持久化 JSON 载荷指纹并与登记指纹比对（ 防静默篡改）。"""
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT config_fingerprint, payload_json FROM catalog_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
        if row is None:
            return FingerprintVerificationReport(
                edition_id=edition_id,
                expected_fingerprint="",
                computed_fingerprint="",
                valid=False,
                reason="目标审定目录版本不存在",
            )
        expected = str(row["config_fingerprint"])
        payload = json.loads(str(row["payload_json"]))
        computed = compute_catalog_fingerprint(payload)
        valid = computed == expected
        reason = "指纹一致，词典载荷完整" if valid else "检测到存储载荷与登记 SHA-256 指纹不一致，已拒绝加载"
        return FingerprintVerificationReport(
            edition_id=edition_id,
            expected_fingerprint=expected,
            computed_fingerprint=computed,
            valid=valid,
            reason=reason,
        )

    def activate_edition(
        self,
        edition_id: str,
        canary_ratio: float = 1.0,
    ) -> EditionActivationReceipt:
        """全量激活（canary_ratio=1.0）或开启灰度切流（0 < canary_ratio < 1.0）。"""
        if not (0.0 < canary_ratio <= 1.0):
            raise ValueError("canary_ratio 必须在 (0.0, 1.0] 范围内")

        report = self.verify_edition_fingerprint(edition_id)
        if not report.valid:
            with self._store.connect() as conn:
                conn.execute(
                    "UPDATE catalog_editions SET state = ? WHERE edition_id = ?",
                    (EditionState.QUARANTINED.value, edition_id),
                )
            raise FingerprintMismatchError(
                edition_id,
                report.expected_fingerprint,
                report.computed_fingerprint,
            )

        now = _utc_now_iso()
        with self._store.connect() as conn:
            target = conn.execute(
                "SELECT edition_seq, config_fingerprint FROM catalog_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if target is None:
                raise KeyError(f"未找到审定目录版本：{edition_id}")
            target_seq = int(target["edition_seq"])
            target_fp = str(target["config_fingerprint"])

            current_slot = conn.execute(
                "SELECT * FROM catalog_activation_state WHERE slot_key = ?",
                (DEFAULT_SLOT_KEY,),
            ).fetchone()

            if canary_ratio >= 1.0 or current_slot is None:
                conn.execute(
                    "UPDATE catalog_editions SET state = ?, canary_ratio = 0.0 WHERE state IN ('ACTIVE', 'CANARY')",
                    (EditionState.STAGED.value,),
                )
                conn.execute(
                    "UPDATE catalog_editions SET state = ?, canary_ratio = 1.0, activated_at = ? WHERE edition_id = ?",
                    (EditionState.ACTIVE.value, now, edition_id),
                )
                conn.execute(
                    """
                    INSERT INTO catalog_activation_state (
                        slot_key, active_edition_id, canary_edition_id, canary_ratio,
                        active_fingerprint, edition_seq, updated_at
                    ) VALUES (?, ?, NULL, 0.0, ?, ?, ?)
                    ON CONFLICT(slot_key) DO UPDATE SET
                        active_edition_id = excluded.active_edition_id,
                        canary_edition_id = NULL,
                        canary_ratio = 0.0,
                        active_fingerprint = excluded.active_fingerprint,
                        edition_seq = excluded.edition_seq,
                        updated_at = excluded.updated_at
                    """,
                    (DEFAULT_SLOT_KEY, edition_id, target_fp, target_seq, now),
                )
                action = "ACTIVATE_FULL"
                active_id = edition_id
                canary_id = None
                effective_canary = 0.0
                active_fp = target_fp
                effective_seq = target_seq
                notes = (f"版本 {edition_id} 全量生效，指纹 {target_fp[:12]}",)
            else:
                active_id = str(current_slot["active_edition_id"])
                active_fp = str(current_slot["active_fingerprint"])
                effective_seq = int(current_slot["edition_seq"])
                canary_id = edition_id
                effective_canary = float(canary_ratio)
                conn.execute(
                    "UPDATE catalog_editions SET state = ?, canary_ratio = ? WHERE edition_id = ?",
                    (EditionState.CANARY.value, effective_canary, edition_id),
                )
                conn.execute(
                    """
                    UPDATE catalog_activation_state
                    SET canary_edition_id = ?, canary_ratio = ?, updated_at = ?
                    WHERE slot_key = ?
                    """,
                    (edition_id, effective_canary, now, DEFAULT_SLOT_KEY),
                )
                action = "ACTIVATE_CANARY"
                notes = (
                    f"主版本维持 {active_id}，灰度版本 {edition_id} 分流比例 {effective_canary:.2f}",
                )

            conn.execute(
                """
                INSERT INTO catalog_audit_events (edition_id, action, fingerprint, detail, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (edition_id, action, target_fp, notes[0], now),
            )

        return EditionActivationReceipt(
            action=action,
            active_edition_id=active_id,
            canary_edition_id=canary_id,
            canary_ratio=effective_canary,
            active_fingerprint=active_fp,
            edition_seq=effective_seq,
            verified=True,
            notes=notes,
        )

    def rollback_to_edition(self, edition_id: str) -> EditionActivationReceipt:
        """回滚主生效目录到指定历史版本并清空灰度配置。"""
        receipt = self.activate_edition(edition_id, canary_ratio=1.0)
        return EditionActivationReceipt(
            action="ROLLBACK",
            active_edition_id=receipt.active_edition_id,
            canary_edition_id=None,
            canary_ratio=0.0,
            active_fingerprint=receipt.active_fingerprint,
            edition_seq=receipt.edition_seq,
            verified=receipt.verified,
            notes=(f"已安全回滚审定目录至 {edition_id}",),
        )

    def load_snapshot(self, edition_id: str) -> CatalogEditionSnapshot:
        """按版本 ID 加载不可变快照，并在加载时二次验证配置指纹。"""
        report = self.verify_edition_fingerprint(edition_id)
        if not report.valid:
            raise FingerprintMismatchError(
                edition_id,
                report.expected_fingerprint,
                report.computed_fingerprint,
            )
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM catalog_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"未找到审定目录版本：{edition_id}")
        payload = json.loads(str(row["payload_json"]))
        return self._build_snapshot(
            payload=payload,
            seq=int(row["edition_seq"]),
            fingerprint=str(row["config_fingerprint"]),
            state=EditionState(str(row["state"])),
            canary_ratio=float(row["canary_ratio"]),
        )

    def resolve_active_snapshot(self, routing_key: str | None = None) -> CatalogEditionSnapshot:
        """解析当前生效审定目录；若处于灰度状态则按 routing_key 确定性哈希分桶。"""
        with self._store.connect() as conn:
            slot = conn.execute(
                "SELECT * FROM catalog_activation_state WHERE slot_key = ?",
                (DEFAULT_SLOT_KEY,),
            ).fetchone()
        if slot is None:
            raise RuntimeError("尚未激活任何审定目录版本，请先发布并激活目录")

        active_id = str(slot["active_edition_id"])
        canary_id = slot["canary_edition_id"]
        canary_ratio = float(slot["canary_ratio"])

        if canary_id and canary_ratio > 0.0 and routing_key:
            bucket = int(hashlib.sha256(routing_key.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
            if bucket < canary_ratio:
                return self.load_snapshot(str(canary_id))

        return self.load_snapshot(active_id)

    def list_editions(self) -> list[dict[str, Any]]:
        """列出全部已发布审定目录版本摘要。"""
        with self._store.connect() as conn:
            rows = conn.execute(
                """
                SELECT edition_id, edition_seq, issuer, effective_date,
                       config_fingerprint, state, canary_ratio, published_at, activated_at
                FROM catalog_editions
                ORDER BY edition_seq ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_activation_slot(self, slot_key: str = DEFAULT_SLOT_KEY) -> dict[str, Any] | None:
        """读取当前单槽位生效指针（主版本/灰度版本/比例/指纹/序列）。"""
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM catalog_activation_state WHERE slot_key = ?",
                (slot_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def load_payload(self, edition_id: str) -> dict[str, Any]:
        """读取已发布版本的原始 JSON 载荷（调用方负责先做指纹/结构校验）。"""
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM catalog_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"未找到审定目录版本：{edition_id}")
        return json.loads(str(row["payload_json"]))

    def quarantine_edition(self, edition_id: str, reason: str = "") -> bool:
        """将校验失败/指纹失配的候选版本隔离为 QUARANTINED 并写审计事件。

        返回是否确实更新了某个已存在版本。隔离只改候选版本状态，不动生效槽位，
        从而保证上一版有效目录继续提供改写服务。
        """
        now = _utc_now_iso()
        with self._store.connect() as conn:
            existing = conn.execute(
                "SELECT edition_id, state FROM catalog_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if existing is None:
                return False
            conn.execute(
                "UPDATE catalog_editions SET state = ? WHERE edition_id = ?",
                (EditionState.QUARANTINED.value, edition_id),
            )
            conn.execute(
                """
                INSERT INTO catalog_audit_events (edition_id, action, fingerprint, detail, created_at)
                VALUES (?, 'QUARANTINE', '', ?, ?)
                """,
                (edition_id, f"目录校验失败自动隔离：{reason or '未提供原因'}", now),
            )
        return True

    @staticmethod
    def _build_snapshot(
        payload: dict[str, Any],
        seq: int,
        fingerprint: str,
        state: EditionState,
        canary_ratio: float,
    ) -> CatalogEditionSnapshot:
        varieties = tuple(parse_variety_record(v) for v in payload.get("varieties", []))
        alias_links = tuple(
            (str(pair[0]).strip(), str(pair[1]).strip())
            for pair in payload.get("alias_links", [])
            if len(pair) == 2
        )
        replacement_edges = tuple(
            (str(pair[0]).strip(), str(pair[1]).strip())
            for pair in payload.get("replacement_edges", [])
            if len(pair) == 2
        )
        return CatalogEditionSnapshot(
            edition_id=str(payload["edition_id"]).strip(),
            edition_seq=seq,
            issuer=str(payload.get("issuer", "")).strip(),
            effective_date=str(payload.get("effective_date", "")).strip(),
            config_fingerprint=fingerprint,
            state=state,
            canary_ratio=canary_ratio,
            varieties=varieties,
            alias_links=alias_links,
            replacement_edges=replacement_edges,
        )
