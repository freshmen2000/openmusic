#!/bin/sh
# Обновление OpenMusic на VPS: свежий образ из GHCR и перезапуск.
# На сервере лежит как /usr/local/bin/openmusic-deploy (root:root, 755).
#
#   sudo openmusic-deploy          — основной бот (/opt/music_bot, образ :latest)
#   sudo openmusic-deploy test     — тестовый бот (/opt/music_bot_test, образ :dev)
#
# GitHub Actions заходит пользователем deploy, ключ которого может запустить только этот
# скрипт; цель (prod/test) приходит в SSH_ORIGINAL_COMMAND и строго проверяется здесь.
set -eu

target="${1:-prod}"
[ "$#" -le 1 ] || { echo "too many arguments" >&2; exit 2; }
case "$target" in
  prod|deploy) dir=/opt/music_bot ;;
  test)        dir=/opt/music_bot_test ;;
  *)           echo "unknown target: $target (prod|test)" >&2; exit 2 ;;
esac
[ -d "$dir" ] || { echo "$dir not found" >&2; exit 1; }

cd "$dir"
docker compose pull --quiet bot
docker compose up -d --remove-orphans
docker image prune -f >/dev/null
container=$(docker compose ps -q bot)
rev=$(docker inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$container" 2>/dev/null || true)
echo "OpenMusic deployed to $target: ${rev:-unknown}"
