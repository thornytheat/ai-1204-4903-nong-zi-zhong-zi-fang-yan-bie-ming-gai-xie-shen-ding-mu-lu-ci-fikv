"""禁推规则变更驱动的改写缓存失效范围裁定器。

核心裁定问题（见需求）：禁推规则更新后，全量作废改写缓存最安全但会拖慢早高峰；
只清退主品种（审定号/标准名）对应的扩写缓存，又可能漏掉“大棒335”“老先玉”
“先玉三三五”等方言别名入口的缓存。

本裁定器的策略是 **按影响闭包精确失效（TARGETED）**：

1. 以变更规则声明的 ``edition_scope`` 划定目录版本边界——灰度期间仅声明版本
   （如 CANARY 的 NAT-2026-Q1）的缓存可被清退，旧主版本（NAT-2025-Q4）查单
   缓存原样保留；
2. 在每个声明版本快照内，沿“品种标准名 + 目录 aliases + alias_links”构建别名
   同义图，BFS 求主品种的方言别名等价闭包，得到全部受影响审定号与别名词面；
3. 缓存条目同时按 ``edition_id + 省份/积温带上下文 + allowed_codes 审定号交集
   + cleaned_query 别名词面子串`` 四个通道匹配，确保别名入口不漏网；
4. 当影响范围无法裁定（如规则品种在所有声明版本目录中均不存在、别名闭包无法
   构建，或策略配置强制保守模式）时，降级为 **FULL_FALLBACK** 全量清空，杜绝
   因裁定不全导致错推。

本模块只依赖 M3 契约与 M5 规则契约，通过鸭子类型调用 M6 缓存服务的
``invalidate_matching`` / ``invalidate_all``，不反向导入 M6 service，避免循环依赖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.banned_seed_shield.contracts import BanRuleRecord
from agri_seed_query.banned_seed_shield.policy_registry import BanPolicyUpdateReport
from agri_seed_query.banned_seed_shield.withdrawal_guard import parse_ban_rule

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查，避免运行期循环导入
    from agri_seed_query.agronomy_query_expander.service import AgronomyQueryExpanderService


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def coerce_rule(rule: BanRuleRecord | Mapping[str, Any]) -> BanRuleRecord:
    """接受强类型规则记录或与清单同构的规则字典，统一为 ``BanRuleRecord``。"""
    if isinstance(rule, BanRuleRecord):
        return rule
    return parse_ban_rule(dict(rule))


TARGETED_DECISION = "TARGETED"
FULL_FALLBACK_DECISION = "FULL_FALLBACK"


@dataclass(frozen=True)
class InvalidationScope:
    """一次失效裁定确定的影响范围。"""

    decision: str
    reason: str
    rule_ids: tuple[str, ...] = ()
    edition_ids: tuple[str, ...] = ()
    approval_codes: tuple[str, ...] = ()
    alias_terms: tuple[str, ...] = ()
    provinces: tuple[str, ...] = ()
    zones: tuple[str, ...] = ()

    @property
    def matches_all_editions(self) -> bool:
        return "*" in self.edition_ids

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "rule_ids": list(self.rule_ids),
            "edition_ids": list(self.edition_ids),
            "approval_codes": list(self.approval_codes),
            "alias_terms": list(self.alias_terms),
            "provinces": list(self.provinces),
            "zones": list(self.zones),
            "matches_all_editions": self.matches_all_editions,
        }


@dataclass(frozen=True)
class CacheInvalidationReport:
    """缓存失效范围裁定与执行结果（可直接进入运营回执/审计）。"""

    decision: str
    reason: str
    strategy: str
    scope: InvalidationScope
    before_size: int
    evicted_entries: int
    retained_entries: int
    evicted_keys: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    adjudicated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "strategy": self.strategy,
            "scope": self.scope.to_dict(),
            "before_size": self.before_size,
            "evicted_entries": self.evicted_entries,
            "retained_entries": self.retained_entries,
            "evicted_keys": list(self.evicted_keys),
            "adjudicated_at": self.adjudicated_at,
        }


def alias_closure_for_code(
    snapshot: CatalogEditionSnapshot,
    approval_code: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """计算某审定号在指定目录版本内的方言别名等价闭包。

    返回 ``(受影响审定号集合, 用于词面匹配的别名/标准名集合)``。
    同义图边来源：每个品种的 ``canonical_name <-> aliases``，以及目录显式
    ``alias_links``（名称对，含跨别名传递链，如 大棒335 -> 老先玉 -> 先玉335）。
    """
    name_to_code: dict[str, str] = {}
    adjacency: dict[str, set[str]] = {}

    def register_name(name: str, code: str) -> None:
        name = str(name).strip()
        if name:
            name_to_code[name] = code
            adjacency.setdefault(name, set())

    def add_edge(left: str, right: str) -> None:
        left, right = str(left).strip(), str(right).strip()
        if not left or not right:
            return
        adjacency.setdefault(left, set()).add(right)
        adjacency.setdefault(right, set()).add(left)

    target_variety = None
    for variety in snapshot.varieties:
        register_name(variety.canonical_name, variety.approval_code)
        for alias in variety.aliases:
            register_name(alias, variety.approval_code)
            add_edge(variety.canonical_name, alias)
        if variety.approval_code == approval_code:
            target_variety = variety

    for left, right in snapshot.alias_links:
        # alias_links 可能只给出名称而未在品种 aliases 中登记，仍需建图。
        register_name(left, name_to_code.get(left, ""))
        register_name(right, name_to_code.get(right, ""))
        add_edge(left, right)

    if target_variety is None:
        # 目录中没有该审定号：无法展开闭包，仅能以规则自带标准名做弱匹配。
        terms = (str(getattr(target_variety, "canonical_name", "") or "").strip(),)
        return (approval_code,), tuple(term for term in terms if term)

    seeds = [target_variety.canonical_name, *target_variety.aliases]
    visited: set[str] = set()
    queue: list[str] = [str(name).strip() for name in seeds if str(name).strip()]
    while queue:
        current = queue.pop()
        if current in visited:
            continue
        visited.add(current)
        queue.extend(adjacency.get(current, ()))

    terms = tuple(sorted(visited))
    codes = {approval_code}
    for name in visited:
        code = name_to_code.get(name)
        if code:
            codes.add(code)
    return tuple(sorted(codes)), terms


def build_rule_scope(
    rule: BanRuleRecord | Mapping[str, Any],
    snapshots_by_edition: Mapping[str, CatalogEditionSnapshot] | None = None,
    known_edition_ids: Sequence[str] = (),
    *,
    force_full: bool = False,
) -> InvalidationScope:
    """把一条禁推规则翻译为缓存失效范围裁定。

    版本边界严格取 ``rule.edition_scope``：``*`` 表示全版本（含未来版本哨兵），
    显式版本列表则只失效这些命名空间。
    """
    rule = coerce_rule(rule)
    snapshots_by_edition = dict(snapshots_by_edition or {})
    declared = tuple(str(e).strip() for e in rule.edition_scope if str(e).strip())
    wildcard = "*" in declared
    concrete_scopes = [e for e in declared if e != "*"]

    if wildcard:
        edition_ids = tuple(dict.fromkeys(["*", *known_edition_ids, *snapshots_by_edition.keys()]))
    else:
        edition_ids = tuple(dict.fromkeys(concrete_scopes))

    codes: set[str] = {rule.approval_code}
    terms: set[str] = {rule.canonical_name}
    code_found_in_any_edition = False
    closure_errors: list[str] = []

    for edition_id in edition_ids:
        if edition_id == "*":
            continue
        snapshot = snapshots_by_edition.get(edition_id)
        if snapshot is None:
            continue
        if rule.approval_code in snapshot.variety_by_code():
            code_found_in_any_edition = True
        try:
            edition_codes, edition_terms = alias_closure_for_code(snapshot, rule.approval_code)
        except Exception as exc:  # noqa: BLE001 - 闭包构建失败按不可裁定处理
            closure_errors.append(f"{edition_id}:{exc}")
            continue
        codes.update(edition_codes)
        terms.update(edition_terms)

    reason_parts = [
        f"规则 {rule.rule_id} 作用于版本 {','.join(edition_ids) or '未声明'}，"
        f"闭包覆盖审定号 {len(codes)} 个、方言别名词面 {len(terms)} 个"
    ]
    if closure_errors:
        reason_parts.append("别名闭包构建异常：" + "；".join(closure_errors))

    # 显式声明版本中没有任何目录包含该审定号时，无法可靠展开方言别名闭包，
    # 按“宁可多清不可漏网”降级全量保守失效；通配 * 规则本身按全版本匹配。
    unresolvable = not code_found_in_any_edition and bool(concrete_scopes) and not wildcard
    if force_full or unresolvable:
        reason_parts.append(
            "影响范围无法通过目录别名闭包可靠裁定，为杜绝方言别名漏网，降级全量保守失效"
        )
        return InvalidationScope(
            decision=FULL_FALLBACK_DECISION,
            reason="；".join(reason_parts),
            rule_ids=(rule.rule_id,),
            edition_ids=edition_ids,
            approval_codes=tuple(sorted(codes)),
            alias_terms=tuple(sorted(t for t in terms if t)),
            provinces=rule.provinces,
            zones=rule.zones,
        )

    return InvalidationScope(
        decision=TARGETED_DECISION,
        reason="；".join(reason_parts),
        rule_ids=(rule.rule_id,),
        edition_ids=edition_ids,
        approval_codes=tuple(sorted(codes)),
        alias_terms=tuple(sorted(t for t in terms if t)),
        provinces=rule.provinces,
        zones=rule.zones,
    )


def combine_scopes(scopes: Sequence[InvalidationScope]) -> InvalidationScope:
    """合并一次整单替换中多条规则的范围（任一范围要求全量则整体全量）。"""
    if not scopes:
        return InvalidationScope(
            decision=TARGETED_DECISION,
            reason="无规则变更，无需失效缓存",
        )
    if any(scope.decision == FULL_FALLBACK_DECISION for scope in scopes):
        first_full = next(scope for scope in scopes if scope.decision == FULL_FALLBACK_DECISION)
        return InvalidationScope(
            decision=FULL_FALLBACK_DECISION,
            reason="合并变更范围中存在不可裁定规则，执行全量保守失效；" + first_full.reason,
            rule_ids=tuple(dict.fromkeys(rid for s in scopes for rid in s.rule_ids)),
            edition_ids=tuple(dict.fromkeys(eid for s in scopes for eid in s.edition_ids)),
            approval_codes=tuple(sorted({code for s in scopes for code in s.approval_codes})),
            alias_terms=tuple(sorted({term for s in scopes for term in s.alias_terms})),
            provinces=tuple(dict.fromkeys(p for s in scopes for p in s.provinces)),
            zones=tuple(dict.fromkeys(z for s in scopes for z in s.zones)),
        )
    return InvalidationScope(
        decision=TARGETED_DECISION,
        reason="合并 " + str(len(scopes)) + " 条规则变更的别名闭包影响范围，执行定向失效",
        rule_ids=tuple(dict.fromkeys(rid for s in scopes for rid in s.rule_ids)),
        edition_ids=tuple(dict.fromkeys(eid for s in scopes for eid in s.edition_ids)),
        approval_codes=tuple(sorted({code for s in scopes for code in s.approval_codes})),
        alias_terms=tuple(sorted({term for s in scopes for term in s.alias_terms})),
        provinces=tuple(dict.fromkeys(p for s in scopes for p in s.provinces)),
        zones=tuple(dict.fromkeys(z for s in scopes for z in s.zones)),
    )


class CacheScopeAdjudicator:
    """依据禁推口径变更报告裁定并执行改写缓存失效范围。"""

    def __init__(
        self,
        expander: "AgronomyQueryExpanderService",
        catalog_service: Any | None = None,
        policy: Mapping[str, Any] | None = None,
    ) -> None:
        self._expander = expander
        self._catalog_service = catalog_service
        cache_cfg = dict((policy or {}).get("cache_invalidation", {}))
        self._forced_mode = str(cache_cfg.get("mode", "adjudicated")).strip().lower()
        self.reports: list[CacheInvalidationReport] = []

    # ------------------------------------------------------------------ 目录解析

    def _known_edition_ids(self) -> tuple[str, ...]:
        if self._catalog_service is None:
            return ()
        try:
            return tuple(str(item["edition_id"]) for item in self._catalog_service.list_editions())
        except Exception:  # noqa: BLE001
            return ()

    def _load_snapshots(self, edition_ids: Sequence[str]) -> dict[str, CatalogEditionSnapshot]:
        snapshots: dict[str, CatalogEditionSnapshot] = {}
        if self._catalog_service is None:
            return snapshots
        for edition_id in dict.fromkeys(edition_ids):
            if edition_id == "*":
                continue
            try:
                snapshots[edition_id] = self._catalog_service.get_edition(edition_id)
            except Exception:  # noqa: BLE001 - 被隔离/指纹失配版本不参与闭包，按不可解析兜底
                continue
        return snapshots

    def scope_for_rule(self, rule: BanRuleRecord | Mapping[str, Any]) -> InvalidationScope:
        rule = coerce_rule(rule)
        known = self._known_edition_ids()
        declared = [e for e in rule.edition_scope if e != "*"]
        snapshots = self._load_snapshots(
            [*rule.edition_scope, *(known if "*" in rule.edition_scope else [])]
        )
        return build_rule_scope(
            rule,
            snapshots_by_edition=snapshots,
            known_edition_ids=known,
            force_full=(self._forced_mode == "full"),
        )

    def scope_for_change_report(self, report: BanPolicyUpdateReport) -> InvalidationScope:
        scopes: list[InvalidationScope] = []
        for change in report.changes:
            effective = change.after if change.after is not None else change.before
            if effective is None:
                continue
            scopes.append(self.scope_for_rule(effective))
        return combine_scopes(scopes)

    # ------------------------------------------------------------------ 裁定执行

    def adjudicate_report(self, report: BanPolicyUpdateReport) -> CacheInvalidationReport:
        """对一次口径变更报告完成范围裁定并调用 M6 缓存执行失效，返回审计报告。"""
        scope = self.scope_for_change_report(report)
        return self.apply_scope(scope)

    def apply_scope(self, scope: InvalidationScope) -> CacheInvalidationReport:
        """直接对给定范围执行失效（也供运维/测试单独调用）。"""
        before_size = int(self._expander.cache_size)
        strategy = (
            "CONSERVATIVE_FULL_FLUSH"
            if scope.decision == FULL_FALLBACK_DECISION or self._forced_mode == "full"
            else "ALIAS_CLOSURE_TARGETED"
        )

        if strategy == "CONSERVATIVE_FULL_FLUSH":
            evicted, summaries = self._expander.invalidate_all(
                reason=f"[范围裁定-全量] {scope.reason}"
            )
            decision = FULL_FALLBACK_DECISION
        else:
            evicted, summaries = self._expander.invalidate_matching(scope)
            decision = TARGETED_DECISION

        after_size = int(self._expander.cache_size)
        report_obj = CacheInvalidationReport(
            decision=decision,
            reason=scope.reason,
            strategy=strategy,
            scope=scope,
            before_size=before_size,
            evicted_entries=evicted,
            retained_entries=after_size,
            evicted_keys=tuple(summaries[:50]),
            adjudicated_at=_utc_now_iso(),
        )
        self.reports.append(report_obj)
        return report_obj
