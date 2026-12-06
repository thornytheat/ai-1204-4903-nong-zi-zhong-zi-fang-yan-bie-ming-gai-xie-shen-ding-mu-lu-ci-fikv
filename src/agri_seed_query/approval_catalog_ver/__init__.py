"""M3 审定目录词典版本发布、灰度切换与配置指纹校验公开门面。"""

from .catalog_validator import CatalogValidationError, validate_catalog_payload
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
    "CatalogValidationError",
    "CatalogVarietyRecord",
    "EditionActivationReceipt",
    "EditionState",
    "FingerprintMismatchError",
    "FingerprintVerificationReport",
    "validate_catalog_payload",
]
