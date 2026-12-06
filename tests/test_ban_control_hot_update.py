"""管控口径热更新、失效范围裁定、灰度版本隔离与目录校验自动回退的回归测试。

覆盖需求：
1. 区域突发禁推令后，新改写回执立即体现最新管控口径（修订号 + 命中规则）；
2. 禁推规则更新时系统裁定失效范围：主品种 + 全部方言别名等价闭包定向清退，
   无关品种缓存保留；范围不可裁定/强制保守时全量兜底；
3. 运行期新增/撤销省级禁推即时改变改写结果（无需重启）；
4. 灰度期间新增禁推只作用于声明的目录版本，旧版查单缓存与结果不被误伤；
5. 目录校验失败自动隔离候选版本并恢复上一版有效目录继续改写。
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from agri_seed_query.agronomy_query_expander import (
    AgronomyQueryExpanderService,
    CacheScopeAdjudicator,
    build_rule_scope,
)
from agri_seed_query.api import SeedQueryRuntime, dispatch
from agri_seed_query.approval_catalog_ver import (
    ApprovalCatalogService,
    CatalogValidationError,
)
from agri_seed_query.banned_seed_shield import (
    BanPolicyRegistry,
    BannedSeedShieldService,
)
from agri_seed_query.cli import main as cli_main
from agri_seed_query.climate_zone_router import ClimateZoneRouterService
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.dialect_token_mapper import DialectTokenMapperService

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
HOT_958_V2_RULE = json.loads(
    (SAMPLE_DIR / "ban_rule_zhengdan958_henan_v2.json").read_text(encoding="utf-8")
)


def make_rule(
    rule_id: str,
    code: str,
    name: str,
    *,
    scope: tuple[str, ...] = ("NAT-2025-Q4",),
    provinces: tuple[str, ...] = ("河南",),
    zones: tuple[str, ...] = ("HUANGHUAI_SUMMER",),
    rule_type: str = "PROVINCIAL_BAN",
    priority: int = 80,
    reason: str = "测试突发禁推",
) -> dict:
    return {
        "rule_id": rule_id,
        "edition_scope": list(scope),
        "approval_code": code,
        "canonical_name": name,
        "rule_type": rule_type,
        "priority": priority,
        "provinces": list(provinces),
        "zones": list(zones),
        "reason": reason,
    }


class TestBanPolicyRegistryHotUpdate(unittest.TestCase):
    """M5 运行期规则注册表：增改撤、修订指纹、订阅与 SQLite 持久化。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_ban_reg_")
        self.db_path = Path(self._tmp.name) / "registry.sqlite3"
        self.store = CatalogSQLiteStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_upsert_add_update_revoke_revision_and_listeners(self) -> None:
        registry = BanPolicyRegistry(
            rules=[make_rule("R-BASE", "国审玉2000009", "郑单958")],
            schedule_id="BAN-BASE",
            policy_version="2026.03",
            store=self.store,
        )
        events: list = []
        registry.subscribe(lambda report: events.append(report.revision))
        self.assertEqual(registry.revision, 0)
        self.assertEqual(len(registry), 1)

        added = registry.upsert_rule(
            make_rule("R-HOT-1", "国审玉2004017", "先玉335", scope=("NAT-2025-Q4",))
        )
        self.assertEqual(added.revision, 1)
        self.assertEqual(added.changes[0].change_type, "RULE_ADDED")
        self.assertIn("R-HOT-1", registry)
        fp_after_add = registry.fingerprint

        updated = registry.upsert_rule(
            make_rule(
                "R-HOT-1",
                "国审玉2004017",
                "先玉335",
                scope=("NAT-2025-Q4",),
                reason="口径升级：扩大到山东",
                provinces=("河南", "山东"),
            )
        )
        self.assertEqual(updated.revision, 2)
        self.assertEqual(updated.changes[0].change_type, "RULE_UPDATED")
        self.assertIn("provinces", updated.changes[0].changed_fields)
        self.assertNotEqual(registry.fingerprint, fp_after_add)

        revoked = registry.revoke_rule("R-HOT-1")
        self.assertEqual(revoked.revision, 3)
        self.assertEqual(revoked.changes[0].change_type, "RULE_REVOKED")
        self.assertNotIn("R-HOT-1", registry)
        self.assertEqual(events, [1, 2, 3])

        with self.assertRaises(KeyError):
            registry.revoke_rule("R-HOT-1")
        missing = registry.revoke_rule("R-NOT-EXIST", missing_ok=True)
        self.assertEqual(missing.revision, 4)

    def test_replace_schedule_diff_and_idempotent_reload(self) -> None:
        registry = BanPolicyRegistry(store=self.store)
        payload_v1 = {
            "schedule_id": "BAN-S",
            "policy_version": "v1",
            "rules": [
                make_rule("R-A", "国审玉2004017", "先玉335"),
                make_rule("R-B", "国审玉2000009", "郑单958"),
            ],
        }
        registry.seed_from_payload(payload_v1)
        calls: list[int] = []
        registry.subscribe(lambda report: calls.append(report.revision))

        payload_v2 = {
            "schedule_id": "BAN-S",
            "policy_version": "v2",
            "rules": [
                # R-A 修改原因
                make_rule("R-A", "国审玉2004017", "先玉335", reason="新口径"),
                # R-B 保留
                make_rule("R-B", "国审玉2000009", "郑单958"),
                # R-C 新增
                make_rule("R-C", "国审玉2010009", "登海605"),
                # R-D 在 v1 中不存在 -> 这里用 R-D 模拟；先在 v1 放 R-D
            ],
        }
        payload_v1["rules"].append(make_rule("R-D", "国审麦20170016", "济麦22"))
        registry.seed_from_payload(payload_v1)
        report = registry.replace_schedule(payload_v2, source="file")
        types = {change.rule_id: change.change_type for change in report.changes}
        self.assertEqual(types["R-A"], "RULE_UPDATED")
        self.assertEqual(types["R-C"], "RULE_ADDED")
        self.assertEqual(types["R-D"], "RULE_REVOKED")
        self.assertEqual(report.revision, 1)
        self.assertEqual(calls, [1])

        # 完全相同的清单重载：无差异、不递增、不触发监听
        before_rev = registry.revision
        noop = registry.replace_schedule(payload_v2)
        self.assertEqual(noop.changes, ())
        self.assertEqual(registry.revision, before_rev)
        self.assertEqual(calls, [1])

    def test_persisted_state_restored_on_new_registry(self) -> None:
        registry = BanPolicyRegistry(store=self.store)
        registry.upsert_rule(HOT_958_V2_RULE)
        self.assertTrue(registry.list_events())

        reloaded = BanPolicyRegistry(store=self.store)
        self.assertTrue(reloaded.load_persisted_state())
        self.assertIn("R-HOT-PROV-958-HN-V2", reloaded)
        self.assertEqual(reloaded.revision, 1)
        rule = reloaded.get_rule("R-HOT-PROV-958-HN-V2")
        self.assertEqual(rule.edition_scope, ("NAT-2026-Q1",))
        self.assertEqual(rule.approval_code, "国审玉2000009")


class TestCacheScopeAdjudication(unittest.TestCase):
    """失效范围裁定：别名闭包完整性、定向清退精度、版本边界与全量兜底。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_scope_")
        store = CatalogSQLiteStore(Path(self._tmp.name) / "scope.sqlite3")
        self.catalog_svc = ApprovalCatalogService(store)
        self.v1_snap, _ = self.catalog_svc.publish_and_activate_file(
            SAMPLE_DIR / "approval_catalog_v1.json"
        )
        self.v2_snap = self.catalog_svc.publish_from_file(SAMPLE_DIR / "approval_catalog_v2.json")
        self.mapper = DialectTokenMapperService()
        self.router = ClimateZoneRouterService()
        self.shield = BannedSeedShieldService(catalog_service=self.catalog_svc)
        self.expander = AgronomyQueryExpanderService()
        self.adjudicator = CacheScopeAdjudicator(self.expander, self.catalog_svc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _warm(self, raw_query: str, province: str, zone: str, code: str, snapshot):
        view = self.mapper.parse_query(raw_query)
        routing = self.router.route_and_calibrate(
            view, snapshot, province, zone, [code]
        )
        shield_res = self.shield.screen_candidates(
            [code], province, zone, snapshot=snapshot
        )
        plan = self.expander.expand_query(view, snapshot, routing, shield_res)
        return plan

    def test_alias_closure_covers_main_code_and_all_dialect_surfaces(self) -> None:
        rule = make_rule(
            "R-NEW-335-HN", "国审玉2004017", "先玉335", scope=("NAT-2025-Q4",)
        )
        scope = self.adjudicator.scope_for_rule(rule)
        self.assertEqual(scope.decision, "TARGETED")
        self.assertIn("国审玉2004017", scope.approval_codes)
        for alias in ("先玉335", "大棒335", "老先玉", "先玉三三五", "XY335"):
            self.assertIn(alias, scope.alias_terms, msg=f"方言别名 {alias} 未进入失效闭包")
        self.assertEqual(scope.edition_ids, ("NAT-2025-Q4",))

    def test_targeted_eviction_clears_alias_entries_but_preserves_others(self) -> None:
        # 先在 v1/河南 上下文预热三条先玉335 的不同方言入口 + 两条无关品种缓存
        self._warm("大棒335 耐密", "河南", "HUANGHUAI_SUMMER", "国审玉2004017", self.v1_snap)
        self._warm("老先玉 耐密", "河南", "HUANGHUAI_SUMMER", "国审玉2004017", self.v1_snap)
        self._warm("先育三三五早熟耐密", "河南", "HUANGHUAI_SUMMER", "国审玉2004017", self.v1_snap)
        plan_958 = self._warm(
            "郑单958 抗倒", "河南", "HUANGHUAI_SUMMER", "国审玉2000009", self.v1_snap
        )
        self._warm("小德美亚 机收", "黑龙江", "NORTHEAST_COLD", "黑审玉2016012", self.v1_snap)
        self.assertEqual(self.expander.cache_size, 5)
        self.assertFalse(plan_958.cache_telemetry.cache_hit)

        rule = make_rule("R-NEW-335-HN-V1", "国审玉2004017", "先玉335", scope=("NAT-2025-Q4",))
        report = self.adjudicator.apply_scope(self.adjudicator.scope_for_rule(rule))

        self.assertEqual(report.decision, "TARGETED")
        self.assertEqual(report.strategy, "ALIAS_CLOSURE_TARGETED")
        self.assertEqual(report.evicted_entries, 3)
        self.assertEqual(report.retained_entries, 2)
        remaining = self.expander.cache_entries_summary()
        self.assertTrue(all("335" not in item["cleaned_query"] for item in remaining))
        self.assertTrue(any(item["allowed_codes"] == ["国审玉2000009"] for item in remaining))

        # 无关品种缓存仍然命中，早高峰无需重算
        again = self._warm(
            "郑单958 抗倒", "河南", "HUANGHUAI_SUMMER", "国审玉2000009", self.v1_snap
        )
        self.assertTrue(again.cache_telemetry.cache_hit)

    def test_alias_text_channel_matches_entries_without_code_overlap(self) -> None:
        # 直接验证词面通道：即使缓存键 allowed_codes 不含受影响审定号，
        # cleaned_query 命中方言别名也必须被裁定清退。
        from agri_seed_query.agronomy_query_expander.cache_scope import InvalidationScope

        scope = InvalidationScope(
            decision="TARGETED",
            reason="unit",
            edition_ids=("NAT-2025-Q4",),
            approval_codes=("国审玉2004017",),
            alias_terms=("大棒335", "先玉335"),
            provinces=("河南",),
            zones=("HUANGHUAI_SUMMER",),
        )
        alias_key = (
            "大棒335 耐密", "河南", "HUANGHUAI_SUMMER", (), 0.72, "NAT-2025-Q4"
        )
        unrelated_key = (
            "郑单958 抗倒", "河南", "HUANGHUAI_SUMMER", ("国审玉2000009",), 0.72, "NAT-2025-Q4"
        )
        self.assertTrue(AgronomyQueryExpanderService._key_matches_scope(alias_key, scope))
        self.assertFalse(
            AgronomyQueryExpanderService._key_matches_scope(unrelated_key, scope)
        )

    def test_edition_scoped_rule_spares_old_edition_namespace(self) -> None:
        # 同一品种在 v1/v2 两个版本命名空间各有一条缓存
        self._warm("郑单958 抗倒", "河南", "HUANGHUAI_SUMMER", "国审玉2000009", self.v1_snap)
        self._warm("郑单958 抗倒", "河南", "HUANGHUAI_SUMMER", "国审玉2000009", self.v2_snap)
        self.assertEqual(self.expander.cache_size, 2)

        rule = make_rule(
            "R-HOT-958-HN-V2",
            "国审玉2000009",
            "郑单958",
            scope=("NAT-2026-Q1",),
        )
        scope = self.adjudicator.scope_for_rule(rule)
        self.assertEqual(scope.edition_ids, ("NAT-2026-Q1",))
        report = self.adjudicator.apply_scope(scope)

        self.assertEqual(report.evicted_entries, 1)
        self.assertEqual(report.retained_entries, 1)
        remaining_editions = {item["edition_id"] for item in self.expander.cache_entries_summary()}
        self.assertEqual(remaining_editions, {"NAT-2025-Q4"})

    def test_unresolvable_scope_and_forced_full_mode_fallback(self) -> None:
        self._warm("郑单958 抗倒", "河南", "HUANGHUAI_SUMMER", "国审玉2000009", self.v1_snap)
        self._warm("小德美亚 机收", "黑龙江", "NORTHEAST_COLD", "黑审玉2016012", self.v1_snap)

        unknown_rule = make_rule("R-GHOST", "国审玉9999999", "幽灵品种", scope=("NAT-2025-Q4",))
        scope = build_rule_scope(
            unknown_rule,
            snapshots_by_edition={"NAT-2025-Q4": self.v1_snap},
            known_edition_ids=["NAT-2025-Q4"],
        )
        self.assertEqual(scope.decision, "FULL_FALLBACK")
        report = self.adjudicator.apply_scope(scope)
        self.assertEqual(report.decision, "FULL_FALLBACK")
        self.assertEqual(report.strategy, "CONSERVATIVE_FULL_FLUSH")
        self.assertEqual(report.evicted_entries, 2)
        self.assertEqual(self.expander.cache_size, 0)

        # 策略配置强制 full：即使范围可裁定也全量清空
        self._warm("郑单958 抗倒", "河南", "HUANGHUAI_SUMMER", "国审玉2000009", self.v1_snap)
        forced = CacheScopeAdjudicator(
            self.expander, self.catalog_svc, policy={"cache_invalidation": {"mode": "full"}}
        )
        rule = make_rule("R-X", "国审玉2000009", "郑单958")
        report = forced.apply_scope(forced.scope_for_rule(rule))
        self.assertEqual(report.strategy, "CONSERVATIVE_FULL_FLUSH")
        self.assertEqual(self.expander.cache_size, 0)


class TestRuntimeHotBanAndCanaryIsolation(unittest.TestCase):
    """端到端：运行期禁推即时生效、回执体现新口径、灰度版本隔离与撤销恢复。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_hot_e2e_")
        self.db_path = Path(self._tmp.name) / "hot.sqlite3"
        self.runtime = SeedQueryRuntime(
            db_path=self.db_path,
            bootstrap_catalog=SAMPLE_DIR / "approval_catalog_v1.json",
        )
        self.runtime.activate_catalog(
            catalog_path=SAMPLE_DIR / "approval_catalog_v2.json", canary_ratio=0.5
        )
        self.k_v1, self.k_v2 = self._pick_canary_keys()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _pick_canary_keys(self) -> tuple[str, str]:
        buckets: dict[str, str] = {}
        for i in range(500):
            key = f"canary-farmer-{i}"
            edition = self.runtime.catalog_service.get_active_edition(routing_key=key).edition_id
            buckets.setdefault(edition, key)
        self.assertIn("NAT-2025-Q4", buckets)
        self.assertIn("NAT-2026-Q1", buckets)
        return buckets["NAT-2025-Q4"], buckets["NAT-2026-Q1"]

    def _rewrite(self, query_id: str, key: str, raw: str = "郑单958 抗倒"):
        return self.runtime.rewrite_query(
            raw_query=raw,
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            query_id=query_id,
            routing_key=key,
        )

    def test_add_v2_scoped_ban_changes_only_canary_and_receipt_tracks_policy(self) -> None:
        # 预热新旧两个版本的同查询缓存（版本命名空间共存）
        old_warm = self._rewrite("OLD-WARM", self.k_v1)
        new_warm = self._rewrite("NEW-WARM", self.k_v2)
        self.assertEqual(old_warm["receipt"]["verdict_status"], "REWRITTEN_APPROVED")
        self.assertEqual(new_warm["receipt"]["verdict_status"], "REWRITTEN_APPROVED")
        self.assertEqual(self.runtime.query_expander.cache_size, 2)

        # 运行期新增仅声明 NAT-2026-Q1 的河南郑单958禁推
        result = self.runtime.upsert_ban_rule(HOT_958_V2_RULE)
        self.assertEqual(result["policy"]["revision"], 1)
        invalidation = result["invalidation"]
        self.assertEqual(invalidation["decision"], "TARGETED")
        self.assertEqual(invalidation["scope"]["edition_ids"], ["NAT-2026-Q1"])
        self.assertEqual(invalidation["evicted_entries"], 1)
        self.assertEqual(invalidation["retained_entries"], 1)

        # 旧版（NAT-2025-Q4）查单：结果不变且缓存仍命中，未被新口径误伤
        old_after = self._rewrite("OLD-AFTER", self.k_v1)
        self.assertEqual(old_after["edition"]["edition_id"], "NAT-2025-Q4")
        self.assertEqual(old_after["receipt"]["verdict_status"], "REWRITTEN_APPROVED")
        self.assertTrue(
            old_after["expansion_plan"]["cache_telemetry"]["cache_hit"],
            msg="旧版缓存应被保留并命中，证明失效范围按版本裁定",
        )
        self.assertIn(
            "ban_policy_rev:1", old_after["receipt"]["audit_tags"]
        )

        # 灰度新版本查单：立即被新禁推阻断，回执携带最新规则与修订号
        new_after = self._rewrite("NEW-AFTER-BAN", self.k_v2)
        self.assertEqual(new_after["edition"]["edition_id"], "NAT-2026-Q1")
        self.assertEqual(new_after["receipt"]["verdict_status"], "BLOCKED_REGULATORY")
        blocked = new_after["receipt"]["shield_summary"]["blocked_verdicts"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["winning_rule_id"], HOT_958_V2_RULE["rule_id"])
        self.assertEqual(
            new_after["receipt"]["shield_summary"]["policy_revision"], 1
        )
        self.assertIn("ban_policy_rev:1", new_after["receipt"]["audit_tags"])

        # 撤销该省级禁推：灰度结果立即恢复放行
        revoke = self.runtime.revoke_ban_rule(HOT_958_V2_RULE["rule_id"])
        self.assertEqual(revoke["policy"]["revision"], 2)
        new_revoked = self._rewrite("NEW-AFTER-REVOKE", self.k_v2)
        self.assertEqual(new_revoked["receipt"]["verdict_status"], "REWRITTEN_APPROVED")

        # 旧版全程不受影响
        old_final = self._rewrite("OLD-FINAL", self.k_v1)
        self.assertEqual(old_final["receipt"]["verdict_status"], "REWRITTEN_APPROVED")

    def test_runtime_registry_direct_mutation_drives_invalidation(self) -> None:
        """直接操作注册表（不经 runtime 门面）时订阅回调仍完成缓存裁定失效。"""
        self._rewrite("DIRECT-WARM-V2", self.k_v2)
        self.assertEqual(self.runtime.query_expander.cache_size, 1)
        self.runtime.ban_registry.upsert_rule(HOT_958_V2_RULE)
        self.assertIsNotNone(self.runtime.last_invalidation_report)
        self.assertEqual(
            self.runtime.last_invalidation_report["scope"]["edition_ids"], ["NAT-2026-Q1"]
        )
        after = self._rewrite("DIRECT-AFTER", self.k_v2)
        self.assertEqual(after["receipt"]["verdict_status"], "BLOCKED_REGULATORY")


class TestCatalogValidationFailover(unittest.TestCase):
    """目录校验失败 -> 自动隔离候选 -> 恢复上一版有效目录继续改写。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_failover_")
        self.db_path = Path(self._tmp.name) / "failover.sqlite3"
        self.runtime = SeedQueryRuntime(
            db_path=self.db_path,
            bootstrap_catalog=SAMPLE_DIR / "approval_catalog_v1.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bad_schema_file_quarantined_and_previous_edition_restored(self) -> None:
        result = self.runtime.safe_activate_catalog(
            catalog_path=SAMPLE_DIR / "approval_catalog_bad_schema.json"
        )
        self.assertEqual(result["status"], "QUARANTINED_FALLBACK")
        self.assertTrue(result["fallback"])
        self.assertEqual(result["quarantined_edition_id"], "NAT-BAD-SCHEMA")
        self.assertTrue(result["quarantined"])
        self.assertEqual(result["restored_edition_id"], "NAT-2025-Q4")
        self.assertTrue(any("approval_code" in err for err in result["errors"]))

        editions = {e["edition_id"]: e["state"] for e in self.runtime.catalog_service.list_editions()}
        self.assertEqual(editions["NAT-BAD-SCHEMA"], "QUARANTINED")
        self.assertEqual(
            self.runtime.catalog_service.get_activation_slot()["active_edition_id"],
            "NAT-2025-Q4",
        )

        # 恢复后改写链路照常工作
        out = self.runtime.rewrite_query(
            raw_query="先育三三五早熟耐密",
            province="吉林",
            thermal_zone="NORTHEAST_COLD",
            query_id="FAILOVER-OK",
        )
        self.assertEqual(out["edition"]["edition_id"], "NAT-2025-Q4")
        self.assertEqual(out["receipt"]["verdict_status"], "REWRITTEN_APPROVED")

    def test_tampered_published_catalog_quarantined_and_restored(self) -> None:
        self.runtime.catalog_service.publish_from_file(SAMPLE_DIR / "approval_catalog_v2.json")
        # 离线篡改 v2 载荷但不更新指纹
        with self.runtime.store.connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM catalog_editions WHERE edition_id = 'NAT-2026-Q1'"
            ).fetchone()
            tampered = json.loads(str(row["payload_json"]))
            tampered["varieties"][0]["status"] = "REVOKED"
            conn.execute(
                "UPDATE catalog_editions SET payload_json = ? WHERE edition_id = 'NAT-2026-Q1'",
                (json.dumps(tampered, ensure_ascii=False),),
            )

        result = self.runtime.safe_activate_catalog(edition_id="NAT-2026-Q1")
        self.assertEqual(result["status"], "QUARANTINED_FALLBACK")
        self.assertEqual(result["quarantined_edition_id"], "NAT-2026-Q1")
        self.assertEqual(result["restored_edition_id"], "NAT-2025-Q4")
        editions = {e["edition_id"]: e["state"] for e in self.runtime.catalog_service.list_editions()}
        self.assertEqual(editions["NAT-2026-Q1"], "QUARANTINED")

        out = self.runtime.rewrite_query(
            raw_query="大棒335 耐密",
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            query_id="TAMPER-FAILOVER",
        )
        self.assertEqual(out["edition"]["edition_id"], "NAT-2025-Q4")
        self.assertEqual(out["receipt"]["verdict_status"], "REWRITTEN_APPROVED")

    def test_valid_catalog_safe_activation_succeeds_and_takes_effect(self) -> None:
        result = self.runtime.safe_activate_catalog(
            catalog_path=SAMPLE_DIR / "approval_catalog_v2.json", canary_ratio=1.0
        )
        self.assertEqual(result["status"], "ACTIVATED")
        self.assertFalse(result["fallback"])
        self.assertEqual(result["edition"]["edition_id"], "NAT-2026-Q1")

        out = self.runtime.rewrite_query(
            raw_query="大棒335 耐密",
            province="河南",
            thermal_zone="HUANGHUAI_SUMMER",
            query_id="SAFE-V2",
        )
        self.assertEqual(out["receipt"]["verdict_status"], "BLOCKED_REGULATORY")
        self.assertEqual(
            out["receipt"]["shield_summary"]["blocked_verdicts"][0]["winning_rule_id"],
            "R-PROV-335-HN",
        )

    def test_strict_activate_rejects_bad_payload_without_switching_slot(self) -> None:
        with self.assertRaises((CatalogValidationError, KeyError, ValueError)):
            self.runtime.activate_catalog(
                catalog_path=SAMPLE_DIR / "approval_catalog_bad_schema.json"
            )
        self.assertEqual(
            self.runtime.catalog_service.get_activation_slot()["active_edition_id"],
            "NAT-2025-Q4",
        )
        out = self.runtime.rewrite_query(
            raw_query="郑丹九五八抗倒", province="河南", thermal_zone="HUANGHUAI_SUMMER",
            query_id="STRICT-OK",
        )
        self.assertEqual(out["receipt"]["verdict_status"], "REWRITTEN_APPROVED")


class TestBanControlHttpAndCli(unittest.TestCase):
    """HTTP 分发器与 CLI 新命令的契约级验证。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_ban_http_")
        self.runtime = SeedQueryRuntime(
            db_path=Path(self._tmp.name) / "http.sqlite3",
            bootstrap_catalog=SAMPLE_DIR / "approval_catalog_v1.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_routes_catalog_lists_new_endpoints(self) -> None:
        code, routes = dispatch("GET", "/routes", runtime=self.runtime)
        self.assertEqual(code, 200)
        paths = {item["path"] for item in routes["routes"]}
        for expected in (
            "/api/bans",
            "/api/bans/rules",
            "/api/bans/revoke",
            "/api/bans/reload",
            "/api/editions/safe-activate",
            "/api/receipts/<receipt_id>/reassess",
        ):
            self.assertIn(expected, paths)

    def test_ban_crud_and_rewrite_via_dispatch(self) -> None:
        code, listing = dispatch("GET", "/api/bans", runtime=self.runtime)
        self.assertEqual(code, 200)
        self.assertEqual(listing["policy"]["revision"], 0)
        self.assertGreaterEqual(listing["policy"]["rule_count"], 5)

        # 先全量激活 v2，使 v2 作用域规则可被路由命中
        code, act = dispatch(
            "POST",
            "/api/editions/activate",
            payload={"catalog_path": str(SAMPLE_DIR / "approval_catalog_v2.json"),
                     "canary_ratio": 1.0},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200, msg=act)
        self.assertEqual(act["edition"]["edition_id"], "NAT-2026-Q1")

        code, added = dispatch(
            "POST", "/api/bans/rules", payload=HOT_958_V2_RULE, runtime=self.runtime
        )
        self.assertEqual(code, 200, msg=added)
        self.assertEqual(added["policy"]["revision"], 1)
        self.assertEqual(added["invalidation"]["scope"]["edition_ids"], ["NAT-2026-Q1"])

        code, rw = dispatch(
            "POST",
            "/api/rewrite",
            payload={"raw_query": "郑单958 抗倒", "province": "河南",
                     "thermal_zone": "HUANGHUAI_SUMMER", "query_id": "HTTP-HOT"},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200, msg=rw)
        self.assertEqual(rw["receipt"]["verdict_status"], "BLOCKED_REGULATORY")
        self.assertEqual(
            rw["receipt"]["shield_summary"]["blocked_verdicts"][0]["winning_rule_id"],
            HOT_958_V2_RULE["rule_id"],
        )

        # 缺少 rule_id -> 400
        code, err = dispatch("POST", "/api/bans/rules", payload={"reason": "x"}, runtime=self.runtime)
        self.assertEqual(code, 400)
        self.assertIn("error", err)

        # DELETE 撤销 -> 立即恢复
        code, revoked = dispatch(
            "DELETE",
            f"/api/bans/rules/{HOT_958_V2_RULE['rule_id']}",
            runtime=self.runtime,
        )
        self.assertEqual(code, 200, msg=revoked)
        code, rw2 = dispatch(
            "POST",
            "/api/rewrite",
            payload={"raw_query": "郑单958 抗倒", "province": "河南",
                     "thermal_zone": "HUANGHUAI_SUMMER", "query_id": "HTTP-REVOKED"},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200)
        self.assertEqual(rw2["receipt"]["verdict_status"], "REWRITTEN_APPROVED")

    def test_safe_activate_route_recovers_previous_edition(self) -> None:
        code, resp = dispatch(
            "POST",
            "/api/editions/safe-activate",
            payload={"catalog_path": str(SAMPLE_DIR / "approval_catalog_bad_schema.json")},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200)
        self.assertTrue(resp["fallback"])
        self.assertEqual(resp["quarantined_edition_id"], "NAT-BAD-SCHEMA")
        self.assertEqual(resp["restored_edition_id"], "NAT-2025-Q4")

    def test_reassess_old_receipt_pinned_to_its_edition(self) -> None:
        # v1 下河南查“大棒335”放行并落凭证
        code, rw = dispatch(
            "POST",
            "/api/rewrite",
            payload={"raw_query": "大棒335 耐密", "province": "河南",
                     "thermal_zone": "HUANGHUAI_SUMMER", "query_id": "OLD-ORDER"},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200)
        self.assertEqual(rw["edition"]["edition_id"], "NAT-2025-Q4")
        self.assertEqual(rw["receipt"]["verdict_status"], "REWRITTEN_APPROVED")
        receipt_id = rw["receipt"]["receipt_id"]

        # 切到 v2 全量（v2 河南先玉335有省级禁推）
        code, _ = dispatch(
            "POST",
            "/api/editions/activate",
            payload={"catalog_path": str(SAMPLE_DIR / "approval_catalog_v2.json"),
                     "canary_ratio": 1.0},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200)
        # 当前新版本直接查同词会被阻断
        code, now = dispatch(
            "POST",
            "/api/rewrite",
            payload={"raw_query": "大棒335 耐密", "province": "河南",
                     "thermal_zone": "HUANGHUAI_SUMMER", "query_id": "NEW-ORDER"},
            runtime=self.runtime,
        )
        self.assertEqual(now["receipt"]["verdict_status"], "BLOCKED_REGULATORY")

        # 重放旧凭证：钉住 NAT-2025-Q4，旧版查单不被新版管控误伤
        code, replay = dispatch(
            "POST", f"/api/receipts/{receipt_id}/reassess", runtime=self.runtime
        )
        self.assertEqual(code, 200, msg=replay)
        self.assertEqual(replay["edition"]["edition_id"], "NAT-2025-Q4")
        self.assertEqual(replay["receipt"]["verdict_status"], "REWRITTEN_APPROVED")

        code, missing = dispatch(
            "POST", "/api/receipts/RCPT-NOTEXIST/reassess", runtime=self.runtime
        )
        self.assertEqual(code, 404)

    def test_alias_routes_runtime_methods_and_shield_delegation(self) -> None:
        # runtime 兼容别名可用
        self.assertTrue(callable(self.runtime.add_ban_rule))
        self.assertTrue(callable(self.runtime.remove_ban_rule))
        self.assertTrue(callable(self.runtime.safe_activate))
        self.assertTrue(callable(self.runtime.replay_receipt))

        # Shield 门面委托到同一注册表，订阅裁定照常触发
        report = self.runtime.ban_shield.upsert_rule(HOT_958_V2_RULE)
        self.assertEqual(report.revision, 1)
        self.assertIsNotNone(self.runtime.last_invalidation_report)

        # 别名路由 /api/bans/add 与 /api/bans/remove
        code, added = dispatch(
            "POST", "/api/bans/add", payload=HOT_958_V2_RULE, runtime=self.runtime
        )
        self.assertEqual(code, 200, msg=added)
        # 同 rule_id 再 upsert 为更新（修订递增）
        self.assertEqual(added["policy"]["changes"][0]["change_type"], "RULE_UPDATED")

        code, removed = dispatch(
            "POST", "/api/bans/remove",
            payload={"rule_id": HOT_958_V2_RULE["rule_id"]},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200, msg=removed)
        self.assertEqual(removed["status"], "RULE_REVOKED")

        # 安全激活别名路由
        code, safe = dispatch(
            "POST", "/api/editions/auto-activate",
            payload={"catalog_path": str(SAMPLE_DIR / "approval_catalog_bad_schema.json")},
            runtime=self.runtime,
        )
        self.assertEqual(code, 200)
        self.assertTrue(safe["fallback"])

    def test_cli_ban_list_and_safe_activate_emit_json(self) -> None:
        db_path = Path(self._tmp.name) / "cli.sqlite3"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--db-path", str(db_path), "ban-list"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertIn("policy", payload)
        self.assertGreaterEqual(payload["policy"]["rule_count"], 5)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main([
                "--db-path", str(db_path), "safe-activate",
                "--catalog", str(SAMPLE_DIR / "approval_catalog_bad_schema.json"),
            ])
        self.assertEqual(rc2, 0)
        safe_payload = json.loads(buf2.getvalue())
        self.assertEqual(safe_payload["status"], "QUARANTINED_FALLBACK")
        self.assertEqual(safe_payload["restored_edition_id"], "NAT-2025-Q4")


if __name__ == "__main__":
    unittest.main()
