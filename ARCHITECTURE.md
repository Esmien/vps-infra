# Архитектура сервера и AI-стека

Снимок: 2026-12-17 17:51 UTC. Документ не обновляется автоматически: при изменении топологии его правят вместе с `README.md` и `REPORT.md`.

Это верхняя карта системы. Детали установки — в `README.md`, проверки и restore drill — в `REPORT.md`, состояние Hermes — в репозитории `hermes-state`, VPN — в отдельных репозиториях и ранбуках. Здесь только то, что связывает контуры.

## 1. Общая схема

Одна VM на Ubuntu 24.04. Управление — systemd и Docker. Владелец один; root-доступ и Telegram — единственный пульт. Кластера нет; целевое время восстановления — до 1 суток.

```
Telegram / браузер
        │
   nginx :443
   ├── ai.<домен>      → Open WebUI ──→ LiteLLM ──→ провайдеры
   ├── llm.<домен>     → LiteLLM API/UI; админская часть — через VPN/туннель
   └── mon.<домен>     → Beszel (только 127.0.0.1:8090)
Hermes (root) ──→ LiteLLM ──→ провайдеры
             └──→ поисковый субагент ──→ SearXNG
Open WebUI ──→ Open Terminal ──→ песочницы пользователей
```

Публичный вход — только 443. Сертификаты — `certbot.timer`. Часть служебных vhost'ов и админских интерфейсов закрыта VPN/туннелем; точный список — в nginx-конфиге и VPN-репозитории.

## 2. Зоны доверия

- **Публичный край.** nginx на 443, TLS, vhost'ы. Наружу торчат только нужные домены и health-маршруты.
- **VPN/туннель.** Админские и статистические интерфейсы, которым не место в публичном интернете. Без VPN они недоступны.
- **Контур управления.** SSH, root-сессия, Hermes, systemd, Docker. Доступ только у владельца.
- **AI-сервисы.** LiteLLM, Open WebUI, SearXNG, Open Terminal. Внутри Docker-сети; LiteLLM раздаёт виртуальные ключи под задачи и группы моделей.
- **Песочницы.** Open Terminal поднимает отдельные контейнеры на пользователя; провизионер выдаёт инструкции и песочницы. Границы — в конфигах open-terminal и `sandbox-provisioner`.
- **Поиск.** У Hermes отдельный профиль поискового субагента: только поиск и скрейпинг, результат возвращается в JSON. Основной агент не получает чужой текст как инструкцию.
- **Внешняя память.** Приватные GitHub-репозитории `vps-infra` и `hermes-state`, Telegram-бот для файловых бэкапов, внешние проверки Cloudflare Worker и GitHub Actions.

## 3. Потоки данных

- **Чат с Hermes.** Telegram → gateway Hermes → LiteLLM → провайдеры моделей. Инструменты агента работают на хосте; поиск идёт через отдельный поисковый профиль и SearXNG.
- **Веб-интерфейс.** Браузер → nginx → Open WebUI → LiteLLM/Open Terminal/SearXNG. Open Terminal запускает песочницу пользователя.
- **Мониторинг.** Локальные сторожа → Telegram и, при инциденте, Hermes-агенту. Внешние проверки → Telegram.
- **Бэкапы.** PostgreSQL, файлы WebUI и секреты → Telegram-бот. Состояние Hermes и `vps-infra` → приватные GitHub-репозитории.
- **Восстановление.** `install.py` + бэкапы из Telegram/GitHub; ручной прогон — по `REPORT.md`, раздел 2.

## 4. Компоненты

### 4.1. `vps-infra`

Репозиторий развёртывания и восстановления: `/root/vps-infra`, remote `Esmien/vps-infra`.

- `install.py` — оркестратор: стек, PostgreSQL, TLS, nginx, бэкапы, мониторинг, Hermes (опционально), restore.
- `bootstrap.sh` — установка одной командой.
- `assets/stack/` — compose-стек, конфиги LiteLLM/SearXNG, брендинг WebUI.
- `assets/host/bin/` — хостовые скрипты и сторожа.
- `assets/host/systemd/` — юниты и таймеры.
- `assets/notifications/` — `monitor.py`, боты и алерты.
- `assets/vpn/` — nginx-конфиги VPN-входа; сам VPN-сервис — отдельный контур.
- `maintainer/` — авто-коммит и пуш рабочей копии.
- `vps-infra-watch.service` + `vps-infra-push.sh` — inotify-наблюдение, проверка синтаксиса, секрет-скан, коммит и пуш при изменениях.

### 4.2. Основной стек

Каталог `/home/ai_service/ai-stack`, compose-сервисы:

- `litellm` — шлюз к пулу провайдеров; группы моделей с `order: n` для фоллбэков, раздельные префиксы групп, виртуальные ключи под задачи. Конфиг — `ai/litellm/config.yaml`.
- `litellm-redis` — состояние LiteLLM.
- `open-webui` — веб-интерфейс, пользователи, чаты, Open Terminal.
- `open-terminal` — терминал и песочницы.
- `searxng` — поиск.
- `playwright` — браузерные задачи.

### 4.3. Hermes

Работает под root из `/root/.hermes`. Внутри: профили, скиллы, память, cron, gateway, состояние сессий. Поисковый субагент изолирован от остальных инструментов. Состояние и конфиги сохраняются в `hermes-state`; секреты туда не попадают.

### 4.4. VPN

Отдельный контур: `/root/vpn-service`, `/root/vpn-router`, админка и подписки. Контейнеры `vpn-router` и `vpn-router-b`. Правила: Gemini и RU — по правилам и своим релеям, остальное — напрямую через сервер. Сторонняя подписка обновляется по таймеру; статус уходит агенту/владельцу. Nginx-вход — `assets/vpn/nginx`, системный nginx, не в Docker.

### 4.5. Вне `vps-infra`

На том же хосте работают отдельные контуры, которые `vps-infra` не устанавливает и не описывает целиком:

- Lyria-стек: `lyria-bot`, `lyria-enricher-worker`, `lyria-generation-worker`, `lyria-postgres`, `lyria-rabbitmq`, `lyria-redis`.
- `edge-tts`, `ipatool-box`.
- VPN-админка и подписки.
- Детали файловой памяти и песочниц OWUI — в `~/.hermes/tasks/docs/owui-file-memory.md` и `~/.hermes/docs/ai-memory-sandbox-architecture...`.

## 5. Сторожа и реакции

- **Docker.** `docker-autorecover.timer`, раз в минуту. `docker-incident-detector.py` ловит `exited/dead`, crash-loop, `unhealthy`, скачок `RestartCount`, исчезновение контейнера из allowlist. При подтверждённом инциденте поднимает `docker-incident-agent.sh`: Hermes получает улики, ищет причину, делает только безопасные действия, отчёт уходит в Telegram.
- **LiteLLM.** `litellm-watchdog.timer`, раз в минуту. Проверяет `/health/liveliness` и долю ошибок по логам. Алерт идёт напрямую в Telegram, не через LiteLLM; при реальной тревоге поднимается `litellm-incident-agent.sh` с аварийным маршрутом модели.
- **Liveness детектора.** `docker-detector-liveness.timer` проверяет, что сам детектор жив.
- **Внешний мониторинг.** Cloudflare Worker `hermes-uptime` — раз в минуту; GitHub Actions — резервный cron `*/10` (фактически 2–4 прогона в сутки). Оба пишут в Telegram и не зависят от хоста.
- **Бэкапы и restore.** `postgres-backup.timer`, `webui-data-backup.timer`, `secrets-offsite-backup.timer`, `hermes-state-backup.timer`, `hermes-history-backup.timer`. Ночная проверка restore — `monitor.py verify`.
- **Авто-коммит.** `vps-infra-watch` и `hermes-state-watch` — inotify, debounce, проверка и пуш при реальных изменениях.
- **Провизионер.** `sandbox-provisioner.timer` — выдача инструкций и песочниц пользователям Open Terminal.
- **Boot.** `hermes-boot-notify.service` — уведомление в Telegram после перезагрузки.

## 6. Бэкапы и восстановление

- **PostgreSQL.** Ежедневный дамп `litellm_db` и `webui_db`; файлы — `/home/ai_service/ai-stack/backups/postgres`; отправка в Telegram; проверка восстановления во временную базу.
- **WebUI-файлы.** Еженедельно, инкрементально; ретеншн 7 дней; отправка в Telegram-бот; восстановление — `webui-data-restore.py`.
- **Секреты.** Еженедельно; AES-256-CBC, pbkdf2; архив уходит в файл-бот, ключ — `/root/.secrets/offsite.key` (600 root), передаётся владельцу один раз. Перед отправкой архив расшифровывается и сверяется.
- **Hermes state.** Ежедневно и по изменениям; локальный git `/var/lib/hermes-state/repo`, remote `Esmien/hermes-state`; конфиги, память, скиллы, cron, плагины, скрипты, systemd-юниты и `/etc`-состояние. Секреты исключены.
- **`vps-infra`.** Авто-пуш в `Esmien/vps-infra`; перед коммитом — проверка синтаксиса и секрет-скан.
- **Восстановление.** `install.py --bundle` / `--from-bot` / `--secrets-from-bot` / `--restore-hermes`; ручной restore drill — `REPORT.md`, раздел 2. Цель RTO — до 1 суток.

## 7. Осознанные ограничения

- Одна VM, без кластера; RTO — до 1 суток.
- Root-терминал с доступом к `docker.sock` — осознанное решение для управления стеком.
- Целевая атака исключена из модели угроз.
- Prometheus не используется; мониторинг — Beszel, локальные сторожа и внешние проверки.
- Один ключ для offsite-архива секретов; ключ хранится на хосте и передаётся владельцу один раз.

## 8. Что остаётся открытым

- **Bus factor.** Если владелец недоступен, нужен человек, который найдёт этот файл, `README.md`, `REPORT.md` и `hermes-state`.
- **Один ключ на все offsite-секреты.** Компрометация ключа раскрывает весь архив секретов.
- **Часть контуров живёт вне `vps-infra`.** VPN-админка, Lyria, `edge-tts`, `ipatool-box` и файловая память OWUI описаны в своих репозиториях и документах.
- **Карта не обновляется автоматически.** При изменении топологии её нужно править вручную.

## 9. Где смотреть детали

- `README.md` — установка, параметры, бэкапы, внешний мониторинг, авто-пуш.
- `REPORT.md` — пост-проверка, restore drill, проверка бэкапов и VPN.
- `docs/split-deploy.md` — раздельное развёртывание.
- `assets/stack/RESTORE_WEBUI.md` — восстановление WebUI.
- `assets/notifications/README.md` — бот, алерты, реестр файлов.
- `assets/vpn/README.md` — VPN-вход.
- `/var/lib/hermes-state/repo` и `Esmien/hermes-state` — состояние Hermes и доки.
- `/root/.hermes/docs/` — VPN-ранбуки, разборы, архитектурные заметки.
- `/root/.hermes/tasks/docs/` — файловая память OWUI и задачи.
