> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 农资种子方言别名改写与审定目录词典生效 (`agri_seed_query`)

面向农资电商检索与农技咨询系统的纯标准库查询改写引擎。输入农户口语化方言品种词、错别字、熟期缩写及所在种植区信息，结合国家级/省级农作物品种审定目录版本，输出标准化审定品种改写方案与跨区禁推品种阻断单，并落盘可回溯审计凭证。

## 核心特性

- **零第三方依赖**：纯 Python 3.11 标准库实现（`sqlite3` WAL、`http.server.ThreadingHTTPServer`、`unittest`、`hashlib`、`unicodedata` 等），无需联网安装依赖，兼容 Apple Silicon (`arm64`) 与 `x86_64`。
- **7 个物理隔离领域模块**：
  1. `dialect_token_mapper`：方言、错别字与熟期缩写标准化，严格保持原文字符偏移区间。
  2. `crop_variety_equivalents`：审定品种别名等价类并查集合并与亲本替代链有向环检测。
  3. `approval_catalog_ver`：国家级/省级审定目录版本发布、灰度切流、回滚与 SHA-256 配置指纹校验。
  4. `climate_zone_router`：积温带适宜性路由、温度缩放概率校准与未知/跨带 OOD 拒识。
  5. `banned_seed_shield`：退市撤销/省级禁推/跨种植区显式优先级阻断与空命中安全评测；运行期禁推口径热更新注册表（增/改/撤即时生效、修订指纹、SQLite 事件审计）。
  6. `agronomy_query_expander`：长度惩罚归一化束搜索、n-gram 去重阻塞与目录版本变更缓存失效；禁推变更驱动的**失效范围裁定**——按声明目录版本 + 方言别名等价闭包定向清退（主品种与“大棒335/老先玉/先玉三三五”等别名入口一网打尽），无关缓存保留，范围不可裁定则全量兜底。
  7. `seed_rewrite_receipt`：改写方案与禁推阻断凭证 SQLite WAL 台账落盘、原子 JSON 导出与审计检索，凭证加盖禁推口径修订号。
  8. 目录上线三级校验（SHA-256 指纹 + 结构规则 + 强类型解析），校验失败自动隔离候选版本并回滚上一版有效目录继续改写；灰度期间新增禁推严格限定声明版本，旧版查单与旧凭证重放不受误伤。

## 快速运行

### 本地命令行 (CLI)

```bash
# 正常农户方言改写演练（激活 v1 审定目录并处理常规查询）
PYTHONPATH=src python3 -m agri_seed_query.cli demo

# 退化与异常场景演练（环状别名、跨区禁推、OOD 黑话、空命中、全角/零宽字符 + v2 版本热切换）
PYTHONPATH=src python3 -m agri_seed_query.cli degraded

# 激活指定审定目录版本
PYTHONPATH=src python3 -m agri_seed_query.cli activate --catalog sample_data/approval_catalog_v2.json

# 单条方言查询改写
PYTHONPATH=src python3 -m agri_seed_query.cli rewrite --query "先育三三五早熟耐密" --province "吉林" --zone "NORTHEAST_COLD"

# 查询台账凭证
PYTHONPATH=src python3 -m agri_seed_query.cli receipts --limit 10

# 区域突发禁推令：运行期新增一条仅作用于灰度版本 NAT-2026-Q1 的河南郑单958禁推
# （输出同时返回缓存失效范围裁定：版本边界、别名闭包、清退/保留条数）
PYTHONPATH=src python3 -m agri_seed_query.cli ban-add \
  --rule-file sample_data/ban_rule_zhengdan958_henan_v2.json

# 查看当前管控口径、变更事件与最近裁定报告；撤销规则即时恢复改写
PYTHONPATH=src python3 -m agri_seed_query.cli ban-list
PYTHONPATH=src python3 -m agri_seed_query.cli ban-revoke --rule-id R-HOT-PROV-958-HN-V2
PYTHONPATH=src python3 -m agri_seed_query.cli ban-reload

# 坏目录演练：结构/指纹校验失败 -> 自动隔离 NAT-BAD-SCHEMA 并恢复上一版有效目录
PYTHONPATH=src python3 -m agri_seed_query.cli safe-activate \
  --catalog sample_data/approval_catalog_bad_schema.json
```

HTTP 侧对应 `GET /api/bans`、`POST /api/bans/rules`、`POST /api/bans/revoke`、`DELETE /api/bans/rules/<rule_id>`、`POST /api/bans/reload`、`POST /api/editions/safe-activate` 与 `POST /api/receipts/<receipt_id>/reassess`（钉住凭证原目录版本重算），完整契约见 [docs/SPEC.md](docs/SPEC.md)。

### HTTP 服务 (ThreadingHTTPServer)

```bash
PYTHONPATH=src python3 -m agri_seed_query.api --host 0.0.0.0 --port 8000
```

容器编排默认映射宿主机端口 `18203` 至容器端口 `8000`：

```bash
docker compose up --build -d
curl http://127.0.0.1:18203/healthz
curl http://127.0.0.1:18203/routes
```

### 自动化测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

## 文档索引

- 架构与契约规范：[docs/SPEC.md](docs/SPEC.md)
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
