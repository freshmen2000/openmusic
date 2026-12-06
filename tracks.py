"""Чистая логика по трекам: метаданные, подписи, выбор лучшей версии. Без зависимостей."""


def fmt_duration(seconds) -> str:
    mins, secs = divmod(int(seconds or 0), 60)
    return f"{mins}:{secs:02d}"


def extract_title_performer(info: dict) -> tuple[str, str]:
    raw_title = info.get("track") or info.get("title") or info.get("fulltitle") or "Unknown"
    performer = (
        info.get("artist")
        or info.get("creator")
        or info.get("uploader")
        or info.get("channel")
        or "Unknown"
    )
    # Автоканалы YouTube Music называются «Artist - Topic»
    if performer.endswith(" - Topic"):
        performer = performer[: -len(" - Topic")]

    title = raw_title
    if not info.get("track"):
        for sep in (" - ", " – ", " — ", " | "):
            if sep in raw_title:
                left, right = raw_title.split(sep, 1)
                if len(left.strip()) > 1:
                    performer, title = left.strip(), right.strip()
                    break

    for junk in (
        "(Official Video)", "(Official Music Video)", "(Official Audio)",
        "(Lyric Video)", "(Lyrics)", "[Official Video]", "[Official Audio]",
        "(Official Lyric Video)", "[Lyrics]",
    ):
        title = title.replace(junk, "")
        performer = performer.replace(junk, "")

    title = (title.strip() or "Unknown")[:64]
    performer = (performer.strip() or "Unknown")[:64]
    return title, performer


def caption_for(title: str, performer: str) -> str:
    return f"{performer} — {title}" if performer != "Unknown" else title


# Слова, которые обычно означают «не та версия» (если их нет в названии самой песни)
_BAD_WORDS = (
    "live", "cover", "karaoke", "remix", "nightcore", "sped up", "slowed",
    "instrumental", "reaction", "8d", "1 hour", "tutorial", "lesson",
    "кавер", "минус", "караоке", "живое", "концерт", "разбор",
)


def pick_best(results: list, artist: str, title: str, max_duration: int = 1800) -> dict | None:
    """Выбирает из выдачи YouTube самую вероятную студийную версию песни."""
    artist_l, title_l = artist.lower(), title.lower()
    best, best_score = None, float("-inf")
    for pos, item in enumerate(results):
        duration = item.get("duration") or 0
        if duration and (duration > max_duration or duration < 45):
            continue
        name = (item.get("title") or "").lower()
        channel = (item.get("channel") or item.get("uploader") or "").lower()

        score = -0.3 * pos  # выдача YouTube уже отсортирована по релевантности
        if channel.endswith(" - topic"):
            score += 3  # автоканал YouTube Music: чистая студийная запись
        if "official audio" in name or "audio" in name:
            score += 1.5
        if title_l and title_l in name:
            score += 2
        if artist_l and (artist_l in name or artist_l in channel):
            score += 1
        for word in _BAD_WORDS:
            if word in name and word not in title_l:
                score -= 3
        if score > best_score:
            best, best_score = item, score
    return best


def _tokens(text: str) -> set[str]:
    """Слова без регистра и знаков препинания (для сравнения названий)."""
    cleaned = "".join(ch.lower() if ch.isalnum() else " " for ch in text or "")
    return {w for w in cleaned.split() if len(w) > 1}


def text_overlap(needle: str, haystack: str) -> float:
    """Доля слов needle, найденных в haystack (0..1)."""
    words = _tokens(needle)
    if not words:
        return 0.0
    return len(words & _tokens(haystack)) / len(words)


def pick_best_song(songs: list, artist: str, title: str, max_duration: int = 1800) -> dict | None:
    """Выбирает релиз из выдачи YouTube Music, совпадающий с песней по названию.

    Если название не совпало хотя бы на 60% слов — None (тогда ищем на обычном YouTube).
    """
    best, best_score = None, 0.0
    for pos, song in enumerate(songs):
        duration = song.get("duration") or 0
        if duration and (duration > max_duration or duration < 45):
            continue
        title_match = text_overlap(title, song.get("title", ""))
        if title_match < 0.6:
            continue
        artist_match = text_overlap(artist, song.get("artist", "")) if artist else 0.5
        score = 2 * title_match + 1.5 * artist_match - 0.1 * pos
        if score > best_score:
            best, best_score = song, score
    return best


def playback_plan(video_ids: list[str], cached: set[str], album_size: int = 10) -> list[tuple[str, list[str]]]:
    """План отправки плейлиста строго по порядку.

    Подряд идущие треки из кэша — альбомом (до album_size, отправляются мгновенно),
    трек без кэша — отдельным шагом «download» на своём месте. Плеер Telegram играет
    аудио из чата по очереди, поэтому порядок сообщений = порядок воспроизведения.
    """
    plan: list[tuple[str, list[str]]] = []
    album: list[str] = []
    for vid in video_ids:
        if vid in cached:
            album.append(vid)
            if len(album) == album_size:
                plan.append(("album", album))
                album = []
        else:
            if album:
                plan.append(("album", album))
                album = []
            plan.append(("download", [vid]))
    if album:
        plan.append(("album", album))
    return plan
