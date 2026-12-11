# Умные плейлисты Brain: единый контракт

Один реестр типов вместо зоопарка endpoint'ов. Клиент (PC, мобилка, веб)
спрашивает каталог, рисует из него разделы и просит генерацию по `kind`.

Старые endpoint'ы (`/generate-daily`, `/my-wave`, `/weekly-discovery`,
`/ai-generate`) остаются и работают как раньше — их можно перевести на новый
контракт постепенно.

## 1. Каталог

```
GET /api/playlists/kinds?lang=ru
```

```json
{
  "ok": true,
  "lang": "ru",
  "defaults": {"n": 30, "min_n": 5, "max_n": 100},
  "kinds": [
    {
      "id": "daily",
      "group": "core",
      "title": {"ru": "Микс дня", "en": "Daily Mix"},
      "description": {"ru": "…", "en": "…"},
      "emoji": "🌤",
      "producer": "daily",
      "default_n": 30,
      "min_n": 5,
      "max_n": 100,
      "schedule": "daily",
      "params": [],
      "aliases": ["daily-mix", "generate-daily", "mix"]
    }
  ]
}
```

`group` — для группировки в UI:

| group | что внутри |
|---|---|
| `core` | `daily` |
| `wave` | `my_wave` |
| `discovery` | `discover_weekly` |
| `ai` | `ai` |
| `smart` | `forgotten`, `night`, `sport` |

`schedule` — `daily`, `weekly` или `on_demand`: подсказка, как часто
пересоздавать плейлист, не дёргая сервер лишний раз.

## 2. Генерация

```
POST /api/playlists/generate
Authorization: Bearer <token>
Content-Type: application/json

{"kind": "my_wave", "n": 40, "user_id": "<uuid или external_id>",
 "params": {"mood": "calm"}}
```

Ответ (общие поля + то, что вернул конкретный генератор):

```json
{
  "ok": true,
  "kind": "my_wave",
  "playlist_id": "…",
  "tracks": 40,
  "mode": "my_wave",
  "pushed": false
}
```

Правила:

* `n` клампится по границам типа (`min_n`…`max_n`), мусор → `default_n`.
* `user_id` берётся из `params.user_id`, если не указан в корне.
* Владелец токена и `user_id` сверяются (`check_body_user`), как в старых
  endpoint'ах: чужого пользователя запросить нельзя.
* Неизвестный `kind` → `404` с подсказкой `/api/playlists/kinds`.
* `kind=ai` без `params.query` → `400`.
* Если данных нет (например, «Забытые» без лайков) — `200`,
  `playlist_id: null`, `tracks: 0`, `message`: «нет данных для этого типа».

### Параметры по типам

| kind | params | примечание |
|---|---|---|
| `daily` | `query?` | с `query` уходит в AI-ветку |
| `my_wave` | `seed_track_id?`, `mood?` | `mood`: calm/happy/sad/energetic/melancholy/focus/party/romance |
| `discover_weekly` | — | CLAP-открытия + объяснения |
| `ai` | `query` (обязателен) | LLM-микс |
| `forgotten` | `days?` | по умолчанию 90 дней |
| `night` | — | energy < 0.4 / calm |
| `sport` | — | tempo > 110 или energy > 0.7 |

### Алиасы

Принимаются snake_case, kebab-case и «человеческие» названия:

* `daily-mix`, `mix`, `Daily Mix` → `daily`
* `my-wave`, `mywave` → `my_wave`
* `discover-weekly`, `weekly-discovery`, `discoveries` → `discover_weekly`
* `ai-generated` → `ai`
* `workout`, `sport-mix` → `sport`

## 3. Что уже есть в Brain и на чём считать

Brain богаче PC по данным: `TrackFeatures` (energy/tempo/mood), CLAP-эмбеддинги,
`PlayHistory`, `TrackStat`, `Favorite`, `TrackDislike`, `ArtistBan`,
`wave.rerank_pool()`, жанры/годы/новинки, кросс-юзер коллаборативка.

Этапы миграции типов PC-плеера:

| Этап | Типы | На чём |
|---|---|---|
| 1 (готово) | daily, my-wave, discover-weekly, ai, discoveries/forgotten/night/sport | существующие генераторы |
| 2 | mood, activity (running/workout/cycling/sleep/acoustic/…), time-of-day, because-you-listened, vibe-similarity/song-alchemy, similar-artists | `mood_labels`, energy/tempo, час, CLAP-сид |
| 3 | decade, genre, new-releases, trends, shared-listens/collab, holiday | годы/жанры, новинки, кросс-юзер, сезонные пресеты |
| 4 | перевод PC/мобилки на `/kinds` + `/generate`; локальный ML — фолбэк при выключенном Brain | — |

Правила, чтобы не плодить дубли:

* имя плейлиста — `"{title} · {YYYY-MM-DD}"`, тип хранится в
  `generated_playlist_type` (для авто-плейлистов уже есть `generated_for_date`);
* повторная генерация того же типа заменяет прошлый плейлист пользователя;
* тяжёлые типы (CLAP) ограничивать пулом 800–1500 кандидатов и кэшировать по
  `(user_id, kind, params_hash, дата)`;
* имена и комментарии — через `playlist_names.py`, локализация — по `lang`.

## 4. Проверка после деплоя

```bash
curl -s "$BRAIN/api/playlists/kinds" | jq '.kinds[].id'
curl -s -X POST "$BRAIN/api/playlists/generate" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind":"night","n":20}' | jq
```
