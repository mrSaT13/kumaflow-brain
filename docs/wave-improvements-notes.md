# KumaFlow Brain — анализ улучшений волны

> Рабочий конспект. Пока ничего в коде не меняли.
> Источники проверки: `server/app/services/wave.py`, `wave_settings.py`, `rec_tuning.py`, `rec_feedback.py`, `auto_tune.py`, `skip_model.py`, `taste.py`, `playlist_names.py`, `playlist_ai.py`, `orchestrator.py`, `server/app/api/wave.py`, `server/app/api/users.py`, `server/app/api/playlists.py`, `server/app/db/models.py`, `server/app/services/navidrome/client.py`, `server/app/workers/tasks`, `docs/roadmap.md`.
> Отдельно разбиралось поведение Яндекс Музыки по очищенному MITM-захвату «Моя волна» и публичной `MarshalX/yandex-music-api`.

---

## 0. Главный вывод

KumaFlow Brain уже не случайный плейлист. В `wave.py` есть аддитивный scorer:

```text
audio / sonic / CLAP / timbre / KNN / KMeans
genre / artist / mood / key / bpm / energy
favorite / unfamiliar / popular / default seeds
language / characteristic / country / activity
session_drift / infer_auto_mood / skip_risk / skip_model
morphing / adaptive_count / wave arc / mood ramp
novelty / recency / anti-repeat / diversity / MMR
key smoothing / energy smoothing / flow smoothing
rec_tuning / auto_tune / recommendation feedback
```

**Что мешает стать умнее — не отсутствие scorer, а качество входящих данных, точность контракта, session tracking, evaluation.**

Правило:

```text
field added ≠ field used
```

Нужна полная цепочка:

```text
источник данных
    ↓
чтение / получение
    ↓
сохранение в KumaFlow DB
    ↓
использование scorer’ом
    ↓
output / rendering
    ↓
feedback
    ↓
измерение реального улучшения
```

Просто добавить колонку, поле API или новый `setting*` недостаточно.

---

## 1. Полная простая таблица: функция = что даст; что есть = чего не хватает

| Функция / что даст | Что уже есть | Чего не хватает |
|---|---|---|
| **1. Полные события прослушивания** — точнее понимать skip/completion, почему трек понравился/отвергся; лучше scorer | `PlayEvent`: `track_id`, `action`, `position_sec`, `created_at`, `hour`, `day_of_week`; `recent_events`; `ratings_delta`; `RecommendationFeedback`; `rec_feedback`; `skip_model`; `auto_tune`. Действия `PlayEvent`: `play`, `complete`, `skip`, `replay`, `seek_back`, `abandon`. Дополнительно `like`, `favorite`, `dislike`, `ban`. Recommendation outcomes: `played`, `early_skip`, `skipped`, `completed`, `abandoned`, `liked`, `disliked`. | `event_id`, `play_id`, client `timestamp`, `received_at`, `listened_seconds`, `totalPlayedSeconds`, `end_position`, `endPositionSeconds`, `track_duration`, `trackLengthSeconds`, `reason`, `changeReason`, `session_id`, `radioSessionId`, `batchId`, `context`, `contextItem`, `from`, `source`, `idForFrom`, `playback_speed`, `seek`, `pause`, `from_cache`, `is_restored`, `audio_output`, `audioAuto`, `audioOutputName`, `audioOutputType`, `isFromAutoflow`, `isFromPumpkin`, `startTimestamp`, `maxPlayerStage`. Явно разделить `position_sec`, `listened_seconds`, `end_position`. |
| **2. Rotor-session** — получать партии треков, посылать feedback, перестраивать волну | `wave_continue`, `rerank_pool`, `select_seeds`, `recent_events`, `ratings_delta`, `exclude_ids`, `queue`, `current_track_id`, `wave_seed`, `wave_live`, `wave_publish`, `wave_resume`, `rec_feedback`. | `radioSessionId`, `batchId`, `session_id`, `acceptedSeeds`, `descriptionSeed`, `wave`, `sequence`, `terminated`, `idForFrom`, `rebuild`, `rebuild_reason`, `queue`, `feedbacks`, `trackStarted`, `trackFinished`, `radioStarted`, `skip`, `totalPlayedSeconds`. |
| **3. Настройки волны** — одни и те же пилюли везде, быстрая пересборка | `wave_settings`: `mood`, `activity`, `characteristic`, `language`, `country`, `version`, `updated_at`; `rebuild`; `morphing`; `wave_preset`; `wave_options`. `characteristic=favorite/unfamiliar/popular`; `language=ru/foreign/instrumental`; `mood`; `activity`. Shared across devices; request-level overrides; empty reset. | `settingDiversity`, `settingMoodEnergy`, `settingLanguage`, `serializedSeed`. **Diversity:** `favorite`, `discover`, `popular`, `default`. **Mood+energy:** `active`, `fun`, `calm`, `sad`, `all`. **Language:** `russian`, `not-russian`, `any`, `without-words`. `rebuild_reason=settings_change`, `changed_keys`, `settings_change`, `acceptedSeeds`, `idForFrom`. Aliases. |
| **4. Объяснение scorer** — видеть, почему трек на этом месте; улучшать по данным | `reason`, `score`, `score_raw`, `rank`, `morph`, `adaptive`, `drift`, `auto_mood`, `mood_source`, `mood_target`, `applied`, `count_requested`, `count_effective`, `rec_tuning`, `recommendation_feedback`. | `score_breakdown`, `feature_contributions`, `reason_code`, `reason_seed`, `blocked_by`, `fallback_used`, `settings_snapshot`, `rendered_position`, `source`. Контрибуции `audio`, `genre`, `artist`, `mood`, `language`, `novelty`, `skip`, `session`, `CLAP`, `key`, `time`, `arm`, `assoc`, `knn`, `timbre`, `cluster`, `negative`, `fatigue`, `recency`. |
| **5. Плавные переходы** — лучше порядок и стыки между пачками | `key_compatibility`, `key`, `scale`, `bpm`, `energy`, `CLAP`, timbre, `_smooth_keys_order`, `_smooth_energy_local`, `_smooth_energy_pass`, `_smooth_flow_order`, `order_by_mood_ramp`, `_smooth_ramp_order`, `order_by_wave_arc`, `session_drift`, `wave_live`, `_smooth_keys_order`. | `fade`, `mixFade`, `R128`, `normalization`, реальное применение fade/mix в player. `hue`, `derivedColors`, `coverWithoutText`, `animatedCoverUri` — в основном UI. |
| **6. Больше метаданных** — cold start, фильтры, похожие треки | `Track`: `artist_external_id`, `artist_name`, `album_external_id`, `album_name`, `genre`, `duration_sec`, `year`, `track_no`, `disc_no`, `bitrate`, `suffix`, `size_bytes`, `content_type`, `path`, `starred`, `play_count`, `last_played_at`, `rating`, `cover_art_id`. `TrackFeatures`. `Lyrics.language`. `TrackMetadataEnrich`. `TrackEmbedding`. `TrackCluster`. `country`. `GENRE_MOOD_FALLBACK`. Bridge / Yandex / Last.fm / MusicBrainz. | track-level `language`, `country`, `label`, `releaseDate`, `available`, `availableForPremiumUsers`, `availableFullWithoutPermission`, `previewDurationMs`, `explicit/contentWarning`, `childContent`, `trackType`, `music/podcast/instrumental/live`, `artist genres`, `release`, `major`, `popularity`, `hue`, `derivedColors`, `mixFade`, `fade`, `R128`, `specialAudioResources`. Не считать поле отсутствующим без проверки. |
| **7. Generated playlists** — готовые капсулы, Daily, Тайник, Премьера, Дежавю, podcasts | `KumaFlow Daily`, `Моя волна`, `KumaFlow Mix`, `Smart`, `AI`, `Weekly`, `Discovery`, `orchestrator`, `playlist_ai`, `is_auto_generated`, `comment`, `name`, `generated_for_date`, `created_at`. `PlaylistTrack.position`, `added_at`. | `generatedPlaylistType`, `idForFrom`, `madeFor`, `everPlayed`, `playCounter`, `animatedCoverUri`, `coverWithoutText`, `ready`, `notify`, `revision`, `snapshot`, `modified`, `tags`, `cover`, `descriptionFormatted`, `duration`, `liked`. Per-track `reason`, `score`, `score_raw`, `rank`, `source`, `morph`, `adaptive`. |
| **8. Названия и описания** — красивые title + «почему» | `playlist_names.make_name`, `make_comment`, `playlist_ai`, `comment`. Жанр / mood / energy / time / query / dominant features. | `subtitle`, `reason`, `idForFrom`, `generatedPlaylistType`, stable machine `kind`, localization, `cover`, scheduled `ready`, `playCounter`. |
| **9. Multi-device / sync** — общая волна, remote control, pause/next/volume/progress | per-device `wave_live` slots; `wave_publish`; `wave_resume`; `position_sec`; `duration_sec`; `device_id`; `paused`; `current_track_id`; `queue`; shared `wave_settings`; KumaFlow Connect roadmap. | `session_id`, `state_version`, `queue_version`, `rid`, `repeat`, `shuffle`, `playback_speed`, `progress_ms`, `duration_ms`, `active_device`, `volume`, `UpdatePlayingStatus`, `UpdatePlayerState`, `UpdateVolumeInfo`, `UpdateActiveDevice`, `UpdateSessionParams`, `UpdateFullState`, `stale-state protection`, reconnect, keepalive. |
| **10. Evaluation** — знать, что улучшение реально лучше | `rec_feedback`, `wave_feedback`, `rec_tuning`, `auto_tune`, `skip_model`, `score`, `score_raw`, `outcome`, `position`, `duration`, `early_skip`, `skipped`, `completed`, `played`, `abandoned`, `liked`, `disliked`, per-user tuning. | **A/B test**, `session_id`, `batch_id`, `event_id`, `settings_snapshot`, `rebuild_reason`, `settings_change`, `idForFrom`, `rendered_position`, `score_breakdown`, `reason_code`, `fallback_used`, offline replay. Метрики: `nDCG`, recall, `MRR`, completion, `early_skip`, `skipped`, `totalPlayedSeconds`, `listened_seconds`, replay, like/dislike, `time_to_skip`, artist repeat, genre repeat, mood repeat, language match, diversity, novelty, session retention, rebuild recovery. |

---

## 2. Что можно добавить и откуда брать: Navidrome vs Player vs Brain

**Не всё зависит от Navidrome.** Источник может быть:

```text
Navidrome / Subsonic / OpenSubsonic
KumaFlow Player
KumaFlow Brain itself
audio analysis
external enrichment
```

| Данные / функция | Что даст | Откуда взять | Нужно ли Navidrome? |
|---|---|---|---|
| `settingDiversity`, `settingMoodEnergy`, `settingLanguage` | перенастройка волны, session rebuild, `morphing` | KumaFlow Player + Brain | **Нет** |
| `settingDiversity=favorite/discover/popular/default` | стиль подбора | Player setting | Нет |
| `settingMoodEnergy=active/fun/calm/sad/all` | mood+energy | Player setting | Нет |
| `settingLanguage=russian/not-russian/any/without-words` | язык / vocal filter | Player + KumaFlow metadata | Navidrome только как источник языка треков |
| `session_id`, `radioSessionId`, `batchId`, `playId`, `event_id`, `rid` | связать треки, партии, feedback, settings change | Player + Brain | Нет |
| `totalPlayedSeconds`, `endPosition`, `trackDuration`, `listened_seconds`, `end_position`, `track_duration` | early skip / abandon / complete accuracy | Player | Нет |
| `timestamp`, `reason`, `changeReason`, `context`, `contextItem`, `from`, `source`, `idForFrom` | причина и контекст события | Player | Нет |
| `trackStarted`, `trackFinished`, `radioStarted`, `skip` | session feedback | Player | Нет |
| `score_breakdown`, `feature_contributions`, `reason_code`, `blocked_by`, `fallback_used`, `rendered_position`, `settings_snapshot`, `rebuild_reason`, `changed_keys`, `acceptedSeeds`, `idForFrom` | diagnostic + tuning + generated quality | Brain + Player | Нет |
| `GeneratedPlaylist` metadata + per-track provenance | generated playlists, capsules, evaluation | Brain DB + Player | **Нет**, если KumaFlow сам генерирует playlist |
| `fade`, `mixFade` | smoother transitions | Brain audio analysis **или** Navidrome/OpenSubsonic if supplied | **Не обязательно**, если KumaFlow читает audio; нужно применять в Player |
| `R128`, `normalization`, `loudness` | loudness normalization | Brain audio scan **или** Navidrome/OpenSubsonic | **Не обязательно**; Player должен использовать |
| `hue`, `derivedColors`, `coverWithoutText`, `animatedCoverUri` | cover/UI | image processing + cover art | Нет, если KumaFlow обрабатывает; UI должен использовать |
| track `language` | `without-words`, `russian`, `not-russian`, `any`, filters | KumaFlow `Lyrics`, lyrics analysis, tags, external metadata, Navidrome if supplied | Нет, можно обогащать отдельно |
| `country`, `label`, `releaseDate`, `explicit`, `popularity`, `artist genres`, `trackType`, `podcast`, `instrumental`, `release`, `major`, `available`, `preview`, `album`, `artist`, `genre`, `year`, `contentWarning` | filters, cold start, diversity | tags + KumaFlow enrichment + Navidrome if supported | Нет автоматически; взять из Navidrome или обогащать |

### Что KumaFlow уже читает из Navidrome

Из `_store_album` / `_store_track`:

```text
title
artist / artistId
album / albumId
genre
duration
year
track / discNumber
bitRate
suffix
size
contentType
path
coverArt
starred
playCount
userRating / rating
played / lastPlayed
```

### Что KumaFlow Brain может посчитать сам

```text
tempo / bpm
key
energy
danceability
valence
arousal
loudness
spectral features
MFCC
chroma
mood
CLAP embeddings
timbre
...
```

Audio source не обязательно Navidrome: KumaFlow Brain может читать local file или скачать stream из Navidrome и считать.

### Что Navidrome не даст автоматически

```text
setting*
radioSessionId
batchId
trackStarted / trackFinished
changeReason
rendered recommendation reasons
KumaFlow generated-playlist metadata
session rebuild info
listened accuracy if Player doesn't send it
```

### Как проверить реальный Navidrome

```text
getOpenSubsonicExtensions
getSong(...)
getAlbum(...)
```

Проверить actual fields returned by installed Navidrome version; не предполагать OpenSubsonic field только потому, что API клиент OpenSubsonic-aware.

---

## 3. Приоритеты

### P0 — сначала наблюдаемость и точность

1. Полные события прослушивания.
2. `session_id`, `batch_id`, `event_id`, `play_id`.
3. `listened_seconds`, `end_position`, `track_duration`, `totalPlayedSeconds`, `endPositionSeconds`, `trackLengthSeconds`.
4. `reason`, `changeReason`, `context`, `contextItem`, `from`, `source`, `idForFrom`.
5. `timestamp`, `playback_speed`, `seek`, `pause`, `from_cache`, `is_restored`, `audio_output`.
6. `settings_snapshot`, `settingDiversity`, `settingMoodEnergy`, `settingLanguage`.
7. `rebuild`, `rebuild_reason`, `changed_keys`, `morph`, `adaptive`, `drift`.
8. `score_raw`, `score`, `reason`, `rank`, `rendered_position`.

### P1 — единые настройки волны

1. `characteristic`: `favorite`, `unfamiliar`, `popular`, `default`.
2. `mood`, `activity`, `language`, `country`.
3. `settingDiversity`: `favorite`, `discover`, `popular`, `default`.
4. `settingMoodEnergy`: `active`, `fun`, `calm`, `sad`, `all`.
5. `settingLanguage`: `russian`, `not-russian`, `any`, `without-words`.
6. `serializedSeed`, `acceptedSeeds`, `descriptionSeed`, `idForFrom`.
7. `rebuild_reason=settings_change`, `changed_keys`.
8. `rebuild` triggers for `characteristic`, `language`, `country`, `mood`, `activity`, `base_seed`, `setting*`.

**Aliases:**

```text
unfamiliar → discover
active → energetic
fun → happy
russian → ru
not-russian → foreign
without-words → instrumental
any / all / empty → no filter
wake-up → wakeup
fall-asleep → sleep
```

**Base seeds observed in Yandex:**

```text
user:onyourwave
activity:wake-up
activity:fall-asleep
```

**Published additional seeds to verify:**

```text
genre:*
artist:*
track:*
album:*
playlist:*
podcast:*
book:*
generative:*
fm_radio:*
video_wave:*
local_tracks:*
```

### P1 — scoring

1. `score_breakdown`, `feature_contributions`, `reason_code`, `blocked_by`, `fallback_used`.
2. `audio`, `genre`, `artist`, `mood`, `language`, `novelty`, `skip`, `session`, `CLAP`, `key`, `time`, `arm`, `assoc`, `knn`, `timbre`, `cluster`, `negative`, `fatigue`, `recency`.
3. `fade`, `mixFade`, `R128`, `normalization`.
4. `language`, `country`, `label`, `releaseDate`, `release`, `explicit`, `contentWarning`, `popularity`, `artist genres`, `trackType`, `podcast`, `instrumental`, `major`, `available`, `preview`, `hue`, `derivedColors`, `specialAudioResources`.
5. Content-type: `music`, `instrumental`, `vocal`, `podcast`, `audiobook`, `radio`, `interlude`, `intro`, `outro`, `skit`, `remix`, `live`, `cover`, `acoustic`.
6. `language_strict` already exists; use it.

### P2 — generated playlists

1. `GeneratedPlaylist` model.
2. `generatedPlaylistType`, `id`, `kind`, `owner`, `title`, `description`, `created`, `modified`, `revision`, `snapshot`, `cover`, `tags`, `duration`, `trackCount`, `liked`, `visibility`, `madeFor`, `idForFrom`, `everPlayed`, `playCounter`, `animatedCoverUri`, `coverWithoutText`, `ready`, `notify`, `isBanner`, `isPremiere`.
3. Per-track `position`, `added_at`, `reason`, `score`, `score_raw`, `rank`, `source`, `rendered_position`, `morph`, `adaptive`.
4. Names: `playlist_names`, `playlist_ai`, `comment`, `subtitle`, `reason`, `localization`, stable `kind`, `idForFrom`, `cover`, `generatedPlaylistType`.
5. Candidate types from Yandex `MarshalX`: `daily`, `missedLikes`, `recentTracks`, `neverHeard`, `podcasts`, `origin`.
   Meaning per source: `daily=Плейлист дня`, `missedLikes=Тайник`, `recentTracks=Премьера`, `neverHeard=Дежавю`, `podcasts=Подкасты недели`, `origin=Плейлист с Алисой`.
   Not all observed in actual capture; not proof of KumaFlow semantics.
6. KumaFlow types: `KumaFlow Daily`, `my_wave`, `KumaFlow Mix`, `smart`, `ai`, `weekly`, `discovery`, `origin`, `podcasts`, `recentTracks`, `missedLikes`, `neverHeard`.
7. Scheduled generated playlists `daily`, `missedLikes`, `recentTracks`, `neverHeard`, `podcasts`, `origin`, `ai`, `smart`, `weekly`, `discovery`; choose only what fits KumaFlow.

### P3 — sync / Ynison

1. KumaFlow Connect protocol v2.
2. `stable device_id`, unique `session_id`, `state_version`, `rid`, monotonic version.
3. `PlayingStatus`: `progress_ms`, `duration_ms`, `paused`, `playback_speed`, `version`.
4. `PlayerQueue`: `current_playable_index`, `playable_list`, `recommended_playable_list`, `repeat_mode`, `shuffle`, `version`.
5. `repeat_mode=NONE/ONE/ALL`, `shuffle.playable_indices`.
6. `UpdateFullState`, `UpdateActiveDevice`, `UpdatePlayingStatus`, `UpdatePlayerState`, `UpdateVolumeInfo`, `UpdateSessionParams`, `UpdateVolume`.
7. `active_device_id`, `volume`, `volume_granularity`, `can_be_player`, `can_be_remote_controller`.
8. Reconnect, backoff, keepalive, stale-state protection.
9. Secrets not logged.

---

## 4. Evaluation

**Не только крутить `rec_tuning`, а проверить.**

### Controlled experiments

```text
baseline vs settingDiversity=favorite
baseline vs settingDiversity=discover
baseline vs settingDiversity=popular
baseline vs settingDiversity=default

baseline vs settingMoodEnergy=active
baseline vs settingMoodEnergy=fun
baseline vs settingMoodEnergy=calm
baseline vs settingMoodEnergy=sad
baseline vs settingMoodEnergy=all

baseline vs settingLanguage=russian
baseline vs settingLanguage=not-russian
baseline vs settingLanguage=any
baseline vs settingLanguage=without-words

KumaFlow characteristic=favorite vs unfamiliar vs popular vs default
KumaFlow mood=energetic vs happy vs calm vs sad vs unset
KumaFlow language=ru vs foreign vs instrumental vs unset
```

### Minimal tests for Point 1

```text
skip after 2 seconds vs skip after 60 seconds
skip after 2 seconds vs skip after 60 seconds + changeReason
complete track
replay track
seek_back
abandon
like / dislike
recommended track vs manual track
same event with session_id / batch_id
same event with context / source
same event with listened_seconds / end_position / track_duration
same event with playback_speed
same event with from_cache / is_restored
same event with client timestamp vs server timestamp
```

### Metrics

```text
early_skip
skipped
completed
played
abandoned
liked
disliked
replay
seek_back
totalPlayedSeconds
listened_seconds
end_position
track_duration
time_to_skip
session retention
rebuild recovery
artist repeat
genre repeat
mood repeat
language match
diversity
novelty
nDCG
recall
MRR
session completion
```

### A/B requirements

```text
settings snapshot
session id
batch id
event id
rendered order
rendered reason
score_raw
score_breakdown
rebuild reason
changed keys
idForFrom
fallback used
blocked by
source
```

---

## 5. Secrets / safe diagnostics

Не логировать и не публиковать:

```text
Authorization
OAuth token
Cookie
Sec-WebSocket-Protocol
X-Yandex-*
X-Yandex-Music-Multi-Auth-User-Id
redirect_ticket
session_id / radioSessionId if sensitive
batchId if sensitive
rid if sensitive
playId if sensitive
device_id
user_id
trackId / albumId if sensitive
signed URLs
downloadInfo.key
downloadInfo.urls
sign
ts
email
login
phone
password
API keys
```

Safe diagnostic fields preferred:

```text
field names
schema
type
counts
non-secret protocol values: type/tag/value for setting*
reason_code
score_breakdown keys
endpoint names with IDs replaced by {id}
```

---

## 6. Что перенесено из Яндекс-анализа

### My Wave / Rotor observed

```text
GET /rotor/wave/last
GET /rotor/wave/settings
POST /rotor/session/new
POST /rotor/session/{radioSessionId}/clone
POST /rotor/session/{radioSessionId}/feedback/
```

No `POST /rotor/station/{station}/settings3` in actual app capture.
No `POST /rotor/session/{id}/tracks` in actual app capture.
Published `MarshalX` supports `POST /rotor/session/{id}/tracks`, `/feedbacks`, `/clone`, `POST /rotor/station/{station}/settings3`, but actual app version used `POST /rotor/session/new`.

### `POST /rotor/session/new` observed

```json
{
  "seeds": [
    "user:onyourwave",
    "settingDiversity:favorite",
    "settingMoodEnergy:fun",
    "settingLanguage:russian"
  ],
  "queue": ["<track-id>", "<track-id>"],
  "includeTracksInResponse": true,
  "includeWaveModel": true,
  "interactive": true
}
```

### `POST /rotor/session/new` response observed

```text
acceptedSeeds
descriptionSeed
batchId
radioSessionId
sequence
wave
offlineRecommenderData
pumpkin
terminated
interactive
```

### `acceptedSeeds` for settings

```json
{ "type": "settingDiversity", "tag": "favorite", "value": "favorite" }
```

```json
{ "type": "settingMoodEnergy", "tag": "fun", "value": "fun" }
```

```json
{ "type": "settingLanguage", "tag": "not-russian", "value": "not-russian" }
```

### `idForFrom`

```text
user-onyourwave
user-onyourwave_settingDiversity:favorite
user-onyourwave_settingDiversity:favorite_settingMoodEnergy:fun
user-onyourwave_settingLanguage:russian_settingDiversity:popular
activity-fallasleep_settingDiversity:favorite
activity-fallasleep_settingDiversity:favorite_settingMoodEnergy:fun
activity-fallasleep_settingDiversity:favorite_settingMoodEnergy:fun_settingLanguage:not-russian
```

### Sequence

Initial `clone` / `new` batches returned `sequence_length=5`; each `type=track`; `liked=false`.
Each setting change created a new session with new `batchId`, `radioSessionId`, `acceptedSeeds`, `wave`, `sequence`, `idForFrom`.
Old session received `skip`, `trackStarted`, `radioStarted`, `trackFinished`; in short test only `skip`, `trackStarted`, `radioStarted` were confirmed.

### Feedback observed

```text
radioStarted
trackStarted
skip
```

`trackFinished` supported by published schema but not confirmed in short test.
`skip` observed in `POST /rotor/session/{id}/feedback/`, `POST /tracks`? no in actual app; `POST /plays.changeReason=skip`.
Precisely: actual app had `POST /rotor/session/{id}/feedback/ type=skip`; `POST /plays changeReason=skip`; no `POST /rotor/session/{id}/tracks` in this capture.

### Track fields observed

```text
id realId title version contentWarning type major artists albums durationMs fileSize
coverUri derivedColors ogImage lyricsAvailable lyricsInfo available availableForPremiumUsers
availableFullWithoutPermission availableForOptions rememberPosition trackSource trackSharingFlag
storageDir previewDurationMs r128 fade mixFade disclaimers specialAudioResources
```

### TrackParameters observed

```text
bpm
energy
hue
userCollectionHue
mixFade? { inStart inStop outStart outStop }
```

### `Plays` observed

```text
playId from totalPlayedSeconds endPositionSeconds trackLengthSeconds timestamp albumId
context contextItem addTracksToPlayerTime fromCache isRestored audioAuto audioOutputName
audioOutputType trackId radioSessionId batchId isFromAutoflow isFromPumpkin seek pause
startTimestamp? maxPlayerStage? changeReason?
```

### Audio `encraw`

```text
GET /get-file-info
GET /get-file-info/batch
transport=encraw
codec=aac-mp4
bitrate=192
quality=nq
gain=false
key=<present>
url=<present>
urls[]=<present>
```

TLS-MITM reveals API but not automatically audio decryption. `encraw`, DRM, paywall, copyright restrictions separate.

### Ynison

```text
JSON over WebSocket
redirector.YnisonRedirectService/GetRedirectToYnison
ynison_state.YnisonStateService/PutYnisonState
```

Dynamic `*.ynison.music.yandex.ru` state host.
`Sec-WebSocket-Protocol=Bearer,v2,<percent-encoded-json>`.
Inside protocol JSON: `Ynison-Device-Id`, `Ynison-Device-Info`, `authorization`, `X-Yandex-Music-Multi-Auth-User-Id`, `Ynison-Redirect-Ticket`, `Ynison-Session-Id`.
`Ynison-Device-Info` nested JSON `app_name`, `app_version`, `type`.
Redirect response `host`, `redirect_ticket`, `session_id`, `keep_alive_params`.
Keepalive observed `60/30`; fallback `20/20`.
PutYnisonState request/response structure listed above.
Actual My Wave reconfiguration observed through Rotor, not necessarily Ynison.

### Generated playlists in Yandex

Published `MarshalX` `playlists_personal` known IDs:

```text
daily       Плейлист дня
missedLikes Тайник
recentTracks Премьера
neverHeard  Дежавю
podcasts    Подкасты недели
origin      Плейлист с Алисой
```

Published `Playlist`, `GeneratedPlaylist`, `GeneratedPlaylistLandingBlock`, `Rotor`, `RotorSettings`, `RotorSettings2`, `restrictions`, `restrictions2`, `possibleValues`, `serializedSeed`, `idForFrom`, `madeFor`, `everPlayed`, `playCounter`, `generatedPlaylistType`, `playlistOfTheDay`.
Not verified in actual short My Wave capture.

---

## 7. Feasibility checklist per field

For each candidate field answer:

```text
1. Is there a real source? Navidrome / Player / Brain / external?
2. Can KumaFlow read it?
3. Which DB table/field receives it?
4. Is it preserved by API input normalization?
5. Does scorer read it?
6. Is it used in filtering, scoring, ordering, reason, or output?
7. Does player need it?
8. What test would fail if implementation is removed?
9. What test proves output really changes?
10. What happens when field is absent / null / unknown?
11. What happens on old clients?
12. Is migration needed?
13. Is source available on Navidrome, or must KumaFlow enrich/calculate?
```

### Example `contentWarning`

```text
Navidrome/OpenSubsonic or tags
    → read field
    → Track.content_warning
    → filter/score in wave_continue
    → API output
    → test explicit track excluded if needed
```

### Example `totalPlayedSeconds`

```text
KumaFlow Player
    → send totalPlayedSeconds
    → PlayEvent.listened_seconds
    → scorer uses it
    → test skip after 2s differs from skip after 60s
```

### Example `settingDiversity`

```text
Player choice favorite/discover/popular/default
    → wave_settings.characteristic / settingDiversity
    → session rebuild
    → scorer seeds + candidate filters
    → acceptedSeeds + idForFrom
    → test output really changes
```

### Example `fade`

```text
audio analysis or source metadata
    → TrackFeatures.fade
    → scorer/output transition instructions
    → player applies fade
    → test actual transition smoother
```

---

## 8. First item to dissect

### Point 1. Full event logging

Goal: make recommendations smarter and more accurate by giving scorer precise evidence, not just `play/skip/complete` + integer `position_sec`.

Currently:

```text
PlayEvent:
  track_id
  action
  position_sec integer
  hour
  day_of_week
  created_at

apply_delta:
  track_id
  action
  position_sec

recent_events:
  track_id
  action
  position_sec

RecommendationFeedback:
  source reason score rank served_at outcome position_sec duration_sec decided_at
```

Currently `recent_events` drops `totalPlayedSeconds`, `endPositionSeconds`, `trackLengthSeconds`, `timestamp`, `reason`, `changeReason`, `session_id`, `batch_id`, `play_id`, `context`, `from`, `source`, etc.
`PlayEvent.created_at` uses server time, not necessarily client event time.
`position_sec` semantic must be verified per action/player.
For `skip`, `rec_feedback` uses `position_sec` + `duration_sec` to classify `early_skip` vs `skipped`; `taste` uses `position_sec < 30` for early skip reward.
`session_drift` uses recent event `action`, `track_id`, `position_sec`; `score_candidates` receives normalized `recent_events`.
`RecommendationFeedback.mark_outcome` already upgrades `liked` / `disliked`, preserves `position_sec`, `duration_sec`, but does not accept richer fields.
`RecommendationFeedback` has no session linkage; dedup uses track + `OPEN_PENDING_HOURS`; repeated recommendations for same track can complicate attribution.
No event type `trackStarted`; `play` / `trackStarted` need mapping if coming from Rotor-style player.
No explicit `radioStarted`, `trackFinished`, `skip` aliases? `trackFinished` would need map to `complete`, `trackStarted` to `play`, `radioStarted` session marker.
No `incognito`, `child`, `allowExplicit`, `interactive` session flags.
No `event schema version`.

### If choose one concrete first slice

```text
add `listened_seconds`
```

Reason: currently cannot accurately distinguish skip after 2 seconds from skip after 60 seconds unless `position_sec` really means listened time. We must verify current player semantics first.

Chain:

```text
KumaFlow Player sends totalPlayedSeconds / listened_seconds
    ↓
Pydantic `EventsIn` currently accepts list[dict], no strip? verify
    ↓
`taste.record_events` currently reads only position_sec
    ↓
add parse + preserve `listened_seconds`
    ↓
`PlayEvent.listened_seconds` nullable + migration/schema patch
    ↓
`rec_feedback.mark_outcome` receives listened_seconds
    ↓
`classify_outcome` uses listened_seconds for early_skip/skipped/completed, not conflated end_position
    ↓
`taste.action_reward` uses listened_seconds for skip/play
    ↓
`session_drift` uses listened_seconds if available
    ↓
scorer `skip_risk` / recent events uses listened_seconds if available
    ↓
fallback to `position_sec` for old clients
    ↓
tests
```

### Minimum tests

```text
skip with listened_seconds=2 → early_skip
skip with listened_seconds=60 → skipped
skip with listened_seconds=120 → skipped / or completed threshold check
complete with listened_seconds=full → completed
old event only position_sec → old fallback
no fields → no crash
skip after 2s vs skip after 60s produce different score/reward
recommended source linked if session_id exists later
```

### Keep separate

```text
position_sec     current position or currently listened time? verify
listened_seconds total played seconds
end_position     where playback stopped
track_duration   total track length
started_at       event start
ended_at         event end
timestamp        client event time
created_at       server receipt time
```

### Why this is highest priority

KumaFlow can become more accurate **without Navidrome changes**. KumaFlow Player already knows `totalPlayedSeconds`; currently KumaFlow Brain can only infer from `position_sec`, if at all. Better evidence improves `taste`, `skip_model`, `session_drift`, `auto_tune`, `rec_feedback`, and future `score_breakdown`.

It is also safer than adding a new recommendation heuristic: first verify what happened, then tune what it means.
