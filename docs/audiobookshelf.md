# Audiobookshelf через KumaFlow Brain

Дата: 2026-12-16. Интеграция опциональная, по умолчанию выключена.
Книги **не попадают** в таблицу `tracks`, не анализируются Sonic/CLAP/Сонаром
и не участвуют в рекомендациях/волне — это отдельный каталог.

## 1. Настройка (один раз, в вебе мозга)

Настройки → Подключения → **Audiobookshelf** (или env `AUDIOBOOKSHELF_URL` +
`AUDIOBOOKSHELF_TOKEN` как fallback первого запуска):

- `url` — адрес ABS, например `http://192.168.1.10:13378` (из backend-контейнера
  `localhost` — это сам контейнер, нужен LAN-IP или имя хоста);
- `token` — API-токен пользователя ABS (Настройки ABS → API token). Хранится
  шифром Fernet в Vault (как пароли/токен Яндекса), наружу не отдаётся,
  только `has_token: true`;
- `enabled` — тумблер; пустое поле токена при сохранении = оставить прежний,
  `clear_token: true` — явно очистить.

Эндпоинты настроек (admin, bootstrap-пути как у media-server):

```
GET  /api/settings/audiobookshelf       -> {configured, enabled, url, has_token, source}
POST /api/settings/audiobookshelf       {url, token?, enabled?, clear_token?}
POST /api/settings/audiobookshelf/test  {url?, token?} -> {ok, libraries|error}
```

Проверка подключения: `GET {ABS}/api/libraries` с `Authorization: Bearer <token>`,
возвращает список библиотек `{id, name, media_type}`.

## 2. Публичное API для плееров (`/api/audiobooks`, любой brain-токен)

Клиенты ходят только в мозг (тот же `BRAIN_API_TOKEN`, можно `?token=` для
just_audio / `<img>`). ABS-адрес и токен на устройство не попадают.

| Метод | Что делает |
|---|---|
| `GET /api/audiobooks/health` | `{ok, available, configured, enabled, url, has_token, libraries?, error?}` |
| `GET /api/audiobooks/home?limit=12` | для виджета на главной: `{ok, available, continue:[Book], recent:[Book]}`; если интеграция выключена — `available:false`, 200 и мгновенно |
| `GET /api/audiobooks/libraries` | `{ok, libraries:[{id, name, media_type}]}` |
| `GET /api/audiobooks/books?library_id=&q=&filter=all\|in_progress\|finished\|not_started&page=0&limit=50` | `{ok, items:[Book], total, page, limit, has_more, library_id}`; `q` идёт через ABS search, фильтры прогресса считаются на сервере по нормализованному прогрессу |
| `GET /api/audiobooks/books/{id}` | `Book` + `chapters[]`, `audio_files[]`, `parts[]` (готовые куски для плеера) |
| `GET /api/audiobooks/books/{id}/progress` | `{ok, item_id, progress:{current_sec,duration_sec,fraction,is_finished,last_update}}` |
| `PUT /api/audiobooks/books/{id}/progress` | body `{current_sec, duration_sec?, is_finished?}` (алиасы `currentTime`/`duration`/`isFinished`); мозг сам делает `PATCH {ABS}/api/me/progress/{id}` |
| `GET /api/audiobooks/books/{id}/stream?file={file_id}` | прокси-стрим ABS `/api/items/{id}/file/{file_id}` с пробросом `Range` (206/200) и `Accept-Ranges`; без `file` берётся первый аудиофайл |
| `GET /api/audiobooks/covers/{id}?width=400&height=` | прокси-обложка ABS с ETag/304 и кэшем в памяти |
| `GET /api/audiobooks/continue?limit=12` | `{ok, items:[Book]}` — алиас полки «Продолжить слушать» |

`available:false` / 503 при выключенной интеграции: плееры просто не показывают
книжный виджет, музыка работает как раньше.

### Модель `Book`

```json
{
  "id": "li_...",
  "title": "Название",
  "author": "Автор",
  "narrator": "Чтец",
  "series": [{"name": "Серия", "sequence": "1"}],
  "description": "текст без HTML",
  "publisher": "...", "year": 2020, "language": "ru",
  "genres": ["..."],
  "duration_sec": 41234.5,
  "cover_url": "/api/audiobooks/covers/li_...",
  "progress": {
    "current_sec": 1234.5, "duration_sec": 41234.5,
    "fraction": 0.03, "is_finished": false, "last_update": 1734300000000
  },
  "chapters_count": 12,
  "audio_files_count": 3,
  "added_at": 1734000000000,
  "updated_at": 1734300000000
}
```

Детали (`GET /books/{id}`) добавляют:

- `chapters[]` — `{index, title, start, end, duration}` в секундах от начала книги;
- `audio_files[]` — `{id, filename, duration_sec}` (id = ABS `ino`, он же `file_id`);
- `parts[]` — плоский список воспроизводимых кусков, уже размапленных на файлы:
  `{index, chapter_index, part_index, part_count, title, start, end, duration,
    file_id, file_index, file_start, file_end, stream_path}`.
  `start/end` — глобальные по книге, `file_start/file_end` — внутри файла.
  Глава, переходящая через границу файлов, режется на несколько parts
  (старый клиентский маппинг этого не умел).

### Правила нормализации

- Прогресс: `userMediaProgress` → `mediaProgress` → `progress` (dict или число),
  поддержаны `currentTime`/`progress` (0..1 или секунды) и `isFinished`
  (`>= 0.99` тоже считается завершённой книгой);
- Главы: `media.chapters` → `audioFiles[].chapters` (со сдвигом на смещение файла)
  → один файл = одна глава → одна глава на всю книгу;
- Длительность: `media.duration`, иначе сумма файлов;
- `q`: ABS `/api/libraries/{id}/search?q=`, нормализация тех же полей;
- фильтр `in_progress|finished|not_started`: ABS-страницы подтягиваются и
  фильтруются на сервере (до 500 книг, кэш 30 c);
- таймауты ABS: 12 c на JSON, стрим без чтения — 15 c / чтение 120 c;
- ошибки ABS → 502 `{"detail": "..."}` (404 — если книга/файл не найдены).

## 3. Защита рекомендаций от книг

1. **Раздельные каталоги.** Прокси ABS не пишет ничего в `tracks` и не вызывает
   scan/analysis/sonar. Книги — только ответы `/api/audiobooks/*`.
2. **`content_guard` (defense-in-depth).** Если аудиокниги/подкасты всё же
   оказались в `tracks` (например, папка книг попала в Navidrome), модуль
   `server/app/services/content_guard.py` исключает их:
   - из выбора треков для Sonic-анализа, CLAP текст/аудио и Сонар-отпечатков;
   - из пула волны/радио (`drop_non_music_tracks` в `wave.py`, используется и
     `seed_radio.py`);
   - из playable-id для recall (`recall.py`).
   Маркеры: `audiobook`, `audio book`, `аудиокниг*`, `podcast`, `подкаст*`,
   `аудиоспектакл*`, `радиоспектакл*`, `аудиосказк*`, `spoken word`,
   `audio drama` в жанре/альбоме/пути.
3. **Мобильный клиент.** `_brainEvent`/`_brainRate`/`_brainHistory` не шлют
   события по `abs_*` и `podcast:*` id — книги и подкасты не портят вкус и
   историю в мозге.

## 4. Клиенты (KumaFlow Mobile)

- `AudiobookshelfService` умеет два режима: локальный ABS (как раньше, если
  в настройках включён и заполнен URL+токен) и **режим мозга** — если локально
  ABS не настроен, а мозг отвечает `available:true` на `/api/audiobooks/home`.
  Приоритет: локальная настройка → мозг. В brain-режиме все запросы идут через
  `KumaFlowBrainClient`, сырой ответ нормализуется в прежнюю ABS-форму, чтобы
  экраны книг не переписывать.
- **Виджет на главной** «Продолжить слушать · Книги» появляется сам, когда
  интеграция активна (локально или на мозге) — в настройки заходить не нужно.
  Если книг в прогрессе нет, показываются недавние книги.
- Плеер в brain-режиме использует `brain_parts` из деталей книги: главы уже
  размаплены на файлы, клиентский хрупкий маппинг обходится.
- Скачивание офлайн: `OfflineService.downloadBook` принимает `urlBuilder`,
  чтобы качать через brain-стрим с токеном в query (как и воспроизведение).
- Настройки → Сервер: плитка Audiobookshelf показывает статус «через мозг»
  и кнопку «Книги».

## 5. Что осталось за рамками

- Подкасты ( парсер `packages/kumaflow_podcast` в мобиле) — можно позже
  перенести в мозг тем же паттерном; сейчас только книги.
- Витрина «Что послушать» в плеерах может добавить секции «Аудиокниги»/
  «Подкасты» из локальных источников, не смешивая их с волной.
