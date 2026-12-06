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
from agri_seed_query.approval_catalog_ver import (
    ApprovalCatalogService,
    FingerprintMismatchError,
)
from agri_seed_query.banned_seed_shield import BannedSeedShieldService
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
        self.ban_shield = BannedSeedShieldService(
            catalog_service=self.catalog_service,
            schedule_path=ban_schedule_path,
            policy=self.policy,
        )
        self.query_expander = AgronomyQueryExpanderService(self.policy)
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

    def activate_catalog(
        self,
        catalog_path: str | Path | None = None,
        edition_id: str | None = None,
        payload: dict[str, Any] | None = None,
        canary_ratio: float = 1.0,
    ) -> dict[str, Any]:
        """发布并激活审定目录版本，支持全量生效与灰度比例切流。"""
        if payload is not None:
            snap = self.catalog_service.publish_payload(payload)
            target_id = snap.edition_id
        elif catalog_path is not None:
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
    ) -> dict[str, Any]:
        """执行 M1 -> M3 -> M2 -> M4 -> M5 -> M6 -> M7 端到端改写与阻断流水线。"""
        # M1: 方言切分与原文字符偏移标准化
        query_view = self.dialect_mapper.parse_query(raw_query)
        span_evidence = self.dialect_mapper.extract_span_evidence(query_view)

        # M3: 读取当前生效审定目录版本快照（支持灰度路由与指纹验证）
        snapshot = self.catalog_service.get_active_edition(routing_key=routing_key or query_id)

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
            "expander_cache_invalidations": self.query_expander.invalidation_count,
        }


ROUTES_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康与当前生效审定目录探针"},
    {"method": "GET", "path": "/routes", "summary": "列出全部 HTTP 接口路由"},
    {"method": "GET", "path": "/api/editions", "summary": "查询已发布的审定目录版本列表"},
    {"method": "POST", "path": "/api/editions/activate", "summary": "发布并全量/灰度激活审定目录版本"},
    {"method": "POST", "path": "/api/editions/rollback", "summary": "回滚审定目录至历史版本"},
    {"method": "POST", "path": "/api/rewrite", "summary": "执行方言品种改写与跨区禁推阻断流水线"},
    {"method": "GET", "path": "/api/receipts", "summary": "按条件检索改写与阻断凭证台账"},
    {"method": "GET", "path": "/api/receipts/<receipt_id>", "summary": "按凭证编号读取单条审计凭证"},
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
