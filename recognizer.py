"""Поиск песни по словам (Genius) и распознавание по записи (ShazamIO)."""
import asyncio
import logging
import os
import tempfile
from pathlib import Path

import aiohttp

logger = logging.getLogger(__name__)

GENIUS_API = "https://api.genius.com"

# Shazam ищет по фрагменту около 12 секунд, длинную запись обрезаем
RECOGNIZE_MAX_SECONDS = 30
# Не больше двух распознаваний одновременно: ffmpeg + Shazam на слабом VPS
_recognize_sem = asyncio.Semaphore(2)


# --- Genius: поиск по словам ---

def genius_token() -> str:
    # Читаем при вызове, а не при импорте: .env загружается в bot.py позже
    return os.getenv("GENIUS_TOKEN", "").strip()


async def search_by_lyrics(text: str, limit: int = 5) -> list[dict]:
    """Ищет песни по фрагменту текста. Возвращает [{'artist', 'title'}].

    Пустой список — если токена нет, ничего не найдено или Genius недоступен.
    """
    token = genius_token()
    if not token:
        return []
    headers = {"Authorization": f"Bearer {token}"}
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(f"{GENIUS_API}/search", params={"q": text}) as resp:
                if resp.status != 200:
                    logger.warning("Genius search HTTP %s", resp.status)
                    return []
                data = await resp.json(content_type=None)
    except Exception:
        logger.exception("Genius request failed")
        return []

    songs, seen = [], set()
    for hit in (data.get("response") or {}).get("hits") or []:
        if hit.get("type") != "song":
            continue
        result = hit.get("result") or {}
        title = (result.get("title") or "").strip()
        artist = ((result.get("primary_artist") or {}).get("name") or "").strip()
        if not title or not artist:
            continue
        key = (artist.lower(), title.lower())
        if key in seen:
            continue
        seen.add(key)
        songs.append({"artist": artist, "title": title, "url": result.get("url") or ""})
        if len(songs) >= limit:
            break
    return songs


async def find_lyrics_url(artist: str, title: str) -> str | None:
    """Ссылка на страницу с текстом песни на Genius (сам текст не парсим)."""
    if not title:
        return None
    songs = await search_by_lyrics(f"{artist} {title}".strip(), limit=10)
    artist_l, title_l = artist.lower(), title.lower()

    def score(s: dict) -> int:
        sa, st = s["artist"].lower(), s["title"].lower()
        return (
            2 * bool(artist_l and (artist_l in sa or sa in artist_l))
            + 2 * (st == title_l)
            + int(title_l in st or st in title_l)
        )

    best = max(songs, key=score, default=None)
    if not best or not best.get("url") or score(best) < 2:
        return None
    return best["url"]


# --- Shazam: распознавание по записи ---

async def _to_wav(src: Path, dst: Path) -> bool:
    """ffmpeg: любой звук/видео из Telegram → wav mono 16 кГц, первые N секунд."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
        "-i", str(src), "-t", str(RECOGNIZE_MAX_SECONDS),
        "-vn", "-ac", "1", "-ar", "16000", str(dst),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        logger.warning("ffmpeg failed: %s", err.decode(errors="ignore")[:300])
        return False
    return dst.exists() and dst.stat().st_size > 0


async def _shazam_recognize(path: Path) -> dict:
    from shazamio import Shazam  # импорт здесь: модуль тяжёлый

    shazam = Shazam()
    if hasattr(shazam, "__aenter__"):  # новые версии shazamio — контекстный менеджер
        async with shazam as s:
            return await s.recognize(str(path))
    return await shazam.recognize(str(path))


async def recognize_file(src: Path) -> dict | None:
    """Распознаёт песню в файле. Возвращает {'artist', 'title'} или None."""
    async with _recognize_sem:
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            if not await _to_wav(src, wav):
                return None
            try:
                out = await _shazam_recognize(wav)
            except Exception:
                logger.exception("Shazam recognition failed")
                raise

    track = (out or {}).get("track") or {}
    title = (track.get("title") or "").strip()
    artist = (track.get("subtitle") or "").strip()
    if not title:
        return None
    return {"artist": artist, "title": title}
