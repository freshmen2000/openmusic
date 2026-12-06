"""Поиск релизных треков в YouTube Music (ytmusicapi, без авторизации).

Результаты с фильтром «songs» — это официальные релизы (автоканалы «Исполнитель - Topic»):
та же запись, что в Spotify и Яндекс Музыке, без звуков из клипов.
Скачиваются они обычным yt-dlp по videoId.
"""
import logging

logger = logging.getLogger(__name__)


def parse_songs(raw: list, limit: int) -> list[dict]:
    """Ответ ytmusicapi → [{id, title, artist, album, duration, thumb, source}]."""
    songs, seen = [], set()
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        vid = item.get("videoId")
        title = (item.get("title") or "").strip()
        if not vid or not title or vid in seen:
            continue
        if item.get("resultType") not in (None, "song"):
            continue
        artists = ", ".join(
            a["name"] for a in (item.get("artists") or []) if isinstance(a, dict) and a.get("name")
        )
        album = (item.get("album") or {}).get("name") if isinstance(item.get("album"), dict) else None
        thumbs = item.get("thumbnails") or []
        seen.add(vid)
        songs.append({
            "id": vid,
            "title": title,
            "artist": artists.strip(),
            "album": album or "",
            "duration": int(item.get("duration_seconds") or 0),
            "thumb": thumbs[-1]["url"] if thumbs and isinstance(thumbs[-1], dict) else "",
            "source": "ytm",
        })
        if len(songs) >= limit:
            break
    return songs


def search_songs_sync(query: str, limit: int = 20) -> list[dict]:
    """Синхронный поиск (вызывать через asyncio.to_thread). Ошибки — пустой список."""
    try:
        from ytmusicapi import YTMusic

        raw = YTMusic().search(query, filter="songs", limit=limit)
        return parse_songs(raw, limit)
    except Exception:
        logger.warning("YouTube Music search failed for %r", query, exc_info=True)
        return []
