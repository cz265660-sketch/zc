"""项目路径与基础环境变量加载配置。"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
DB_DIR = DATA_DIR / "db"
RAW_DIR = DATA_DIR / "raw"
IMAGES_DIR = DATA_DIR / "images"
EXPORTS_DIR = DATA_DIR / "exports"

load_dotenv(PROJECT_ROOT / ".env")


def get_sqlite_db_path() -> Path:
    """获取本地 SQLite 数据库文件路径（用于记录已处理 SKU 等状态）。"""
    rel_or_abs = os.getenv("SQLITE_DB_PATH", "data/db/fbm_production.sqlite3")
    path = Path(rel_or_abs)
    return path if path.is_absolute() else PROJECT_ROOT / path
