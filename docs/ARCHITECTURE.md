# 架构与核心设计 · 农资种子方言别名改写与审定目录词典生效 (`agri_seed_query`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `dialect_token_mapper` | 农户方言、错别字与熟期缩写标准化，严格保持原文字符偏移区间 | `src/agri_seed_query/dialect_token_mapper/contracts.py` `src/agri_seed_query/dialect_token_mapper/span_normalizer.py` `src/agri_seed_query/dialect_token_mapper/service.py` | `tests/test_dialect_token_mapper.py` |
| `crop_variety_equivalents` | 审定品种别名等价类并查集归并、多品种桥接冲突仲裁与亲本替代链有向环检测 | `src/agri_seed_query/crop_variety_equivalents/contracts.py` `src/agri_seed_query/crop_variety_equivalents/lineage_resolver.py` `src/agri_seed_query/crop_variety_equivalents/service.py` | `tests/test_crop_variety_equivalents.py` |
| `approval_catalog_ver` | 国家级/省级审定目录词典版本发布、灰度切流、回滚与 SHA-256 配置指纹防篡改校验 | `src/agri_seed_query/approval_catalog_ver/contracts.py` `src/agri_seed_query/approval_catalog_ver/edition_registry.py` `src/agri_seed_query/approval_catalog_ver/service.py` | `tests/test_approval_catalog_ver.py` |
| `climate_zone_router` | 农艺积温带适宜性路由、温度缩放概率校准与未知黑话/跨带 OOD 拒识 | `src/agri_seed_query/climate_zone_router/contracts.py` `src/agri_seed_query/climate_zone_router/thermal_calibrator.py` `src/agri_seed_query/climate_zone_router/service.py` | `tests/test_climate_zone_router.py` |
| `banned_seed_shield` | 撤销审定/省级禁推/跨种植区显式优先级阻断与空命中零分母安全评测 | `src/agri_seed_query/banned_seed_shield/contracts.py` `src/agri_seed_query/banned_seed_shield/withdrawal_guard.py` `src/agri_seed_query/banned_seed_shield/service.py` | `tests/test_banned_seed_shield.py` |
| `agronomy_query_expander` | 带 Wu 长度惩罚归一化、n-gram 重复阻塞与目录版本指纹缓存失效的束搜索改写扩展器 | `src/agri_seed_query/agronomy_query_expander/contracts.py` `src/agri_seed_query/agronomy_query_expander/beam_rewriter.py` `src/agri_seed_query/agronomy_query_expander/service.py` | `tests/test_agronomy_query_expander.py` |
| `seed_rewrite_receipt` | 审定标准品种改写方案与跨区禁推阻断凭证 SQLite WAL 台账落盘、检索与原子 JSON 审计快照 | `src/agri_seed_query/seed_rewrite_receipt/contracts.py` `src/agri_seed_query/seed_rewrite_receipt/ledger_store.py` `src/agri_seed_query/seed_rewrite_receipt/service.py` | `tests/test_seed_rewrite_receipt.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 全角数字、零宽字符（`\u200b`）、中文数字与错别字规范化导致原文字符起止偏移漂移；通过逐字符 `IndexedChar` 映射表与反向切片一致性断言确保 `raw[orig_start:orig_end]` 精确对齐 | `src/agri_seed_query/dialect_token_mapper/span_normalizer.py:131` | `tests/test_dialect_token_mapper.py::TestDialectTokenMapper::test_unicode_zero_width_and_fullwidth_span_alignment` |
| INV-02 | 亲本或退市替代链存在有向环（`A -> B -> C -> A`）导致递归展开无限循环；采用三色 DFS 环检测剪断回边并生成 `CycleBreakReport` 安全隔离 | `src/agri_seed_query/crop_variety_equivalents/lineage_resolver.py:199` | `tests/test_crop_variety_equivalents.py::TestCropVarietyEquivalents::test_cyclic_parent_replacement_chain_broken_safely` |
| INV-03 | 方言别名传递链需并查集归并至统一审定号，但脏别名边可能错误桥接两个不同审定品种；在 `union_with_guard` 中拦截跨品种合并并按国审优先原则输出冲突仲裁记录 | `src/agri_seed_query/crop_variety_equivalents/lineage_resolver.py:73` | `tests/test_crop_variety_equivalents.py::TestCropVarietyEquivalents::test_transitive_alias_union_and_conflict_arbitration` |
| INV-04 | 持久化审定目录载荷若被离线篡改而未同步指纹，会静默污染线上改写；发布、激活与加载时强制重算规范化 JSON SHA-256 指纹，失配即抛出 `FingerprintMismatchError` 并隔离版本 | `src/agri_seed_query/approval_catalog_ver/edition_registry.py:148` | `tests/test_approval_catalog_ver.py::TestApprovalCatalogVer::test_tampered_catalog_fingerprint_rejected_and_quarantined` |
| INV-05 | 未校准 Softmax 在跨积温带或未知农资黑话下容易输出虚假高置信推荐；引入温度缩放校准、OOD 背景锚点与有效积温偏差阈值，显式触发 `OOD_REJECTED_*` 拒识 | `src/agri_seed_query/climate_zone_router/thermal_calibrator.py:139` | `tests/test_climate_zone_router.py::TestClimateZoneRouter::test_temperature_calibrated_ood_rejection_for_cross_zone_and_slang` |
| INV-06 | 同一品种同时命中低优先级放行与高优先级省级禁推/撤销审定时，按规则列表顺序覆盖会导致违规漏放；改为显式数值优先级降序裁决（撤销 100 > 省禁 80 > 跨区 60 > 试种 30 > 放行 10） | `src/agri_seed_query/banned_seed_shield/withdrawal_guard.py:193` | `tests/test_banned_seed_shield.py::TestBannedSeedShield::test_explicit_priority_ban_overrides_allow_regardless_of_order` |
| INV-07 | 原始查询无命中或全部候选被阻断拦截后合法候选集为空，评测指标若直接除以候选数会触发 `ZeroDivisionError`；安全返回 `empty_hit=True`、有限 `0.0` 指标与降级模式标签 | `src/agri_seed_query/banned_seed_shield/withdrawal_guard.py:60` | `tests/test_banned_seed_shield.py::TestBannedSeedShield::test_empty_hit_and_all_blocked_safe_metrics_no_zero_division` |
| INV-08 | 束搜索仅累加负对数概率会导致短残缺改写系统性霸榜并输出重复词片；引入 Wu 长度惩罚归一化 `raw / ((5 + L) / 6)^alpha` 与 no-repeat n-gram 阻塞 | `src/agri_seed_query/agronomy_query_expander/beam_rewriter.py:27` | `tests/test_agronomy_query_expander.py::TestAgronomyQueryExpander::test_length_penalty_normalization_and_ngram_blocking` |
