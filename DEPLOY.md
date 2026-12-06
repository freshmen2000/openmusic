# Развёртывание OpenMusic (с версии 1.4: git → GitHub Actions → GHCR → VPS)

```
devbox: git push ──► GitHub Actions: тесты → сборка образа → ghcr.io/freshmen2000/openmusic
                                                         │
VPS /opt/music_bot: openmusic-deploy (pull + up -d) ◄────┘  вручную или автодеплоем
```

На VPS больше нет кода: только `docker-compose.yml`, `.env` и `data/`. Образ собирает GitHub, сервер его только скачивает.

---

## 1. Репозиторий (один раз)

1. На GitHub создайте **пустой** репозиторий `openmusic`, без README, .gitignore и лицензии.
2. На devbox (у него уже есть SSH-ключ для GitHub):

```bash
cd ~ && unzip -o ~/OpenMusic_v1.4.zip     # распакуется в ~/openmusic
cd ~/openmusic
git init -b main
git add .
git commit -m "OpenMusic v1.4"
git remote add origin git@github.com:freshmen2000/openmusic.git
git push -u origin main
git tag v1.4.0 && git push --tags
```

3. На GitHub откройте вкладку **Actions** и дождитесь зелёного прогона: `test` → `build`. Первый прогон занимает 3–5 минут.

## 2. Доступ VPS к образу

Образ появится в **Packages** профиля (`ghcr.io/freshmen2000/openmusic`). Выберите один из вариантов.

- **Публичный репозиторий**: откройте пакет → **Package settings** → **Change visibility** → **Public**. Логин не нужен.
- **Приватный репозиторий**: создайте токен (Settings → Developer settings → Personal access tokens → Tokens (classic)) только с правом `read:packages`. Затем на VPS:
  ```bash
  sudo docker login ghcr.io -u freshmen2000     # пароль = токен
  ```

## 3. Перевести VPS на образ (один раз)

С ПК скопируйте два файла из архива:

```powershell
scp openmusic\docker-compose.yml openmusic\deploy\deploy.sh vps:/tmp/
```

На VPS:

```bash
cd /opt/music_bot
sudo install -o root -g root -m 755 /tmp/deploy.sh /usr/local/bin/openmusic-deploy
cp /tmp/docker-compose.yml /opt/music_bot/docker-compose.yml
sudo openmusic-deploy            # pull образа из GHCR и перезапуск
sudo docker compose logs --tail 20
```

После сообщения «✅ OpenMusic v1.4 запущен» старый код можно удалить, оставив `.env`, `data/` и `docker-compose.yml`:

```bash
cd /opt/music_bot && rm -rf *.py docs tests deploy Dockerfile requirements*.txt README.md DEPLOY.md .dockerignore .github .gitignore
sudo docker image rm music_bot:latest 2>/dev/null || true
crontab -l 2>/dev/null | grep -v update.sh | crontab -   # старый cron с update.sh больше не нужен
```

## 4. Как выпускать обновления

```bash
# devbox
cd ~/openmusic && unzip -o ~/OpenMusic_vX.zip -d ~    # архив с новой версией
git add -A && git commit -m "vX: что изменилось" && git push
```

Через 3–5 минут образ готов. Дальше:
- **без автодеплоя**: на VPS `sudo openmusic-deploy`;
- **с автодеплоем** (раздел 5): ничего, бот обновится сам и пришлёт «✅ запущен».

Каждый понедельник Actions пересобирает образ без кэша со свежим yt-dlp. С автодеплоем бот обновляется сам, без него — запускайте `openmusic-deploy` по cron:

```bash
sudo crontab -e
# 30 3 * * 1 /usr/local/bin/openmusic-deploy >> /var/log/openmusic-deploy.log 2>&1
```

## 5. Автодеплой из GitHub Actions (по желанию)

Отдельный пользователь `deploy` без пароля и без shell-доступа: его ключ умеет запускать **только** `openmusic-deploy`. Даже если ключ утечёт из GitHub, им можно только обновить бота.

На VPS:

```bash
sudo adduser --system --group --home /home/deploy --shell /bin/sh deploy
echo 'deploy ALL=(root) NOPASSWD: /usr/local/bin/openmusic-deploy' | sudo tee /etc/sudoers.d/openmusic-deploy
sudo chmod 440 /etc/sudoers.d/openmusic-deploy && sudo visudo -c
sudo sshd -T | grep -i -E 'allowusers|allowgroups'   # если строка есть — добавьте deploy в AllowUsers
```

На devbox создайте ключ (без пароля, только для Actions):

```bash
ssh-keygen -t ed25519 -N "" -C "github-actions-openmusic" -f ~/.ssh/openmusic_deploy
cat ~/.ssh/openmusic_deploy.pub
```

На VPS положите публичный ключ с ограничением (одной строкой):

```bash
sudo install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
echo 'command="sudo /usr/local/bin/openmusic-deploy",restrict ssh-ed25519 AAAA...ВАШ_КЛЮЧ... github-actions-openmusic' \
  | sudo tee /home/deploy/.ssh/authorized_keys
sudo chown deploy:deploy /home/deploy/.ssh/authorized_keys && sudo chmod 600 /home/deploy/.ssh/authorized_keys
```

Проверка с devbox (должно напечатать `OpenMusic deployed: …`):

```bash
ssh -i ~/.ssh/openmusic_deploy deploy@213.193.199.84
```

В репозитории на GitHub: **Settings → Secrets and variables → Actions**.

| Где | Имя | Значение |
|---|---|---|
| Secrets | `DEPLOY_HOST` | `213.193.199.84` |
| Secrets | `DEPLOY_KEY` | содержимое `~/.ssh/openmusic_deploy` (приватный ключ целиком) |
| Secrets | `DEPLOY_KNOWN_HOSTS` | вывод `ssh-keyscan -t ed25519 213.193.199.84` |
| Variables | `DEPLOY_ENABLED` | `true` |

Приватный ключ после этого можно удалить с devbox: он нужен только GitHub.

## Тестовый бот и ветка dev (с v1.9)

```
ветка dev  → Actions → образ :dev    → тестовый бот  (/opt/music_bot_test)
ветка main → Actions → образ :latest → основной бот  (/opt/music_bot)
```

Новая версия сначала уходит в `dev`, проверяется на тестовом боте и только потом сливается в `main`.

### Один раз: обновить скрипт деплоя и ключ

Новый `openmusic-deploy` понимает цель: `prod` (по умолчанию) или `test`. На VPS:

```bash
sudo curl -fsSLo /usr/local/bin/openmusic-deploy https://raw.githubusercontent.com/freshmen2000/openmusic/main/deploy/deploy.sh
sudo chmod 755 /usr/local/bin/openmusic-deploy
curl -fsSLo /opt/music_bot/docker-compose.yml https://raw.githubusercontent.com/freshmen2000/openmusic/main/docker-compose.yml
sudo nano /home/deploy/.ssh/authorized_keys
```

В начале строки ключа замените `command="sudo /usr/local/bin/openmusic-deploy"` на
`command="sudo /usr/local/bin/openmusic-deploy $SSH_ORIGINAL_COMMAND"` — так GitHub сможет передать цель (`prod`/`test`), а скрипт её проверит: любое другое значение отклоняется.

### Один раз: тестовый бот

1. В @BotFather — `/newbot`, например `OpenMusic Test` / `openmusic_test_bot`; токен — в KeePass.
2. В @BotFather для тестового бота тоже включить `/setinline` и `/setinlinefeedback`.
3. На VPS:

```bash
sudo mkdir -p /opt/music_bot_test/data && sudo chown -R vagan:vagan /opt/music_bot_test
cp /opt/music_bot/docker-compose.yml /opt/music_bot_test/
nano /opt/music_bot_test/.env      # см. ниже
chmod 600 /opt/music_bot_test/.env
```

```
BOT_TOKEN=<токен тестового бота>
ADMIN_IDS=543028613
GENIUS_TOKEN=<тот же>
MAX_WORKERS=1
OPENMUSIC_TAG=dev
CONTAINER_NAME=music_bot_test
MEM_LIMIT=400m
BACKUP_SEND=off
```

4. На devbox — ветка `dev`:

```bash
cd ~/openmusic && git checkout -b dev && git push -u origin dev
```

Actions соберёт `:dev` и задеплоит тестового бота; придёт «✅ OpenMusic … запущен» от тестового бота (сначала нажмите у него /start).

Память: основной бот ограничен 700 МБ, тестовый — 400 МБ; в простое оба занимают гораздо меньше. Проверка: `sudo docker stats --no-stream`.

### Как теперь выпускать версии

```bash
# devbox: новая версия — в dev
cd ~/openmusic && git checkout dev
cd ~ && unzip -o ~/OpenMusic_vX.zip && cd ~/openmusic
git add -A && git commit -m "vX: …" && git push          # → тестовый бот

# проверили тестового бота — в прод
git checkout main && git merge dev && git push            # → основной бот
git tag vX && git push --tags
git checkout dev
```

## Мониторинг (с v1.9)

- Бот раз в минуту обновляет `data/heartbeat`, если база отвечает и загрузки работают. Docker `HEALTHCHECK` помечает контейнер `unhealthy`, если файл старше 3 минут: `sudo docker ps` покажет `(healthy)` / `(unhealthy)`.
- **Внешний монитор** (сработает, даже если VPS целиком выключен): https://healthchecks.io → New Check → Period 5 min, Grace 10 min → скопировать Ping URL → в `.env` бота `HEALTHCHECK_URL=https://hc-ping.com/…` → `sudo docker compose up -d`. В Integrations — Telegram или почта для тревог. Если база перестала отвечать, бот сам отправит `…/fail`.
- `/stats` (админ) — откуда пришли пользователи, нагрузка: скачано, из кэша, среднее время, очередь.

## Inline-режим (один раз, с v1.5)

В @BotFather:
1. `/setinline` → выбрать бота → подсказка в поле ввода, например `название песни…`.
2. `/setinlinefeedback` → выбрать бота → `Enabled`. Без этого бот не узнает, какой трек выбрали, и новые треки не загрузятся (из кэша будут работать).

Новые треки в inline сначала загружаются в служебный чат: по умолчанию — личка первого админа (сообщение тут же удаляется, уведомления нет). Можно завести приватный канал, добавить бота админом и указать его id в `STORAGE_CHAT_ID`.

## Бэкапы базы (с v1.7)

Что происходит само:
- каждую ночь в 04:00 МСК бот делает согласованную копию `data/cache.db` (sqlite backup API — корректно, даже если в этот момент идёт запись), сжимает и проверяет её (`integrity_check`);
- хранит на VPS в `data/backups/` 7 последних дней и 4 понедельника, `latest.db.gz` — всегда самая свежая;
- по понедельникам присылает файл первому админу в Telegram — это копия **вне VPS**;
- сразу после запуска (деплоя) делает копию, если за сегодня её ещё нет;
- если бэкап не удался — приходит «⚠️ ERROR».

Вручную: команда `/backup` (только админам) — копия прямо сейчас и файл в чат.

### Восстановление

```bash
cd /opt/music_bot
sudo docker compose stop
cp data/cache.db data/cache.db.broken-$(date +%F) 2>/dev/null || true
rm -f data/cache.db-wal data/cache.db-shm
gunzip -c data/backups/latest.db.gz > data/cache.db      # или файл из Telegram: scp на VPS → gunzip -c
sudo docker compose start
```

### Копия домой на devbox (по желанию)

На VPS — пользователь `backup`, ключ которого умеет только выдать `latest.db.gz`:

```bash
sudo adduser --system --group --home /home/backup --shell /bin/sh backup
sudo install -d -m 700 -o backup -g backup /home/backup/.ssh
```

На devbox — ключ и строка для VPS:

```bash
ssh-keygen -t ed25519 -N "" -C "openmusic-backup-pull" -f ~/.ssh/openmusic_backup
printf 'command="cat /opt/music_bot/data/backups/latest.db.gz",restrict %s\n' "$(cat ~/.ssh/openmusic_backup.pub)"
```

Эту строку — в `/home/backup/.ssh/authorized_keys` на VPS (`sudo nano`, затем `sudo chown backup:backup` и `sudo chmod 600`). Проверка и cron на devbox:

```bash
~/openmusic/deploy/backup-pull.sh          # OK: ~/backups/openmusic/cache-ГГГГ-ММ-ДД.db.gz
crontab -e
# 30 5 * * * $HOME/openmusic/deploy/backup-pull.sh >> $HOME/backups/openmusic/pull.log 2>&1
```

Этот ключ не секрет для GitHub — он хранится только на devbox.

## Первая установка с нуля (новый сервер)

Docker, swap 1 ГБ, затем:

```bash
sudo mkdir -p /opt/music_bot/data && sudo chown -R 1000:1000 /opt/music_bot/data
# скопировать docker-compose.yml, создать .env по .env.example (chmod 600)
# установить openmusic-deploy как в разделе 3 и запустить: sudo openmusic-deploy
```

## Полезные команды (VPS)

```bash
cd /opt/music_bot
sudo docker compose ps
sudo docker compose logs --tail 100
sudo docker stats music_bot --no-stream
sudo OPENMUSIC_TAG=1.4.0 docker compose up -d     # откат на версию по тегу из GHCR (1.4.0, sha-abc1234)
sqlite3 data/cache.db ".backup data/backup-$(date +%F).db"
```

## Если YouTube начнёт блокировать IP

Признак — в логах `Sign in to confirm you're not a bot`. Порядок действий:
1. Запустить пересборку вручную: **Actions → CI/CD → Run workflow**, затем `openmusic-deploy`.
2. Cookies **отдельного** Google-аккаунта и опция `cookiefile` в yt-dlp.
3. PO Token provider: https://github.com/yt-dlp/yt-dlp/wiki/PO-Token-Guide
