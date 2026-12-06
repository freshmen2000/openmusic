# Архитектура OpenMusic Bot

## Общая схема

```
Пользователь (Telegram)
        │
        ▼
  Telegram Bot API  ◄──►  bot.py (aiogram Dispatcher)
        │
        ├── search  → yt-dlp (ytsearch) → inline keyboard
        ├── download → Downloader (queue) → yt-dlp + ffmpeg → answer_audio
        ├── cache    → SQLite (file_id)
        ├── playlists / history / activity → SQLite
        ├── lyrics   → Genius API /search (recognizer.py)
        ├── voice/audio/video → ffmpeg → ShazamIO (recognizer.py)
        └── recommend → Deezer API (aiohttp, без ключа)
```

## Модули

### bot.py
- Точка входа `main()`: `init_db()` → `downloader.start()` → `dp.start_polling(bot)`.
- Reply-клавиатура и все message/callback handlers.
- In-memory: `search_cache`, `last_results_message`, `rec_cache`; ввод имени плейлиста — FSM `NewPlaylist`.
- `_video_locks`: блокировка на video_id, чтобы один трек не качался параллельно.
- Лимит файла `MAX_FILE_SIZE = 50 * 1024 * 1024`.

### downloader.py
- `Downloader`: `asyncio.Queue` + N воркеров.
- `add_task(video_id)` → `Future` с `(путь, info)`: метаданные из того же запроса yt-dlp.
- Синхронная часть `_download_sync` в `asyncio.to_thread`:
  - format: bestaudio; `match_filter` отсекает ролики длиннее `MAX_DURATION` и эфиры (`TooLongError`)
  - postprocessor: FFmpegExtractAudio → mp3 192k
  - файл: `downloads/{video_id}.mp3`

### Автодоставка найденных песен
- `auto_deliver` → `search_youtube_sync(query, 8)` → `pick_best` → `deliver_track`. Если подходящей версии нет или скачивание не удалось — обычный список результатов.
- `deliver_track` — общая логика отправки трека (кэш, блокировка по video_id, скачивание), используется и кнопками `dl:`.

### ytmusic.py
- `search_songs_sync(query, limit)` — `YTMusic().search(filter="songs")` → `parse_songs` → `{id, title, artist, album, duration, thumb, source="ytm"}`. Ошибки → `[]` (бот уходит на обычный YouTube).
- В bot.py: `search_releases` (таймаут), `known_meta[video_id]` — точные название/исполнитель для подписи и кэша.

### Inline-режим
- `inline_query`: релизы (или YouTube) → кэшированные треки — `InlineQueryResultCachedAudio`, остальные — `InlineQueryResultArticle` с клавиатурой «⏳» (без клавиатуры Telegram не присылает `inline_message_id`).
- `chosen_inline_result` (`d_<video_id>`): `fetch_track` → аудио в `STORAGE_CHAT_ID` (сообщение удаляется, file_id остаётся) → `editMessageMedia(inline_message_id)`.

### Импорт плейлистов (importer.py, ocr.py)
- FSM `ImportPlaylist.collect` → `ImportPlaylist.name`; собранные треки — в данных FSM (`items`), счётчик — одно редактируемое сообщение; альбом скриншотов обрабатывается под блокировкой пользователя.
- Скриншот: `ocr.preprocess` (серый, инверсия тёмной темы, увеличение до 1400 px) → Tesseract `--psm 4` → строки с координатами → `group_rows` (порог промежутков 1D k-means) → `importer.rows_to_items` (`clean_line`: длительности, нумерация, слова интерфейса).
- Ссылки: `detect_link` → `fetch_youtube_playlist_sync` / `fetch_yandex_sync`; Spotify и VK — подсказка прислать скриншоты.
- `run_import` → `find_song` (YouTube Music → `pick_best_song` или первый результат с совпадением слов ≥50%, иначе YouTube) → `create_playlist_unique` + `add_tracks_bulk`. Без скачивания.
- Воспроизведение: `start_playback` → фоновая задача `_playback` на пользователя (`_playbacks`, ⏹ — `task.cancel()`): `playback_plan` → альбомы из кэша и `fetch_track` для недостающих строго по порядку, по `MAX_PLAY_TRACKS`=50, «Следующие» — `playpl:<id>:<offset>`.

### Бэкапы (backup.py)
- `backup_scheduler` (фоновая задача): старт — копия, если за сегодня нет; дальше ежедневно в `BACKUP_HOUR_UTC` → `run_backup`: `make_backup` (sqlite3 `backup()` → gzip → атомарный `os.replace`, `latest.db.gz`) → `verify_backup` (распаковка, `integrity_check`, счётчики) → `rotate` (`select_to_delete`: N последних + K понедельников). По понедельникам `send_document` первому админу.

### Запуск, источники, обратная связь (v1.8)
- `/start <payload>`: `pl_<code>` — ссылка на плейлист (`playlist_shares`), иначе метка источника (`[A-Za-z0-9_-]{1,64}`) → `register_user` (first-touch, таблица `users`). Новым — приветствие.
- `/feedback` → FSM → текст админам с `ID: <user_id>`; reply админа → `admin_reply` → `feedback_user_id` → сообщение пользователю.

### Мониторинг (v1.9)
- `heartbeat()` — раз в минуту `health_ok()` (запрос к базе + `downloader.healthy`) → `data/heartbeat`; раз в `HEALTHCHECK_INTERVAL` — GET `HEALTHCHECK_URL` (или `/fail`). Dockerfile `HEALTHCHECK` проверяет возраст файла.
- `METRICS` (в памяти): скачивания, ошибки, попадания в кэш, длительности → `/stats`.

### music_api.py
- Deezer без ключа: `get_similar_artists` (рекомендации), `get_similar_tracks` (кнопка 🔁: `/search/track` → `/artist/{id}/radio`, запасной путь — топ-треки похожих исполнителей), `pick_varied` — не больше 2 треков от исполнителя.

### ops.py
- `RateLimiter` — скользящее окно на пользователя.
- `AdminAlertHandler` — logging-handler: ERROR → очередь → `notify_admins`. Троттлинг одинаковых ошибок (10 мин) и общий лимит (20/час). Логгер `alerts` не пересылается, чтобы не зациклиться.

### recognizer.py
- `search_by_lyrics(text)` — Genius API `/search` (Bearer `GENIUS_TOKEN`), до 5 уникальных песен `{artist, title}`.
- `recognize_file(path)` — ffmpeg → wav (моно, 16 кГц, до 30 с) → ShazamIO; `track.title` / `track.subtitle`. Семафор: 2 распознавания одновременно.

### database.py
- aiosqlite, файл `data/cache.db` (`DB_PATH`), `PRAGMA foreign_keys = ON`, WAL.
- Все функции плейлистов принимают `user_id` и проверяют владельца.
- Таблицы: cache, playlists, playlist_tracks, history, activity.
- Функции CRUD + `get_stats()`, `get_top_artists()`, `log_activity()`.

## Поток скачивания

1. Callback `dl:{video_id}`.
2. `get_cached` — hit → сразу `answer_audio(file_id)`.
3. Miss → блокировка по video_id → повторная проверка кэша → `downloader.add_task` → ожидание Future.
4. Проверка размера → `answer_audio(FSInputFile)` с метаданными из info.
5. `save_cache` + `add_to_history` + удаление локального файла.
6. `offer_add_to_playlist`.

## Callback data (соглашения)

| Префикс | Формат | Назначение |
|---------|--------|------------|
| `dl:` | `dl:{video_id}` | Скачать / отправить трек |
| `page:` | `page:{n}` | Страница результатов |
| `addto:` | `addto:{playlist_id}:{video_id}` | В плейлист |
| `editpl:` | `editpl:{id}` | Редактировать плейлист |
| `delpl:` | `delpl:{id}` | Удалить плейлист |
| `rmtrack:` | `rmtrack:{pl_id}:{video_id}` | Удалить трек |
| `playpl:` | `playpl:{id}` | Воспроизвести плейлист |
| `rec:` | `rec:{index}` | Поиск по рекомендации (имя берётся из `rec_cache`) |
| `found:` | `found:{index}` | Сразу прислать песню, найденную по словам (`found_cache` → `auto_deliver`) |
| `alt:` | `alt:{index}` | Полный список версий найденной песни |
| `fav:` | `fav:{video_id}` | ❤️ в «Любимое» / убрать |
| `pl:` / `back:` | `pl:{video_id}` | Показать плейлисты вместо кнопок трека / вернуть кнопки |
| `sim:` | `sim:{video_id}` | Похожие треки (Deezer) |
| `lyr:` | `lyr:{video_id}` | Ссылка на текст (Genius) |
| `noop` | — | Кнопка номера страницы |
| `noadd` | — | Отказаться от плейлиста |
| `back_to_playlists` | — | Назад к списку |

Telegram callback_data ≤ 64 байт — короткие id YouTube (11 символов) укладываются.

## CI/CD

- GitHub Actions: `test` (pytest) → `build` (GHCR, теги latest / semver / sha, еженедельно без кэша) → `deploy` (опционально, SSH с forced command → `openmusic-deploy`).
- VPS: только `docker-compose.yml`, `.env`, `data/`. Подробно — `DEPLOY.md`.

## Docker

- Base: `python:3.12-slim` + `ffmpeg` + Deno (JS-рантайм для yt-dlp).
- Volume: `./data` (база). Запуск от пользователя `bot` (UID 1000), `mem_limit: 700m`.
- `restart: unless-stopped`.
- Опционально `network_mode: host` при WARP на хосте.

## Обход блокировок (РФ)

Если `api.telegram.org` недоступен:

1. **Cloudflare WARP** на хосте Debian/Ubuntu:
   ```bash
   # установка warp-cli, затем:
   warp-cli register
   warp-cli connect
   ```
2. **Свой VPS** за рубежом + SOCKS5/HTTP proxy, прокинутый в окружение бота.
3. Для контейнера: `network_mode: host`, чтобы видеть WARP хоста.

## Автоперезапуск

- Еженедельная пересборка образа в GitHub Actions (свежий yt-dlp)
- systemd timer / Windows Task Scheduler — см. README.

## Масштабирование (идеи)

- Вынести SQLite → PostgreSQL.
- Redis для search_cache / FSM.
- Несколько инстансов бота нельзя с одним token (polling конфликт) — webhook + load balancer.
- Локальный Bot API Server — для файлов > 50 МБ.

## Безопасность

- `.env` только на сервере, права 600.
- Не логировать BOT_TOKEN.
- ADMIN_IDS — whitelist для `/stats`.
- callback_data можно подделать модифицированным клиентом, поэтому все операции с плейлистами проверяют `user_id` на уровне SQL.
