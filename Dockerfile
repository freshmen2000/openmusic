# Deno — JS-рантайм, без которого yt-dlp не решает JS-проверки YouTube
FROM denoland/deno:bin AS deno

FROM python:3.12-slim

COPY --from=deno /deno /usr/local/bin/deno

# ffmpeg — конвертация звука; tesseract — распознавание скриншотов плейлистов (импорт)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Не запускаем бота от root. UID 1000 совпадает с первым пользователем на Ubuntu,
# поэтому смонтированный ./data будет доступен на запись.
RUN useradd -u 1000 -m bot && mkdir -p /app/data /app/downloads \
    && chown -R bot:bot /app
USER bot

ENV DB_PATH=/app/data/cache.db \
    DOWNLOADS_DIR=/app/downloads \
    PYTHONUNBUFFERED=1

# Бот раз в минуту обновляет data/heartbeat, если база отвечает и загрузки работают.
# Файл старше 3 минут — контейнер «unhealthy» (видно в docker ps).
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import os,sys,time; p=os.environ.get('HEARTBEAT_FILE','/app/data/heartbeat'); sys.exit(0 if time.time()-os.path.getmtime(p) < 180 else 1)"

CMD ["python", "bot.py"]
