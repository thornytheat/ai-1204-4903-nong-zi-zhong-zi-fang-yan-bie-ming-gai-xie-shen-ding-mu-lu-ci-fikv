"""运行期区域禁推口径热更新注册表。

设计目标（对应管控口径突发更新场景）：

- 省级禁推令/撤销令在进程运行期间新增、撤销或整单替换后，下一次改写立即按
  最新规则裁决，无需重启服务或重新加载清单文件；
- 每次变更生成单调递增的 ``revision`` 与确定性 SHA-256 口径指纹，回执与阻断单
  可回溯到具体管控版本；
- 变更通过订阅者回调驱动 M6 缓存失效范围裁定器，回调异常不得阻断规则生效；
- 可选绑定 SQLite WAL 存储，将当前规则与变更事件持久化，进程重启后恢复最新口径。

本模块只依赖 M5 契约与 core 基础设施，不导入 M6/M7，保持子系统 DAG 方向。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Sequence

from agri_seed_query.core import CatalogSQLiteStore, sha256_canonical

from .contracts import BanRuleRecord
from .withdrawal_guard import parse_ban_rule, parse_ban_rules


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class BanPolicyChangeType(str, Enum):
    """禁推口径变更类型。"""

    RULE_ADDED = "RULE_ADDED"
    RULE_UPDATED = "RULE_UPDATED"
    RULE_REVOKED = "RULE_REVOKED"
    SCHEDULE_REPLACED = "SCHEDULE_REPLACED"
    POLICY_SEEDED = "POLICY_SEEDED"


@dataclass(frozen=True)
class BanPolicyChange:
    """单条规则的一次增/改/撤差异记录。"""

    change_type: str
    rule_id: str
    before: BanRuleRecord | None
    after: BanRuleRecord | None
    changed_fields: tuple[str, ...] = field(default_factory=tuple)
    applied_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_type": self.change_type.value if isinstance(self.change_type, Enum) else self.change_type,
            "rule_id": self.rule_id,
            "before": self.before.to_dict() if self.before is not None else None,
            "after": self.after.to_dict() if self.after is not None else None,
            "changed_fields": list(self.changed_fields),
            "applied_at": self.applied_at,
        }


@dataclass(frozen=True)
class BanPolicyUpdateReport:
    """一次口径变更（单条 upsert/revoke 或整单替换）的完整报告。"""

    revision: int
    schedule_id: str
    policy_version: str
    fingerprint: str
    changes: tuple[BanPolicyChange, ...]
    rules: tuple[BanRuleRecord, ...]
    source: str = ""
    applied_at: str = ""

    @property
    def changed_rule_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(change.rule_id for change in self.changes))

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "schedule_id": self.schedule_id,
            "policy_version": self.policy_version,
            "fingerprint": self.fingerprint,
            "source": self.source,
            "applied_at": self.applied_at,
            "rule_count": len(self.rules),
            "changed_rule_ids": list(self.changed_rule_ids),
            "changes": [change.to_dict() for change in self.changes],
            "rules": [rule.to_dict() for rule in self.rules],
        }


PolicyChangeListener = Callable[[BanPolicyUpdateReport], Any]


def _rule_comparable(rule: BanRuleRecord) -> dict[str, Any]:
    """规则的稳定可比字典（用于字段级差异与指纹）。"""
    return rule.to_dict()


class BanPolicyRegistry:
    """线程安全的运行期禁推规则注册表，支持热更新、修订指纹、订阅与 SQLite 持久化。"""

    def __init__(
        self,
        rules: Sequence[BanRuleRecord] = (),
        *,
        schedule_id: str = "",
        policy_version: str = "",
        store: CatalogSQLiteStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        normalized_rules = [
            rule if isinstance(rule, BanRuleRecord) else parse_ban_rule(dict(rule))
            for rule in rules
        ]
        self._rules: dict[str, BanRuleRecord] = {rule.rule_id: rule for rule in normalized_rules}
        self._schedule_id = schedule_id
        self._policy_version = policy_version
        self._revision = 0
        self._store = store
        self._listeners: list[PolicyChangeListener] = []
        self._change_log: list[BanPolicyChange] = []
        self._persisted_loaded = False

    # ------------------------------------------------------------------ 基础视图

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    @property
    def schedule_id(self) -> str:
        return self._schedule_id

    @property
    def policy_version(self) -> str:
        return self._policy_version

    @property
    def rules(self) -> tuple[BanRuleRecord, ...]:
        """返回按 rule_id 确定性排序的当前生效规则元组。"""
        with self._lock:
            return tuple(self._rules[rule_id] for rule_id in sorted(self._rules))

    @property
    def fingerprint(self) -> str:
        """当前口径的确定性 SHA-256 指纹（规则内容任何变化都会改变）。"""
        with self._lock:
            payload = [_rule_comparable(self._rules[rule_id]) for rule_id in sorted(self._rules)]
            return sha256_canonical(payload)

    @property
    def change_log(self) -> tuple[BanPolicyChange, ...]:
        with self._lock:
            return tuple(self._change_log[-100:])

    def get_rule(self, rule_id: str) -> BanRuleRecord | None:
        with self._lock:
            return self._rules.get(rule_id)

    def __contains__(self, rule_id: object) -> bool:
        with self._lock:
            return str(rule_id) in self._rules

    def __len__(self) -> int:
        with self._lock:
            return len(self._rules)

    def snapshot(self) -> dict[str, Any]:
        """面向 HTTP/CLI/健康探针的当前口径快照。"""
        with self._lock:
            return {
                "revision": self._revision,
                "schedule_id": self._schedule_id,
                "policy_version": self._policy_version,
                "fingerprint": self.fingerprint,
                "rule_count": len(self._rules),
                "rules": [rule.to_dict() for rule in self.rules],
                "recent_changes": [change.to_dict() for change in self._change_log[-20:]],
            }

    # ------------------------------------------------------------------ 订阅

    def subscribe(self, listener: PolicyChangeListener) -> None:
        """注册口径变更监听者（典型为 M6 缓存失效范围裁定器回调）。"""
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def unsubscribe(self, listener: PolicyChangeListener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _notify(self, report: BanPolicyUpdateReport) -> list[Any]:
        """同步通知全部监听者；单个监听者异常被隔离，不影响口径生效。"""
        results: list[Any] = []
        for listener in list(self._listeners):
            try:
                results.append(listener(report))
            except Exception as exc:  # noqa: BLE001 - 监听者故障不得回滚管控变更
                results.append(exc)
        return results

    # ------------------------------------------------------------------ 变更操作

    def upsert_rule(
        self,
        rule: BanRuleRecord | dict[str, Any],
        *,
        source: str = "runtime",
    ) -> BanPolicyUpdateReport:
        """运行期新增或更新单条禁推规则，立即对后续裁决生效并触发失效裁定。"""
        record = rule if isinstance(rule, BanRuleRecord) else parse_ban_rule(dict(rule))
        now = _utc_now_iso()
        with self._lock:
            before = self._rules.get(record.rule_id)
            if before is None:
                change_type = BanPolicyChangeType.RULE_ADDED
                changed_fields: tuple[str, ...] = ()
            else:
                changed_fields = tuple(
                    key
                    for key in _rule_comparable(record)
                    if _rule_comparable(before).get(key) != _rule_comparable(record).get(key)
                )
                # 显式 upsert 即使内容逐字相同也视为一次运营发布（修订号递增并触发裁定）。
                change_type = BanPolicyChangeType.RULE_UPDATED
            change = BanPolicyChange(
                change_type=change_type.value,
                rule_id=record.rule_id,
                before=before,
                after=record,
                changed_fields=changed_fields,
                applied_at=now,
            )
            self._rules[record.rule_id] = record
            self._revision += 1
            self._change_log.append(change)
            self._persist_rule(record, self._revision, now)
            self._persist_event(self._revision, change.change_type, record.rule_id,
                                f"{source}: {change.change_type} {record.rule_id} {changed_fields or ''}".strip(), now)
            report = self._build_report((change,), source=source, applied_at=now)
            listeners = list(self._listeners)
        # 通知在锁外执行，避免监听者（缓存裁定）反向取锁造成长时间持锁；
        # 监听者异常已隔离，不影响规则变更本身生效。
        for listener in listeners:
            try:
                listener(report)
            except Exception:  # noqa: BLE001
                pass
        return report

    def revoke_rule(
        self,
        rule_id: str,
        *,
        missing_ok: bool = False,
        source: str = "runtime",
    ) -> BanPolicyUpdateReport:
        """运行期撤销一条禁推规则；撤销后该品种/区域立即恢复按其余规则裁决。"""
        rule_id = str(rule_id).strip()
        now = _utc_now_iso()
        with self._lock:
            before = self._rules.pop(rule_id, None)
            if before is None:
                if missing_ok:
                    change = BanPolicyChange(
                        change_type=BanPolicyChangeType.RULE_REVOKED.value,
                        rule_id=rule_id,
                        before=None,
                        after=None,
                        applied_at=now,
                    )
                    self._revision += 1
                    report = self._build_report((change,), source=source, applied_at=now)
                    return report
                raise KeyError(f"禁推规则不存在：{rule_id}")
            change = BanPolicyChange(
                change_type=BanPolicyChangeType.RULE_REVOKED.value,
                rule_id=rule_id,
                before=before,
                after=None,
                applied_at=now,
            )
            self._revision += 1
            self._change_log.append(change)
            self._delete_persisted_rule(rule_id)
            self._persist_event(self._revision, change.change_type, rule_id,
                                f"{source}: RULE_REVOKED {rule_id}", now)
            report = self._build_report((change,), source=source, applied_at=now)
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(report)
            except Exception:  # noqa: BLE001
                pass
        return report

    def replace_schedule(
        self,
        schedule_payload: dict[str, Any],
        *,
        source: str = "schedule",
    ) -> BanPolicyUpdateReport:
        """用整份区域禁推清单替换当前口径，按 rule_id 计算增/改/撤差异并一次性裁定。"""
        incoming_rules = parse_ban_rules(schedule_payload)
        incoming_map = {rule.rule_id: rule for rule in incoming_rules}
        now = _utc_now_iso()
        changes: list[BanPolicyChange] = []

        with self._lock:
            old_map = dict(self._rules)
            added_ids = sorted(set(incoming_map) - set(old_map))
            removed_ids = sorted(set(old_map) - set(incoming_map))
            updated_ids: list[str] = []
            for rule_id in sorted(set(incoming_map) & set(old_map)):
                before = old_map[rule_id]
                after = incoming_map[rule_id]
                changed_fields = tuple(
                    key
                    for key in _rule_comparable(after)
                    if _rule_comparable(before).get(key) != _rule_comparable(after).get(key)
                )
                if changed_fields:
                    updated_ids.append(rule_id)
                    changes.append(
                        BanPolicyChange(
                            change_type=BanPolicyChangeType.RULE_UPDATED.value,
                            rule_id=rule_id,
                            before=before,
                            after=after,
                            changed_fields=changed_fields,
                            applied_at=now,
                        )
                    )
            for rule_id in removed_ids:
                changes.append(
                    BanPolicyChange(
                        change_type=BanPolicyChangeType.RULE_REVOKED.value,
                        rule_id=rule_id,
                        before=old_map[rule_id],
                        after=None,
                        applied_at=now,
                    )
                )
            for rule_id in added_ids:
                changes.append(
                    BanPolicyChange(
                        change_type=BanPolicyChangeType.RULE_ADDED.value,
                        rule_id=rule_id,
                        before=None,
                        after=incoming_map[rule_id],
                        applied_at=now,
                    )
                )

            if not changes:
                # 清单内容无变化：刷新清单元数据但不递增修订、不触发缓存失效。
                self._schedule_id = str(schedule_payload.get("schedule_id", self._schedule_id))
                self._policy_version = str(schedule_payload.get("policy_version", self._policy_version))
                return self._build_report((), source=source, applied_at=now)

            self._rules = dict(incoming_map)
            self._schedule_id = str(schedule_payload.get("schedule_id", self._schedule_id))
            self._policy_version = str(schedule_payload.get("policy_version", self._policy_version))
            self._revision += 1
            self._change_log.extend(changes)
            self._persist_all_rules(self._revision, now)
            for change in changes:
                self._persist_event(
                    self._revision,
                    change.change_type,
                    change.rule_id,
                    f"{source}: {change.change_type} {change.rule_id} "
                    f"{','.join(change.changed_fields)}".strip(),
                    now,
                )
            report = self._build_report(tuple(changes), source=source, applied_at=now)
            listeners = list(self._listeners)

        for listener in listeners:
            try:
                listener(report)
            except Exception:  # noqa: BLE001
                pass
        return report

    def seed_from_payload(
        self,
        schedule_payload: dict[str, Any],
        *,
        source: str = "bootstrap",
        persist: bool = True,
    ) -> BanPolicyUpdateReport:
        """运行时启动时以清单文件作为初始口径（不视为一次业务变更）。"""
        rules = parse_ban_rules(schedule_payload)
        now = _utc_now_iso()
        with self._lock:
            self._rules = {rule.rule_id: rule for rule in rules}
            self._schedule_id = str(schedule_payload.get("schedule_id", ""))
            self._policy_version = str(schedule_payload.get("policy_version", ""))
            self._revision = 0
            change = BanPolicyChange(
                change_type=BanPolicyChangeType.POLICY_SEEDED.value,
                rule_id="*",
                before=None,
                after=None,
                changed_fields=tuple(rule.rule_id for rule in rules),
                applied_at=now,
            )
            self._change_log.append(change)
            if persist and self._store is not None:
                self._persist_all_rules(0, now)
            return self._build_report((), source=source, applied_at=now)

    # ------------------------------------------------------------------ SQLite 持久化

    def load_persisted_state(self) -> bool:
        """从 SQLite 恢复最近一次热更新口径；存在持久化规则时返回 True。"""
        if self._store is None:
            return False
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT rule_json, revision FROM ban_policy_rules ORDER BY rule_id"
            ).fetchall()
            event_row = conn.execute(
                "SELECT COALESCE(MAX(revision), 0) AS max_rev FROM ban_policy_events"
            ).fetchone()
        if not rows:
            return False
        rules = [parse_ban_rule(json.loads(str(row["rule_json"]))) for row in rows]
        rule_rev = max(int(row["revision"]) for row in rows)
        revision = max(rule_rev, int(event_row["max_rev"]) if event_row is not None else 0)
        with self._lock:
            self._rules = {rule.rule_id: rule for rule in rules}
            self._revision = revision
            self._persisted_loaded = True
        return True

    @property
    def persisted_loaded(self) -> bool:
        return self._persisted_loaded

    def _persist_rule(self, rule: BanRuleRecord, revision: int, now: str) -> None:
        if self._store is None:
            return
        serialized = json.dumps(rule.to_dict(), ensure_ascii=False, sort_keys=True)
        with self._store.connect() as conn:
            conn.execute(
                """
                INSERT INTO ban_policy_rules (rule_id, rule_json, revision, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(rule_id) DO UPDATE SET
                    rule_json = excluded.rule_json,
                    revision = excluded.revision,
                    updated_at = excluded.updated_at
                """,
                (rule.rule_id, serialized, revision, now),
            )

    def _delete_persisted_rule(self, rule_id: str) -> None:
        if self._store is None:
            return
        with self._store.connect() as conn:
            conn.execute("DELETE FROM ban_policy_rules WHERE rule_id = ?", (rule_id,))

    def _persist_all_rules(self, revision: int, now: str) -> None:
        if self._store is None:
            return
        with self._store.connect() as conn:
            conn.execute("DELETE FROM ban_policy_rules")
            for rule_id in sorted(self._rules):
                rule = self._rules[rule_id]
                serialized = json.dumps(rule.to_dict(), ensure_ascii=False, sort_keys=True)
                conn.execute(
                    """
                    INSERT INTO ban_policy_rules (rule_id, rule_json, revision, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (rule.rule_id, serialized, revision, now),
                )

    def _persist_event(
        self,
        revision: int,
        change_type: str,
        rule_id: str | None,
        detail: str,
        now: str,
    ) -> None:
        if self._store is None:
            return
        with self._store.connect() as conn:
            conn.execute(
                """
                INSERT INTO ban_policy_events (revision, change_type, rule_id, detail, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (revision, change_type, rule_id, detail, now),
            )

    def list_events(self, limit: int = 50) -> list[dict[str, Any]]:
        """读取口径变更审计事件（供运维排查与回执溯源）。"""
        if self._store is None:
            return []
        with self._store.connect() as conn:
            rows = conn.execute(
                """
                SELECT event_id, revision, change_type, rule_id, detail, created_at
                FROM ban_policy_events ORDER BY event_id DESC LIMIT ?
                """,
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ 报告构造

    def _build_report(
        self,
        changes: tuple[BanPolicyChange, ...] | list[BanPolicyChange],
        *,
        source: str,
        applied_at: str,
    ) -> BanPolicyUpdateReport:
        with self._lock:
            rules = self.rules
            revision = self._revision
            fingerprint = self.fingerprint
            schedule_id = self._schedule_id
            policy_version = self._policy_version
        return BanPolicyUpdateReport(
            revision=revision,
            schedule_id=schedule_id,
            policy_version=policy_version,
            fingerprint=fingerprint,
            changes=tuple(changes),
            rules=rules,
            source=source,
            applied_at=applied_at,
        )
