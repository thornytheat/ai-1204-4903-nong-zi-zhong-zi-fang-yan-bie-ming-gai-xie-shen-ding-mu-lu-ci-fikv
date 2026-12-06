"""农资种子方言别名改写与审定目录生效命令行入口 (CLI)。"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from agri_seed_query.api import PROJECT_ROOT, SeedQueryRuntime

SAMPLE_DIR = PROJECT_ROOT / "sample_data"


def run_demo_scenario(db_path: str | Path | None = None) -> dict[str, Any]:
    """执行常规农户方言查询改写演练（激活 v1 审定目录并处理全部正常样例）。"""
    tmp_ctx = tempfile.TemporaryDirectory(prefix="agri_seed_demo_") if db_path is None else None
    try:
        effective_db = Path(db_path) if db_path is not None else Path(tmp_ctx.name) / "demo.sqlite3"
        runtime = SeedQueryRuntime(
            db_path=effective_db,
            bootstrap_catalog=SAMPLE_DIR / "approval_catalog_v1.json",
        )
        queries = json.loads((SAMPLE_DIR / "farmer_queries_normal.json").read_text(encoding="utf-8"))
        results: list[dict[str, Any]] = []
        for item in queries:
            outcome = runtime.rewrite_query(
                raw_query=item["raw_query"],
                province=item["province"],
                thermal_zone=item.get("thermal_zone"),
                query_id=item["query_id"],
            )
            results.append(
                {
                    "query_id": item["query_id"],
                    "raw_query": item["raw_query"],
                    "province": item["province"],
                    "verdict_status": outcome["receipt"]["verdict_status"],
                    "receipt_id": outcome["receipt"]["receipt_id"],
                    "top_expansion": (
                        outcome["receipt"]["expansions"][0]["rewritten_query"]
                        if outcome["receipt"]["expansions"]
                        else None
                    ),
                    "all_spans_valid": outcome["alignment"]["all_spans_valid"],
                    "blocking_notice": outcome["receipt"]["blocking_notice"],
                }
            )
        return {
            "mode": "demo",
            "active_edition": runtime.catalog_service.get_active_edition().to_summary(),
            "ledger_stats": runtime.receipt_service.ledger_stats().to_dict(),
            "processed": results,
        }
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def run_degraded_scenario(db_path: str | Path | None = None) -> dict[str, Any]:
    """执行退化与边界演练：v1->v2 审定目录热切换、缓存失效、跨区禁推、OOD拒识与环检测。"""
    tmp_ctx = tempfile.TemporaryDirectory(prefix="agri_seed_degraded_") if db_path is None else None
    try:
        effective_db = Path(db_path) if db_path is not None else Path(tmp_ctx.name) / "degraded.sqlite3"
        runtime = SeedQueryRuntime(
            db_path=effective_db,
            bootstrap_catalog=SAMPLE_DIR / "approval_catalog_v1.json",
        )

        # 先在 v1 目录下预热一次先玉335在河南的改写（v1 未省级禁推先玉335）
        warmup_v1 = runtime.rewrite_query(
            raw_query="大棒335 耐密",
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            query_id="Q-WARMUP-V1",
        )

        # 升级激活 v2 审定目录（新增先玉1483、河南先玉335省级禁推、含替代链有向环测试边）
        v2_activation = runtime.activate_catalog(
            catalog_path=SAMPLE_DIR / "approval_catalog_v2.json",
            canary_ratio=1.0,
        )

        degraded_queries = json.loads(
            (SAMPLE_DIR / "farmer_queries_degraded.json").read_text(encoding="utf-8")
        )
        outcomes: list[dict[str, Any]] = []
        for item in degraded_queries:
            res = runtime.rewrite_query(
                raw_query=item["raw_query"],
                province=item["province"],
                thermal_zone=item.get("thermal_zone"),
                query_id=item["query_id"],
            )
            outcomes.append(
                {
                    "query_id": item["query_id"],
                    "scenario": item["scenario"],
                    "raw_query": item["raw_query"],
                    "verdict_status": res["receipt"]["verdict_status"],
                    "receipt_id": res["receipt"]["receipt_id"],
                    "blocked_count": len(res["receipt"]["shield_summary"]["blocked_verdicts"]),
                    "expansion_count": len(res["receipt"]["expansions"]),
                    "is_ood": res["receipt"]["routing_summary"]["is_ood"],
                    "all_spans_valid": res["alignment"]["all_spans_valid"],
                    "blocking_notice": res["receipt"]["blocking_notice"],
                }
            )

        return {
            "mode": "degraded",
            "v1_warmup_verdict": warmup_v1["receipt"]["verdict_status"],
            "v2_activation": v2_activation,
            "cache_invalidations_after_v2": runtime.query_expander.invalidation_count,
            "equivalents_rebuilds": runtime.equivalents_service.rebuild_count,
            "ledger_stats": runtime.receipt_service.ledger_stats().to_dict(),
            "degraded_cases": outcomes,
        }
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agri_seed_query",
        description="农资种子方言别名改写与审定目录词典生效 CLI",
    )
    parser.add_argument("--db-path", default=None, help="SQLite WAL 数据库路径")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("demo", help="运行正常方言改写演练")
    subparsers.add_parser("degraded", help="运行退化异常与版本切换演练")

    p_act = subparsers.add_parser("activate", help="发布并激活审定目录版本")
    p_act.add_argument("--catalog", default=None, help="审定目录 JSON 文件路径")
    p_act.add_argument("--edition-id", default=None, help="已发布的审定目录版本 ID")
    p_act.add_argument("--canary-ratio", type=float, default=1.0, help="灰度比例 (0, 1]")

    p_safe = subparsers.add_parser(
        "safe-activate", help="校验失败自动隔离候选目录并恢复上一版有效目录"
    )
    p_safe.add_argument("--catalog", default=None, help="审定目录 JSON 文件路径")
    p_safe.add_argument("--edition-id", default=None, help="已发布的审定目录版本 ID")
    p_safe.add_argument("--canary-ratio", type=float, default=1.0, help="灰度比例 (0, 1]")

    subparsers.add_parser("ban-list", help="查看运行期禁推口径版本、规则与失效裁定记录")

    p_ban_add = subparsers.add_parser("ban-add", help="运行期新增/更新一条禁推规则并裁定缓存失效范围")
    p_ban_add.add_argument("--rule-json", default=None, help="单条规则的 JSON 字符串")
    p_ban_add.add_argument("--rule-file", default=None, help="单条规则 JSON 文件路径")

    p_ban_revoke = subparsers.add_parser("ban-revoke", help="运行期撤销一条禁推规则")
    p_ban_revoke.add_argument("--rule-id", required=True, help="待撤销规则编号")

    p_ban_reload = subparsers.add_parser("ban-reload", help="从禁推清单文件整单重载口径")
    p_ban_reload.add_argument("--schedule", default=None, help="禁推清单 JSON 路径（默认取环境/样例）")

    p_rw = subparsers.add_parser("rewrite", help="执行单条农户方言查询改写")
    p_rw.add_argument("--query", required=True, help="农户原始方言搜索词")
    p_rw.add_argument("--province", required=True, help="所在省份")
    p_rw.add_argument("--zone", default=None, help="显式积温带代码")
    p_rw.add_argument("--query-id", default="Q-CLI", help="查询跟踪编号")

    p_rc = subparsers.add_parser("receipts", help="检索已落盘的改写与阻断凭证台账")
    p_rc.add_argument("--edition-id", default=None, help="按审定版本过滤")
    p_rc.add_argument("--province", default=None, help="按省份过滤")
    p_rc.add_argument("--status", default=None, help="按处置状态过滤")
    p_rc.add_argument("--limit", type=int, default=20, help="最大返回条数")
    p_rc.add_argument("--export", default=None, help="原子导出 JSON 审计快照路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        output = run_demo_scenario(db_path=args.db_path)
    elif args.command == "degraded":
        output = run_degraded_scenario(db_path=args.db_path)
    elif args.command == "activate":
        runtime = SeedQueryRuntime(db_path=args.db_path)
        output = runtime.activate_catalog(
            catalog_path=args.catalog,
            edition_id=args.edition_id,
            canary_ratio=args.canary_ratio,
        )
    elif args.command == "safe-activate":
        runtime = SeedQueryRuntime(db_path=args.db_path)
        output = runtime.safe_activate_catalog(
            catalog_path=args.catalog,
            edition_id=args.edition_id,
            canary_ratio=args.canary_ratio,
        )
    elif args.command == "ban-list":
        runtime = SeedQueryRuntime(db_path=args.db_path)
        output = runtime.ban_policy_snapshot()
    elif args.command == "ban-add":
        if args.rule_json:
            rule_payload = json.loads(args.rule_json)
        elif args.rule_file:
            rule_payload = json.loads(Path(args.rule_file).read_text(encoding="utf-8"))
        else:
            parser.error("ban-add 需要 --rule-json 或 --rule-file")
            return 2
        runtime = SeedQueryRuntime(db_path=args.db_path)
        output = runtime.upsert_ban_rule(rule_payload)
    elif args.command == "ban-revoke":
        runtime = SeedQueryRuntime(db_path=args.db_path)
        output = runtime.revoke_ban_rule(args.rule_id)
    elif args.command == "ban-reload":
        runtime = SeedQueryRuntime(db_path=args.db_path)
        output = runtime.reload_ban_schedule(schedule_path=args.schedule)
    elif args.command == "rewrite":
        runtime = SeedQueryRuntime(db_path=args.db_path)
        output = runtime.rewrite_query(
            raw_query=args.query,
            province=args.province,
            thermal_zone=args.zone,
            query_id=args.query_id,
        )
    elif args.command == "receipts":
        runtime = SeedQueryRuntime(db_path=args.db_path)
        if args.export:
            export_info = runtime.receipt_service.export_audit_json(
                target_path=args.export,
                edition_id=args.edition_id,
                limit=args.limit,
            )
            output = {"exported": export_info}
        else:
            receipts = runtime.receipt_service.list_receipts(
                edition_id=args.edition_id,
                province=args.province,
                verdict_status=args.status,
                limit=args.limit,
            )
            output = {
                "stats": runtime.receipt_service.ledger_stats().to_dict(),
                "receipts": [r.to_dict() for r in receipts],
            }
    else:
        parser.error(f"未知子命令：{args.command}")
        return 2

    sys.stdout.write(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
