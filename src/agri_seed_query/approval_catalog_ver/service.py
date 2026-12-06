"""M3 审定目录版本管理服务门面。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agri_seed_query.core import CatalogSQLiteStore

from .contracts import (
    CatalogEditionSnapshot,
    EditionActivationReceipt,
    FingerprintMismatchError,
    FingerprintVerificationReport,
)
from .catalog_validator import CatalogValidationError, validate_catalog_payload
from .edition_registry import CatalogEditionRegistry, compute_catalog_fingerprint


class ApprovalCatalogService:
    """对外提供审定目录发布、灰度/全量激活、回滚、指纹核验与上线前校验服务。"""

    def __init__(self, store: CatalogSQLiteStore) -> None:
        self._store = store
        self._registry = CatalogEditionRegistry(store)

    def publish_from_file(
        self,
        catalog_path: str | Path,
        expected_fingerprint: str | None = None,
    ) -> CatalogEditionSnapshot:
        """从 JSON 文件加载并发布审定目录版本。"""
        path = Path(catalog_path)
        if not path.is_file():
            raise FileNotFoundError(f"审定目录文件不存在：{path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        return self._registry.publish_edition(payload, expected_fingerprint=expected_fingerprint)

    def publish_payload(
        self,
        payload: dict[str, Any],
        expected_fingerprint: str | None = None,
    ) -> CatalogEditionSnapshot:
        """直接发布内存中的审定目录字典。"""
        return self._registry.publish_edition(payload, expected_fingerprint=expected_fingerprint)

    def publish_and_activate_file(
        self,
        catalog_path: str | Path,
        canary_ratio: float = 1.0,
    ) -> tuple[CatalogEditionSnapshot, EditionActivationReceipt]:
        """发布审定目录文件并立即按比例激活。"""
        snapshot = self.publish_from_file(catalog_path)
        receipt = self._registry.activate_edition(snapshot.edition_id, canary_ratio=canary_ratio)
        active = self._registry.load_snapshot(snapshot.edition_id)
        return active, receipt

    def activate(self, edition_id: str, canary_ratio: float = 1.0) -> EditionActivationReceipt:
        """激活指定审定目录版本（全量或灰度）。"""
        return self._registry.activate_edition(edition_id, canary_ratio=canary_ratio)

    def rollback(self, edition_id: str) -> EditionActivationReceipt:
        """回滚到历史已发布的审定目录版本。"""
        return self._registry.rollback_to_edition(edition_id)

    def get_active_edition(self, routing_key: str | None = None) -> CatalogEditionSnapshot:
        """获取当前生效（或灰度命中的）审定目录快照。"""
        return self._registry.resolve_active_snapshot(routing_key=routing_key)

    def get_edition(self, edition_id: str) -> CatalogEditionSnapshot:
        """按版本 ID 读取已验证指纹的目录快照。"""
        return self._registry.load_snapshot(edition_id)

    def verify_fingerprint(self, edition_id: str) -> FingerprintVerificationReport:
        """校验 SQLite 中持久化的审定目录载荷是否与 SHA-256 指纹一致。"""
        return self._registry.verify_edition_fingerprint(edition_id)

    def validate_edition(self, edition_id: str) -> CatalogEditionSnapshot:
        """激活前完整校验：指纹完整性 + 结构业务规则 + 强类型快照构建。

        任一环节失败抛出 ``FingerprintMismatchError`` 或
        :class:`CatalogValidationError`，调用方据此隔离候选并回退上一版。
        """
        report = self._registry.verify_edition_fingerprint(edition_id)
        if not report.valid:
            raise FingerprintMismatchError(
                edition_id,
                report.expected_fingerprint,
                report.computed_fingerprint,
            )
        payload = self._registry.load_payload(edition_id)
        errors = validate_catalog_payload(payload)
        if errors:
            raise CatalogValidationError(edition_id, errors)
        # 二次构建强类型快照，捕获字段类型/解析阶段的残余异常。
        return self._registry.load_snapshot(edition_id)

    def quarantine_edition(self, edition_id: str, reason: str = "") -> bool:
        """将校验失败的候选版本隔离为 QUARANTINED 并记录审计事件。"""
        return self._registry.quarantine_edition(edition_id, reason=reason)

    def get_activation_slot(self) -> dict[str, Any] | None:
        """读取当前生效槽位指针（用于故障时定位并恢复上一版有效目录）。"""
        return self._registry.get_activation_slot()

    def list_editions(self) -> list[dict[str, Any]]:
        """列出所有审定目录版本元数据。"""
        return self._registry.list_editions()

    @staticmethod
    def preview_fingerprint(payload: dict[str, Any]) -> str:
        """离线预计算目录载荷的标准 SHA-256 指纹。"""
        return compute_catalog_fingerprint(payload)
