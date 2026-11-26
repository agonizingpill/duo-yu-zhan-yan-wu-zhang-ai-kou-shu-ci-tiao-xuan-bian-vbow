from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from src.config import settings

BACKEND_ROOT = Path(__file__).resolve().parent.parent


def connect():
    return psycopg.connect(settings.database_url, row_factory=dict_row, connect_timeout=4)


def migration_dirs():
    # 优先用相对后端包的绝对路径，避免测试从仓库根目录启动时找不到 migrations；
    # 同时保留当前工作目录下的 migrations（容器内 /app 两种定位一致）。
    dirs = [BACKEND_ROOT / "migrations", Path.cwd() / "migrations"]
    unique = []
    for path in dirs:
        resolved = path.resolve()
        if resolved not in unique:
            unique.append(resolved)
    return unique


def migrate():
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(107800)")
        seen = set()
        for directory in migration_dirs():
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.sql")):
                resolved = path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                db.execute(path.read_text(encoding="utf-8"))
