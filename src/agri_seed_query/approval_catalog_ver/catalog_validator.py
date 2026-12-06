"""审定目录载荷上线前结构与业务校验。

指纹校验只能发现“载荷与登记哈希不一致（篡改）”，无法发现“哈希自洽但结构残缺”
的脏目录（例如品种缺少 ``approval_code``、品种列表为空、别名边不是二元组）。
本校验器在激活/灰度切流前执行，任何错误都会阻止版本切流，由运行时编排层
隔离候选版本并恢复上一版有效目录继续改写。
"""

from __future__ import annotations

from typing import Any, Sequence


class CatalogValidationError(ValueError):
    """审定目录未通过上线前校验时抛出，携带全部结构化错误。"""

    def __init__(self, edition_id: str, errors: Sequence[str]) -> None:
        self.edition_id = edition_id
        self.errors: tuple[str, ...] = tuple(errors)
        super().__init__(
            f"审定目录 {edition_id} 校验失败，共 {len(self.errors)} 项错误："
            + "；".join(self.errors[:5])
        )


REQUIRED_VARIETY_FIELDS: tuple[str, ...] = ("approval_code", "canonical_name", "crop")
NUMERIC_VARIETY_FIELDS: tuple[tuple[str, type], ...] = (
    ("maturity_days", int),
    ("gdd_required_c", (int, float)),
)
LINK_FIELDS: tuple[str, ...] = ("alias_links", "replacement_edges")


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_catalog_payload(payload: Any) -> list[str]:
    """对目录 JSON 字典做确定性结构校验，返回错误信息列表（空列表表示通过）。"""
    errors: list[str] = []

    if not isinstance(payload, dict):
        return ["审定目录载荷必须是 JSON 对象"]

    edition_id = str(payload.get("edition_id", "")).strip()
    if not edition_id:
        errors.append("缺少非空 edition_id")

    varieties = payload.get("varieties")
    if not isinstance(varieties, list) or not varieties:
        errors.append("varieties 必须是非空数组")
        return errors

    seen_codes: set[str] = set()
    for index, raw_variety in enumerate(varieties):
        if not isinstance(raw_variety, dict):
            errors.append(f"varieties[{index}] 必须是对象")
            continue
        for field_name in REQUIRED_VARIETY_FIELDS:
            if not _is_nonempty_str(raw_variety.get(field_name)):
                errors.append(f"varieties[{index}] 缺少非空字符串字段 {field_name}")

        code = str(raw_variety.get("approval_code", "")).strip()
        if code:
            if code in seen_codes:
                errors.append(f"approval_code 重复：{code}（varieties[{index}]）")
            seen_codes.add(code)

        for field_name, expected_type in NUMERIC_VARIETY_FIELDS:
            if field_name in raw_variety and raw_variety.get(field_name) is not None:
                value = raw_variety.get(field_name)
                if isinstance(value, bool) or not isinstance(value, expected_type):
                    errors.append(
                        f"varieties[{index}] 的 {field_name} 必须是数值，实际为 {type(value).__name__}"
                    )

        for list_field in ("approved_zones", "approved_provinces", "traits", "aliases"):
            if list_field not in raw_variety or raw_variety.get(list_field) is None:
                continue
            value = raw_variety.get(list_field)
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                errors.append(f"varieties[{index}] 的 {list_field} 必须是字符串数组")
            elif not all(_is_nonempty_str(item) for item in value):
                errors.append(f"varieties[{index}] 的 {list_field} 必须全部是非空字符串")

        status = raw_variety.get("status", "ACTIVE")
        if not _is_nonempty_str(status):
            errors.append(f"varieties[{index}] 的 status 必须是非空字符串")

        parent = raw_variety.get("parent_replacement")
        if parent is not None and not _is_nonempty_str(parent):
            errors.append(f"varieties[{index}] 的 parent_replacement 必须是非空字符串或 null")

    for link_field in LINK_FIELDS:
        links = payload.get(link_field, [])
        if links is None:
            continue
        if not isinstance(links, list):
            errors.append(f"{link_field} 必须是数组")
            continue
        for index, pair in enumerate(links):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                errors.append(f"{link_field}[{index}] 必须是包含两个元素的二元组")
                continue
            if not all(_is_nonempty_str(item) for item in pair):
                errors.append(f"{link_field}[{index}] 的两个端点都必须是非空字符串")

    return errors
