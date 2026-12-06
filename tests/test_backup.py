import gzip
import sqlite3
from datetime import date

import pytest

from backup import human_size, make_backup, rotate, select_to_delete, verify_backup


@pytest.fixture
def db_file(tmp_path):
    path = tmp_path / "cache.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript("""
        CREATE TABLE playlists (id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT);
        CREATE TABLE playlist_tracks (id INTEGER PRIMARY KEY, playlist_id INTEGER, video_id TEXT);
        CREATE TABLE cache (video_id TEXT PRIMARY KEY, file_id TEXT);
        CREATE TABLE activity (id INTEGER PRIMARY KEY, user_id INTEGER);
        INSERT INTO playlists VALUES (1, 10, 'a'), (2, 11, 'b');
        INSERT INTO playlist_tracks VALUES (1, 1, 'v1'), (2, 1, 'v2'), (3, 2, 'v3');
        INSERT INTO cache VALUES ('v1', 'f1');
        INSERT INTO activity (user_id) VALUES (10), (10), (11);
    """)
    conn.commit()
    yield path   # соединение открыто: бэкап должен работать и при активной WAL-базе
    conn.close()


def test_backup_roundtrip(db_file, tmp_path):
    dest = tmp_path / "backups"
    path = make_backup(str(db_file), str(dest), day=date(2026, 12, 7))
    assert path.name == "cache-2026-12-07.db.gz"
    assert (dest / "latest.db.gz").read_bytes() == path.read_bytes()
    stats = verify_backup(str(path))
    assert stats["playlists"] == 2 and stats["tracks"] == 3
    assert stats["cached"] == 1 and stats["users"] == 2 and stats["size"] > 0
    assert not list(dest.glob("tmp*"))   # временные файлы убраны


def test_verify_rejects_garbage(tmp_path):
    bad = tmp_path / "bad.db.gz"
    with gzip.open(bad, "wb") as f:
        f.write(b"not a database" * 100)
    with pytest.raises(Exception):
        verify_backup(str(bad))


def test_select_to_delete_keeps_daily_and_mondays():
    from datetime import timedelta

    end = date(2026, 12, 7)                       # понедельник
    days = [end - timedelta(days=i) for i in range(30)]
    names = [f"cache-{d.isoformat()}.db.gz" for d in days] + ["latest.db.gz", "junk.txt"]
    removed = set(select_to_delete(names, keep_daily=7, keep_weekly=4))
    kept = {n for n in names if n.startswith("cache-")} - removed
    # 7 последних дней (среди них понедельник 7.12) + ещё 3 понедельника: 30.11, 23.11, 16.11
    assert len(kept) == 10
    for d in ("2026-12-07", "2026-12-01", "2026-11-30", "2026-11-23", "2026-11-16"):
        assert f"cache-{d}.db.gz" in kept
    assert "cache-2026-11-09.db.gz" in removed     # пятый понедельник — уже не храним
    assert "latest.db.gz" not in removed and "junk.txt" not in removed


def test_rotate_deletes_files(tmp_path):
    for d in range(1, 11):
        (tmp_path / f"cache-2026-12-{d:02d}.db.gz").write_bytes(b"x")
    removed = rotate(str(tmp_path), keep_daily=3, keep_weekly=0)
    assert len(removed) == 7
    assert sorted(p.name for p in tmp_path.glob("cache-*")) == [
        "cache-2026-12-08.db.gz", "cache-2026-12-09.db.gz", "cache-2026-12-10.db.gz",
    ]


def test_human_size():
    assert human_size(512) == "512 Б"
    assert human_size(2048) == "2.0 КБ"
    assert human_size(5 * 1024 * 1024) == "5.0 МБ"
