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
- `catalog_audit_events`：版本发布、激活、灰度与回滚事件日志。
- `seed_rewrite_receipts`：全链路改写方案与禁推阻断凭证台账，支持按 `edition_id`、`province`、`verdict_status` 索引检索。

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

## 4. 接口契约（CLI 与 HTTP API）

### 4.1 CLI (`python3 -m agri_seed_query.cli`)

- `demo`：激活 v1 审定目录并处理 `sample_data/farmer_queries_normal.json`，输出结构化 JSON。
- `degraded`：先预热 v1 再切换至 v2 审定目录，验证缓存失效与 `sample_data/farmer_queries_degraded.json` 全量边界场景。
- `activate --catalog <path> [--canary-ratio 1.0]`：发布并激活目录。
- `rewrite --query <text> --province <prov> [--zone <zone>]`：执行单条改写并落盘凭证。
- `receipts [--edition-id <id>] [--province <prov>] [--status <st>] [--export <path>]`：检索台账或原子导出 JSON 审计快照。

### 4.2 HTTP API (`python3 -m agri_seed_query.api`, 宿主机端口 `18203` -> 容器 `8000`)

- `GET /healthz`：健康检查与 SQLite WAL 状态、当前生效版本摘要。
- `GET /routes`：路由清单。
- `GET /api/editions`：版本列表与当前生效快照摘要。
- `POST /api/editions/activate`：发布并全量或灰度激活审定目录。
- `POST /api/editions/rollback`：回滚主生效版本。
- `POST /api/rewrite`：执行全链路方言改写与跨区阻断并返回凭证。
- `GET /api/receipts` / `GET /api/receipts/<receipt_id>`：审计台账分页检索与详情查询。
