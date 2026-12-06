"""Открытый API Deezer (без ключа): похожие исполнители и похожие треки."""
import logging
import random

import aiohttp

logger = logging.getLogger(__name__)

DEEZER_API = "https://api.deezer.com"
_TIMEOUT = aiohttp.ClientTimeout(total=10)


async def _deezer_get(session: aiohttp.ClientSession, path: str, **params) -> list:
    """GET к Deezer. Возвращает поле data или []."""
    async with session.get(f"{DEEZER_API}{path}", params=params) as resp:
        if resp.status != 200:
            return []
        payload = await resp.json(content_type=None)
    # Ошибки Deezer приходят с кодом 200 и полем "error"
    if not isinstance(payload, dict) or "error" in payload:
        return []
    return payload.get("data") or []


async def _find_artist_id(session, artist: str, title: str = "") -> int | None:
    """id исполнителя: сначала через поиск трека (точнее), потом через поиск исполнителя."""
    if title:
        tracks = await _deezer_get(session, "/search/track", q=f"{artist} {title}", limit=1)
        if tracks and (tracks[0].get("artist") or {}).get("id"):
            return tracks[0]["artist"]["id"]
    found = await _deezer_get(session, "/search/artist", q=artist, limit=1)
    if found and found[0].get("id"):
        return found[0]["id"]
    return None


async def get_similar_artists(artist: str, limit: int = 5) -> list[str]:
    """Похожие исполнители: поиск исполнителя → /artist/{id}/related."""
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            artist_id = await _find_artist_id(session, artist)
            if not artist_id:
                return []
            related = await _deezer_get(session, f"/artist/{artist_id}/related", limit=limit)
            return [a["name"] for a in related if isinstance(a, dict) and a.get("name")]
    except Exception:
        logger.exception("Deezer similar artists failed for %r", artist)
        return []


def pick_varied(tracks: list[dict], exclude_title: str, limit: int, per_artist: int = 2) -> list[dict]:
    """Перемешивает и берёт треки так, чтобы не было больше per_artist от одного исполнителя."""
    exclude = exclude_title.lower().strip()
    pool = list(tracks)
    random.shuffle(pool)
    result, per, seen = [], {}, set()
    for t in pool:
        title = (t.get("title") or "").strip()
        artist = ((t.get("artist") or {}).get("name") or "").strip()
        if not title or not artist:
            continue
        key = (artist.lower(), title.lower())
        if title.lower() == exclude or key in seen:
            continue
        if per.get(artist.lower(), 0) >= per_artist:
            continue
        seen.add(key)
        per[artist.lower()] = per.get(artist.lower(), 0) + 1
        result.append({"artist": artist, "title": title})
        if len(result) >= limit:
            break
    return result


async def get_similar_tracks(artist: str, title: str = "", limit: int = 5) -> list[dict]:
    """Похожие треки: «радио» исполнителя в Deezer, запасной путь — топ-треки похожих исполнителей.

    Возвращает [{'artist', 'title'}].
    """
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            artist_id = await _find_artist_id(session, artist, title)
            if not artist_id:
                return []
            radio = await _deezer_get(session, f"/artist/{artist_id}/radio", limit=40)
            tracks = pick_varied(radio, title, limit)
            if len(tracks) >= limit:
                return tracks

            # Запасной путь: по одному топ-треку от похожих исполнителей
            related = await _deezer_get(session, f"/artist/{artist_id}/related", limit=limit * 2)
            extra = []
            for a in related:
                if not a.get("id"):
                    continue
                top = await _deezer_get(session, f"/artist/{a['id']}/top", limit=1)
                extra.extend(top)
                if len(tracks) + len(extra) >= limit * 2:
                    break
            return (tracks + pick_varied(extra, title, limit))[:limit]
    except Exception:
        logger.exception("Deezer similar tracks failed for %r %r", artist, title)
        return []
