#!/bin/sh
# Обновление OpenMusic на VPS: свежий образ из GHCR и перезапуск.
# На сервере лежит как /usr/local/bin/openmusic-deploy (root:root, 755).
# Его запускают: вы вручную (sudo openmusic-deploy) или GitHub Actions
# через пользователя deploy, ключу которого разрешена только эта команда.
set -eu
cd /opt/music_bot
docker compose pull --quiet bot
docker compose up -d --remove-orphans
docker image prune -f >/dev/null
rev=$(docker inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' music_bot 2>/dev/null || true)
echo "OpenMusic deployed: ${rev:-unknown}"
