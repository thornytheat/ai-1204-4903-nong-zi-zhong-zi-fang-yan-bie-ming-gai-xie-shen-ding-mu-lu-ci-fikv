"""SQLite WAL 持久化连接管理、表结构初始化与原子快照工具。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_POLICY_REL = Path("configs/seed_catalog_policy.json")


def canonical_json_bytes(payload: Any) -> bytes:
    """将任意 JSON 可序列化对象规范化为键有序、无多余空白的 UTF-8 字节串。"""
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text.encode("utf-8")


def sha256_canonical(payload: Any) -> str:
    """基于规范化 JSON 字节串计算确定性 SHA-256 指纹。"""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """使用同目录临时文件 + fsync + os.replace 执行原子 JSON 落盘。"""
    destination = Path(target_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.stem}.",
        suffix=".tmp",
        dir=str(destination.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, destination)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return destination


def load_policy_config(policy_path: str | Path | None = None) -> dict[str, Any]:
    """加载策略配置 JSON，优先使用显式路径或环境变量。"""
    if policy_path is not None:
        candidate = Path(policy_path)
    else:
        env_path = os.environ.get("AGRI_SEED_POLICY_PATH")
        if env_path:
            candidate = Path(env_path)
        else:
            candidate = Path(__file__).resolve().parents[3] / DEFAULT_POLICY_REL
    if not candidate.is_file():
        raise FileNotFoundError(f"策略配置文件不存在：{candidate}")
    return json.loads(candidate.read_text(encoding="utf-8"))


class CatalogSQLiteStore:
    """统一管理审定目录版本表与改写阻断凭证台账表的 SQLite WAL 连接器。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """创建启用 WAL、外键约束与忙等待超时的事务连接。"""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS catalog_editions (
                    edition_id TEXT PRIMARY KEY,
                    edition_seq INTEGER NOT NULL,
                    issuer TEXT NOT NULL,
                    effective_date TEXT NOT NULL,
                    config_fingerprint TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    canary_ratio REAL NOT NULL DEFAULT 0.0,
                    published_at TEXT NOT NULL,
                    activated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS catalog_activation_state (
                    slot_key TEXT PRIMARY KEY,
                    active_edition_id TEXT NOT NULL,
                    canary_edition_id TEXT,
                    canary_ratio REAL NOT NULL DEFAULT 0.0,
                    active_fingerprint TEXT NOT NULL,
                    edition_seq INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS catalog_audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    edition_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seed_rewrite_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    query_id TEXT NOT NULL,
                    raw_query TEXT NOT NULL,
                    province TEXT NOT NULL,
                    thermal_zone TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    edition_fingerprint TEXT NOT NULL,
                    verdict_status TEXT NOT NULL,
                    blocked_count INTEGER NOT NULL,
                    expansion_count INTEGER NOT NULL,
                    receipt_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_receipts_edition
                    ON seed_rewrite_receipts (edition_id, created_at DESC);

                CREATE INDEX IF NOT EXISTS idx_receipts_status_province
                    ON seed_rewrite_receipts (verdict_status, province);

                CREATE TABLE IF NOT EXISTS ban_policy_rules (
                    rule_id TEXT PRIMARY KEY,
                    rule_json TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ban_policy_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    revision INTEGER NOT NULL,
                    change_type TEXT NOT NULL,
                    rule_id TEXT,
                    detail TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_ban_policy_events_rev
                    ON ban_policy_events (revision, event_id);
                """
            )

    def journal_mode(self) -> str:
        """返回当前 SQLite 日志模式用于健康与持久化自检。"""
        with self.connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"
