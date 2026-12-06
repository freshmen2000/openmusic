"""Бэкап базы SQLite: согласованная копия (backup API), gzip, ротация, проверка.

Файлы: data/backups/cache-ГГГГ-ММ-ДД.db.gz + latest.db.gz (копия последнего).
Хранится KEEP_DAILY последних дней и KEEP_WEEKLY понедельников (недельные).
"""
import gzip
import logging
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_NAME = re.compile(r"^cache-(\d{4}-\d{2}-\d{2})\.db\.gz$")


def make_backup(db_path: str, dest_dir: str, day: date | None = None) -> Path:
    """Копия базы через sqlite3 backup API (корректно при WAL и одновременной записи) + gzip."""
    day = day or datetime.now(timezone.utc).date()
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / f"cache-{day.isoformat()}.db.gz"

    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        raw = Path(tmp) / "snapshot.db"
        src = sqlite3.connect(db_path)
        try:
            out = sqlite3.connect(raw)
            try:
                src.backup(out)
            finally:
                out.close()
        finally:
            src.close()
        packed = Path(tmp) / "snapshot.db.gz"
        with open(raw, "rb") as f_in, gzip.open(packed, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
        os.replace(packed, target)                      # атомарно: нет полузаписанных файлов
    shutil.copyfile(target, dest / "latest.db.gz")
    return target


def verify_backup(path: str) -> dict:
    """Распаковывает копию и проверяет её: integrity_check + счётчики. Ошибка — исключение."""
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "check.db"
        with gzip.open(path, "rb") as f_in, open(raw, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        conn = sqlite3.connect(raw)
        try:
            status = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if status != "ok":
                raise ValueError(f"integrity_check: {status}")

            def count(sql: str) -> int:
                try:
                    return conn.execute(sql).fetchone()[0]
                except sqlite3.Error:
                    return 0

            return {
                "playlists": count("SELECT COUNT(*) FROM playlists"),
                "tracks": count("SELECT COUNT(*) FROM playlist_tracks"),
                "cached": count("SELECT COUNT(*) FROM cache"),
                "users": count("SELECT COUNT(DISTINCT user_id) FROM activity"),
                "size": os.path.getsize(path),
            }
        finally:
            conn.close()


def select_to_delete(names: list[str], keep_daily: int = 7, keep_weekly: int = 4) -> list[str]:
    """Какие файлы бэкапов удалить: оставляем keep_daily последних и keep_weekly понедельников."""
    dated = []
    for name in names:
        m = _NAME.match(name)
        if m:
            try:
                dated.append((date.fromisoformat(m.group(1)), name))
            except ValueError:
                continue
    dated.sort(reverse=True)
    keep = {name for _, name in dated[:keep_daily]}
    mondays = [name for d, name in dated if d.weekday() == 0]
    keep.update(mondays[:keep_weekly])
    return [name for _, name in dated if name not in keep]


def rotate(dest_dir: str, keep_daily: int = 7, keep_weekly: int = 4) -> list[str]:
    dest = Path(dest_dir)
    removed = select_to_delete([p.name for p in dest.glob("cache-*.db.gz")], keep_daily, keep_weekly)
    for name in removed:
        (dest / name).unlink(missing_ok=True)
    return removed


def human_size(size: int) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{size:.0f} {unit}" if unit == "Б" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size} Б"
