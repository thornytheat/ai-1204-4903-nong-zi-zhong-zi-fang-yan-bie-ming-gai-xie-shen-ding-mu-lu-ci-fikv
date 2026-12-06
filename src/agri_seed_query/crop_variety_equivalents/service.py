"""M2 品种别名等价类合并与亲本替代链解析服务。"""

from __future__ import annotations

from typing import Iterable, Sequence

from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.approval_catalog_ver.service import ApprovalCatalogService

from .contracts import AliasResolutionResult, CanonicalCatalogIndex
from .lineage_resolver import LineageEquivalenceResolver


class CropVarietyEquivalentsService:
    """绑定审定目录版本的品种等价类与替代链服务，随版本指纹变化自动重建索引。"""

    def __init__(
        self,
        catalog_service: ApprovalCatalogService | None = None,
        resolver: LineageEquivalenceResolver | None = None,
    ) -> None:
        self._catalog_service = catalog_service
        self._resolver = resolver or LineageEquivalenceResolver()
        self._cached_index: CanonicalCatalogIndex | None = None
        self._cached_fingerprint: str | None = None
        self._rebuild_count: int = 0

    @property
    def rebuild_count(self) -> int:
        return self._rebuild_count

    def get_index_for_snapshot(
        self,
        snapshot: CatalogEditionSnapshot,
        extra_alias_links: Iterable[tuple[str, str]] = (),
        extra_replacement_edges: Iterable[tuple[str, str]] = (),
    ) -> CanonicalCatalogIndex:
        """获取指定目录快照对应的等价类索引；存在额外边时直接实时构建。"""
        extra_links_list = list(extra_alias_links)
        extra_edges_list = list(extra_replacement_edges)

        if not extra_links_list and not extra_edges_list:
            if (
                self._cached_index is not None
                and self._cached_fingerprint == snapshot.config_fingerprint
            ):
                return self._cached_index

        index = self._resolver.build_index(
            snapshot=snapshot,
            extra_alias_links=extra_links_list,
            extra_replacement_edges=extra_edges_list,
        )
        if not extra_links_list and not extra_edges_list:
            self._cached_index = index
            self._cached_fingerprint = snapshot.config_fingerprint
            self._rebuild_count += 1
        return index

    def resolve_mentions(
        self,
        mentions: Sequence[str],
        snapshot: CatalogEditionSnapshot | None = None,
        routing_key: str | None = None,
    ) -> tuple[CanonicalCatalogIndex, list[AliasResolutionResult]]:
        """解析一组品种别名提及，自动从 M3 获取当前生效版本并构建/命中索引。"""
        active_snapshot = snapshot
        if active_snapshot is None:
            if self._catalog_service is None:
                raise ValueError("未提供 snapshot 且未绑定 ApprovalCatalogService")
            active_snapshot = self._catalog_service.get_active_edition(routing_key=routing_key)

        index = self.get_index_for_snapshot(active_snapshot)
        results = [
            self._resolver.resolve_mention(mention, index, active_snapshot)
            for mention in mentions
        ]
        return index, results

    def inspect_lineage_health(
        self,
        snapshot: CatalogEditionSnapshot,
        extra_alias_links: Sequence[tuple[str, str]] = (),
        extra_replacement_edges: Sequence[tuple[str, str]] = (),
    ) -> dict[str, object]:
        """输出当前审定目录等价类簇、冲突仲裁与环检测健康体检报告。"""
        index = self.get_index_for_snapshot(
            snapshot=snapshot,
            extra_alias_links=extra_alias_links,
            extra_replacement_edges=extra_replacement_edges,
        )
        return index.to_summary()
