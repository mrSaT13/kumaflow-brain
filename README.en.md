<div align="center">

<img src="web/public/app-icon.png" width="128" alt="KumaFlow Brain" />

# 🐻‍❄️ KumaFlow Brain

**Self-hosted music intelligence layer for your media server**

*Sonic analysis · CLAP semantic search · Smart recall · My Wave · Daily playlists*

[🇷🇺 Русский](README.md) · [🇬🇧 English](README.en.md)

[![CI](https://github.com/mrSaT13/kumaflow-brain/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/mrSaT13/kumaflow-brain/actions)
[![Backend](https://img.shields.io/badge/ghcr-backend-blue?logo=docker)](https://github.com/mrSaT13/kumaflow-brain/pkgs/container/kumaflow-brain-backend)
[![Web](https://img.shields.io/badge/ghcr-web-black?logo=docker)](https://github.com/mrSaT13/kumaflow-brain/pkgs/container/kumaflow-brain-web)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Python 3.11](https://img.shields.io/badge/python-3.11-blue?logo=python)](server/)
[![Next.js 14](https://img.shields.io/badge/Next.js-14-black?logo=next.js)](web/)
[![Version](https://img.shields.io/badge/version-0.5.0-blue)](CHANGELOG.md)

[🚀 Quick start](#-quick-start-in-5-minutes) · [✨ Features](#-features) · [🧪 Heavy features](#-heavy-features) · [📸 Screenshots](#-screenshots) · [🏗 Architecture](#-architecture) · [📖 API](#-api) · [🛠 Development](#-local-development) · [💬 Discussions](https://github.com/mrSaT13/kumaflow-brain/discussions)

</div>

> 🧩 **The KumaFlow ecosystem:** 🧠 **Brain** (this repository — server-side analysis and recommendations) + 🎵 **[KumaFlow Player](https://github.com/mrSaT13/kumaflow)** — desktop and web player (Windows · macOS · Linux · Docker, an Electron fork of Aonsoku with Vibe Similarity and Smart Auto-DJ) + 📱 **[KumaFlow Mobile](https://github.com/mrSaT13/KumaFlow_mobile)** — Flutter mobile client (Android · Windows · Linux: Subsonic/Navidrome, offline cache, My Wave, lyrics, Chromecast/DLNA).

---

> Indexes your **Navidrome / Jellyfin / Emby / Lyrion** library, runs real sonic analysis of audio files (tempo, key, energy, danceability, mood — powered by `librosa`), computes **CLAP embeddings for text and audio**, fetches lyrics, enriches metadata through **Yandex Music / Last.fm**, and generates per-user daily playlists — just like the desktop and mobile KumaFlow clients.

## ✨ Features

| | Feature |
|---|---|
| 🎧 | **Sonic analysis** — tempo, key, energy, danceability, mood. Files are read from the worker's disk (`/music`) or streamed from Navidrome via Subsonic `download` |
| 🔌 | **Media servers** — Navidrome, Jellyfin, Emby, Lyrion; Subsonic/OpenSubsonic, API key or username/password auth, connection testing and ID sync |
| 🔍 | **CLAP semantic search** — `Xenova/clap-htsat-unfused` quantized 512-dim (~165 MB, baked into the image): text embeddings, `embedding` mode or `keyword` fallback |
| 🎼 | **CLAP audio** — 512-dim embeddings of the sound itself: "sounds alike", audio similarity and wave recall. New tracks get embeddings during Sonic analysis; older tracks can be backfilled with one button |
| 🗣 | **Smart query resolver** — handles voice and text queries: tracks, albums and stations, fixes ASR mistakes, learns aliases, offers AI suggestions with confirmation (`/api/resolve/*`) |
| 🌊 | **My Wave** — dynamic queue via `POST /api/wave/continue` and a live queue on the `/wave` page: seeds, 9 activities, mood presets, temporary artist cooldowns, per-device slots, shared wave settings and `position_sec` handoff |
| 🧠 | **Smart Wave** — CLAP audio in scoring (librosa fallback when analysis is missing), session mood detection (a manual "mood pill" always wins), skip risk `<30s`, UCB-lite bandit (artist/genre/mood), wave shape "build-up → peak → fade" |
| 🧭 | **Recall (experiment)** — exact k-NN over the CLAP audio matrix in RAM (numpy, no HNSW/Voyager) plus co-occurrence from listening history. Candidates are promoted into the wave pool with priority. **Off by default** |
| 🎯 | **Ranker (experiment)** — GBDT on `rec_feedback`: skip probability and gentle queue reordering (`weight 0.25`). Training runs in the background and never blocks `/continue`. **Off by default** |
| ⚡ | **Warm batches (experiment)** — caches the next batch in Redis keyed by the last track: a hit returns the queue without recomputation. **Off by default** |
| 📻 | **Daily playlists** — cold start (`0.6 floor`), AI generator, wave orchestrator, `0 3 * * *` cron, keeps the last 7 editions per user |
| 🔔 | **Library Sync** — artist subscriptions and an event receiver for an external provider: "New releases", notifications, a full favorite-artists list, deletion tombstones, self-service tokens (`/api/me/tokens`) |
| 👤 | **Taste engine** — taste profile, history, collaborative recommendations, per-user era/depth tuning, artist listeners, client sync, encrypted Vault (Fernet), taste drift and Wrapped |
| 📊 | **Recommendation metrics** — early skips, completions, likes and dislikes, breakdown by day and user, pill-cohort lift comparison, fallback/no-signal |
| 📝 | **Lyrics** — LRCLIB (synced + plain, no token), cache, language detection for wave filtering |
| 🖼 | **Covers like the mobile client** — size-aware, `ETag` and `Cache-Control 7d`, LRU up to 2 GB, prefetch in batches of 8 |
| 🤖 | **AI providers** — Ollama (local/cloud), OpenAI-compatible, LM Studio, OpenCode Free; pull models from the UI and test the connection |
| 🌉 | **Metadata and enrichment** — MusicBrainz + Last.fm via the optional `:8001` bridge (stats, moods, charts, artist pages) and Yandex Music (taste/history import, charts, corrections) |
| 📡 | **Sonar** — local "what is playing now": audio fingerprints of the library (peak hashes, no external APIs). A client submits a recording (`POST /api/sonar/recognize`) and the server responds with a track (`external_id`). Enabled in Settings → Automation; fingerprints are collected in chunks. Also finds sound-alike duplicates and fills missing genre/year/album |
| 🧹 | **Reconcile and deduplication** — Navidrome ID sync after a rescan, duplicate merging by stable file path, plan and auto mode, fingerprints for identical files |
| 🩺 | **Administration** — scans and live logs, DB pool tuning from the web, idle transaction inspection, tokens and security, an About page with update checks and a changelog |
| 🧩 | **Hardware remote** — ESP32 + PCM5100A firmware for a kitchen remote (optional, `esp/` directory) |
| 💾 | **Nightly backups** — `pg_dump` into `./backups`, 14-day rotation |

Web UI (`:3000`): library · track · artists · wave · playlists · history · cold start · smart search · stats · scans · users · Wrapped · settings · experiments.

## 🧪 Heavy features

> **Recall · Ranker · Warm batches** are optional acceleration and quality improvements for the wave.
> All three are **off by default**. While the switches are off, the wave behaves exactly as before.
> Enable them manually in **Settings → Experiments** (`Настройки → Эксперименты`). The same page offers "Check readiness" (`Проверить готовность`), "CLAP test" (`Тест CLAP`), metrics and the "Retrain" / "Reload recall" buttons.

| Feature | What it does | When to enable |
|---|---|---|
| 🧭 **Recall** | Exact k-NN over the CLAP audio matrix plus co-occurrence from listening history. Candidates are promoted into the wave pool and keep their priority inside the scoring window | When `clap_audio` is populated. On 8 GB RAM use `k-NN 150`, `co-occurrence 100` (defaults are 300/200 for 16 GB) |
| 🎯 **Ranker** | Predicts skip probability and gently reorders the queue. Training runs in a background thread on the freshest `rec_feedback` rows | When there are **≥1500** labeled rows and **≥150** positives, with holdout AUC **≥0.55**. Otherwise it is a no-op and retries later |
| ⚡ **Warm batches** | Caches the next batch in Redis keyed by the **last** track (clients refill near the end of the queue). A hit returns the batch without recomputation | When recall is stable and metrics show `hit > miss`. Skips, dislikes and abandons always take the regular path |

**Memory.** The CLAP matrix takes ~150–180 MB per 80k tracks **per uvicorn worker** (the image runs 2), plus load spikes. On 8 GB enable one feature at a time and watch `docker stats`; on 16 GB it is comfortable.

<details>
<summary><b>🧪 How to enable and verify</b></summary>

<br/>

1. **Tasks & logs → CLAP text** (`Задачи и логи → CLAP текст`) — populate `clap_text` (search, discovery, AI playlists). Re-running resumes from where it stopped.
2. **Tasks & logs → CLAP audio** (`CLAP аудио`) — backfill `clap_audio` for tracks already processed by Sonic. This is CPU-heavy (audio decoding and ONNX); run it several times while the server is idle.
3. **Settings → Experiments → "Check readiness"** — coverage, CLAP, feedback, Redis and warnings, without loading the heavy matrix.
4. Enable one feature at a time: **Recall** → **Ranker** → **Warm**.
5. Watch the metrics: `matrix_rows`, `matrix_ram_mb`, `cooccur_pairs`, `hit/miss/put`, AUC and `reason`.

CLI:

```bash
docker compose exec backend python -m app.verify_recall          # light check
docker compose exec backend python -m app.verify_recall --full   # matrix/k-NN/co-occurrence/dataset (heavy)
```

Environment variables act as fallbacks: `RECALL_ENABLED`, `RANKER_ENABLED`, `WARM_BATCH_ENABLED`; the value stored from the web UI (AppSetting) takes precedence. `RANKER_DATASET_LIMIT` (default `40000`) controls how many recent feedback rows are used for training.

</details>

## 🔄 Continue on another device

One account — one listening session. With the brain connected on two clients, you can start a wave on a PC and continue from the same second on a phone (or the other way around).

- **Device slot.** Every client generates a stable `device` (UUID) and sends it in `POST /api/wave/publish`. Slots never overwrite each other: a phone and a PC can publish their queues at the same time.
- **What is published:** the queue from the current track (up to 100), `current_track_id`, `position_sec`, `duration_sec`, `paused`, `is_wave`, `playlist_name`, the `wave_settings` pills and the `radio_seed`. The desktop publishes on play/pause/seek/track change (5 s throttle); mobile publishes immediately on events plus a heartbeat every 15 s.
- **How to resume:** `GET /api/wave/resume?user_id=<id>&device=<slot>` returns the track, position, queue tail (up to 50), `stale`/`age_sec` and `devices[]`. Without `device` the freshest slot is used.
- **Device selector:** `GET /api/me/devices` lists every live slot with its name and `now_playing`; rename it in the web UI (`PUT /api/me/devices/{slot}`). `GET /api/wave/live?user_id=` returns the same snapshot for the `/wave` page.
- **Freshness:** a slot lives for 10 minutes. An expired slot is marked `stale=true` and is never resumed blindly; the position is clamped to the track duration.
- **Clients:** the desktop shows "Continue from …" on the wave card hover (30 s polling); mobile shows a hero card and auto-resumes on launch; the web `/wave` page only watches and switches slots.
- Without the brain there is no sync — each client plays its own local queue.

## 📸 Screenshots

| Playlists: cold start + AI mix + CLAP discoveries | Cold start: genres | Taste profile: genre cloud + top artists |
|---|---|---|
| ![Playlists](docs/screenshots/playlists.png) | ![Cold start](docs/screenshots/cold-start.png) | ![Taste](docs/screenshots/taste-cloud.png) |

## 🏗 Architecture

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

Recall, ranker and warm batches run inside `backend` (uvicorn) and are disabled by default. Warm batches use Redis as a cache; recall keeps the CLAP matrix in RAM.

| Service | Image | Purpose |
|---|---|---|
| `backend` | `ghcr.io/mrsat13/kumaflow-brain-backend:latest` | FastAPI + SQLAlchemy + RQ (Python 3.11) |
| `web` | `ghcr.io/mrsat13/kumaflow-brain-web:latest` | Next.js 14 App Router + TypeScript + Tailwind |
| `bridge` | `ghcr.io/mrsat13/kumaflow-brain-bridge:latest` | Metadata, `bridge` profile (optional) |
| `worker` / `worker-audio` / `worker-clap` / `scheduler` / `backup` | backend / postgres | RQ queues, audio analysis, CLAP embeddings, cron, backups |

Default ports: `3000` — web · `8000` — API · `8001` — bridge · `5432` — Postgres · `6379` — Redis · `4533` — Navidrome.

| Client | Platforms | Repository |
|---|---|---|
| 🎵 KumaFlow Player | Windows · macOS · Linux · web | [mrSaT13/kumaflow](https://github.com/mrSaT13/kumaflow) |
| 📱 KumaFlow Mobile | Android · Windows · Linux | [mrSaT13/KumaFlow_mobile](https://github.com/mrSaT13/KumaFlow_mobile) |
| 🧩 ESP32 remote | ESP32 + PCM5100A | [`esp/`](esp/) in this repository |

## 🚀 Quick start in 5 minutes

```bash
git clone https://github.com/mrSaT13/kumaflow-brain.git kumaflow && cd kumaflow
nano docker-compose.yml   # optional: NAVIDROME_URL (if not on this host), BRAIN_API_TOKEN (if exposed outside LAN)
docker compose pull && docker compose up -d
curl -s http://localhost:8000/api/health   # {"status":"ok"}
# If BRAIN_API_TOKEN is empty, the first-login code is printed in the log:
docker compose logs backend | grep BOOTSTRAP
```

Open: web — `http://<server>:3000` · API — `http://<server>:8000/api/health` · docs — `http://<server>:8000/api/docs`.

**A first run needs no edits.** The default configuration has no token, so the backend prints a one-time `BOOTSTRAP CODE` to the log, the web asks for it and creates an admin token for the browser. If your Navidrome is not on this host, set `NAVIDROME_URL`; if you expose the ports outside your LAN, also set `BRAIN_API_TOKEN` (`openssl rand -hex 32`) and use that token in the desktop and mobile clients. Existing installs that already have a token never see this step.

Upgrading to a new version uses the same two commands: `docker compose pull && docker compose up -d`.

<details>
<summary><b>🎧 Sonic analysis: how the worker reads mp3 files</b></summary>

<br/>

By default nothing has to be mounted: the worker streams each track from Navidrome via Subsonic `download` into a temporary file, extracts features with librosa and deletes the file. Slower, but works out of the box.

For speed, mount the same music folder used by Navidrome (read-only) into `worker` and `worker-audio` at the same `/music` path:

```yaml
environment:
  MUSIC_DIR: /music
volumes:
  - /path/to/music/on/host:/music:ro
```

Analysis processes every unanalyzed track (`ANALYSIS_MAX_TRACKS_PER_RUN=0` — all; `200` for the audio worker — in resumable chunks). Progress is shown in the task logs (Tasks & logs → logs).

</details>

<details>
<summary><b>🧠 CLAP out of the box: text and audio (baked into the image)</b></summary>

<br/>

The `Xenova/clap-htsat-unfused` quantized model (~165 MB) is baked into the backend image at build time — nothing to download, `worker-clap` starts immediately.

- **Text** (`clap_text`) — the meaning of titles and genres: semantic search, discovery, AI playlists, cold start. Populated with **Tasks & logs → CLAP text** (`POST /api/scan/clap`); commits every 100 tracks, re-running resumes from where it stopped.
- **Audio** (`clap_audio`) — the sound itself: wave recall and "sounds alike". New tracks get embeddings during Sonic analysis; older tracks can be backfilled with **CLAP audio** (`POST /api/scan/clap-audio`). CPU-heavy; run it when Sonic is not using the cores, and feel free to run it several times.
- **Self-test** — Settings → Experiments → **"CLAP test"** (`POST /api/analysis/clap-selftest`): flag, ONNX sessions, tokenizer and a real 512-dim vector.

Without the models, search falls back to `keyword` mode and the wave uses librosa features.

</details>

<details>
<summary><b>🌉 Optional: metadata bridge (MusicBrainz / Last.fm)</b></summary>

```bash
docker compose --profile bridge up -d
```

1. Open `http://<server>:3000/settings`
2. "Metadata bridge" section: URL `http://bridge:8001` → "Test bridge" → "Save"
3. `LASTFM_API_KEY` (https://www.last.fm/api/account/create) — in the `bridge` section of the compose file; without it the bridge uses MusicBrainz only

Check: `curl -s http://localhost:8001/api/bridge/health`

</details>

## 📖 API

Full specification: `http://<server>:8000/api/docs`. Key endpoints:

| Group | Endpoints |
|---|---|
| 🌊 Wave | `POST /api/wave/continue` (CLAP + auto mood + skip risk + UCB) · `GET /api/wave/options` · `GET /api/wave/seeds` · `POST /api/wave/preset` · `POST /api/wave/publish` · `GET /api/wave/live?user_id=` · `GET /api/wave/resume` · `GET/PUT/POST /api/wave/settings` · `GET /api/wave/feedback` · `GET/POST/DELETE /api/wave/seed` |
| 🗣 Smart search | `POST /api/resolve/query` · `POST /api/resolve/confirm` · `POST /api/resolve/suggest` · `POST /api/resolve/decide` · `GET /api/resolve/suggestions` · `GET/DELETE /api/resolve/aliases` · `POST /api/resolve/import` · `GET /api/resolve/misses` |
| 🔔 Library Sync | `POST /api/library-sync/events` · `GET/POST /api/library-sync/config` · `POST /api/library-sync/config/test` · `GET/POST/DELETE /api/library-sync/subscriptions` · `GET /api/users/{id}/favorite-artists` · `POST /api/users/{id}/sync-from-mobile` |
| 🧪 Heavy features | `GET/PUT /api/settings/heavy` · `POST /api/settings/heavy/ranker/train` · `POST /api/settings/heavy/recall/reload` · `GET /api/settings/heavy/verify` |
| 👤 Users | `POST /api/users/` · `POST /api/users/by-credentials` · `POST /api/users/{id}/events` · `POST /api/users/{id}/rate` · `POST /api/users/{id}/ban-artist` · `POST /api/users/{id}/cooldown-artist` · `GET /api/users/{id}/profile` · `GET /api/users/{id}/wrapped` |
| 📻 Playlists | `POST /api/playlists/generate-daily` · `POST /api/playlists/my-wave` · `POST /api/playlists/weekly-discovery` · `POST /api/playlists/ai-generate` · `GET /api/analysis/cold-start?user_id=&n=30` |
| 🔍 Analysis | `POST /api/analysis/search-by-text` (`embedding`/`keyword`) · `POST /api/analysis/clap-selftest` · `POST /api/scan/clap` · `POST /api/scan/clap-audio` |
| 📈 Metrics | `GET /api/rec-metrics` · `GET /api/status/skip-model` · `GET /api/status/updates` · `POST /api/status/updates/check` |
| 📚 Library | `/api/library/*` (overview, artists, similar, duplicates, dedup-settings) · `/api/tracks/*` · `/api/covers/*` · `/api/lyrics/*` · `/api/collab/*` · `/api/cron` · `/api/me/tokens` · `/api/settings/*` |
| 📡 Sonar | `POST /api/sonar/recognize` (`audio` field, up to 10 MB) · `GET /api/sonar/` (coverage) · `POST /api/sonar/enroll?limit=` · `GET /api/sonar/duplicates` · `POST /api/sonar/enrich` |

## 🛠 Local development

**Backend** (sqlite by default, Postgres not required):

```bash
cd server
python -m venv .venv && .\.venv\Scripts\Activate.ps1  # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
# in a second terminal:
python -m app.workers.rq_worker
```

**Frontend:**

```bash
cd web
npm install
npm run dev    # http://localhost:3000
```

**Everything in Docker from source:**

```bash
cp server/.env.example server/.env
cd deploy && docker compose up -d --build
```

### Structure

```
.
├── docker-compose.yml        # DEPLOYMENT: prebuilt GHCR images (no build)
├── .env.example              # reference of env vars (the root compose does not read it)
├── deploy/
│   ├── docker-compose.yml    # local development: build from source
│   ├── Dockerfile.server     # backend + workers
│   └── Dockerfile.web        # frontend
├── server/                   # FastAPI + SQLAlchemy + RQ (Python 3.11)
│   ├── app/api/resolve.py          # smart query resolver and aliases
│   ├── app/api/library_sync.py     # Library Sync subscriptions and events
│   ├── app/services/recall.py      # k-NN over CLAP audio + co-occurrence
│   ├── app/services/ranker.py      # GBDT on rec_feedback
│   ├── app/services/warm_batch.py  # warm batches in Redis
│   └── app/verify_recall.py        # readiness CLI
├── web/                      # Next.js 14 + TypeScript + TailwindCSS
├── bridge/                   # metadata bridge (MusicBrainz / Last.fm)
├── esp/                      # ESP32 remote firmware
└── .github/workflows/docker-publish.yml  # CI: build and publish images to GHCR
```

### Environment variables

| File | Purpose |
|---|---|
| `.env` (root) | not read by the root `docker-compose.yml` — set values directly in the compose file |
| `server/.env` | local run without Docker |
| `web/.env.local` | local `npm run dev` (usually not needed — `/api → backend` proxy is built in) |

Key variables: `MUTAGEN_WRITEBACK` · `YANDEX_MUSIC_TOKEN/THROTTLE` · `CLAP_ENABLED` · `CLAP_AUDIO_ENABLED` (CLAP in the wave, weight `0.08`) · `ANALYSIS_MAX_TRACKS_PER_RUN=0` · `TASTE_VAULT_KEY` · `BRAIN_API_TOKEN`. In containers Postgres is forced (`DB_URL_OVERRIDE=""`); sqlite is not used in Docker.

Heavy features: `RECALL_ENABLED` · `RANKER_ENABLED` · `WARM_BATCH_ENABLED` are fallbacks only; a value saved in **Settings → Experiments** (AppSetting) takes precedence, and everything is off by default. `RANKER_DATASET_LIMIT` (default `40000`) controls how many recent feedback rows are used for training.

### Useful commands

```bash
docker compose logs -f backend worker web   # logs
docker compose ps                           # status
docker compose down                         # stop (volume data is preserved)
docker compose down -v                      # stop AND delete data (careful!)

# heavy feature readiness
docker compose exec backend python -m app.verify_recall
docker compose exec backend python -m app.verify_recall --full

# embedding coverage
docker compose exec postgres psql -U kumaflow -d kumaflow \
  -c "select model, count(*) from track_embeddings group by model;"
```

## 📄 License

Copyright (C) 2026 mrSaT13.

Licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see [LICENSE](LICENSE).
