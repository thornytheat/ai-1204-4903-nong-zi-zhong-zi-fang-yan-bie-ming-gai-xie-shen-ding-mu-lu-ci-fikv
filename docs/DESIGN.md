# 系统设计文档 · 农资种子方言别名改写与审定目录词典生效（`agri_seed_query`）

## 1. 系统定位与架构概览

- 项目标识：`agri_seed_query`
- 领域：AI/ML - 搜索与推荐
- 交付形态：CLI/API（纯 Python 3.11 标准库后端，零第三方依赖，SQLite WAL 持久化）
- **业务对象与输出**：对象：农户方言品种搜索词与体系区审定品种词典；结果：审定标准品种改写方案与跨区禁推品种阻断单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `dialect_token_mapper` | 农户方言、错别字与熟期缩写标准化，严格保持原文字符偏移区间 | 模块门面 `service.py` | `src/agri_seed_query/dialect_token_mapper/contracts.py`, `src/agri_seed_query/dialect_token_mapper/span_normalizer.py`, `src/agri_seed_query/dialect_token_mapper/service.py` | `tests/test_dialect_token_mapper.py` |
| `crop_variety_equivalents` | 审定品种别名等价类并查集归并、多品种桥接冲突仲裁与亲本替代链有向环检测 | 模块门面 `service.py` | `src/agri_seed_query/crop_variety_equivalents/contracts.py`, `src/agri_seed_query/crop_variety_equivalents/lineage_resolver.py`, `src/agri_seed_query/crop_variety_equivalents/service.py` | `tests/test_crop_variety_equivalents.py` |
| `approval_catalog_ver` | 国家级/省级审定目录词典版本发布、灰度切流、回滚与 SHA-256 配置指纹防篡改校验 | 模块门面 `service.py` | `src/agri_seed_query/approval_catalog_ver/contracts.py`, `src/agri_seed_query/approval_catalog_ver/edition_registry.py`, `src/agri_seed_query/approval_catalog_ver/service.py` | `tests/test_approval_catalog_ver.py` |
| `climate_zone_router` | 农艺积温带适宜性路由、温度缩放概率校准与未知黑话/跨带 OOD 拒识 | 模块门面 `service.py` | `src/agri_seed_query/climate_zone_router/contracts.py`, `src/agri_seed_query/climate_zone_router/thermal_calibrator.py`, `src/agri_seed_query/climate_zone_router/service.py` | `tests/test_climate_zone_router.py` |
| `banned_seed_shield` | 撤销审定/省级禁推/跨种植区显式优先级阻断与空命中零分母安全评测 | 模块门面 `service.py` | `src/agri_seed_query/banned_seed_shield/contracts.py`, `src/agri_seed_query/banned_seed_shield/withdrawal_guard.py`, `src/agri_seed_query/banned_seed_shield/service.py` | `tests/test_banned_seed_shield.py` |
| `agronomy_query_expander` | 带 Wu 长度惩罚归一化、n-gram 重复阻塞与目录版本指纹缓存失效的束搜索改写扩展器 | 模块门面 `service.py` | `src/agri_seed_query/agronomy_query_expander/contracts.py`, `src/agri_seed_query/agronomy_query_expander/beam_rewriter.py`, `src/agri_seed_query/agronomy_query_expander/service.py` | `tests/test_agronomy_query_expander.py` |
| `seed_rewrite_receipt` | 审定标准品种改写方案与跨区禁推阻断凭证 SQLite WAL 台账落盘、检索与原子 JSON 审计快照 | 模块门面 `service.py` | `src/agri_seed_query/seed_rewrite_receipt/contracts.py`, `src/agri_seed_query/seed_rewrite_receipt/ledger_store.py`, `src/agri_seed_query/seed_rewrite_receipt/service.py` | `tests/test_seed_rewrite_receipt.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 多字节混排与偏移映射保真 | 全角数字、零宽字符（`\u200b`）、中文数字与错别字规范化导致原文字符起止偏移漂移 | 通过逐字符 `IndexedChar` 映射表与反向切片一致性断言确保 `raw[orig_start:orig_end]` 精确对齐 | `src/agri_seed_query/dialect_token_mapper/span_normalizer.py:131` | `tests/test_dialect_token_mapper.py::TestDialectTokenMapper::test_unicode_zero_width_and_fullwidth_span_alignment` |
| 同义图与依赖环路检测 | 亲本或退市替代链存在有向环（`A -> B -> C -> A`）导致递归展开无限循环 | 采用三色 DFS 环检测剪断回边并生成 `CycleBreakReport` 安全隔离 | `src/agri_seed_query/crop_variety_equivalents/lineage_resolver.py:199` | `tests/test_crop_variety_equivalents.py::TestCropVarietyEquivalents::test_cyclic_parent_replacement_chain_broken_safely` |
| 实体等价类归并一致性 | 方言别名传递链需并查集归并至统一审定号 | 但脏别名边可能错误桥接两个不同审定品种；在 `union_with_guard` 中拦截跨品种合并并按国审优先原则输出冲突仲裁记录 | `src/agri_seed_query/crop_variety_equivalents/lineage_resolver.py:73` | `tests/test_crop_variety_equivalents.py::TestCropVarietyEquivalents::test_transitive_alias_union_and_conflict_arbitration` |
| 版本与参数变更缓存自动失效 | 持久化审定目录载荷若被离线篡改而未同步指纹 | 会静默污染线上改写；发布、激活与加载时强制重算规范化 JSON SHA-256 指纹，失配即抛出 `FingerprintMismatchError` 并隔离版本 | `src/agri_seed_query/approval_catalog_ver/edition_registry.py:148` | `tests/test_approval_catalog_ver.py::TestApprovalCatalogVer::test_tampered_catalog_fingerprint_rejected_and_quarantined` |
| 置信度校准与分布外拒识 | 未校准 Softmax 在跨积温带或未知农资黑话下容易输出虚假高置信推荐 | 引入温度缩放校准、OOD 背景锚点与有效积温偏差阈值，显式触发 `OOD_REJECTED_*` 拒识 | `src/agri_seed_query/climate_zone_router/thermal_calibrator.py:139` | `tests/test_climate_zone_router.py::TestClimateZoneRouter::test_temperature_calibrated_ood_rejection_for_cross_zone_and_slang` |
| 规则优先级冲突仲裁 | 同一品种同时命中低优先级放行与高优先级省级禁推/撤销审定时 | 按规则列表顺序覆盖会导致违规漏放；改为显式数值优先级降序裁决（撤销 100 > 省禁 80 > 跨区 60 > 试种 30 > 放行 10） | `src/agri_seed_query/banned_seed_shield/withdrawal_guard.py:193` | `tests/test_banned_seed_shield.py::TestBannedSeedShield::test_explicit_priority_ban_overrides_allow_regardless_of_order` |
| 空集与零正样本安全评测 | 原始查询无命中或全部候选被阻断拦截后合法候选集为空 | 评测指标若直接除以候选数会触发 `ZeroDivisionError`；安全返回 `empty_hit=True`、有限 `0.0` 指标与降级模式标签 | `src/agri_seed_query/banned_seed_shield/withdrawal_guard.py:60` | `tests/test_banned_seed_shield.py::TestBannedSeedShield::test_empty_hit_and_all_blocked_safe_metrics_no_zero_division` |
| 束搜索预算与合法序列约束 | 束搜索仅累加负对数概率会导致短残缺改写系统性霸榜并输出重复词片 | 引入 Wu 长度惩罚归一化 `raw / ((5 + L) / 6)^alpha` 与 no-repeat n-gram 阻塞 | `src/agri_seed_query/agronomy_query_expander/beam_rewriter.py:27` | `tests/test_agronomy_query_expander.py::TestAgronomyQueryExpander::test_length_penalty_normalization_and_ngram_blocking` |
| 突发禁推令的口径即时生效与回执溯源 | 区域临时发布省级禁推时，重启加载清单会中断早高峰服务；回执若只记结果不记口径版本则无法审计“最新管控口径” | `BanPolicyRegistry` 线程安全热更新（增/改/撤/整单替换），单调 `revision` + 规则集 SHA-256 指纹，SQLite `ban_policy_rules/events` 持久化；M5 每次裁决重读规则，`ShieldAssessment` 与凭证写入 `policy_revision`、`policy_fingerprint`、`ban_policy_rev:<n>` 标签 | `src/agri_seed_query/banned_seed_shield/policy_registry.py:60` | `tests/test_ban_control_hot_update.py::TestRuntimeHotBanAndCanaryIsolation::test_add_v2_scoped_ban_changes_only_canary_and_receipt_tracks_policy` |
| 缓存失效范围裁定（全量 vs 仅主品种的两难） | 规则更新后全量清空改写缓存最安全但拖慢早高峰；只清主品种（审定号/标准名）扩写又会漏掉“大棒335/老先玉/先玉三三五”等方言别名入口的旧缓存 | `CacheScopeAdjudicator` 以规则 `edition_scope` 划版本边界，在快照别名图上 BFS 求主品种方言等价闭包，按版本+上下文+`allowed_codes` 交集+别名词面四通道定向清退并产出 `CacheInvalidationReport`（清退/保留条数）；品种不可解析或 `mode=full` 时降级全量兜底 | `src/agri_seed_query/agronomy_query_expander/cache_scope.py:150` | `tests/test_ban_control_hot_update.py::TestCacheScopeAdjudication::test_targeted_eviction_clears_alias_entries_but_preserves_others` |
| 灰度期新禁推的版本隔离 | 灰度切流期间新增禁推若对全版本生效，会误伤仍由旧主版本服务的查单与历史凭证 | 规则匹配（`_rule_matches_context` 的 `edition_scope`）与缓存失效范围双重以声明版本为界；M6 缓存键追加 `edition_id` 形成命名空间；旧凭证可 `reassess` 钉住原版本重算 | `src/agri_seed_query/agronomy_query_expander/service.py:57` | `tests/test_ban_control_hot_update.py::TestBanControlHttpAndCli::test_reassess_old_receipt_pinned_to_its_edition` |
| 坏目录切流自动隔离与恢复 | 结构残缺（缺审定号、空品种、类型错误）或指纹篡改的目录一旦激活会让全链路改写失败 | 激活前三级校验（指纹 → `validate_catalog_payload` → 强类型快照）；`safe_activate_catalog` 失败时候选置 `QUARANTINED`、写 `QUARANTINE` 审计、清其缓存并回滚上一版有效主目录，改写不中断 | `src/agri_seed_query/approval_catalog_ver/catalog_validator.py:31` | `tests/test_ban_control_hot_update.py::TestCatalogValidationFailover::test_bad_schema_file_quarantined_and_previous_edition_restored` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **管控口径热一致**：禁推规则增/改/撤在进程内即时生效，裁决与凭证携带单调修订号和口径指纹；缓存失效范围必须覆盖规则声明版本内主品种的全部方言别名等价闭包，无法可靠裁定时一律保守全量失效。
- **灰度版本隔离**：管控规则与改写缓存均按 `edition_id` / `edition_scope` 隔离，灰度新增口径不得改变旧主版本查单结果；历史凭证重放钉住其声明版本。
- **故障隔离与可恢复**：目录校验失败的候选版本必须 `QUARANTINED` 且不进入生效槽位，系统自动恢复上一版有效目录并继续服务。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码；运行期注册表与缓存使用可重入锁保证线程安全。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
