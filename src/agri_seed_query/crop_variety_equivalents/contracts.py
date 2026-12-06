"""M2 品种别名等价类与亲本替代链契约数据模型。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class EquivalenceCluster:
    """并查集归并后的审定品种等价类簇。"""

    cluster_id: str
    canonical_name: str
    approval_code: str
    approval_level: str
    members: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["members"] = list(self.members)
        return payload


@dataclass(frozen=True)
class ConflictArbitrationNote:
    """脏别名桥接两个不同审定品种时的冲突仲裁记录。"""

    bridged_edge: tuple[str, str]
    competing_codes: tuple[str, ...]
    winner_code: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "bridged_edge": list(self.bridged_edge),
            "competing_codes": list(self.competing_codes),
            "winner_code": self.winner_code,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CycleBreakReport:
    """亲本或退市品种替代链检测到的有向环与安全截断报告。"""

    cycle_nodes: tuple[str, ...]
    quarantined_edge: tuple[str, str]
    fallback_node: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_nodes": list(self.cycle_nodes),
            "quarantined_edge": list(self.quarantined_edge),
            "fallback_node": self.fallback_node,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AliasResolutionResult:
    """单个查询别名解析后的标准审定品种与替代链追踪结果。"""

    query_mention: str
    matched: bool
    canonical_name: str | None
    approval_code: str | None
    resolved_replacement_code: str | None
    resolved_replacement_name: str | None
    lineage_chain: tuple[str, ...] = field(default_factory=tuple)
    cycle_detected: bool = False
    cycle_path: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["lineage_chain"] = list(self.lineage_chain)
        payload["cycle_path"] = list(self.cycle_path)
        return payload


@dataclass(frozen=True)
class CanonicalCatalogIndex:
    """绑定特定审定目录版本指纹的别名等价类与替代链索引快照。"""

    edition_id: str
    edition_fingerprint: str
    alias_to_code: dict[str, str]
    clusters: tuple[EquivalenceCluster, ...]
    conflicts: tuple[ConflictArbitrationNote, ...]
    cycles: tuple[CycleBreakReport, ...]
    replacement_terminal: dict[str, str]

    def to_summary(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "edition_fingerprint": self.edition_fingerprint,
            "alias_count": len(self.alias_to_code),
            "cluster_count": len(self.clusters),
            "conflict_count": len(self.conflicts),
            "cycle_count": len(self.cycles),
            "conflicts": [c.to_dict() for c in self.conflicts],
            "cycles": [c.to_dict() for c in self.cycles],
        }
