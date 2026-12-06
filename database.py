import os
import secrets
from contextlib import asynccontextmanager
from typing import List, Optional

import aiosqlite

DB_PATH = os.getenv("DB_PATH", "data/cache.db")


@asynccontextmanager
async def connect():
    """Соединение с включёнными внешними ключами (без них не работает ON DELETE CASCADE)."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        yield db


async def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    async with connect() as db:
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS cache (
                video_id TEXT PRIMARY KEY,
                file_id TEXT NOT NULL,
                title TEXT,
                performer TEXT,
                duration INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS playlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, name)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                playlist_id INTEGER NOT NULL,
                video_id TEXT NOT NULL,
                title TEXT,
                performer TEXT,
                duration INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                video_id TEXT NOT NULL,
                title TEXT,
                performer TEXT,
                listened_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Пользователи: откуда пришли (first-touch, метка из t.me/бот?start=<метка>)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                source TEXT NOT NULL DEFAULT 'direct',
                first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute(
            "INSERT OR IGNORE INTO users (user_id, source, first_seen) "
            "SELECT user_id, 'unknown', MIN(ts) FROM activity GROUP BY user_id"
        )
        # Ссылки «поделиться плейлистом»: t.me/бот?start=pl_<code>
        await db.execute("""
            CREATE TABLE IF NOT EXISTS playlist_shares (
                code TEXT PRIMARY KEY,
                playlist_id INTEGER NOT NULL UNIQUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
            )
        """)

        # Миграция старых баз: убрать «осиротевшие» треки и дубли,
        # затем запретить дубли уникальным индексом.
        await db.execute(
            "DELETE FROM playlist_tracks "
            "WHERE playlist_id NOT IN (SELECT id FROM playlists)"
        )
        await db.execute(
            "DELETE FROM playlist_tracks WHERE id NOT IN ("
            "  SELECT MIN(id) FROM playlist_tracks GROUP BY playlist_id, video_id)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_playlist_track "
            "ON playlist_tracks(playlist_id, video_id)"
        )
        await db.execute("CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity(ts)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_activity_user ON activity(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_history_user ON history(user_id)")
        await db.commit()


# --- Кэш file_id ---

async def get_cached(video_id: str) -> Optional[dict]:
    async with connect() as db:
        async with db.execute(
            "SELECT * FROM cache WHERE video_id = ?", (video_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def save_cache(
    video_id: str, file_id: str, title: str, performer: str, duration: int
):
    async with connect() as db:
        await db.execute(
            """INSERT OR REPLACE INTO cache
               (video_id, file_id, title, performer, duration)
               VALUES (?, ?, ?, ?, ?)""",
            (video_id, file_id, title, performer, duration),
        )
        await db.commit()


# --- Плейлисты (все операции проверяют владельца) ---

async def create_playlist(user_id: int, name: str) -> bool:
    async with connect() as db:
        try:
            await db.execute(
                "INSERT INTO playlists (user_id, name) VALUES (?, ?)",
                (user_id, name),
            )
            await db.commit()
            return True
        except aiosqlite.IntegrityError:
            return False


async def get_user_playlists(user_id: int) -> List[dict]:
    async with connect() as db:
        async with db.execute(
            "SELECT id, name FROM playlists WHERE user_id = ? ORDER BY created_at",
            (user_id,),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


async def get_playlist(playlist_id: int, user_id: int) -> Optional[dict]:
    """Плейлист, только если он принадлежит пользователю."""
    async with connect() as db:
        async with db.execute(
            "SELECT id, name FROM playlists WHERE id = ? AND user_id = ?",
            (playlist_id, user_id),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def add_track_to_playlist(
    playlist_id: int,
    user_id: int,
    video_id: str,
    title: str,
    performer: str,
    duration: int,
) -> str:
    """Возвращает 'added', 'exists' или 'forbidden'."""
    if not await get_playlist(playlist_id, user_id):
        return "forbidden"
    async with connect() as db:
        cursor = await db.execute(
            """INSERT OR IGNORE INTO playlist_tracks
               (playlist_id, video_id, title, performer, duration)
               VALUES (?, ?, ?, ?, ?)""",
            (playlist_id, video_id, title, performer, duration),
        )
        await db.commit()
        return "added" if cursor.rowcount > 0 else "exists"


async def get_playlist_tracks(playlist_id: int, user_id: int) -> List[dict]:
    async with connect() as db:
        async with db.execute(
            """SELECT t.video_id, t.title, t.performer, t.duration
               FROM playlist_tracks t
               JOIN playlists p ON p.id = t.playlist_id
               WHERE t.playlist_id = ? AND p.user_id = ?
               ORDER BY t.added_at, t.id""",
            (playlist_id, user_id),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


async def get_all_user_tracks(user_id: int) -> List[dict]:
    """Все уникальные треки из всех плейлистов пользователя."""
    async with connect() as db:
        async with db.execute(
            """SELECT DISTINCT t.video_id, t.title, t.performer, t.duration
               FROM playlist_tracks t
               JOIN playlists p ON p.id = t.playlist_id
               WHERE p.user_id = ?""",
            (user_id,),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


async def create_playlist_unique(user_id: int, name: str) -> tuple[int, str]:
    """Создаёт плейлист; если имя занято — добавляет « (2)», « (3)»… Возвращает (id, имя)."""
    base = name.strip()[:50] or "Импорт"
    async with connect() as db:
        for n in range(1, 100):
            candidate = base if n == 1 else f"{base[:45]} ({n})"
            try:
                cursor = await db.execute(
                    "INSERT INTO playlists (user_id, name) VALUES (?, ?)", (user_id, candidate)
                )
                await db.commit()
                return cursor.lastrowid, candidate
            except aiosqlite.IntegrityError:
                continue
    raise ValueError("too many playlists with the same name")


async def add_tracks_bulk(playlist_id: int, user_id: int, tracks: List[dict]) -> int:
    """Добавляет треки ({video_id, title, performer, duration}) пачкой. Возвращает число добавленных."""
    if not await get_playlist(playlist_id, user_id):
        return 0
    async with connect() as db:
        added = 0
        for t in tracks:
            cursor = await db.execute(
                """INSERT OR IGNORE INTO playlist_tracks
                   (playlist_id, video_id, title, performer, duration)
                   VALUES (?, ?, ?, ?, ?)""",
                (playlist_id, t["video_id"], t.get("title"), t.get("performer"), t.get("duration") or 0),
            )
            added += cursor.rowcount > 0
        await db.commit()
        return added


async def rename_playlist(playlist_id: int, user_id: int, name: str) -> str:
    """'ok', 'exists' (имя занято) или 'forbidden' (чужой / нет такого)."""
    async with connect() as db:
        try:
            cursor = await db.execute(
                "UPDATE playlists SET name = ? WHERE id = ? AND user_id = ?",
                (name, playlist_id, user_id),
            )
            await db.commit()
        except aiosqlite.IntegrityError:
            return "exists"
        return "ok" if cursor.rowcount > 0 else "forbidden"


async def get_or_create_playlist(user_id: int, name: str) -> int:
    """id плейлиста с таким именем; создаёт, если его нет (для «❤️ Любимое»)."""
    async with connect() as db:
        await db.execute(
            "INSERT OR IGNORE INTO playlists (user_id, name) VALUES (?, ?)",
            (user_id, name),
        )
        await db.commit()
        async with db.execute(
            "SELECT id FROM playlists WHERE user_id = ? AND name = ?", (user_id, name)
        ) as cursor:
            return (await cursor.fetchone())[0]


async def is_track_in_playlist(playlist_id: int, video_id: str) -> bool:
    async with connect() as db:
        async with db.execute(
            "SELECT 1 FROM playlist_tracks WHERE playlist_id = ? AND video_id = ?",
            (playlist_id, video_id),
        ) as cursor:
            return await cursor.fetchone() is not None


async def delete_playlist(playlist_id: int, user_id: int) -> bool:
    async with connect() as db:
        cursor = await db.execute(
            "DELETE FROM playlists WHERE id = ? AND user_id = ?",
            (playlist_id, user_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def remove_track_from_playlist(
    playlist_id: int, user_id: int, video_id: str
) -> bool:
    async with connect() as db:
        cursor = await db.execute(
            """DELETE FROM playlist_tracks
               WHERE playlist_id = ? AND video_id = ?
                 AND playlist_id IN (SELECT id FROM playlists WHERE user_id = ?)""",
            (playlist_id, video_id, user_id),
        )
        await db.commit()
        return cursor.rowcount > 0


# --- История и статистика ---

async def add_to_history(user_id: int, video_id: str, title: str, performer: str):
    async with connect() as db:
        await db.execute(
            """INSERT INTO history (user_id, video_id, title, performer)
               VALUES (?, ?, ?, ?)""",
            (user_id, video_id, title, performer),
        )
        await db.commit()


async def get_recent_history(user_id: int, limit: int = 20) -> List[dict]:
    """Последние уникальные треки пользователя, свежие сверху."""
    async with connect() as db:
        async with db.execute(
            """SELECT video_id, title, performer, MAX(id) AS last_id
               FROM history WHERE user_id = ?
               GROUP BY video_id
               ORDER BY last_id DESC
               LIMIT ?""",
            (user_id, limit),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


async def get_top_artists(user_id: int, limit: int = 5) -> list:
    async with connect() as db:
        async with db.execute(
            """SELECT performer, COUNT(*) AS cnt
               FROM history
               WHERE user_id = ? AND performer IS NOT NULL
                 AND performer != 'Unknown' AND performer != ''
               GROUP BY performer
               ORDER BY cnt DESC
               LIMIT ?""",
            (user_id, limit),
        ) as cursor:
            return [row[0] for row in await cursor.fetchall()]


async def log_activity(user_id: int):
    async with connect() as db:
        await db.execute(
            "INSERT INTO activity (user_id, ts) VALUES (?, datetime('now'))",
            (user_id,),
        )
        await db.execute("INSERT OR IGNORE INTO users (user_id, source) VALUES (?, 'direct')", (user_id,))
        await db.commit()


async def register_user(user_id: int, source: str) -> bool:
    """Запоминает, откуда пришёл пользователь (только первый раз). True — новый пользователь."""
    async with connect() as db:
        cursor = await db.execute(
            "INSERT OR IGNORE INTO users (user_id, source) VALUES (?, ?)", (user_id, source[:64])
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_source_stats(limit: int = 15) -> list[dict]:
    """По источникам: сколько пришло, активны за 7 дней, вернулись хотя бы раз на другой день."""
    async with connect() as db:
        async with db.execute(
            """SELECT u.source,
                      COUNT(*) AS users,
                      SUM(EXISTS (SELECT 1 FROM activity a WHERE a.user_id = u.user_id
                                  AND a.ts >= datetime('now', '-7 days'))) AS active7,
                      SUM(EXISTS (SELECT 1 FROM activity a WHERE a.user_id = u.user_id
                                  AND date(a.ts) > date(u.first_seen))) AS returned
               FROM users u
               GROUP BY u.source
               ORDER BY users DESC
               LIMIT ?""",
            (limit,),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


# --- «Поделиться плейлистом» ---

async def get_or_create_share_code(playlist_id: int, user_id: int) -> str | None:
    """Код ссылки на плейлист (один на плейлист). None — плейлист чужой или его нет."""
    if not await get_playlist(playlist_id, user_id):
        return None
    async with connect() as db:
        async with db.execute(
            "SELECT code FROM playlist_shares WHERE playlist_id = ?", (playlist_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return row[0]
        for _ in range(5):
            code = secrets.token_urlsafe(6)   # 8 символов: A-Z a-z 0-9 - _
            try:
                await db.execute(
                    "INSERT INTO playlist_shares (code, playlist_id) VALUES (?, ?)", (code, playlist_id)
                )
                await db.commit()
                return code
            except aiosqlite.IntegrityError:
                continue
    return None


async def get_shared_playlist(code: str) -> dict | None:
    """Плейлист по коду ссылки: {id, name, owner_id, tracks}."""
    async with connect() as db:
        async with db.execute(
            """SELECT p.id, p.name, p.user_id FROM playlist_shares s
               JOIN playlists p ON p.id = s.playlist_id WHERE s.code = ?""",
            (code,),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return None
        async with db.execute(
            """SELECT video_id, title, performer, duration FROM playlist_tracks
               WHERE playlist_id = ? ORDER BY added_at, id""",
            (row["id"],),
        ) as cursor:
            tracks = [dict(r) for r in await cursor.fetchall()]
        return {"id": row["id"], "name": row["name"], "owner_id": row["user_id"], "tracks": tracks}


async def delete_user_data(user_id: int) -> dict:
    """/deletemydata: плейлисты (с треками и ссылками), история, активность, запись пользователя."""
    async with connect() as db:
        counts = {}
        for table, sql in (
            ("playlists", "DELETE FROM playlists WHERE user_id = ?"),
            ("history", "DELETE FROM history WHERE user_id = ?"),
            ("activity", "DELETE FROM activity WHERE user_id = ?"),
            ("users", "DELETE FROM users WHERE user_id = ?"),
        ):
            cursor = await db.execute(sql, (user_id,))
            counts[table] = cursor.rowcount
        await db.commit()
        return counts


async def get_stats() -> dict:
    async with connect() as db:
        async with db.execute(
            "SELECT COUNT(DISTINCT user_id) FROM activity WHERE date(ts) = date('now')"
        ) as c:
            today = (await c.fetchone())[0]
        async with db.execute(
            """SELECT COUNT(DISTINCT user_id) FROM activity
               WHERE ts >= datetime('now', '-30 days')"""
        ) as c:
            month = (await c.fetchone())[0]
        async with db.execute("SELECT COUNT(DISTINCT user_id) FROM activity") as c:
            total = (await c.fetchone())[0]
        return {"today": today, "month": month, "total": total}
