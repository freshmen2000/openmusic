"""Импорт плейлистов: разбор текста, строк со скриншота и ссылок.

Источники:
- текст «исполнитель — песня» (по строке на трек) — любой сервис;
- скриншоты списка треков (OCR, см. ocr.py) — Spotify, VK Музыка, Apple Music и др.;
- ссылки на плейлисты YouTube / YouTube Music (yt-dlp) и публичные плейлисты и альбомы
  Яндекс Музыки (неофициальный API, без авторизации).
Spotify и VK по ссылке не поддерживаются: их API закрыты для сторонних ботов.
"""
import logging
import re

logger = logging.getLogger(__name__)

MAX_IMPORT_TRACKS = 300

# Слова интерфейса музыкальных приложений, которые OCR видит на скриншоте
UI_WORDS = {
    "shuffle", "play", "pause", "download", "downloaded", "follow", "following", "share",
    "add", "added", "liked", "songs", "song", "tracks", "playlist", "album", "single", "ep",
    "explicit", "lyrics", "home", "search", "library", "premium", "save", "saved", "more",
    "перемешать", "слушать", "скачать", "скачано", "плейлист", "альбом", "сингл", "треки",
    "трека", "треков", "трек", "добавить", "добавлено", "поделиться", "подписаться", "мне",
    "нравится", "любимое", "моя", "волна", "главная", "поиск", "коллекция", "музыка", "ещё",
    "еще", "всё", "все", "мин", "ч", "часа", "часов", "минут", "минуты", "назад", "вчера",
    "сегодня", "прослушиваний", "слушателей", "текст", "сортировка", "изменить",
    "мои", "мой", "мои треки", "liked", "your", "my", "вы", "вам",
    "недавно", "прослушанные", "прослушанное", "recently", "recent", "played", "history", "история",
    "любимые", "избранное", "медиатека", "медиатеки", "создать", "create", "главное", "your library",
    "подкасты", "аудиокниги", "podcasts", "audiobooks", "радио", "radio", "профиль", "profile",
}

SEPARATORS = (" — ", " – ", " - ", " −", " | ", " • ", " · ", "—", "–")

# Длительность; OCR часто читает «:» как «-» или «.»
_DURATION = re.compile(r"\b\d{1,2}[:\-.·]\d{2}(?::\d{2})?\b")
_NUMBERING = re.compile(r"^\s*(?:#?\d{1,3}[.)\]:]?|[-*•·▶►]+)\s+")
_NOISE_CHARS = re.compile(r"[♥❤️♡🅴⋮…⋯›‹»«“”\"_=~<>]+")
_LETTERS = re.compile(r"[A-Za-zА-Яа-яЁё]")
_WORD3 = re.compile(r"[A-Za-zА-Яа-яЁё]{3,}")
# Процент заряда рядом со временем или значками сети — строка состояния, а не трек
_STATUS_BAR = re.compile(r"\d{1,3}\s?%.*\d{1,2}:\d{2}|\d{1,2}:\d{2}.*\d{1,3}\s?%|\b(?:volte|lte|4g|5g)\b", re.I)


def clean_line(text: str) -> str | None:
    """Убирает нумерацию, длительности и мусор. None — если строка не похожа на трек."""
    if not text:
        return None
    if _STATUS_BAR.search(text):
        return None   # строка состояния телефона: «t2 VoLTE 57 % 16:45»
    line = _DURATION.sub(" ", text)
    line = _NOISE_CHARS.sub(" ", line)
    line = _NUMBERING.sub("", line)
    # одиночная «E» (explicit) и обрывки иконок по краям
    line = re.sub(r"(^|\s)[EЕ](\s|$)", " ", line)
    line = re.sub(r"\s+", " ", line).strip(" .,;:-|•·")
    # обрезанное приложением название: «DIEAGAIN (The Only Way T» — незакрытую скобку убираем
    trimmed = re.sub(r"\s*[(\[][^)\]]*$", "", line).strip()
    if trimmed and _WORD3.search(trimmed):
        line = trimmed
    # одиночные строчные буквы по краям — обрывки обложек и значков («a Queen»)
    line = re.sub(r"^(?:[a-zа-яё]\s+)+|(?:\s+[a-zа-яё])+$", "", line).strip()
    # Мусор со строки состояния и панели навигации телефона («® --- Да (5) е», «Oo Q BW &»):
    # нужно хотя бы одно слово от 3 букв и буквы — минимум половина символов
    if not _WORD3.search(line):
        return None
    visible = line.replace(" ", "")
    if len(_LETTERS.findall(line)) < 0.5 * len(visible):
        return None
    return line


def _segments_into_ui_words(compact: str) -> bool:
    """«любимыетреки» → любимые + треки: OCR склеил заголовок без пробела."""
    if not compact:
        return False
    ok = [True] + [False] * len(compact)
    for i in range(1, len(compact) + 1):
        ok[i] = any(ok[j] and compact[j:i] in UI_WORDS for j in range(max(0, i - 15), i))
    return ok[-1]


def is_ui_line(line: str) -> bool:
    """Строка интерфейса приложения: заголовок экрана, кнопки, панель навигации.

    Смотрим только слова от 3 букв: обрывки иконок («qJ O O (n) Q +») не мешают
    распознать «Главная Поиск Моя медиатека Создать».
    """
    words = [w for w in re.findall(r"[\wЁё']+", line.lower()) if len(w) >= 3 and not w.isdigit()]
    if not words:
        return True
    if all(w in UI_WORDS for w in words):
        return True
    compact = "".join(re.findall(r"[a-zа-яё]+", line.lower()))
    return _segments_into_ui_words(compact)


def split_artist_title(line: str) -> tuple[str, str]:
    """«Исполнитель — Песня» → (исполнитель, песня). Без разделителя — ("", строка)."""
    for sep in SEPARATORS:
        if sep in line:
            left, right = line.split(sep, 1)
            left, right = left.strip(), right.strip()
            if left and right:
                return left, right
    return "", line.strip()


def make_item(artist: str, title: str) -> dict:
    return {"artist": artist, "title": title, "query": f"{artist} {title}".strip()}


def parse_text_list(text: str) -> list[dict]:
    """Список треков, вставленный текстом (по строке на трек)."""
    items, seen = [], set()
    for raw in (text or "").splitlines():
        line = clean_line(raw)
        if not line or is_ui_line(line):
            continue
        artist, title = split_artist_title(line)
        item = make_item(artist, title)
        key = item["query"].lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
        if len(items) >= MAX_IMPORT_TRACKS:
            break
    return items


def rows_to_items(rows: list[list[str]]) -> list[dict]:
    """Строки скриншота, сгруппированные по трекам (см. ocr.group_rows), → треки.

    В приложениях трек — это 1–2 строки: название и под ним исполнитель.
    Что из них что, неизвестно, поэтому для поиска берём обе строки вместе.
    """
    items, seen = [], set()
    for row in rows:
        parts = [p for p in (clean_line(t) for t in row) if p]
        meaningful = [p for p in parts if not is_ui_line(p)]
        if not meaningful:
            continue          # заголовок экрана, кнопки, панель навигации
        if len(meaningful) >= 2:
            parts = meaningful
        # одна «настоящая» строка + строка-«интерфейс» — это может быть трек «Home» от «Daughter»:
        # тогда оставляем обе
        if len(parts) == 1:
            artist, title = split_artist_title(parts[0])
        else:
            title, artist = parts[0], " ".join(parts[1:3])
        item = make_item(artist, title)
        key = item["query"].lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
    return items


# --- Ссылки ---

_YT_PLAYLIST = re.compile(r"https?://(?:www\.|m\.|music\.)?youtube\.com/\S*[?&]list=([\w-]+)")
_YANDEX = re.compile(r"https?://music\.yandex\.\w+/\S+")
_YANDEX_USER_PLAYLIST = re.compile(r"/users/([^/\s?#]+)/playlists/(\d+)")
_YANDEX_ALBUM = re.compile(r"/album/(\d+)(?:[/?#]|$)")
_SPOTIFY = re.compile(r"https?://(?:open\.)?spotify\.com/\S+|spotify:\S+")
_VK = re.compile(r"https?://(?:m\.)?vk\.(?:com|ru)/(?:music|audio|audios)\S*")
_URL = re.compile(r"https?://\S+")


def detect_link(text: str) -> tuple[str, str] | None:
    """(тип, url) для ссылки в тексте: youtube, yandex, spotify, vk, other. None — ссылки нет."""
    text = text or ""
    for kind, pattern in (("youtube", _YT_PLAYLIST), ("yandex", _YANDEX), ("spotify", _SPOTIFY), ("vk", _VK)):
        m = pattern.search(text)
        if m:
            return kind, m.group(0)
    m = _URL.search(text)
    return ("other", m.group(0)) if m else None


def fetch_youtube_playlist_sync(url: str) -> tuple[str, list[dict]]:
    """Плейлист YouTube / YouTube Music через yt-dlp (без скачивания)."""
    import yt_dlp

    from tracks import extract_title_performer

    opts = {
        "quiet": True, "no_warnings": True, "extract_flat": True,
        "socket_timeout": 15, "playlistend": MAX_IMPORT_TRACKS,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    items = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        title, performer = extract_title_performer(e)
        artist = "" if performer == "Unknown" else performer
        item = make_item(artist, title)
        item["video_id"] = e["id"]
        item["duration"] = int(e.get("duration") or 0)
        items.append(item)
    return info.get("title") or "Плейлист YouTube", items


def fetch_yandex_sync(url: str) -> tuple[str, list[dict]]:
    """Публичный плейлист (music.yandex.ru/users/<логин>/playlists/<номер>) или альбом.

    Работает без токена. ValueError — если ссылка другого вида или плейлист закрыт.
    """
    from yandex_music import Client

    client = Client().init()
    m = _YANDEX_USER_PLAYLIST.search(url)
    if m:
        playlist = client.users_playlists(int(m.group(2)), user_id=m.group(1))
        if isinstance(playlist, list):
            playlist = playlist[0] if playlist else None
        if not playlist:
            raise ValueError("playlist not found")
        shorts = playlist.tracks or playlist.fetch_tracks()
        tracks = [s.track or s.fetch_track() for s in shorts[:MAX_IMPORT_TRACKS]]
        name = playlist.title or "Плейлист Яндекс Музыки"
    else:
        m = _YANDEX_ALBUM.search(url)
        if not m:
            raise ValueError("unsupported yandex link")
        album = client.albums_with_tracks(int(m.group(1)))
        if not album:
            raise ValueError("album not found")
        tracks = [t for volume in (album.volumes or []) for t in volume][:MAX_IMPORT_TRACKS]
        name = album.title or "Альбом Яндекс Музыки"

    items = []
    for t in tracks:
        if not t or not t.title:
            continue
        artist = ", ".join(a.name for a in (t.artists or []) if a and a.name)
        title = t.title + (f" ({t.version})" if getattr(t, "version", None) else "")
        items.append(make_item(artist, title))
    return name, items
