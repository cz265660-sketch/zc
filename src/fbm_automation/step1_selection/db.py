"""AMZ Watch 选品监控系统（Step 1）本地 SQLite 数据存储层。"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from fbm_automation.config import PROJECT_ROOT, get_sqlite_db_path

SEED_SELLER_FILE = PROJECT_ROOT / "data" / "seeds" / "seller_ids.txt"

DEFAULT_SETTINGS: dict[str, str] = {
    "auto_enabled": "1",
    "window_start": "09:00",
    "window_end": "15:00",
    "interval_min_sec": "15",
    "interval_max_sec": "35",
    "rest_every_n_stores": "10",
    "rest_duration_sec": "120",
    "detail_interval_min_sec": "8",
    "detail_interval_max_sec": "17",
    "top_n_per_store": "20",
    "stale_days_threshold": "8",
    "us_zip_code": "10001",
    "detail_daily_limit": "150",
    "xiyou_api_key": "",
}

SELLER_ID_RE = re.compile(r"\b(A[A-Z0-9]{7,20})\b")


def _parse_price_num(raw: Any) -> float | None:
    """从 '$19.99' 等价格文本中提取浮点数，供基准库区间筛选。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)", s)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def now_local_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_local_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def extract_seller_id(raw_text: str) -> str:
    """从原始输入（纯 Seller ID 或亚马逊店铺链接）中提取标准 Seller ID。"""
    text = (raw_text or "").strip()
    if not text:
        return ""
    if "amazon." in text.lower() or text.startswith("http"):
        parsed = urlparse(text)
        qs = parse_qs(parsed.query)
        for key in ("me", "seller", "emi"):
            if key in qs and qs[key]:
                return qs[key][0].strip().upper()
    upper = text.upper()
    match = SELLER_ID_RE.search(upper)
    if match:
        return match.group(1)
    cleaned = re.sub(r"[^A-Z0-9]", "", upper)
    return cleaned


class WatchDatabase:
    """管理店铺池、基准 ASIN 库、今日新品、单店日志、异常与系统设置。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or get_sqlite_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._init_default_settings()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.create_function("parse_usd", 1, _parse_price_num)
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS stores (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seller_id TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'normal',
                    status_note TEXT NOT NULL DEFAULT '',
                    baseline_ready INTEGER NOT NULL DEFAULT 0,
                    is_seed INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'seed_txt',
                    product_count INTEGER NOT NULL DEFAULT 0,
                    last_scanned_at TEXT NOT NULL DEFAULT '',
                    last_scanned_date TEXT NOT NULL DEFAULT '',
                    last_new_asin_at TEXT NOT NULL DEFAULT '',
                    last_manual_open_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS deleted_sellers (
                    seller_id TEXT PRIMARY KEY,
                    deleted_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_asins (
                    asin TEXT PRIMARY KEY,
                    first_seller_id TEXT NOT NULL,
                    is_baseline INTEGER NOT NULL DEFAULT 1,
                    first_seen_date TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS new_arrivals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    asin TEXT UNIQUE NOT NULL,
                    seller_id TEXT NOT NULL,
                    store_seq INTEGER NOT NULL DEFAULT 0,
                    discovered_date TEXT NOT NULL,
                    discovered_at TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL DEFAULT '',
                    price TEXT NOT NULL DEFAULT '',
                    product_url TEXT NOT NULL DEFAULT '',
                    detail_status TEXT NOT NULL DEFAULT 'pending',
                    bsr_major_rank TEXT NOT NULL DEFAULT '',
                    bsr_minor_rank TEXT NOT NULL DEFAULT '',
                    date_first_available TEXT NOT NULL DEFAULT '',
                    detail_fetched_at TEXT NOT NULL DEFAULT '',
                    analysis_status TEXT NOT NULL DEFAULT 'idle',
                    analysis_keywords_json TEXT NOT NULL DEFAULT '[]'
                );

                CREATE INDEX IF NOT EXISTS idx_new_arrivals_date
                    ON new_arrivals(discovered_date DESC, id DESC);

                CREATE INDEX IF NOT EXISTS idx_new_arrivals_detail_status
                    ON new_arrivals(detail_status);

                CREATE TABLE IF NOT EXISTS scan_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scanned_at TEXT NOT NULL,
                    seller_id TEXT NOT NULL,
                    store_seq INTEGER NOT NULL DEFAULT 0,
                    task_type TEXT NOT NULL DEFAULT 'auto',
                    result_type TEXT NOT NULL DEFAULT 'success_none',
                    new_count INTEGER NOT NULL DEFAULT 0,
                    total_found INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_scan_logs_time
                    ON scan_logs(id DESC);

                CREATE TABLE IF NOT EXISTS anomalies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seller_id TEXT NOT NULL,
                    store_seq INTEGER NOT NULL DEFAULT 0,
                    anomaly_type TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    resolved INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_anomalies_resolved
                    ON anomalies(resolved, id DESC);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fission_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    discovered_seller_id TEXT NOT NULL,
                    merchant_name TEXT NOT NULL DEFAULT '',
                    via_asin TEXT NOT NULL,
                    via_product_title TEXT NOT NULL DEFAULT '',
                    seed_seller_id TEXT NOT NULL,
                    added_to_monitor INTEGER NOT NULL DEFAULT 1,
                    new_store_seq INTEGER NOT NULL DEFAULT 0,
                    discovered_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_fission_results_id
                    ON fission_results(id DESC);
                """
            )
            # 无损增量迁移列（保留已有扫描数据）
            existing_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(stores)").fetchall()
            }
            if "fission_checked" not in existing_cols:
                conn.execute(
                    "ALTER TABLE stores ADD COLUMN fission_checked INTEGER NOT NULL DEFAULT 1"
                )
            if "first_scan_top_new" not in existing_cols:
                conn.execute(
                    "ALTER TABLE stores ADD COLUMN first_scan_top_new INTEGER NOT NULL DEFAULT 0"
                )
            seen_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(seen_asins)").fetchall()
            }
            for col_name in ("title", "image_url", "price"):
                if col_name not in seen_cols:
                    conn.execute(
                        f"ALTER TABLE seen_asins ADD COLUMN {col_name} TEXT NOT NULL DEFAULT ''"
                    )
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_seen_asins_seller_date
                    ON seen_asins(first_seller_id, first_seen_date DESC);
                CREATE INDEX IF NOT EXISTS idx_seen_asins_date
                    ON seen_asins(first_seen_date DESC, first_seen_at DESC);
                """
            )
            # 从 new_arrivals 无损回填历史增量新品在 seen_asins 中缺失的标题/主图/价格
            conn.execute(
                """
                UPDATE seen_asins
                SET
                    title = COALESCE(
                        (SELECT na.title FROM new_arrivals na WHERE na.asin = seen_asins.asin AND na.title != ''),
                        title
                    ),
                    image_url = COALESCE(
                        (SELECT na.image_url FROM new_arrivals na WHERE na.asin = seen_asins.asin AND na.image_url != ''),
                        image_url
                    ),
                    price = COALESCE(
                        (SELECT na.price FROM new_arrivals na WHERE na.asin = seen_asins.asin AND na.price != ''),
                        price
                    )
                WHERE title = '' OR image_url = '' OR price = ''
                """
            )

    def _init_default_settings(self) -> None:
        with self._connect() as conn:
            existing = {
                r["key"]: r["value"]
                for r in conn.execute("SELECT key, value FROM settings").fetchall()
            }
            # 首次升级到提速版防风控节奏时，同步将旧默认参数（30~60s / 180s）平滑迁移为优化配置（15~35s / 120s / 8~17s）
            if "detail_interval_min_sec" not in existing:
                pacing_updates = {
                    "interval_min_sec": ("30", "15"),
                    "interval_max_sec": ("60", "35"),
                    "rest_every_n_stores": ("10", "10"),
                    "rest_duration_sec": ("180", "120"),
                }
                for key, (old_val, new_val) in pacing_updates.items():
                    if existing.get(key) in (None, old_val):
                        conn.execute(
                            "INSERT INTO settings (key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (key, new_val),
                        )
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (k, v),
                )

    # -------------------- 设置管理 --------------------

    def get_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            merged = dict(DEFAULT_SETTINGS)
            for row in rows:
                merged[row["key"]] = row["value"]
            return merged

    def update_settings(self, updates: dict[str, Any]) -> dict[str, str]:
        with self._connect() as conn:
            for k, v in updates.items():
                if k in DEFAULT_SETTINGS and v is not None:
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (k, str(v).strip()),
                    )
        return self.get_settings()

    # -------------------- 卖家记号导入与店铺管理 --------------------

    def seed_from_txt(self, seed_file: Path | None = None) -> int:
        """从 data/seeds/seller_ids.txt 自动导入尚未入库且未被手动删除的卖家记号。"""
        path = seed_file or SEED_SELLER_FILE
        if not path.exists():
            return 0
        raw_lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        return self.import_sellers(raw_lines, source="seed_txt", skip_deleted=True)["added"]

    def import_sellers(
        self,
        raw_items: list[str],
        source: str = "manual",
        is_seed: bool = False,
        skip_deleted: bool = False,
        first_scan_top_new: int | None = None,
    ) -> dict[str, int]:
        now = now_local_str()
        added = 0
        skipped = 0
        top_new_count = (
            (5 if source == "manual" else 0)
            if first_scan_top_new is None
            else max(0, int(first_scan_top_new))
        )
        with self._connect() as conn:
            deleted_set = {
                r["seller_id"]
                for r in conn.execute("SELECT seller_id FROM deleted_sellers").fetchall()
            }
            existing_set = {
                r["seller_id"]
                for r in conn.execute("SELECT seller_id FROM stores").fetchall()
            }

            for raw in raw_items:
                sid = extract_seller_id(raw)
                if not sid:
                    continue
                if skip_deleted and sid in deleted_set:
                    skipped += 1
                    continue
                if not skip_deleted and sid in deleted_set:
                    conn.execute("DELETE FROM deleted_sellers WHERE seller_id = ?", (sid,))
                    deleted_set.discard(sid)

                if sid in existing_set:
                    if is_seed:
                        conn.execute(
                            "UPDATE stores SET is_seed = 1 WHERE seller_id = ?",
                            (sid,),
                        )
                    if source == "manual" and first_scan_top_new is not None:
                        conn.execute(
                            "UPDATE stores SET first_scan_top_new = ? WHERE seller_id = ? AND baseline_ready = 0",
                            (top_new_count, sid),
                        )
                    skipped += 1
                    continue

                # 校验基础长度格式（标准美国站 Seller ID 通常为 12~14 位以 A 开头）
                if len(sid) < 10 or not sid.startswith("A"):
                    status = "warning"
                    note = "卖家记号格式或长度疑似不完整，待扫描核验"
                else:
                    status = "normal"
                    note = ""

                cur = conn.execute(
                    """
                    INSERT INTO stores (
                        seller_id, name, enabled, status, status_note,
                        baseline_ready, is_seed, source, first_scan_top_new, created_at
                    ) VALUES (?, '', 1, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (sid, status, note, 1 if is_seed else 0, source, top_new_count, now),
                )
                seq = cur.lastrowid or 0
                default_name = f"US-Store-{seq:03d}"
                conn.execute("UPDATE stores SET name = ? WHERE id = ?", (default_name, seq))
                if status == "warning":
                    conn.execute(
                        """
                        INSERT INTO anomalies (seller_id, store_seq, anomaly_type, detail, occurred_at, resolved)
                        VALUES (?, ?, 'format_warning', ?, ?, 0)
                        """,
                        (sid, seq, note, now),
                    )
                existing_set.add(sid)
                added += 1

        return {"added": added, "skipped": skipped}

    def list_stores(self, only_seeds: bool = False) -> list[dict[str, Any]]:
        settings = self.get_settings()
        stale_days = int(settings.get("stale_days_threshold", "8") or 8)
        cutoff_dt = datetime.now() - timedelta(days=stale_days)

        sql = "SELECT * FROM stores"
        if only_seeds:
            sql += " WHERE is_seed = 1"
        sql += " ORDER BY id ASC"

        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()

        result: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            # 计算是否超过 8 天无新 ASIN（针对已建基准的店铺）
            is_stale = False
            ref_time = item["last_new_asin_at"] or (
                item["created_at"] if item["baseline_ready"] else ""
            )
            if item["baseline_ready"] and ref_time:
                try:
                    dt = datetime.strptime(ref_time[:19], "%Y-%m-%d %H:%M:%S")
                    is_stale = dt < cutoff_dt
                except ValueError:
                    is_stale = False
            item["is_stale_8d"] = is_stale
            item["store_url"] = f"https://www.amazon.com/s?me={item['seller_id']}&s=date-desc-rank"
            result.append(item)
        return result

    def get_store_by_id(self, store_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM stores WHERE id = ?", (store_id,)).fetchone()
            return dict(row) if row else None

    def get_stores_for_scan(
        self,
        start_id: int | None = None,
        end_id: int | None = None,
        skip_scanned_today: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["enabled = 1"]
        params: list[Any] = []
        if start_id is not None:
            clauses.append("id >= ?")
            params.append(start_id)
        if end_id is not None:
            clauses.append("id <= ?")
            params.append(end_id)
        if skip_scanned_today:
            clauses.append("last_scanned_date != ?")
            params.append(today_local_str())

        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM stores WHERE {where_sql} ORDER BY id ASC",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def toggle_store(self, store_id: int, enabled: bool) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE stores SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, store_id),
            )
            return cur.rowcount > 0

    def delete_store(self, store_id: int) -> bool:
        now = now_local_str()
        with self._connect() as conn:
            row = conn.execute("SELECT seller_id FROM stores WHERE id = ?", (store_id,)).fetchone()
            if not row:
                return False
            sid = row["seller_id"]
            conn.execute(
                "INSERT OR REPLACE INTO deleted_sellers (seller_id, deleted_at) VALUES (?, ?)",
                (sid, now),
            )
            conn.execute("DELETE FROM stores WHERE id = ?", (store_id,))
            return True

    def mark_manual_open(self, store_id: int) -> str:
        now = now_local_str()
        with self._connect() as conn:
            conn.execute(
                "UPDATE stores SET last_manual_open_at = ? WHERE id = ?",
                (now, store_id),
            )
        return now

    # -------------------- 第一层：扫描结果与新品差分写入 --------------------

    def record_store_scan_success(
        self,
        store_id: int,
        seller_id: str,
        products: list[dict[str, str]],
        task_type: str = "auto",
        detected_store_name: str = "",
    ) -> dict[str, Any]:
        """对比 seen_asins 处理基准入库或今日新品差集入库。"""
        now = now_local_str()
        today = today_local_str()

        with self._connect() as conn:
            store_row = conn.execute(
                "SELECT id, baseline_ready, name, first_scan_top_new FROM stores WHERE id = ?",
                (store_id,),
            ).fetchone()
            if not store_row:
                return {"result_type": "failed", "new_count": 0}

            baseline_ready = bool(store_row["baseline_ready"])
            pick_top_n = max(0, int(store_row["first_scan_top_new"] or 0))
            new_name = store_row["name"]
            if detected_store_name and (not new_name or new_name.startswith("US-Store-")):
                new_name = detected_store_name[:60]

            valid_products = [p for p in products if p.get("asin")]
            asins = [p["asin"] for p in valid_products]

            existing_asins: set[str] = set()
            if asins:
                placeholders = ",".join("?" for _ in asins)
                rows = conn.execute(
                    f"SELECT asin FROM seen_asins WHERE asin IN ({placeholders})",
                    asins,
                ).fetchall()
                existing_asins = {r["asin"] for r in rows}

            def _backfill_seen_meta(item: dict[str, str]) -> None:
                t_val = item.get("title", "")
                i_val = item.get("image_url", "")
                p_val = item.get("price", "")
                if not (t_val or i_val or p_val):
                    return
                conn.execute(
                    """
                    UPDATE seen_asins
                    SET title = CASE WHEN title = '' AND ? != '' THEN ? ELSE title END,
                        image_url = CASE WHEN image_url = '' AND ? != '' THEN ? ELSE image_url END,
                        price = CASE WHEN price = '' AND ? != '' THEN ? ELSE price END
                    WHERE asin = ? AND (title = '' OR image_url = '' OR price = '')
                    """,
                    (t_val, t_val, i_val, i_val, p_val, p_val, item["asin"]),
                )

            if not baseline_ready:
                # 首次扫描：若开启「首扫前 N 个 ASIN 计入今日新品」，则前 N 个（经全局 seen_asins 去重）
                # 直接写入 new_arrivals(pending) + seen_asins，其余商品仅写入 seen_asins 作为存量基准。
                first_scan_fresh: list[dict[str, str]] = []
                for idx_p, p in enumerate(valid_products):
                    asin = p["asin"]
                    if idx_p < pick_top_n and asin not in existing_asins:
                        first_scan_fresh.append(p)
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO seen_asins
                                (asin, first_seller_id, is_baseline, first_seen_date, first_seen_at, title, image_url, price)
                            VALUES (?, ?, 0, ?, ?, ?, ?, ?)
                            """,
                            (
                                asin,
                                seller_id,
                                today,
                                now,
                                p.get("title", ""),
                                p.get("image_url", ""),
                                p.get("price", ""),
                            ),
                        )
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO new_arrivals (
                                asin, seller_id, store_seq, discovered_date, discovered_at,
                                title, image_url, price, product_url, detail_status
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                            """,
                            (
                                asin,
                                seller_id,
                                store_id,
                                today,
                                now,
                                p.get("title", ""),
                                p.get("image_url", ""),
                                p.get("price", ""),
                                f"https://www.amazon.com/dp/{asin}",
                            ),
                        )
                    else:
                        if asin in existing_asins:
                            _backfill_seen_meta(p)
                        else:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO seen_asins
                                    (asin, first_seller_id, is_baseline, first_seen_date, first_seen_at, title, image_url, price)
                                VALUES (?, ?, 1, ?, ?, ?, ?, ?)
                                """,
                                (
                                    asin,
                                    seller_id,
                                    today,
                                    now,
                                    p.get("title", ""),
                                    p.get("image_url", ""),
                                    p.get("price", ""),
                                ),
                            )

                if first_scan_fresh:
                    conn.execute(
                        """
                        UPDATE stores
                        SET name = ?, status = 'normal', status_note = '',
                            baseline_ready = 1, product_count = ?,
                            last_scanned_at = ?, last_scanned_date = ?, last_new_asin_at = ?
                        WHERE id = ?
                        """,
                        (new_name, len(valid_products), now, today, now, store_id),
                    )
                    baseline_only_cnt = len(valid_products) - len(first_scan_fresh)
                    res_type = "success_new"
                    msg = (
                        f"首扫建库完成：最新前 {pick_top_n} 款中 {len(first_scan_fresh)} 款计入今日新品"
                        f"（已入详情补全队列），其余 {baseline_only_cnt} 款归入存量基准库"
                    )
                else:
                    conn.execute(
                        """
                        UPDATE stores
                        SET name = ?, status = 'normal', status_note = '',
                            baseline_ready = 1, product_count = ?,
                            last_scanned_at = ?, last_scanned_date = ?
                        WHERE id = ?
                        """,
                        (new_name, len(valid_products), now, today, store_id),
                    )
                    res_type = "baseline"
                    if pick_top_n > 0:
                        msg = f"首次建库完成：前 {pick_top_n} 款均已在全局基准库内，共收录 {len(valid_products)} 个存量基准 ASIN"
                    else:
                        msg = f"首次建库完成，收录 {len(valid_products)} 个存量基准 ASIN（不计入今日新品）"

                conn.execute(
                    """
                    INSERT INTO scan_logs
                        (scanned_at, seller_id, store_seq, task_type, result_type, new_count, total_found, message)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (now, seller_id, store_id, task_type, res_type, len(first_scan_fresh), len(valid_products), msg),
                )
                return {
                    "result_type": res_type,
                    "new_count": len(first_scan_fresh),
                    "total_found": len(valid_products),
                    "new_asins": [p["asin"] for p in first_scan_fresh],
                }

            # 已建立基准：顺带为历史无标题的基准记录补全元数据，并与全局 seen_asins 做差集筛出真正新品
            for p in valid_products:
                if p["asin"] in existing_asins:
                    _backfill_seen_meta(p)

            fresh_items = [p for p in valid_products if p["asin"] not in existing_asins]
            for p in fresh_items:
                asin = p["asin"]
                conn.execute(
                    """
                    INSERT OR IGNORE INTO seen_asins
                        (asin, first_seller_id, is_baseline, first_seen_date, first_seen_at, title, image_url, price)
                    VALUES (?, ?, 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        asin,
                        seller_id,
                        today,
                        now,
                        p.get("title", ""),
                        p.get("image_url", ""),
                        p.get("price", ""),
                    ),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO new_arrivals (
                        asin, seller_id, store_seq, discovered_date, discovered_at,
                        title, image_url, price, product_url, detail_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                    """,
                    (
                        asin,
                        seller_id,
                        store_id,
                        today,
                        now,
                        p.get("title", ""),
                        p.get("image_url", ""),
                        p.get("price", ""),
                        f"https://www.amazon.com/dp/{asin}",
                    ),
                )

            if fresh_items:
                conn.execute(
                    """
                    UPDATE stores
                    SET name = ?, status = 'normal', status_note = '',
                        product_count = ?, last_scanned_at = ?, last_scanned_date = ?,
                        last_new_asin_at = ?
                    WHERE id = ?
                    """,
                    (new_name, len(valid_products), now, today, now, store_id),
                )
                result_type = "success_new"
                msg = f"发现 {len(fresh_items)} 款新增 ASIN，已加入详情补全队列"
            else:
                conn.execute(
                    """
                    UPDATE stores
                    SET name = ?, status = 'normal', status_note = '',
                        product_count = ?, last_scanned_at = ?, last_scanned_date = ?
                    WHERE id = ?
                    """,
                    (new_name, len(valid_products), now, today, store_id),
                )
                result_type = "success_none"
                msg = f"前 {len(valid_products)} 个 ASIN 均在基准库内，无新增"

            conn.execute(
                """
                INSERT INTO scan_logs
                    (scanned_at, seller_id, store_seq, task_type, result_type, new_count, total_found, message)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    seller_id,
                    store_id,
                    task_type,
                    result_type,
                    len(fresh_items),
                    len(valid_products),
                    msg,
                ),
            )
            return {
                "result_type": result_type,
                "new_count": len(fresh_items),
                "total_found": len(valid_products),
                "new_asins": [p["asin"] for p in fresh_items],
            }

    def record_store_scan_failure(
        self,
        store_id: int,
        seller_id: str,
        anomaly_type: str,
        error_detail: str,
        task_type: str = "auto",
        disable_store: bool = False,
    ) -> None:
        now = now_local_str()
        status_val = "invalid" if disable_store else "warning"
        with self._connect() as conn:
            if disable_store:
                conn.execute(
                    """
                    UPDATE stores
                    SET status = ?, status_note = ?, enabled = 0, last_scanned_at = ?
                    WHERE id = ?
                    """,
                    (status_val, error_detail[:200], now, store_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE stores
                    SET status = ?, status_note = ?, last_scanned_at = ?
                    WHERE id = ?
                    """,
                    (status_val, error_detail[:200], now, store_id),
                )

            conn.execute(
                """
                INSERT INTO scan_logs
                    (scanned_at, seller_id, store_seq, task_type, result_type, new_count, total_found, message)
                VALUES (?, ?, ?, ?, 'failed', 0, 0, ?)
                """,
                (now, seller_id, store_id, task_type, error_detail[:250]),
            )
            conn.execute(
                """
                INSERT INTO anomalies (seller_id, store_seq, anomaly_type, detail, occurred_at, resolved)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (seller_id, store_id, anomaly_type, error_detail[:250], now),
            )

    # -------------------- 第二层：新品详情排名与上架时间补全 --------------------

    def get_pending_detail_arrivals(self, limit: int = 150) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM new_arrivals
                WHERE detail_status = 'pending'
                ORDER BY id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_arrival_detail(
        self,
        asin: str,
        bsr_major_rank: str = "",
        bsr_minor_rank: str = "",
        date_first_available: str = "",
        price: str = "",
        image_url: str = "",
        title: str = "",
        success: bool = True,
    ) -> None:
        now = now_local_str()
        status = "done" if success else "failed"
        with self._connect() as conn:
            row = conn.execute(
                "SELECT title, price, image_url FROM new_arrivals WHERE asin = ?",
                (asin,),
            ).fetchone()
            if not row:
                return
            cur_title = row["title"] or ""
            final_title = title if (title and (not cur_title or cur_title == asin)) else (cur_title or title)
            final_price = price or row["price"]
            final_img = image_url or row["image_url"]
            conn.execute(
                """
                UPDATE new_arrivals
                SET detail_status = ?,
                    bsr_major_rank = ?,
                    bsr_minor_rank = ?,
                    date_first_available = ?,
                    title = ?,
                    price = ?,
                    image_url = ?,
                    detail_fetched_at = ?
                WHERE asin = ?
                """,
                (
                    status,
                    bsr_major_rank,
                    bsr_minor_rank,
                    date_first_available,
                    final_title,
                    final_price,
                    final_img,
                    now,
                    asin,
                ),
            )
            if final_title or final_price or final_img:
                conn.execute(
                    """
                    UPDATE seen_asins
                    SET title = CASE WHEN title = '' AND ? != '' THEN ? ELSE title END,
                        price = CASE WHEN price = '' AND ? != '' THEN ? ELSE price END,
                        image_url = CASE WHEN image_url = '' AND ? != '' THEN ? ELSE image_url END
                    WHERE asin = ?
                    """,
                    (final_title, final_title, final_price, final_price, final_img, final_img, asin),
                )

    # -------------------- 看板统计与查询 --------------------

    def get_dashboard_overview(self) -> dict[str, Any]:
        today = today_local_str()
        seven_days_ago = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")

        with self._connect() as conn:
            today_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt, COUNT(DISTINCT seller_id) AS store_cnt
                FROM new_arrivals
                WHERE discovered_date = ?
                """,
                (today,),
            ).fetchone()

            store_stats = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_stores,
                    SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled_stores,
                    SUM(CASE WHEN enabled = 1 AND last_scanned_date = ? THEN 1 ELSE 0 END) AS scanned_today_stores,
                    SUM(CASE WHEN status != 'normal' THEN 1 ELSE 0 END) AS abnormal_stores,
                    SUM(CASE WHEN baseline_ready = 1 THEN 1 ELSE 0 END) AS baseline_stores,
                    SUM(CASE WHEN is_seed = 1 THEN 1 ELSE 0 END) AS seed_stores
                FROM stores
                """,
                (today,),
            ).fetchone()

            seven_day_total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM new_arrivals WHERE discovered_date >= ?",
                (seven_days_ago,),
            ).fetchone()["cnt"]

            pending_details = conn.execute(
                "SELECT COUNT(*) AS cnt FROM new_arrivals WHERE detail_status = 'pending'"
            ).fetchone()["cnt"]

            last_scan = conn.execute(
                "SELECT scanned_at FROM scan_logs ORDER BY id DESC LIMIT 1"
            ).fetchone()

            unresolved_anomalies = conn.execute(
                "SELECT COUNT(*) AS cnt FROM anomalies WHERE resolved = 0"
            ).fetchone()["cnt"]

            seen_asins_total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM seen_asins"
            ).fetchone()["cnt"]

            # 组装 4 格日期条统计：今天 / 昨天 / 前天 / 更早
            d_today = datetime.now()
            d_yest = d_today - timedelta(days=1)
            d_before = d_today - timedelta(days=2)
            d_earlier = d_today - timedelta(days=3)

            s_today = d_today.strftime("%Y-%m-%d")
            s_yest = d_yest.strftime("%Y-%m-%d")
            s_before = d_before.strftime("%Y-%m-%d")
            s_earlier_cutoff = d_earlier.strftime("%Y-%m-%d")

            cnt_today = conn.execute(
                "SELECT COUNT(*) AS cnt FROM new_arrivals WHERE discovered_date = ?",
                (s_today,),
            ).fetchone()["cnt"]
            cnt_yest = conn.execute(
                "SELECT COUNT(*) AS cnt FROM new_arrivals WHERE discovered_date = ?",
                (s_yest,),
            ).fetchone()["cnt"]
            cnt_before = conn.execute(
                "SELECT COUNT(*) AS cnt FROM new_arrivals WHERE discovered_date = ?",
                (s_before,),
            ).fetchone()["cnt"]
            cnt_earlier = conn.execute(
                "SELECT COUNT(*) AS cnt FROM new_arrivals WHERE discovered_date <= ?",
                (s_earlier_cutoff,),
            ).fetchone()["cnt"]

        date_strip: list[dict[str, Any]] = [
            {"date": s_today, "short_date": d_today.strftime("%m/%d"), "label": "今天", "count": cnt_today or 0},
            {"date": s_yest, "short_date": d_yest.strftime("%m/%d"), "label": "昨天", "count": cnt_yest or 0},
            {"date": s_before, "short_date": d_before.strftime("%m/%d"), "label": "前天", "count": cnt_before or 0},
            {"date": "earlier", "short_date": f"{d_earlier.strftime('%m/%d')} 及以前", "label": "更早", "count": cnt_earlier or 0},
        ]

        return {
            "today_date": today,
            "today_new_count": today_row["cnt"] or 0,
            "today_source_stores": today_row["store_cnt"] or 0,
            "total_stores": store_stats["total_stores"] or 0,
            "enabled_stores": store_stats["enabled_stores"] or 0,
            "scanned_today_stores": store_stats["scanned_today_stores"] or 0,
            "baseline_stores": store_stats["baseline_stores"] or 0,
            "seed_stores": store_stats["seed_stores"] or 0,
            "abnormal_stores": store_stats["abnormal_stores"] or 0,
            "unresolved_anomalies": unresolved_anomalies or 0,
            "seen_asins_count": seen_asins_total or 0,
            "seven_day_new_count": seven_day_total or 0,
            "pending_detail_count": pending_details or 0,
            "last_scan_at": last_scan["scanned_at"] if last_scan else "",
            "date_strip": date_strip,
        }

    def query_new_arrivals(
        self,
        target_date: str | None = None,
        seller_id: str = "",
        keyword: str = "",
        page: int = 1,
        page_size: int = 30,
    ) -> dict[str, Any]:
        date_val = target_date or today_local_str()
        if date_val == "earlier":
            cutoff_3d = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
            clauses = ["discovered_date <= ?"]
            params: list[Any] = [cutoff_3d]
            order_sql = "discovered_date DESC, id DESC"
        else:
            clauses = ["discovered_date = ?"]
            params = [date_val]
            order_sql = "id DESC"

        if seller_id:
            clauses.append("seller_id = ?")
            params.append(seller_id)
        if keyword:
            kw_like = f"%{keyword.strip()}%"
            clauses.append("(title LIKE ? OR asin LIKE ? OR seller_id LIKE ?)")
            params.extend([kw_like, kw_like, kw_like])

        where_sql = " AND ".join(clauses)
        offset = max(0, (page - 1) * page_size)

        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM new_arrivals WHERE {where_sql}",
                params,
            ).fetchone()["cnt"]

            rows = conn.execute(
                f"""
                SELECT * FROM new_arrivals
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()

        items = []
        for r in rows:
            d = dict(r)
            try:
                d["analysis_keywords"] = json.loads(d.get("analysis_keywords_json") or "[]")
            except json.JSONDecodeError:
                d["analysis_keywords"] = []
            items.append(d)

        return {
            "date": date_val,
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": items,
        }

    def list_scan_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM scan_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_anomalies(self, include_resolved: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM anomalies"
        if not include_resolved:
            sql += " WHERE resolved = 0"
        sql += " ORDER BY id DESC LIMIT 100"
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
            return [dict(r) for r in rows]

    def resolve_anomaly(self, anomaly_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT seller_id, store_seq FROM anomalies WHERE id = ?",
                (anomaly_id,),
            ).fetchone()
            if not row:
                return False
            conn.execute("UPDATE anomalies SET resolved = 1 WHERE id = ?", (anomaly_id,))
            conn.execute(
                "UPDATE stores SET status = 'normal', status_note = '' WHERE id = ? AND status != 'normal'",
                (row["store_seq"],),
            )
            return True

    def restore_store_normal(self, store_id: int) -> bool:
        """手动将异常标记的店铺恢复为正常并重新启用。"""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE stores SET status = 'normal', status_note = '', enabled = 1 WHERE id = ?",
                (store_id,),
            )
            conn.execute("UPDATE anomalies SET resolved = 1 WHERE store_seq = ?", (store_id,))
            return cur.rowcount > 0

    # -------------------- 手动裂变（种子店铺池与 3×3×5 裂变入库） --------------------

    def set_store_seed(self, store_id: int, is_seed: bool) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE stores SET is_seed = ?, fission_checked = ? WHERE id = ?",
                (1 if is_seed else 0, 1 if is_seed else 0, store_id),
            )
            return cur.rowcount > 0

    def set_fission_checked(self, store_id: int, checked: bool) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE stores SET fission_checked = ? WHERE id = ?",
                (1 if checked else 0, store_id),
            )
            return cur.rowcount > 0

    def get_participating_seed_stores(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM stores
                WHERE is_seed = 1 AND fission_checked = 1
                ORDER BY id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def record_fission_discovery(
        self,
        discovered_seller_id: str,
        merchant_name: str,
        via_asin: str,
        via_product_title: str,
        seed_seller_id: str,
    ) -> dict[str, Any]:
        """将裂变发现的第三方卖家去重写入监控店铺池（排除亚马逊自营、已有店铺与已删黑名单）。"""
        sid = extract_seller_id(discovered_seller_id)
        # ATVPDKIKX0DER 为 Amazon.com 官方自营记号，不作为第三方同行入库
        if not sid or len(sid) < 10 or not sid.startswith("A") or sid == "ATVPDKIKX0DER":
            return {"added": False, "reason": "invalid_or_amazon_retail"}

        now = now_local_str()
        with self._connect() as conn:
            in_deleted = conn.execute(
                "SELECT 1 FROM deleted_sellers WHERE seller_id = ?", (sid,)
            ).fetchone()
            if in_deleted:
                return {"added": False, "reason": "deleted_blacklist"}

            in_stores = conn.execute(
                "SELECT id FROM stores WHERE seller_id = ?", (sid,)
            ).fetchone()
            if in_stores:
                return {"added": False, "reason": "already_exists", "store_id": in_stores["id"]}

            cur = conn.execute(
                """
                INSERT INTO stores (
                    seller_id, name, enabled, status, status_note,
                    baseline_ready, is_seed, fission_checked, source, created_at
                ) VALUES (?, '', 1, 'normal', '', 0, 0, 0, ?, ?)
                """,
                (sid, f"fission:{seed_seller_id}", now),
            )
            new_seq = cur.lastrowid or 0
            display_name = merchant_name.strip()[:50] if merchant_name.strip() else f"Fission-{new_seq:03d}"
            conn.execute("UPDATE stores SET name = ? WHERE id = ?", (display_name, new_seq))

            conn.execute(
                """
                INSERT INTO fission_results (
                    discovered_seller_id, merchant_name, via_asin,
                    via_product_title, seed_seller_id, added_to_monitor,
                    new_store_seq, discovered_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    sid,
                    display_name,
                    via_asin,
                    via_product_title[:200],
                    seed_seller_id,
                    new_seq,
                    now,
                ),
            )
            return {"added": True, "seller_id": sid, "new_store_seq": new_seq}

    def list_fission_results(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM fission_results ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # -------------------- 基准库 (seen_asins) 分页查询与清理管理 --------------------

    def query_seen_asins(
        self,
        keyword: str = "",
        seller_id: str = "",
        price_min: float | None = None,
        price_max: float | None = None,
        date_filter: str = "all",
        page: int = 1,
        page_size: int = 30,
    ) -> dict[str, Any]:
        clauses: list[str] = ["1=1"]
        params: list[Any] = []

        if seller_id and seller_id.strip():
            clauses.append("sa.first_seller_id = ?")
            params.append(seller_id.strip().upper())

        if keyword and keyword.strip():
            kw_like = f"%{keyword.strip()}%"
            clauses.append(
                "(sa.asin LIKE ? OR sa.title LIKE ? OR sa.first_seller_id LIKE ?)"
            )
            params.extend([kw_like, kw_like, kw_like])

        if price_min is not None:
            clauses.append("parse_usd(sa.price) >= ?")
            params.append(float(price_min))

        if price_max is not None:
            clauses.append("parse_usd(sa.price) <= ?")
            params.append(float(price_max))

        df = (date_filter or "all").strip()
        if df == "today":
            clauses.append("sa.first_seen_date = ?")
            params.append(today_local_str())
        elif df == "recent3":
            cutoff = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
            clauses.append("sa.first_seen_date >= ?")
            params.append(cutoff)
        elif df and df != "all":
            clauses.append("sa.first_seen_date = ?")
            params.append(df)

        where_sql = " AND ".join(clauses)
        offset = max(0, (page - 1) * page_size)

        with self._connect() as conn:
            total_all = conn.execute(
                "SELECT COUNT(*) AS cnt FROM seen_asins"
            ).fetchone()["cnt"]

            store_rows = conn.execute(
                """
                SELECT
                    sa.first_seller_id AS seller_id,
                    COALESCE(st.id, 0) AS store_seq,
                    COALESCE(st.name, '') AS store_name,
                    COUNT(*) AS cnt
                FROM seen_asins sa
                LEFT JOIN stores st ON st.seller_id = sa.first_seller_id
                GROUP BY sa.first_seller_id
                ORDER BY
                    CASE WHEN st.id IS NULL THEN 1 ELSE 0 END ASC,
                    st.id ASC,
                    sa.first_seller_id ASC
                """
            ).fetchall()

            date_rows = conn.execute(
                """
                SELECT first_seen_date AS date, COUNT(*) AS cnt
                FROM seen_asins
                GROUP BY first_seen_date
                ORDER BY first_seen_date DESC
                LIMIT 30
                """
            ).fetchall()

            total_matched = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM seen_asins sa WHERE {where_sql}",
                params,
            ).fetchone()["cnt"]

            rows = conn.execute(
                f"""
                SELECT
                    sa.asin,
                    sa.first_seller_id,
                    sa.is_baseline,
                    sa.first_seen_date,
                    sa.first_seen_at,
                    sa.title,
                    sa.image_url,
                    sa.price,
                    COALESCE(st.id, 0) AS store_seq,
                    COALESCE(st.name, '') AS store_name
                FROM seen_asins sa
                LEFT JOIN stores st ON st.seller_id = sa.first_seller_id
                WHERE {where_sql}
                ORDER BY sa.first_seen_at DESC, sa.rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()

        store_options = []
        for sr in store_rows:
            seq = sr["store_seq"] or 0
            sid = sr["seller_id"]
            label = f"#{seq:03d} · {sid}" if seq > 0 else sid
            store_options.append(
                {
                    "seller_id": sid,
                    "store_seq": seq,
                    "store_name": sr["store_name"],
                    "label": label,
                    "count": sr["cnt"],
                }
            )

        items = []
        for r in rows:
            d = dict(r)
            seq = d.get("store_seq") or 0
            sid = d["first_seller_id"]
            d["store_label"] = f"#{seq:03d} · {sid}" if seq > 0 else sid
            d["price_num"] = _parse_price_num(d.get("price"))
            items.append(d)

        return {
            "total_all": total_all or 0,
            "total_stores": len(store_options),
            "total": total_matched or 0,
            "page": page,
            "page_size": page_size,
            "today_date": today_local_str(),
            "store_options": store_options,
            "date_options": [{"date": dr["date"], "count": dr["cnt"]} for dr in date_rows],
            "items": items,
        }

    def delete_seen_asin(self, asin: str) -> int:
        target = (asin or "").strip().upper()
        if not target:
            return 0
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM seen_asins WHERE asin = ?", (target,))
            return cur.rowcount

    def batch_delete_seen_asins(
        self,
        asins: list[str] | None = None,
        seller_id: str = "",
    ) -> int:
        cleaned = list(
            dict.fromkeys(
                a.strip().upper() for a in (asins or []) if a and a.strip()
            )
        )
        deleted_total = 0
        with self._connect() as conn:
            if cleaned:
                chunk_size = 450
                for i in range(0, len(cleaned), chunk_size):
                    chunk = cleaned[i : i + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = conn.execute(
                        f"DELETE FROM seen_asins WHERE asin IN ({placeholders})",
                        chunk,
                    )
                    deleted_total += cur.rowcount
            elif seller_id and seller_id.strip():
                cur = conn.execute(
                    "DELETE FROM seen_asins WHERE first_seller_id = ?",
                    (seller_id.strip().upper(),),
                )
                deleted_total += cur.rowcount
        return deleted_total
