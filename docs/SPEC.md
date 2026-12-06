# 农资种子方言别名改写与审定目录词典生效 — 架构与契约规范 (`SPEC`)

## 1. 业务对象与主链路

- **输入**：农户方言/错别字/熟期缩写查询词（`raw_query`）、种植省份（`province`）、农艺积温带（`thermal_zone`，可选）以及国家级/省级农作物品种审定目录词典（JSON）。
- **输出**：标准化审定品种改写方案（`QueryExpansionPlan`）与跨区禁推品种阻断单（`ShieldAssessment`），合成可审计凭证（`SeedRewriteReceipt`）落盘至 SQLite WAL。

## 2. 模块依赖拓扑（无环 DAG）

所有跨模块调用仅通过各子包的 `__init__.py`、`contracts.py` 或 `service.py` 公开门面衔接，禁止直接导入其他模块的私有引擎文件：

```
core/catalog_sqlite.py (SQLite WAL + 原子 JSON + 策略加载)
        │
        ├──► M1 dialect_token_mapper (叶模块：方言切分与原文偏移)
        ├──► M3 approval_catalog_ver (审定目录版本发布、灰度与指纹校验)
        │        │
        │        ├──► M2 crop_variety_equivalents (别名等价类并查集 + 替代链环检测)
        │        ├──► M4 climate_zone_router (积温带路由 + 温度缩放 OOD 拒识) ◄── M1
        │        └──► M5 banned_seed_shield (显式优先级阻断 + 空命中评测) ◄── M2
        │                 │
        │                 └──► M6 agronomy_query_expander (长度归一化束搜索 + 版本缓存失效) ◄── M1, M3, M4
        │                          │
        └──────────────────────────┴──► M7 seed_rewrite_receipt (台账落盘与原子审计快照) ◄── M1..M6
```

## 3. 核心契约与持久化表结构

### 3.1 SQLite WAL 表定义（`src/agri_seed_query/core/catalog_sqlite.py`）

- `catalog_editions`：存储已发布审定目录版本（`edition_id` 主键、`edition_seq`、`config_fingerprint`、`payload_json`、`state`、`canary_ratio`）。
- `catalog_activation_state`：单槽位生效指针（`active_edition_id`、`canary_edition_id`、`canary_ratio`、`active_fingerprint`、`edition_seq`）。
- `catalog_audit_events`：版本发布、激活、灰度、回滚与校验失败隔离（`QUARANTINE`）事件日志。
- `seed_rewrite_receipts`：全链路改写方案与禁推阻断凭证台账，支持按 `edition_id`、`province`、`verdict_status` 索引检索。
- `ban_policy_rules` / `ban_policy_events`：运行期热更新禁推规则当前态（含修订号）与增/改/撤审计事件，支持进程重启恢复最新管控口径。

### 3.2 显式禁推优先级矩阵（`configs/seed_catalog_policy.json`）

| 规则类型 | 优先级分值 | 处置动作 | 说明 |
| --- | ---: | --- | --- |
| `REVOKED_NATIONAL` | 100 | `BLOCK_REVOKED` | 国家级公告撤销审定，全国强制停止推广 |
| `PROVINCIAL_BAN` | 80 | `BLOCK_PROVINCIAL_BAN` | 省级高发病害或农艺风险区暂停推广 |
| `THERMAL_ZONE_OUT_OF_BOUNDS` | 60 | `BLOCK_OUT_OF_ZONE` | 超出审定适宜积温带，禁止跨区推广 |
| `TRIAL_ONLY_WARNING` | 30 | `WARN_TRIAL_ONLY` | 仅限完成引种备案地块小面积试种警示 |
| `APPROVED_ALLOW` | 10 | `ALLOW` | 常规审定目录放行规则 |

### 3.3 最终凭证处置状态（`ReceiptVerdictStatus`）

- `REWRITTEN_APPROVED`：品种合法、积温带匹配且至少生成 1 条长度归一化改写候选。
- `BLOCKED_REGULATORY`：候选品种全部命中撤销审定、省级禁推或跨种植区阻断规则。
- `REJECTED_OOD`：触发未知黑话、跨积温带 GDD 严重失配或温度校准低置信拒识。
- `QUARANTINED_CYCLE`：查询命中的替代链存在有向环，已安全隔离防止无限递归。
- `EMPTY_SAFE_FALLBACK`：未命中可用审定品种，空候选集安全降级并给出有限评测指标。

### 3.4 运行期禁推口径热更新与缓存失效范围裁定（`banned_seed_shield/policy_registry.py` + `agronomy_query_expander/cache_scope.py`）

区域突发禁推令时，管控口径必须在**不重启服务**的前提下即时改变改写结果，且方言改写回执可回溯到最新口径：

- **热更新注册表 `BanPolicyRegistry`**：以线程安全的规则字典持有当前 `BanRuleRecord` 集合，支持 `upsert_rule`（新增/更新）、`revoke_rule`（撤销）、`replace_schedule`（整单按 `rule_id` 计算增/改/撤差异）。每次业务变更递增单调 `revision` 并计算规则集规范化 JSON 的 SHA-256 `fingerprint`；变更经订阅回调驱动缓存裁定，规则与事件持久化至 SQLite 表 `ban_policy_rules` / `ban_policy_events`，进程重启恢复最新口径。
- **裁决即时性**：`BannedSeedShieldService` 每次 `screen_candidates` 都从注册表读取最新规则重建 `WithdrawalGuardEngine`；`ShieldAssessment` 加盖 `policy_revision` / `policy_fingerprint`，凭证 `shield_summary` 与审计标签 `ban_policy_rev:<n>` 随之落盘，新回执即体现最新管控口径。历史凭证保持不可变审计记录，可用 `POST /api/receipts/<id>/reassess` 钉住其原目录版本重算。
- **失效范围裁定（系统裁定，而非二选一）**：规则更新后既不无条件全量清空（拖慢早高峰），也不只清主品种（方言别名可能漏网），而是由 `CacheScopeAdjudicator` 生成 `InvalidationScope` 并输出 `CacheInvalidationReport`：
  1. **版本边界**：严格取规则 `edition_scope`。灰度期间新增、仅声明 `["NAT-2026-Q1"]` 的禁推只失效该版本命名空间缓存；主版本 `NAT-2025-Q4` 的旧版查单缓存与结果不受影响。`"*"` 表示全版本（含未来版本哨兵）。
  2. **别名等价闭包**：在每个声明版本快照内沿 `canonical_name ↔ aliases` 与 `alias_links` 建无向同义图并 BFS，得到主品种的全部方言别名/传递别名（如 `先玉335` 闭包覆盖 `大棒335`、`老先玉`、`先玉三三五`、`XY335`）与受影响审定号集合。
  3. **四通道匹配清退**：缓存键含 `edition_id`；条目按 `版本命中 + 省份/积温带上下文命中 + 缓存 allowed_codes 与闭包审定号交集 + cleaned_query 与别名词面 casefold 子串` 任一通道命中即定向删除；无关品种、无关省份/版本的缓存保留并继续命中。
  4. **保守兜底**：规则品种在所有声明版本目录中均不存在、别名闭包构建异常，或策略 `cache_invalidation.mode="full"` 时，裁定降级 `FULL_FALLBACK` 全量清空，杜绝裁定不全导致错推。
- **缓存版本隔离**：M6 缓存键追加 `edition_id` 并以 `OrderedDict` + 可重入锁保护；目录代际切换记录失效 telemetry 但不再物理清空其他版本命名空间，配合 LRU 容量淘汰。

### 3.5 目录校验失败自动隔离与上一版恢复（`approval_catalog_ver/catalog_validator.py` + 运行时 `safe_activate_catalog`）

目录发布/激活链路在切流前执行两级校验：`verify_edition_fingerprint`（持久化载荷 SHA-256 防篡改）与 `validate_catalog_payload`（`edition_id`、非空 `varieties`、必填字段、审定号唯一、数值字段类型、区域/别名数组形态、别名/替代边二元组），并二次构建强类型快照捕获解析异常。

`SeedQueryRuntime.safe_activate_catalog`（HTTP `POST /api/editions/safe-activate`、CLI `safe-activate`）的故障闭环为：候选校验失败 → 候选版本置 `QUARANTINED` 并写 `catalog_audit_events`（`QUARANTINE`）→ 清理其缓存命名空间 → 将生效槽位回滚到调用前的上一版有效主目录（`rollback` 全量激活）→ 返回 `QUARANTINED_FALLBACK` 结构化报告（含 `quarantined_edition_id`、`errors`、`restored_edition_id`）；此后 `rewrite` 继续在上一版有效目录上服务。严格路径 `activate_catalog` / `POST /api/editions/activate` 保持快速失败（`CatalogValidationError` / `FingerprintMismatchError`），且结构校验先于发布，坏目录不入库、不切槽。

## 4. 接口契约（CLI 与 HTTP API）

### 4.1 CLI (`python3 -m agri_seed_query.cli`)

- `demo`：激活 v1 审定目录并处理 `sample_data/farmer_queries_normal.json`，输出结构化 JSON。
- `degraded`：先预热 v1 再切换至 v2 审定目录，验证缓存失效与 `sample_data/farmer_queries_degraded.json` 全量边界场景。
- `activate --catalog <path> [--canary-ratio 1.0]`：发布并激活目录（严格结构/指纹校验，失败即抛错且不切槽）。
- `safe-activate --catalog <path> [--edition-id <id>] [--canary-ratio 1.0]`：校验失败自动隔离候选目录并回滚恢复上一版有效目录，输出 `QUARANTINED_FALLBACK` 报告。
- `ban-list`：查看运行期禁推口径修订号、规则集、变更事件与最近一次缓存失效裁定报告。
- `ban-add (--rule-json '<json>' | --rule-file <path>)`：运行期新增/更新一条禁推规则，即时生效并返回失效范围裁定结果。
- `ban-revoke --rule-id <id>`：运行期撤销禁推规则，后续改写立即按剩余口径裁决。
- `ban-reload [--schedule <path>]`：从清单文件整单重载禁推口径并按差异裁定失效范围。
- `rewrite --query <text> --province <prov> [--zone <zone>]`：执行单条改写并落盘凭证。
- `receipts [--edition-id <id>] [--province <prov>] [--status <st>] [--export <path>]`：检索台账或原子导出 JSON 审计快照。

### 4.2 HTTP API (`python3 -m agri_seed_query.api`, 宿主机端口 `18203` -> 容器 `8000`)

- `GET /healthz`：健康检查与 SQLite WAL 状态、当前生效版本摘要、禁推口径修订号与缓存统计。
- `GET /routes`：路由清单。
- `GET /api/editions`：版本列表与当前生效快照摘要。
- `POST /api/editions/activate`：发布并全量或灰度激活审定目录（严格校验）。
- `POST /api/editions/safe-activate`：发布/激活并执行校验；失败自动隔离候选、恢复上一版有效目录并返回恢复报告。
- `POST /api/editions/rollback`：回滚主生效版本。
- `GET /api/bans`：当前运行期禁推口径（修订号、指纹、规则）、变更事件与最近失效裁定报告。
- `POST /api/bans/rules`：运行期新增/更新单条禁推规则（请求体为规则对象或 `{"rule": {...}}`），返回口径报告与缓存失效裁定。
- `POST /api/bans/revoke`：按 `{"rule_id": ...}` 运行期撤销禁推规则。
- `DELETE /api/bans/rules/<rule_id>`：REST 风格撤销禁推规则（真实 HTTP 服务与纯函数 dispatch 均支持）。
- `POST /api/bans/reload`：从 `schedule_path` 或 `payload` 整单重载禁推清单。
- `POST /api/rewrite`：执行全链路方言改写与跨区阻断并返回凭证。
- `GET /api/receipts` / `GET /api/receipts/<receipt_id>`：审计台账分页检索与详情查询。
- `POST /api/receipts/<receipt_id>/reassess`：钉住凭证声明的目录版本按当前最新口径重算（旧版查单不受新版本定向禁推误伤）。
