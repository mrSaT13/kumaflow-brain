<div align="center">

<img src="web/public/app-icon.png" width="128" alt="KumaFlow Brain" />

# 🐻‍❄️ KumaFlow Brain

**Self-hosted music intelligence layer for your media server**

*Sonic-анализ · CLAP-поиск по смыслу · Умный recall · Моя волна · Ежедневные плейлисты*

[🇷🇺 Русский](README.md) · [🇬🇧 English](README.en.md)

[![CI](https://github.com/mrSaT13/kumaflow-brain/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/mrSaT13/kumaflow-brain/actions)
[![Backend](https://img.shields.io/badge/ghcr-backend-blue?logo=docker)](https://github.com/mrSaT13/kumaflow-brain/pkgs/container/kumaflow-brain-backend)
[![Web](https://img.shields.io/badge/ghcr-web-black?logo=docker)](https://github.com/mrSaT13/kumaflow-brain/pkgs/container/kumaflow-brain-web)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Python 3.11](https://img.shields.io/badge/python-3.11-blue?logo=python)](server/)
[![Next.js 14](https://img.shields.io/badge/Next.js-14-black?logo=next.js)](web/)
[![Version](https://img.shields.io/badge/version-0.5.10-blue)](CHANGELOG.md)

[🚀 Быстрый старт](#-быстрый-старт-за-5-минут) · [✨ Возможности](#-что-умеет) · [🧪 Тяжёлые функции](#-тяжёлые-функции) · [📸 Скриншоты](#-скриншоты) · [🏗 Архитектура](#-архитектура) · [📖 API](#-api) · [🛠 Разработка](#-локальная-разработка) · [💬 Обсуждения](https://github.com/mrSaT13/kumaflow-brain/discussions)

</div>

> 🧩 **Экосистема KumaFlow:** 🧠 **Brain** (этот репозиторий — серверный анализ и рекомендации) + 🎵 **[KumaFlow Player](https://github.com/mrSaT13/kumaflow)** — десктопный и web-плеер (Windows · macOS · Linux · Docker, Electron-форк Aonsoku с Vibe Similarity и Smart Auto-DJ) + 📱 **[KumaFlow Mobile](https://github.com/mrSaT13/KumaFlow_mobile)** — мобильный клиент на Flutter (Android · Windows · Linux: Subsonic/Navidrome, офлайн-кеш, «Моя волна», тексты, Chromecast/DLNA).

---

> Индексирует библиотеку **Navidrome / Jellyfin / Emby / Lyrion**, выполняет sonic-анализ аудиофайлов (темп, тональность, энергия, танцевальность, настроение — движок `librosa`), считает **CLAP-эмбеддинги текста и звука**, подтягивает тексты, обогащает данные через **Yandex Music / Last.fm** и генерирует ежедневные плейлисты для каждого пользователя — как в десктопном и мобильном клиентах KumaFlow.

## ✨ Что умеет

| | Возможность |
|---|---|
| 🎧 | **Sonic-анализ** — tempo, key, energy, danceability, mood. Файлы берутся с диска worker'а (`/music`) или стримом из Navidrome через Subsonic `download` |
| 🔌 | **Медиасерверы** — Navidrome, Jellyfin, Emby, Lyrion; Subsonic/OpenSubsonic, авторизация по API key или логину и паролю, проверка подключения и синхронизация ID |
| 🔍 | **CLAP-поиск по смыслу** — `Xenova/clap-htsat-unfused` quantized 512-dim (~165 МБ, включена в образ): текстовые эмбеддинги, режим `embedding` или fallback `keyword` |
| 🎼 | **CLAP-аудио** — 512-dim эмбеддинги самого звука: «похоже по звуку», аудио-гибрид в похожих треках и recall волны. Новые треки получают эмбеддинги во время Sonic, для старых есть дозаполнение кнопкой |
| 🗣 | **Умный поиск запросов** — разбор голосовых и текстовых запросов: треки, альбомы и станции, исправление ASR-ошибок, самообучающиеся алиасы, ИИ-предложения с подтверждением (`/api/resolve/*`) |
| 🌊 | **Моя волна** — динамическая очередь `POST /api/wave/continue` и live-очередь на странице `/wave`: seeds, 9 занятий, пресеты настроения, временное охлаждение артистов, слоты устройств, общие настройки и handoff `position_sec` |
| 🧠 | **Умная волна** — CLAP-аудио в скоринге (fallback на librosa без анализа), авто-настроение из сессии (ручная «пилюля» всегда побеждает), скип-риск `<30с`, бандит UCB-lite (artist/genre/mood), форма волны «разгон → вершина → спад» |
| 🧭 | **Recall (эксперимент)** — точный k-NN по матрице CLAP-аудио в RAM (numpy, без HNSW/Voyager) и co-occurrence из истории прослушиваний. Кандидаты попадают в пул волны с приоритетом. **По умолчанию выключен** |
| 🎯 | **Ranker (эксперимент)** — GBDT на `rec_feedback`: вероятность скипа и мягкая перестановка очереди (`weight 0.25`). Обучение идёт в фоне и не блокирует `/continue`. **По умолчанию выключен** |
| ⚡ | **Warm batches (эксперимент)** — кэш следующего пакета в Redis по последнему треку: попадание отдаёт готовую очередь без пересчёта. **По умолчанию выключен** |
| 📻 | **Ежедневные плейлисты** — холодный старт (`0.6 floor`), AI-генератор, оркестратор волной, крон `0 3 * * *`, хранение последних 7 выпусков на пользователя |
| 🔔 | **Library Sync** — подписки на артистов и приём событий от внешнего сервиса: «Новинки», уведомления, полный список любимых артистов, tombstones для удалений, самовыпуск токенов (`/api/me/tokens`) |
| 👤 | **Taste engine** — профиль вкусов, история, коллаборативные рекомендации, per-user настройка эпохи и глубины рекомендаций, слушатели артиста, sync с клиентами, Vault (Fernet-шифр паролей), drift вкуса и Wrapped |
| 📊 | **Метрики рекомендаций** — ранние скипы, дослушивания, лайки и дизлайки, разбивка по дням и пользователям, сравнение когорт «пилюль» по lift, fallback/no-signal |
| 📝 | **Тексты песен** — LRCLIB (synced + plain, без токена), кэш, детект языка для фильтра волны |
| 🖼 | **Обложки как в мобильном клиенте** — size-aware, `ETag` и `Cache-Control 7d`, LRU до 2 ГБ, prefetch пакетами по 8 |
| 🤖 | **AI-провайдеры** — Ollama (local/cloud), OpenAI-compatible, LM Studio, OpenCode Free; pull моделей из UI и проверка подключения |
| 🌉 | **Метаданные и обогащение** — MusicBrainz + Last.fm через опциональный мост `:8001` (статистика, настроения, чарты, страница артиста) и Yandex Music (импорт вкуса и истории, чарты, коррекции) |
| 📡 | **Сонар** — локальное «что сейчас играет»: аудио-отпечатки библиотеки (пиковые хэши, без внешних API). Клиент присылает запись (`POST /api/sonar/recognize`), сервер отвечает треком (`external_id`). Включается в Настройки → Автоматизация, отпечатки снимаются частями. Дополнительно — поиск дублей по звуку и заполнение пустых жанр/год/альбом |
| 🧹 | **Reconcile и дедупликация** — синхронизация Navidrome ID после рескана, слияние дублей по стабильному пути файла, план и авто-режим, отпечатки для одинаковых файлов |
| 🩺 | **Администрирование** — сканы и логи в реальном времени, настройка DB pool из веба, просмотр idle-транзакций, токены и безопасность, страница «О программе» с проверкой обновлений и чейнджлогом |
| 🧩 | **Аппаратный пульт** — прошивка ESP32 + PCM5100A для кухонного пульта (опционально, каталог `esp/`) |
| 💾 | **Ночные бэкапы** — `pg_dump` в `./backups`, ротация 14 дней |

Веб-интерфейс (`:3000`): библиотека · трек · артисты · волна · плейлисты · история · холодный старт · умный поиск · статистика · сканы · пользователи · Wrapped · настройки · эксперименты.

## 🧪 Тяжёлые функции

> **Recall · Ranker · Warm batches** — опциональные ускорители и улучшения волны.
> Все три **выключены по умолчанию**. Пока переключатели выключены, волна работает ровно так же, как раньше.
> Включаются вручную: **Настройки → Эксперименты**. Там же — «Проверить готовность», «Тест CLAP», метрики и кнопки «Переобучить» / «Перезагрузить recall».

| Функция | Что делает | Когда включать |
|---|---|---|
| 🧭 **Recall** | Точный k-NN по матрице CLAP-аудио и co-occurrence из истории прослушиваний. Кандидаты поднимаются в пул волны, приоритет сохраняется в окне скоринга | Когда `clap_audio` заполнен. На 8 ГБ: `k-NN 150`, `co-occurrence 100` (значения по умолчанию 300/200 — для 16 ГБ) |
| 🎯 **Ranker** | Предсказывает вероятность скипа и мягко переставляет очередь. Обучение — в фоновом потоке, по свежим строкам `rec_feedback` | Когда есть **≥1500** размеченных строк и **≥150** позитивных, а AUC на holdout **≥0.55**. Иначе функция ничего не меняет и повторяет попытки позже |
| ⚡ **Warm batches** | Кэширует следующий пакет в Redis по **последнему** треку (клиенты добирают у конца очереди). Попадание отдаёт пакет без пересчёта | Когда recall стабилен и в метриках видно `hit > miss`. Скипы, дизлайки и abandon всегда идут обычным путём |

**Память.** Матрица CLAP — ~150–180 МБ на 80k треков **на каждый uvicorn-воркер** (в образе их 2), плюс пик загрузки. На 8 ГБ включать по одной функции и смотреть `docker stats`; на 16 ГБ — спокойно.

<details>
<summary><b>🧪 Как включить и как проверять</b></summary>

<br/>

1. **Задачи и логи → CLAP текст** — заполнить `clap_text` (поиск, discovery, AI-плейлисты). Задача идёт пачками по 10 000 треков и сама ставит следующую; упавшую пачку поднимет сторож или кнопка «Продолжить».
2. **Задачи и логи → CLAP аудио** — дозаполнить `clap_audio` для треков, уже прошедших Sonic. Пачки по 200 треков с автопродолжением; задача тяжёлая (декодирование аудио и ONNX), запускать когда сервер свободен.
3. **Настройки → Эксперименты → «Проверить готовность»** — покрытие, CLAP, feedback, Redis и предупреждения, без загрузки тяжёлой матрицы.
4. Включать по одной функции: **Recall** → **Ranker** → **Warm**.
5. Смотреть метрики: `matrix_rows`, `matrix_ram_mb`, `cooccur_pairs`, `hit/miss/put`, AUC и `reason`.

CLI:

```bash
docker compose exec backend python -m app.verify_recall          # лёгкая проверка
docker compose exec backend python -m app.verify_recall --full   # матрица/k-NN/co-occurrence/датасет (тяжело)
```

Флаги читаются и из переменных окружения как fallback: `RECALL_ENABLED`, `RANKER_ENABLED`, `WARM_BATCH_ENABLED`; значение из веба (AppSetting) приоритетнее. `RANKER_DATASET_LIMIT` (по умолчанию `40000`) — сколько свежих строк feedback брать в обучение.

</details>

## 🔄 Продолжить на другом устройстве

Одна учётная запись — одна музыкальная сессия. Если мозг подключён на двух клиентах, можно начать волну на ПК и продолжить с той же секунды на телефоне (или наоборот).

- **Слот устройства.** Каждый клиент генерирует стабильный `device` (UUID) и передаёт его в `POST /api/wave/publish`. Слоты не затирают друг друга: телефон и ПК могут публиковать очередь одновременно.
- **Что публикуется:** очередь от текущего трека (до 100), `current_track_id`, `position_sec`, `duration_sec`, `paused`, `is_wave`, `playlist_name`, пилюли `wave_settings` и сид радио `radio_seed`. Десктоп шлёт изменения при play/pause/seek/смене трека (троттлинг 5 с), мобильный — сразу на событиях и heartbeat раз в 15 с.
- **Как продолжить:** `GET /api/wave/resume?user_id=<id>&device=<slot>` отдаёт трек, позицию, хвост очереди (до 50), `stale`/`age_sec` и `devices[]`. Без `device` берётся самый свежий слот.
- **Селектор устройств:** `GET /api/me/devices` показывает все живые слоты с именем и `now_playing`; имя меняется в вебе (`PUT /api/me/devices/{slot}`). `GET /api/wave/live?user_id=` отдаёт тот же слепок для страницы `/wave`.
- **Свежесть:** TTL слота — 10 минут. Устаревший слот помечается `stale=true` и не продолжается вслепую; позиция ограничивается длительностью трека.
- **Клиенты:** десктоп показывает «Продолжить с …» в ховере карточки волны (опрос раз в 30 с), мобильный — карточку в hero и автоподхват при старте; веб `/wave` только смотрит и переключает слот.
- Без мозга синхронизации нет — каждый клиент играет свою локальную очередь.

## 📸 Скриншоты

| Плейлисты: cold-start + AI-микс + CLAP-открытия | Холодный старт: жанры | Профиль вкуса: облако жанров + топ артистов |
|---|---|---|
| ![Плейлисты](docs/screenshots/playlists.png) | ![Холодный старт](docs/screenshots/cold-start.png) | ![Вкусы](docs/screenshots/taste-cloud.png) |

## 🏗 Архитектура

```mermaid
graph LR
  Navidrome[(Navidrome :4533<br/>Subsonic API)] --> Backend
  subgraph KumaFlow Brain
    Web[web :3000<br/>Next.js 14] --> Backend[backend :8000<br/>FastAPI + RQ]
    Backend --> PG[(Postgres :5432)]
    Backend --> RD[(Redis :6379)]
    Backend --> W1[worker<br/>high/default/light]
    Backend --> W2[worker-audio<br/>librosa]
    Backend --> W3[worker-clap<br/>CLAP]
    Backend --> SCH[scheduler<br/>cron]
    Backend -.-> BR[bridge :8001<br/>MusicBrainz/Last.fm]
    RD -.->|warm batches| Backend
  end
```

Recall, ranker и warm работают внутри `backend` (uvicorn) и по умолчанию выключены. Warm использует Redis как кэш, recall держит матрицу CLAP в оперативной памяти.

| Сервис | Образ | Назначение |
|---|---|---|
| `backend` | `ghcr.io/mrsat13/kumaflow-brain-backend:latest` | FastAPI + SQLAlchemy + RQ (Python 3.11) |
| `web` | `ghcr.io/mrsat13/kumaflow-brain-web:latest` | Next.js 14 App Router + TypeScript + Tailwind |
| `bridge` | `ghcr.io/mrsat13/kumaflow-brain-bridge:latest` | Метаданные, профиль `bridge` (опционально) |
| `worker` / `worker-audio` / `worker-clap` / `scheduler` / `backup` | backend / postgres | Очереди RQ, аудио-анализ, CLAP-эмбеддинги, крон, бэкапы |

Порты по умолчанию: `3000` — веб · `8000` — API · `8001` — мост · `5432` — Postgres · `6379` — Redis · `4533` — Navidrome.

| Клиент | Платформы | Репозиторий |
|---|---|---|
| 🎵 KumaFlow Player | Windows · macOS · Linux · web | [mrSaT13/kumaflow](https://github.com/mrSaT13/kumaflow) |
| 📱 KumaFlow Mobile | Android · Windows · Linux | [mrSaT13/KumaFlow_mobile](https://github.com/mrSaT13/KumaFlow_mobile) |
| 🧩 ESP32-пульт | ESP32 + PCM5100A | каталог [`esp/`](esp/) этого репозитория |

## 🚀 Быстрый старт за 5 минут

```bash
git clone https://github.com/mrSaT13/kumaflow-brain.git kumaflow && cd kumaflow
nano docker-compose.yml   # опционально: NAVIDROME_URL (если не на этом хосте), BRAIN_API_TOKEN (если открываете наружу)
docker compose pull && docker compose up -d
curl -s http://localhost:8000/api/health   # {"status":"ok"}
# Если BRAIN_API_TOKEN пуст — код первого входа напечатан в логе:
docker compose logs backend | grep BOOTSTRAP
```

Открой: веб — `http://<сервер>:3000` · API — `http://<сервер>:8000/api/health` · документация — `http://<сервер>:8000/api/docs`.

**Для первого запуска ничего править не нужно.** В конфигурации по умолчанию токена нет, поэтому backend печатает в лог одноразовый `BOOTSTRAP CODE`, веб его спрашивает и создаёт admin-токен для браузера. Если Navidrome не на этом хосте — задай `NAVIDROME_URL`; если порты смотрят наружу — ещё и `BRAIN_API_TOKEN` (`openssl rand -hex 32`) и тот же токен впиши в плеер и мобилу. Установки с уже заданным токеном этот шаг не видят.

Обновление до новой версии — те же две команды: `docker compose pull && docker compose up -d`.

<details>
<summary><b>🎧 Sonic-анализ: как worker получает mp3</b></summary>

<br/>

По умолчанию монтировать ничего не нужно: worker получает каждый трек стримом из Navidrome через Subsonic `download` во временный файл, считает признаки через librosa и удаляет файл. Медленнее, но работает из коробки.

Быстрый вариант — примонтировать в `worker` и `worker-audio` ту же папку музыки, что у Navidrome (только чтение), в тот же путь `/music`:

```yaml
environment:
  MUSIC_DIR: /music
volumes:
  - /путь/к/музыке/на/хосте:/music:ro
```

Анализ идёт по всем непроанализированным трекам (`ANALYSIS_MAX_TRACKS_PER_RUN=0` — все; `200` у audio-worker — частями с продолжением). Прогресс — в логах задачи (Задачи и логи → логи).

</details>

<details>
<summary><b>🧠 CLAP из коробки: текст и аудио (включены в образ)</b></summary>

<br/>

Модель `Xenova/clap-htsat-unfused` quantized (~165 МБ) включена в backend-образ при сборке — скачивать ничего не нужно, `worker-clap` запускается сразу.

- **Текст** (`clap_text`) — смысл названий и жанров: поиск по описанию, discovery, AI-плейлисты, холодный старт. Заполняется кнопкой **Задачи и логи → CLAP текст** (`POST /api/scan/clap?limit=`): пачки по 10 000 треков, коммит каждые 100, следующая пачка ставится сама.
- **Аудио** (`clap_audio`) — сам звук: recall волны и «похоже по звуку». Новые треки получают эмбеддинги во время Sonic, для старых есть дозаполнение кнопкой **CLAP аудио** (`POST /api/scan/clap-audio?limit=`), пачки по 200 с автопродолжением. Тяжёлая задача для CPU; запускать, когда Sonic не занимает ядра.
- **Самопроверка** — Настройки → Эксперименты → **«Тест CLAP»** (`POST /api/analysis/clap-selftest`): флаг, ONNX-сессии, токенизатор и реальный 512-dim вектор.

Без моделей поиск работает в режиме `keyword`, волна — на признаках librosa.

</details>

<details>
<summary><b>🌉 Опционально: мост метаданных (MusicBrainz / Last.fm)</b></summary>

```bash
docker compose --profile bridge up -d
```

1. Открой `http://<сервер>:3000/settings`
2. Раздел «Мост метаданных»: URL `http://bridge:8001` → «Проверить мост» → «Сохранить»
3. `LASTFM_API_KEY` (https://www.last.fm/api/account/create) — в секции `bridge` в compose; без него мост работает только через MusicBrainz

Проверка: `curl -s http://localhost:8001/api/bridge/health`

</details>

## 📖 API

Полная спецификация: `http://<сервер>:8000/api/docs`. Ключевое:

| Группа | Endpoints |
|---|---|
| 🌊 Волна | `POST /api/wave/continue` (CLAP + авто-настроение + скип-риск + UCB) · `GET /api/wave/options` · `GET /api/wave/seeds` · `POST /api/wave/preset` · `POST /api/wave/publish` · `GET /api/wave/live?user_id=` · `GET /api/wave/resume` · `GET/PUT/POST /api/wave/settings` · `GET /api/wave/feedback` · `GET/POST/DELETE /api/wave/seed` |
| 🗣 Умный поиск | `POST /api/resolve/query` · `POST /api/resolve/confirm` · `POST /api/resolve/suggest` · `POST /api/resolve/decide` · `GET /api/resolve/suggestions` · `GET/DELETE /api/resolve/aliases` · `POST /api/resolve/import` · `GET /api/resolve/misses` |
| 🔔 Library Sync | `POST /api/library-sync/events` · `GET/POST /api/library-sync/config` · `POST /api/library-sync/config/test` · `GET/POST/DELETE /api/library-sync/subscriptions` · `GET /api/users/{id}/favorite-artists` · `POST /api/users/{id}/sync-from-mobile` |
| 🧪 Тяжёлые функции | `GET/PUT /api/settings/heavy` · `POST /api/settings/heavy/ranker/train` · `POST /api/settings/heavy/recall/reload` · `GET /api/settings/heavy/verify` |
| 👤 Пользователи | `POST /api/users/` · `POST /api/users/by-credentials` · `POST /api/users/{id}/events` · `POST /api/users/{id}/rate` · `POST /api/users/{id}/ban-artist` · `POST /api/users/{id}/cooldown-artist` · `GET /api/users/{id}/profile` · `GET /api/users/{id}/wrapped` |
| 📻 Плейлисты | `POST /api/playlists/generate-daily` · `POST /api/playlists/my-wave` · `POST /api/playlists/weekly-discovery` · `POST /api/playlists/ai-generate` · `GET /api/analysis/cold-start?user_id=&n=30` |
| 🔍 Анализ | `POST /api/analysis/search-by-text` (`embedding`/`keyword`) · `POST /api/analysis/clap-selftest` · `POST /api/scan/clap` · `POST /api/scan/clap-audio` |
| 📈 Метрики | `GET /api/rec-metrics` · `GET /api/status/skip-model` · `GET /api/status/updates` · `POST /api/status/updates/check` |
| 📚 Библиотека | `/api/library/*` (overview, artists, similar, duplicates, dedup-settings) · `/api/tracks/*` · `/api/covers/*` · `/api/lyrics/*` · `/api/collab/*` · `/api/cron` · `/api/me/tokens` · `/api/settings/*` |
| 📡 Сонар | `POST /api/sonar/recognize` (поле `audio`, до 10 МБ) · `GET /api/sonar/` (покрытие) · `POST /api/sonar/enroll?limit=` · `GET /api/sonar/duplicates` · `POST /api/sonar/enrich` |

## 🛠 Локальная разработка

**Backend** (по умолчанию sqlite, Postgres не нужен):

```bash
cd server
python -m venv .venv && .\.venv\Scripts\Activate.ps1  # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
# вторым терминалом:
python -m app.workers.rq_worker
```

**Frontend:**

```bash
cd web
npm install
npm run dev    # http://localhost:3000
```

**Всё в Docker из исходников:**

```bash
cp server/.env.example server/.env
cd deploy && docker compose up -d --build
```

### Структура

```
.
├── docker-compose.yml        # ДЕПЛОЙ: готовые образы из GHCR (без сборки)
├── .env.example              # справочник переменных (корневой compose его не читает)
├── deploy/
│   ├── docker-compose.yml    # локальная разработка: сборка из исходников
│   ├── Dockerfile.server     # backend + workers
│   └── Dockerfile.web        # frontend
├── server/                   # FastAPI + SQLAlchemy + RQ (Python 3.11)
│   ├── app/api/resolve.py          # умный поиск запросов и алиасы
│   ├── app/api/library_sync.py     # подписки и события Library Sync
│   ├── app/services/recall.py      # k-NN по CLAP-аудио + co-occurrence
│   ├── app/services/ranker.py      # GBDT на rec_feedback
│   ├── app/services/warm_batch.py  # тёплые пакеты в Redis
│   └── app/verify_recall.py        # CLI-проверка готовности
├── web/                      # Next.js 14 + TypeScript + TailwindCSS
├── bridge/                   # мост метаданных (MusicBrainz / Last.fm)
├── esp/                      # прошивка ESP32-пульта
└── .github/workflows/docker-publish.yml  # CI: сборка и публикация образов в GHCR
```

### Переменные окружения

| Файл | Назначение |
|---|---|
| `.env` (корень) | корневой `docker-compose.yml` его не читает — значения задаются прямо в compose-файле |
| `server/.env` | локальный запуск без Docker |
| `web/.env.local` | локальный `npm run dev` (обычно не нужен — работает прокси `/api → backend`) |

Ключевые: `MUTAGEN_WRITEBACK` · `YANDEX_MUSIC_TOKEN/THROTTLE` · `CLAP_ENABLED` · `CLAP_AUDIO_ENABLED` (CLAP в волне, вес `0.08`) · `ANALYSIS_MAX_TRACKS_PER_RUN=0` · `TASTE_VAULT_KEY` · `BRAIN_API_TOKEN`. В контейнерах Postgres используется принудительно (`DB_URL_OVERRIDE=""`), sqlite в Docker не применяется.

Тяжёлые функции: `RECALL_ENABLED` · `RANKER_ENABLED` · `WARM_BATCH_ENABLED` — только fallback, если флаг не задан в вебе; значение из **Настройки → Эксперименты** (AppSetting) приоритетнее, по умолчанию всё выключено. `RANKER_DATASET_LIMIT` (по умолчанию `40000`) — сколько свежих строк feedback брать в обучение.

### Полезное

```bash
docker compose logs -f backend worker web   # логи
docker compose ps                           # статус
docker compose down                         # остановить (данные в volumes сохраняются)
docker compose down -v                      # остановить И удалить данные (осторожно!)

# готовность тяжёлых функций
docker compose exec backend python -m app.verify_recall
docker compose exec backend python -m app.verify_recall --full

# покрытие эмбеддингов
docker compose exec postgres psql -U kumaflow -d kumaflow \
  -c "select model, count(*) from track_embeddings group by model;"
```

## 📄 Лицензия

Copyright (C) 2026 mrSaT13.

Проект распространяется под **GNU Affero General Public License v3.0 (AGPL-3.0)** — см. [LICENSE](LICENSE).
