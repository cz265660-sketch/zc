"""Step 1: 选品监控模块入口骨架。

当前阶段仅聚焦 Step 1（监控选品系统 / 抓取待上架新品并过滤已处理 SKU）。
待确认具体选品系统形态（网页抓取 / API / 导出表格）后在此填充采集与去重逻辑。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from fbm_automation.config import get_sqlite_db_path


@dataclass(slots=True)
class CandidateProduct:
    """待上架候选新品基础结构（后续可根据选品系统字段扩展）。"""

    sku: str
    title: str = ""
    source_url: str = ""
    raw_payload: dict = field(default_factory=dict)


class ProcessedSkuStore:
    """基于本地 SQLite 的已处理 SKU 去重存储。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or get_sqlite_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_table()

    def _init_table(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_skus (
                    sku TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'pending',
                    source_url TEXT DEFAULT '',
                    discovered_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def is_processed(self, sku: str) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_skus WHERE sku = ? LIMIT 1",
                (sku,),
            ).fetchone()
            return row is not None

    def filter_unprocessed(
        self, items: Iterable[CandidateProduct]
    ) -> list[CandidateProduct]:
        """过滤掉已处理过的 SKU，仅返回本次新增的待上架新品。"""
        fresh: list[CandidateProduct] = []
        seen_in_batch: set[str] = set()
        for item in items:
            if not item.sku or item.sku in seen_in_batch:
                continue
            if not self.is_processed(item.sku):
                fresh.append(item)
                seen_in_batch.add(item.sku)
        return fresh

    def mark_discovered(self, items: Iterable[CandidateProduct], status: str = "queued") -> int:
        """将新抓取的 SKU 登记到本地库，防止重复处理。"""
        now = datetime.now(timezone.utc).isoformat()
        rows = [(item.sku, status, item.source_url, now, now) for item in items if item.sku]
        if not rows:
            return 0
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO processed_skus (sku, status, source_url, discovered_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            return conn.total_changes


if __name__ == "__main__":
    store = ProcessedSkuStore()
    print(f"[Step 1] 选品监控本地去重库已就绪: {store.db_path}")
