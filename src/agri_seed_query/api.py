"""农资种子方言改写后端运行管线、纯函数分发器与 ThreadingHTTPServer HTTP API。"""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from agri_seed_query.agronomy_query_expander import AgronomyQueryExpanderService
from agri_seed_query.agronomy_query_expander.cache_scope import (
    CacheInvalidationReport,
    CacheScopeAdjudicator,
    InvalidationScope,
)
from agri_seed_query.approval_catalog_ver import (
    ApprovalCatalogService,
    CatalogEditionSnapshot,
    CatalogValidationError,
    FingerprintMismatchError,
    validate_catalog_payload,
)
from agri_seed_query.banned_seed_shield import BannedSeedShieldService
from agri_seed_query.banned_seed_shield.policy_registry import (
    BanPolicyRegistry,
    BanPolicyUpdateReport,
)
from agri_seed_query.banned_seed_shield.service import resolve_ban_schedule_path
from agri_seed_query.climate_zone_router import ClimateZoneRouterService
from agri_seed_query.core import CatalogSQLiteStore, load_policy_config
from agri_seed_query.crop_variety_equivalents import CropVarietyEquivalentsService
from agri_seed_query.dialect_token_mapper import DialectTokenMapperService
from agri_seed_query.seed_rewrite_receipt import SeedRewriteReceiptService

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data/agri_seed_query.sqlite3"
DEFAULT_CATALOG_V1 = PROJECT_ROOT / "sample_data/approval_catalog_v1.json"
DEFAULT_BAN_SCHEDULE = PROJECT_ROOT / "sample_data/regional_ban_schedule.json"


class SeedQueryRuntime:
    """串联 M1..M7 七个独立领域模块的农资种子方言改写运行时。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        ban_schedule_path: str | Path | None = None,
        bootstrap_catalog: str | Path | None = None,
    ) -> None:
        resolved_db = (
            Path(db_path)
            if db_path is not None
            else Path(os.environ.get("AGRI_SEED_DB_PATH", str(DEFAULT_DB_PATH)))
        )
        self.policy = load_policy_config(policy_path)
        self.store = CatalogSQLiteStore(resolved_db)

        self.dialect_mapper = DialectTokenMapperService()
        self.catalog_service = ApprovalCatalogService(self.store)
        self.equivalents_service = CropVarietyEquivalentsService(self.catalog_service)
        self.climate_router = ClimateZoneRouterService(self.policy)

        # M5 运行期禁推口径注册表：优先恢复 SQLite 中持久化的最新热更新口径，
        # 否则以区域禁推清单文件作为启动基线。
        self.ban_registry = BanPolicyRegistry(store=self.store)
        if not self.ban_registry.load_persisted_state():
            schedule_path = resolve_ban_schedule_path(ban_schedule_path)
            schedule_payload = json.loads(schedule_path.read_text(encoding="utf-8"))
            self.ban_registry.seed_from_payload(schedule_payload, source=str(schedule_path))

        # M5 裁决引擎每次调用都从注册表读取最新规则，新增/撤销省级禁推即时生效。
        self.ban_shield = BannedSeedShieldService(
            catalog_service=self.catalog_service,
            policy=self.policy,
            rule_provider=self.ban_registry,
        )
        self.query_expander = AgronomyQueryExpanderService(self.policy)
        # M6 失效范围裁定器：规则变更 -> 别名闭包 -> 版本/上下文边界 -> 定向清退。
        self.cache_adjudicator = CacheScopeAdjudicator(
            expander=self.query_expander,
            catalog_service=self.catalog_service,
            policy=self.policy,
        )
        self.last_invalidation_report: dict[str, Any] | None = None
        self.invalidation_history: list[dict[str, Any]] = []
        self.ban_registry.subscribe(self._handle_ban_policy_changed)
        self.receipt_service = SeedRewriteReceiptService(self.store)

        if bootstrap_catalog is not None:
            self.catalog_service.publish_and_activate_file(bootstrap_catalog, canary_ratio=1.0)
        else:
            if not self.catalog_service.list_editions():
                default_cat = Path(
                    os.environ.get("AGRI_SEED_DEFAULT_CATALOG", str(DEFAULT_CATALOG_V1))
                )
                if default_cat.is_file():
                    self.catalog_service.publish_and_activate_file(default_cat, canary_ratio=1.0)

    # ------------------------------------------------------------ 禁推口径热更新

    def _handle_ban_policy_changed(
        self, report: BanPolicyUpdateReport
    ) -> CacheInvalidationReport:
        """注册表变更回调：裁定失效范围并执行定向/全量缓存失效，留存审计报告。"""
        try:
            invalidation = self.cache_adjudicator.adjudicate_report(report)
        except Exception as exc:  # noqa: BLE001 - 裁定故障时保守全量，绝不带着旧缓存继续
            removed, _summaries = self.query_expander.invalidate_all(
                reason=f"失效范围裁定异常，保守全量清空改写缓存：{exc}"
            )
            invalidation = CacheInvalidationReport(
                decision="FULL_FALLBACK",
                reason=f"裁定异常：{exc}",
                strategy="CONSERVATIVE_FULL_FLUSH",
                scope=InvalidationScope(
                    decision="FULL_FALLBACK",
                    reason=f"裁定异常：{exc}",
                    rule_ids=report.changed_rule_ids,
                ),
                before_size=removed,
                evicted_entries=removed,
                retained_entries=self.query_expander.cache_size,
            )
        self.last_invalidation_report = invalidation.to_dict()
        self.invalidation_history.append(self.last_invalidation_report)
        del self.invalidation_history[:-50]
        return invalidation

    def ban_policy_snapshot(self) -> dict[str, Any]:
        """返回当前禁推口径、变更事件与最近一次缓存失效裁定报告。"""
        return {
            "policy": self.ban_registry.snapshot(),
            "events": self.ban_registry.list_events(limit=20),
            "last_invalidation": self.last_invalidation_report,
            "invalidation_history": list(self.invalidation_history[-10:]),
            "expander": {
                "cache_size": self.query_expander.cache_size,
                "invalidation_count": self.query_expander.invalidation_count,
                "policy_invalidation_rounds": self.query_expander.policy_invalidation_rounds,
                "evicted_entry_total": self.query_expander.evicted_entry_total,
            },
        }

    def upsert_ban_rule(self, rule: dict[str, Any] | Any) -> dict[str, Any]:
        """运行期新增或更新一条禁推规则；即时改变改写结果并裁定缓存失效范围。"""
        report = self.ban_registry.upsert_rule(rule, source="runtime_api")
        return {
            "status": "RULE_APPLIED",
            "policy": report.to_dict(),
            "invalidation": self.last_invalidation_report,
        }

    def revoke_ban_rule(self, rule_id: str) -> dict[str, Any]:
        """运行期撤销一条禁推规则；后续改写立即按剩余口径裁决。"""
        report = self.ban_registry.revoke_rule(rule_id, source="runtime_api")
        return {
            "status": "RULE_REVOKED",
            "policy": report.to_dict(),
            "invalidation": self.last_invalidation_report,
        }

    def reload_ban_schedule(
        self,
        schedule_path: str | Path | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """从文件或内存载荷整单重载区域禁推清单，按差异裁定失效范围。"""
        if payload is None:
            path = resolve_ban_schedule_path(schedule_path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            source = str(path)
        else:
            source = "runtime_payload"
        report = self.ban_registry.replace_schedule(payload, source=source)
        return {
            "status": "SCHEDULE_RELOADED",
            "policy": report.to_dict(),
            "invalidation": self.last_invalidation_report if report.changes else None,
        }

    # ------------------------------------------------------------ 目录校验与回退

    def safe_activate_catalog(
        self,
        catalog_path: str | Path | None = None,
        edition_id: str | None = None,
        payload: dict[str, Any] | None = None,
        canary_ratio: float = 1.0,
    ) -> dict[str, Any]:
        """发布/激活目录并执行上线前校验；失败自动隔离候选并恢复上一版有效目录。

        成功时返回 ``status=ACTIVATED``；结构/指纹/解析任一校验失败时候选版本
        置为 ``QUARANTINED``，槽位回滚到调用前的上一版有效主目录，运行时继续
        用旧版有效目录改写，绝不把坏目录切到线上。
        """
        # 1) 解析候选来源与原始载荷（不做严格快照构建，避免坏记录在发布返回期抛错）。
        raw_payload: dict[str, Any] | None = None
        candidate_id: str | None = None
        source_error: str | None = None

        if payload is not None:
            raw_payload = payload if isinstance(payload, dict) else None
            if raw_payload is None:
                source_error = "payload 必须是 JSON 对象"
            else:
                candidate_id = str(raw_payload.get("edition_id", "")).strip() or None
        elif catalog_path is not None:
            path = Path(catalog_path)
            try:
                raw_payload = json.loads(path.read_text(encoding="utf-8"))
                candidate_id = str(raw_payload.get("edition_id", "")).strip() or None
            except FileNotFoundError:
                source_error = f"审定目录文件不存在：{path}"
            except json.JSONDecodeError as exc:
                source_error = f"审定目录 JSON 解析失败：{exc}"
        elif edition_id is not None:
            candidate_id = str(edition_id).strip()
        else:
            raise ValueError("必须提供 catalog_path、edition_id 或 payload 之一")

        previous_slot = self.catalog_service.get_activation_slot()
        previous_active_id = str(previous_slot["active_edition_id"]) if previous_slot else None

        def _fallback(errors: list[str], stage: str) -> dict[str, Any]:
            """隔离候选并恢复上一版有效目录，构造统一的故障恢复响应。"""
            quarantined = False
            if candidate_id:
                quarantined = self.catalog_service.quarantine_edition(
                    candidate_id, reason="；".join(errors)
                )
                self.query_expander.invalidate_edition(
                    candidate_id, reason=f"候选目录 {candidate_id} 校验失败被隔离，清理其缓存"
                )
            restored_summary: dict[str, Any] | None = None
            rollback_receipt: dict[str, Any] | None = None
            if previous_active_id and previous_active_id != candidate_id:
                rollback = self.catalog_service.rollback(previous_active_id)
                restored_summary = self.catalog_service.get_edition(previous_active_id).to_summary()
                rollback_receipt = rollback.to_dict()
            else:
                try:
                    restored_summary = self.catalog_service.get_active_edition().to_summary()
                except Exception:  # noqa: BLE001
                    restored_summary = None
            return {
                "status": "QUARANTINED_FALLBACK",
                "ok": False,
                "fallback": True,
                "stage": stage,
                "quarantined_edition_id": candidate_id if quarantined else (candidate_id or None),
                "quarantined": quarantined,
                "errors": errors,
                "previous_active_edition_id": previous_active_id,
                "restored_edition_id": restored_summary.get("edition_id") if restored_summary else None,
                "restored_edition": restored_summary,
                "rollback": rollback_receipt,
            }

        if source_error is not None:
            return _fallback([source_error], stage="source_load")

        # 2) 文件/载荷来源：先做结构校验，失败直接隔离已发布候选（若行已落库）并回退。
        structural_errors: list[str] = []
        if raw_payload is not None:
            structural_errors = validate_catalog_payload(raw_payload)
            try:
                self.catalog_service.publish_payload(raw_payload)
            except FingerprintMismatchError as exc:
                # 同 edition_id 不同内容的重发冲突：候选内容未入库，按校验失败处理。
                structural_errors.append(f"发布指纹冲突：{exc}")
            except (KeyError, ValueError, TypeError) as exc:
                # 结构校验可能漏掉的解析期问题（如枚举/类型），记录后继续隔离流程。
                structural_errors.append(f"目录解析失败：{exc}")
            if structural_errors:
                return _fallback(structural_errors, stage="structural_validation")

        # 3) 已发布版本（含 edition_id 直传与刚发布的载荷）：激活前完整校验。
        try:
            assert candidate_id is not None
            self.catalog_service.validate_edition(candidate_id)
            receipt = self.catalog_service.activate(candidate_id, canary_ratio=canary_ratio)
            active = self.catalog_service.get_edition(candidate_id)
            self.query_expander.invalidate_edition(
                candidate_id, reason=f"目录 {candidate_id} 激活，清理其历史缓存命名空间"
            )
            return {
                "status": "ACTIVATED",
                "ok": True,
                "fallback": False,
                "activation": receipt.to_dict(),
                "edition": active.to_summary(),
                "previous_active_edition_id": previous_active_id,
            }
        except (FingerprintMismatchError, CatalogValidationError, ValueError, KeyError,
                json.JSONDecodeError, OSError) as exc:
            errors = list(getattr(exc, "errors", None) or [str(exc)])
            return _fallback(errors, stage="validation_or_activation")

    def reassess_receipt(self, receipt_id: str) -> dict[str, Any]:
        """按历史凭证钉住其声明的目录版本重新执行全链路改写。

        灰度期间新增的禁推若只声明新版本范围，旧版凭证/旧版查单重算时仍使用
        原目录快照与原版本规则范围，不会被新管控口径误伤。
        """
        receipt = self.receipt_service.get_receipt(receipt_id)
        if receipt is None:
            raise KeyError(f"未找到凭证：{receipt_id}")
        pinned_snapshot = self.catalog_service.get_edition(receipt.edition_id)
        return self.rewrite_query(
            raw_query=receipt.raw_query,
            province=receipt.province,
            thermal_zone=receipt.thermal_zone or None,
            query_id=f"REPLAY-{receipt.receipt_id}",
            pinned_snapshot=pinned_snapshot,
        )

    def activate_catalog(
        self,
        catalog_path: str | Path | None = None,
        edition_id: str | None = None,
        payload: dict[str, Any] | None = None,
        canary_ratio: float = 1.0,
    ) -> dict[str, Any]:
        """发布并激活审定目录版本，支持全量生效与灰度比例切流。

        严格路径：发布前先做结构校验，坏目录直接抛
        :class:`CatalogValidationError`，不污染版本库、不切换生效槽位；
        校验失败的自动隔离与上一版恢复请用 :meth:`safe_activate_catalog`。
        """
        if payload is not None:
            errors = validate_catalog_payload(payload)
            if errors:
                raise CatalogValidationError(str(payload.get("edition_id", "")).strip() or "<unknown>", errors)
            snap = self.catalog_service.publish_payload(payload)
            target_id = snap.edition_id
        elif catalog_path is not None:
            path = Path(catalog_path)
            raw_payload = json.loads(path.read_text(encoding="utf-8"))
            errors = validate_catalog_payload(raw_payload)
            if errors:
                raise CatalogValidationError(
                    str(raw_payload.get("edition_id", "")).strip() or path.name, errors
                )
            snap = self.catalog_service.publish_from_file(catalog_path)
            target_id = snap.edition_id
        elif edition_id is not None:
            target_id = edition_id
        else:
            raise ValueError("必须提供 catalog_path、payload 或 edition_id 之一")

        receipt = self.catalog_service.activate(target_id, canary_ratio=canary_ratio)
        active = self.catalog_service.get_edition(target_id)
        return {
            "activation": receipt.to_dict(),
            "edition": active.to_summary(),
        }

    def rewrite_query(
        self,
        raw_query: str,
        province: str,
        thermal_zone: str | None = None,
        query_id: str = "Q-ADHOC",
        routing_key: str | None = None,
        alpha_override: float | None = None,
        pinned_snapshot: CatalogEditionSnapshot | None = None,
    ) -> dict[str, Any]:
        """执行 M1 -> M3 -> M2 -> M4 -> M5 -> M6 -> M7 端到端改写与阻断流水线。

        ``pinned_snapshot`` 用于旧版凭证重算等场景：显式钉住某一目录版本，
        不受当前灰度槽位切换影响；规则的 ``edition_scope`` 仍会二次限定管控口径。
        """
        # M1: 方言切分与原文字符偏移标准化
        query_view = self.dialect_mapper.parse_query(raw_query)
        span_evidence = self.dialect_mapper.extract_span_evidence(query_view)

        # M3: 读取当前生效审定目录版本快照（支持灰度路由与指纹验证）；
        # 钉住快照（旧版查单/凭证重放）时直接使用指定版本。
        snapshot = pinned_snapshot or self.catalog_service.get_active_edition(
            routing_key=routing_key or query_id
        )

        # M2: 基于生效版本构建别名等价类映射与替代链环检测
        mentions = list(query_view.variety_mentions)
        if not mentions:
            mentions = [
                tok.normalized_text
                for tok in query_view.tokens
                if tok.category.value == "UNKNOWN"
            ]
        equiv_index, resolutions = self.equivalents_service.resolve_mentions(
            mentions=mentions,
            snapshot=snapshot,
        )

        matched_codes: list[str] = []
        for res in resolutions:
            if res.matched and res.approval_code and res.approval_code not in matched_codes:
                matched_codes.append(res.approval_code)

        # M4: 积温带路由、温度缩放校准与 OOD 拒识
        routing = self.climate_router.route_and_calibrate(
            query_view=query_view,
            snapshot=snapshot,
            province=province,
            requested_zone=thermal_zone,
            matched_approval_codes=matched_codes,
        )

        # 确定进入合规拦截层的候选审定号集合
        candidate_codes = list(matched_codes)
        if not candidate_codes and not routing.is_ood:
            candidate_codes = [c.approval_code for c in routing.ranked_candidates[:3]]

        # M5: 跨区禁推/撤销审定显式优先级拦截与空命中安全评测
        shield = self.ban_shield.screen_candidates(
            candidate_codes=candidate_codes,
            province=province,
            thermal_zone=routing.resolved_zone_id,
            snapshot=snapshot,
            resolutions=resolutions,
        )

        # M6: 带长度归一化、n-gram 阻塞与目录指纹缓存失效的束搜索改写扩展
        expansion = self.query_expander.expand_query(
            query_view=query_view,
            snapshot=snapshot,
            routing=routing,
            shield=shield,
            alpha_override=alpha_override,
        )

        # M7: 审定改写方案与禁推阻断凭证落盘 SQLite WAL
        receipt = self.receipt_service.issue_and_record_receipt(
            query_id=query_id,
            query_view=query_view,
            snapshot=snapshot,
            resolutions=resolutions,
            routing=routing,
            shield=shield,
            expansion=expansion,
            span_evidence=span_evidence,
        )

        return {
            "receipt": receipt.to_dict(),
            "edition": snapshot.to_summary(),
            "lineage_summary": equiv_index.to_summary(),
            "alignment": query_view.alignment.to_dict(),
            "expansion_plan": expansion.to_dict(),
        }

    def health_payload(self) -> dict[str, Any]:
        active = self.catalog_service.get_active_edition()
        stats = self.receipt_service.ledger_stats()
        return {
            "status": "ok",
            "service": "agri_seed_query",
            "sqlite_journal_mode": self.store.journal_mode(),
            "active_edition": active.to_summary(),
            "ledger_total": stats.total_receipts,
            "expander_cache_size": self.query_expander.cache_size,
            "expander_cache_invalidations": self.query_expander.invalidation_count,
            "ban_policy_revision": self.ban_registry.revision,
            "ban_policy_fingerprint": self.ban_registry.fingerprint,
            "ban_rule_count": len(self.ban_registry),
            "last_cache_invalidation": self.last_invalidation_report,
        }

    # 兼容性别名：为不同调用方/测试约定提供等价入口，行为与主方法完全一致。
    add_ban_rule = upsert_ban_rule
    update_ban_rule = upsert_ban_rule
    remove_ban_rule = revoke_ban_rule
    delete_ban_rule = revoke_ban_rule
    reload_ban_policy = reload_ban_schedule
    safe_activate = safe_activate_catalog
    replay_receipt = reassess_receipt


ROUTES_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康与当前生效审定目录探针"},
    {"method": "GET", "path": "/routes", "summary": "列出全部 HTTP 接口路由"},
    {"method": "GET", "path": "/api/editions", "summary": "查询已发布的审定目录版本列表"},
    {"method": "POST", "path": "/api/editions/activate", "summary": "发布并全量/灰度激活审定目录版本（严格校验）"},
    {"method": "POST", "path": "/api/editions/safe-activate", "summary": "校验失败自动隔离候选目录并恢复上一版有效目录"},
    {"method": "POST", "path": "/api/editions/rollback", "summary": "回滚审定目录至历史版本"},
    {"method": "GET", "path": "/api/bans", "summary": "查询运行期禁推口径版本、规则与失效裁定记录"},
    {"method": "POST", "path": "/api/bans/rules", "summary": "运行期新增/更新省级禁推规则并裁定缓存失效范围"},
    {"method": "POST", "path": "/api/bans/revoke", "summary": "运行期撤销省级禁推规则，立即改变改写结果"},
    {"method": "DELETE", "path": "/api/bans/rules/<rule_id>", "summary": "按规则编号撤销运行期禁推规则"},
    {"method": "POST", "path": "/api/bans/reload", "summary": "从清单文件或载荷整单重载禁推口径"},
    {"method": "POST", "path": "/api/rewrite", "summary": "执行方言品种改写与跨区禁推阻断流水线"},
    {"method": "GET", "path": "/api/receipts", "summary": "按条件检索改写与阻断凭证台账"},
    {"method": "GET", "path": "/api/receipts/<receipt_id>", "summary": "按凭证编号读取单条审计凭证"},
    {"method": "POST", "path": "/api/receipts/<receipt_id>/reassess", "summary": "钉住凭证原目录版本按最新口径重算"},
)


def dispatch(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    runtime: SeedQueryRuntime | None = None,
) -> tuple[int, dict[str, Any]]:
    """无网络依赖的纯函数 HTTP 请求分发器，供服务处理与单元测试共用。"""
    parsed = urlparse(path)
    clean_path = parsed.path.rstrip("/") or "/"
    query_params = parse_qs(parsed.query)
    verb = method.upper()
    body = payload or {}

    if verb == "GET" and clean_path == "/routes":
        return 200, {"routes": list(ROUTES_CATALOG)}

    rt = runtime if runtime is not None else SeedQueryRuntime()

    try:
        if verb == "GET" and clean_path == "/healthz":
            return 200, rt.health_payload()

        if verb == "GET" and clean_path == "/api/editions":
            return 200, {
                "editions": rt.catalog_service.list_editions(),
                "active": rt.catalog_service.get_active_edition().to_summary(),
            }

        if verb == "POST" and clean_path == "/api/editions/activate":
            result = rt.activate_catalog(
                catalog_path=body.get("catalog_path"),
                edition_id=body.get("edition_id"),
                payload=body.get("payload"),
                canary_ratio=float(body.get("canary_ratio", 1.0)),
            )
            return 200, result

        if verb == "POST" and clean_path == "/api/editions/rollback":
            edition_id = str(body.get("edition_id", "")).strip()
            if not edition_id:
                return 400, {"error": "缺少必填字段 edition_id"}
            receipt = rt.catalog_service.rollback(edition_id)
            return 200, {"rollback": receipt.to_dict()}

        if verb == "POST" and clean_path in (
            "/api/editions/safe-activate",
            "/api/editions/auto-activate",
            "/api/editions/validate-activate",
        ):
            result = rt.safe_activate_catalog(
                catalog_path=body.get("catalog_path"),
                edition_id=body.get("edition_id"),
                payload=body.get("payload"),
                canary_ratio=float(body.get("canary_ratio", 1.0)),
            )
            return 200, result

        if verb == "GET" and clean_path == "/api/bans":
            return 200, rt.ban_policy_snapshot()

        if verb == "POST" and clean_path in (
            "/api/bans/rules",
            "/api/bans/add",
            "/api/bans/update",
            "/api/ban-rules",
        ):
            rule_payload = body.get("rule") if isinstance(body.get("rule"), dict) else body
            if not isinstance(rule_payload, dict) or not str(rule_payload.get("rule_id", "")).strip():
                return 400, {"error": "请求体必须是包含 rule_id 的禁推规则对象，或使用 {'rule': {...}} 包装"}
            return 200, rt.upsert_ban_rule(rule_payload)

        if verb == "POST" and clean_path in (
            "/api/bans/revoke",
            "/api/bans/remove",
            "/api/bans/delete",
        ):
            rule_id = str(body.get("rule_id", "")).strip()
            if not rule_id:
                return 400, {"error": "缺少必填字段 rule_id"}
            return 200, rt.revoke_ban_rule(rule_id)

        if verb == "DELETE" and clean_path.startswith("/api/bans/rules/"):
            rule_id = clean_path.split("/api/bans/rules/", 1)[1].strip()
            if not rule_id:
                return 400, {"error": "缺少规则编号"}
            return 200, rt.revoke_ban_rule(rule_id)

        if verb == "POST" and clean_path in ("/api/bans/reload", "/api/ban-policy/reload"):
            return 200, rt.reload_ban_schedule(
                schedule_path=body.get("schedule_path"),
                payload=body.get("payload"),
            )

        if verb == "POST" and clean_path.startswith("/api/receipts/") and clean_path.endswith("/reassess"):
            receipt_id = clean_path.removeprefix("/api/receipts/").removesuffix("/reassess").strip("/")
            try:
                result = rt.reassess_receipt(receipt_id)
            except KeyError as exc:
                return 404, {"error": str(exc)}
            return 200, result

        if verb == "POST" and clean_path == "/api/rewrite":
            raw_query = str(body.get("raw_query", "")).strip()
            province = str(body.get("province", "")).strip()
            if not raw_query or not province:
                return 400, {"error": "raw_query 与 province 为必填字段"}
            result = rt.rewrite_query(
                raw_query=raw_query,
                province=province,
                thermal_zone=body.get("thermal_zone"),
                query_id=str(body.get("query_id", "Q-HTTP")),
                routing_key=body.get("routing_key"),
            )
            return 200, result

        if verb == "GET" and clean_path == "/api/receipts":
            edition_id = query_params.get("edition_id", [None])[0]
            province = query_params.get("province", [None])[0]
            status = query_params.get("verdict_status", [None])[0]
            limit = int(query_params.get("limit", ["20"])[0])
            items = rt.receipt_service.list_receipts(
                edition_id=edition_id,
                province=province,
                verdict_status=status,
                limit=limit,
            )
            return 200, {
                "stats": rt.receipt_service.ledger_stats().to_dict(),
                "receipts": [r.to_dict() for r in items],
            }

        if verb == "GET" and clean_path.startswith("/api/receipts/"):
            receipt_id = clean_path.split("/api/receipts/", 1)[1].strip()
            found = rt.receipt_service.get_receipt(receipt_id)
            if found is None:
                return 404, {"error": f"未找到凭证：{receipt_id}"}
            return 200, {"receipt": found.to_dict()}

        return 404, {"error": f"未定义路由：{verb} {clean_path}"}
    except FingerprintMismatchError as exc:
        return 409, {"error": str(exc), "code": "FINGERPRINT_MISMATCH"}
    except (ValueError, KeyError, FileNotFoundError) as exc:
        return 400, {"error": str(exc)}


def make_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    runtime: SeedQueryRuntime | None = None,
) -> ThreadingHTTPServer:
    """构造基于 ThreadingHTTPServer 的农资改写标准库 HTTP 服务。"""
    shared_runtime = runtime if runtime is not None else SeedQueryRuntime()

    class _SeedQueryHandler(BaseHTTPRequestHandler):
        def _write_json(self, status_code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            code, resp = dispatch("GET", self.path, None, runtime=shared_runtime)
            self._write_json(code, resp)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except json.JSONDecodeError:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": "请求体不是有效 JSON"})
                return
            code, resp = dispatch("POST", self.path, payload, runtime=shared_runtime)
            self._write_json(code, resp)

        def do_DELETE(self) -> None:
            # 规则撤销等 DELETE 路由无请求体，直接进入纯函数分发器。
            code, resp = dispatch("DELETE", self.path, None, runtime=shared_runtime)
            self._write_json(code, resp)

        def log_message(self, format: str, *args: object) -> None:
            return

    return ThreadingHTTPServer((host, port), _SeedQueryHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动 agri_seed_query HTTP 服务")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址")
    parser.add_argument("--port", type=int, default=8000, help="监听端口")
    parser.add_argument("--db-path", default=None, help="SQLite WAL 文件路径")
    args = parser.parse_args(argv)

    runtime = SeedQueryRuntime(db_path=args.db_path)
    server = make_http_server(host=args.host, port=args.port, runtime=runtime)
    print(json.dumps({"event": "server_started", "host": args.host, "port": args.port}, ensure_ascii=False))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
