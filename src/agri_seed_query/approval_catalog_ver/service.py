"""M3 审定目录版本管理服务门面。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agri_seed_query.core import CatalogSQLiteStore

from .contracts import (
    CatalogEditionSnapshot,
    EditionActivationReceipt,
    FingerprintVerificationReport,
)
from .edition_registry import CatalogEditionRegistry, compute_catalog_fingerprint


class ApprovalCatalogService:
    """对外提供审定目录发布、灰度/全量激活、回滚与指纹核验服务。"""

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

    def list_editions(self) -> list[dict[str, Any]]:
        """列出所有审定目录版本元数据。"""
        return self._registry.list_editions()

    @staticmethod
    def preview_fingerprint(payload: dict[str, Any]) -> str:
        """离线预计算目录载荷的标准 SHA-256 指纹。"""
        return compute_catalog_fingerprint(payload)
