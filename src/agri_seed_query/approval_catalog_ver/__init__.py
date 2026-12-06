"""M3 审定目录词典版本发布、灰度切换与配置指纹校验公开门面。"""

from __future__ import annotations

from .contracts import (
    CatalogEditionSnapshot,
    CatalogVarietyRecord,
    EditionActivationReceipt,
    EditionState,
    FingerprintMismatchError,
    FingerprintVerificationReport,
)
from .service import ApprovalCatalogService

__all__ = [
    "ApprovalCatalogService",
    "CatalogEditionSnapshot",
    "CatalogVarietyRecord",
    "EditionActivationReceipt",
    "EditionState",
    "FingerprintMismatchError",
    "FingerprintVerificationReport",
]
