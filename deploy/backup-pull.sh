#!/bin/sh
# Забирает свежий бэкап базы OpenMusic с VPS домой (devbox). Запускать по cron.
# На VPS ключу пользователя backup разрешена только одна команда — выдать latest.db.gz.
set -eu
DEST="${DEST:-$HOME/backups/openmusic}"
KEY="${KEY:-$HOME/.ssh/openmusic_backup}"
HOST="${HOST:-213.193.199.84}"

mkdir -p "$DEST"
tmp="$DEST/.incoming.db.gz"
ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes "backup@$HOST" > "$tmp"
gzip -t "$tmp"                                     # битый архив не сохраняем
mv "$tmp" "$DEST/cache-$(date +%F).db.gz"
find "$DEST" -name 'cache-*.db.gz' -mtime +60 -delete   # дома храним 2 месяца
echo "OK: $DEST/cache-$(date +%F).db.gz ($(du -h "$DEST/cache-$(date +%F).db.gz" | cut -f1))"
