export type Track = {
  id: string;
  title: string;
  artist_name?: string;
  album_name?: string;
  genre?: string;
  duration_sec?: number;
  year?: number;
  cover_art_id?: string;
  play_count?: number;
  rating?: number;
  starred?: boolean;
  last_played_at?: string | null;
  server_id?: string | null;
  source?: "navidrome" | "disk" | "demo" | string;
};

/** Метаданные артиста, синхронизированные с KumaFlow Bridge. */
export type BridgeArtistMeta = {
  name: string;
  name_key: string;
  source: string;
  mbid?: string;
  country?: string;
  artist_type?: string;
  tags: string[];
  mood_tags: string[];
  similar_artists: string[];
  bio_summary?: string;
  lastfm_url?: string;
  cover_url?: string;
  listeners?: number;
  playcount?: number;
  image_url?: string;
  mood?: { valence?: number | null; energy?: number | null; label?: string };
  synced_at?: string | null;
  stale?: boolean;
};

export type ChartArtist = {
  name: string; playcount?: string | number; listeners?: string | number;
  mbid?: string; url?: string; image_url?: string;
};

export type TrackDetail = Track & {
  features?: Record<string, number | string | null>;
  moods?: string[];
  mood_vector?: Record<string, unknown>;
  lyrics?: { provider: string; text: string; language?: string; source_url?: string } | null;
  metadata?: Record<string, Record<string, unknown>>;
  artist_metadata?: BridgeArtistMeta | null;
  cluster?: { id: number; algorithm: string } | null;
};

export type ScanRun = {
  id: string;
  phase: string;
  status: "queued" | "running" | "success" | "partial" | "failure";
  total_items: number;
  processed_items: number;
  started_at: string;
  finished_at?: string | null;
  error?: string | null;
  job_id?: string | null;
  cancellable?: boolean;
  chained_from?: string | null;
  /** Сколько пачек автопродолжения свёрнуто в эту строку истории. */
  batches?: number;
  chain_root?: string;
  /** Итог фоновой задачи (например, перелива дублей). */
  result?: RunResult | null;
};

export type RunResult = {
  groups?: number;
  groups_done?: number;
  tracks_to_merge?: number;
  tracks_merged?: number;
  features_moved?: number;
  failed?: number;
  stopped?: boolean;
};

/** План перелива локальных дублей в Navidrome-треки (dry_run=true). */
export type RecannonicalizePlan = {
  dry_run: true;
  groups: number;
  recannonicalize: number;
  drop_local: number;
  same_file: number;
  tracks_to_merge: number;
  features_to_move: number;
  by_tier: Record<string, number>;
  needs_review: number;
  review_sample: {
    title?: string | null;
    artist_name?: string | null;
    local_dur?: number | null;
    nav_dur?: number | null;
    tier?: string | null;
    reason?: string | null;
  }[];
  local_orphans: number;
  unmatchable: number;
  unmatchable_samples: { id: string; title?: string | null; artist_name?: string | null }[];
  plan: {
    key?: string;
    title?: string | null;
    artist_name?: string | null;
    tier?: string | null;
    action?: string | null;
    keep_id?: string;
    drop_ids?: string[];
    drop_count?: number;
    features_moving?: number;
  }[];
  note?: string;
};

/** Ответ запуска фоновой задачи перелива (dry_run=false) или плана (dry_run=true). */
export type RecannonicalizeQueued = {
  queued: boolean;
  dry_run: boolean;
  run_id: string;
  phase: string;
  status?: string;
  total_items?: number;
};

export type LogLine = {
  id: string;
  level: "info" | "warn" | "error" | string;
  message: string;
  created_at: string;
};

export type DatabasePoolConfig = {
  pool_size: number;
  max_overflow: number;
  pool_timeout: number;
  /** Потолок pool_size + max_overflow на процесс; 0 = без веб-потолка. */
  max_total?: number;
};

export type DatabasePoolPoolStatus = {
  status?: string;
  pool_type?: string;
  size?: number | null;
  checkedin?: number | null;
  checkedout?: number | null;
  overflow?: number | null;
  total_connections?: number | null;
};

export type DatabasePoolSettings = DatabasePoolConfig & {
  ok: boolean;
  configured?: DatabasePoolConfig;
  active?: DatabasePoolConfig;
  saved?: Partial<DatabasePoolConfig>;
  env_defaults?: DatabasePoolConfig;
  /** Потолок pool_size + max_overflow на один процесс (DB_POOL_MAX_TOTAL). */
  max_total?: number | null;
  max_total_env?: number | null;
  max_total_saved?: number | null;
  /** idle_in_transaction_session_timeout из env (мс), применяется к новым соединениям. */
  idle_in_tx_timeout_ms?: number | null;
  capped?: boolean;
  sources?: Record<string, string>;
  env_vars?: Record<string, string>;
  pool?: DatabasePoolPoolStatus;
  pool_settings_supported?: boolean;
  scope?: string;
  sync_interval_seconds?: number;
};

export type HeavyFeatureGroup = {
  available: boolean;
  enabled: boolean;
  error?: string;
  flags?: Record<string, unknown>;
  metrics?: Record<string, unknown> | null;
  training?: boolean;
  model_in_memory?: boolean;
  /** 0.5.17.2: модель обучена (в памяти или сохранена в БД) — можно включать. */
  model_trained?: boolean;
  matrix_rows?: number;
  matrix_ram_mb?: number;
  matrix_load_ms?: number | null;
  matrix_loading?: boolean;
  cooccur_items?: number;
  cooccur_pairs?: number;
  cooccur_loading?: boolean;
  playable_ids?: number;
  stats?: Record<string, number>;
  ttl_sec?: number;
  max_concurrency?: number;
  dry_run_unsupported?: boolean;
};

export type HeavyTagsGroup = HeavyFeatureGroup & {
  prompt_count?: number;
  prompt_ready?: boolean;
  prompt_error?: string;
  embeddings?: number;
  tagged?: number;
  coverage_pct?: number;
  avg_tags?: number;
  running?: boolean;
  last?: Record<string, unknown> | null;
  categories?: Record<string, number>;
  index_rows?: number;
};

export type HeavyFeatures = {
  ok: boolean;
  defaults_off: boolean;
  recall: HeavyFeatureGroup;
  ranker: HeavyFeatureGroup;
  warm: HeavyFeatureGroup;
  /** 0.5.17: zero-shot CLAP-теги (жанр/настроение/инструменты/вокал/энергия/эпоха). */
  tags?: HeavyTagsGroup;
};

export type WarmProgress = {
  /** 0..1 — доля прогрева от холодной волны к тёплой. */
  ramp: number;
  effective_likes: number;
  real_likes: number;
  onboarding_likes: number;
  threshold: number;
  onboarding_weight: number;
  stage: "cold" | "warming" | "warm" | string;
};

export type ClapSelftest = {
  available: boolean;
  audio_available: boolean;
  session: boolean;
  tokenizer: boolean;
  audio_session: boolean;
  ok: boolean;
  dim: number;
  error?: string;
};

export type HeavyVerify = {
  ok: boolean;
  tracks: { total: number; analyzed: number; skipped?: number; analyzed_pct: number };
  embeddings: Record<string, number>;
  clap: { model: string; count: number; coverage_pct: number; text_count: number; text_coverage_pct: number; ram_mb_est: number };
  feedback: {
    total: number;
    decided: number;
    by_outcome: Record<string, number>;
    ranker_ready: boolean;
    ranker_min_rows: number;
    ranker_min_pos: number;
  };
  redis: { ok: boolean; ping_ms?: number; error?: string };
  /** 0.5.17: состояние zero-shot CLAP-тегов. */
  tags?: {
    model?: string; prompt_count?: number; prompt_ready?: boolean;
    prompt_error?: string; embeddings?: number; tagged?: number;
    coverage_pct?: number; avg_tags?: number; running?: boolean;
    last?: Record<string, unknown> | null; error?: string;
    categories?: Record<string, number>;
  };
  warnings: string[];
};

export type ClapMultiwinStatus = {
  ok: boolean;
  total?: number;
  windowed?: number;
  pending?: number;
  coverage_pct?: number;
  windows?: number;
  running?: boolean;
  started_at?: string | null;
  finished_at?: string | null;
  error?: string;
  last?: Record<string, unknown> | null;
};

export type WaveReplayChannelMetrics = Record<string, number>;

export type WaveReplayResult = {
  version?: string;
  generated_at?: string;
  sessions_evaluated?: number;
  users_evaluated?: number;
  best_channel?: string | null;
  channels?: Record<string, WaveReplayChannelMetrics>;
  params?: Record<string, unknown>;
  delta_vs_baseline?: Record<string, WaveReplayChannelMetrics>;
};

export type WaveReplayStatus = {
  ok: boolean;
  running: boolean;
  started_at?: string | null;
  finished_at?: string | null;
  error?: string;
  params?: Record<string, unknown>;
  last?: WaveReplayResult | null;
  has_baseline?: boolean;
  baseline?: {
    generated_at?: string;
    channels?: Record<string, WaveReplayChannelMetrics>;
    sessions_evaluated?: number;
    users_evaluated?: number;
    params?: Record<string, unknown>;
  } | null;
  delta?: Record<string, WaveReplayChannelMetrics> | null;
};

export type DatabasePoolIdleTransaction = {
  pid?: number;
  usename?: string | null;
  application_name?: string | null;
  client_addr?: string | null;
  state?: string | null;
  xact_age_seconds?: number | null;
  idle_age_seconds?: number | null;
  query_start?: string | null;
  wait_event_type?: string | null;
  wait_event?: string | null;
  query?: string | null;
};

export type DatabasePoolIdleLock = {
  pid?: number;
  locktype?: string;
  relation?: string | null;
  mode?: string;
  granted?: boolean;
};

export type DatabasePoolBlocked = {
  blocked_pid?: number;
  blocked_query?: string;
  blocking_pids?: number[];
  wait_event_type?: string | null;
  wait_event?: string | null;
  wait_seconds?: number | null;
};

export type DatabasePoolCheck = {
  ok: boolean;
  database: {
    connected: boolean;
    max_connections?: number;
    total_connections?: number;
    active_connections?: number;
    idle_connections?: number;
    idle_in_transaction?: number;
    idle_in_transaction_aborted?: number;
    idle_in_transaction_total?: number;
    idle_in_transaction_details?: DatabasePoolIdleTransaction[];
    idle_in_transaction_locks?: DatabasePoolIdleLock[];
    blocked?: DatabasePoolBlocked[];
    per_worker_capacity?: number;
    by_state?: Record<string, number>;
    error?: string;
    error_type?: string;
  };
  pool?: DatabasePoolPoolStatus;
  pool_settings_supported?: boolean;
  warnings?: string[];
};

/** Результат авто-выгрузки плейлиста в Navidrome (тумблер в Настройки → Автоматизация).
 *  `ok: false` с `error` = пуш не прошёл; `pushed: false` без push = тумблер выключен. */
export type PushResult = {
  ok: boolean;
  navidrome_id?: string;
  exported?: number;
  skipped?: number;
  error?: string;
};

/** Счётчики показов и исходов (общие для групп). */
type WaveFeedbackRates = {
  served: number;
  decided?: number;
  early_skip: number;
  completed: number;
  liked: number;
  early_skip_rate?: number;
  completion_rate?: number;
  like_rate?: number;
  no_signal?: number;
  fallback_share?: number;
  reliable?: boolean;
  noise_warnings?: string[];
};

/** Сводка метрик волны (server/app/services/rec_feedback.py). */
export type WaveFeedback = {
  ok: boolean;
  days: number;
  source: string | null;
  served: number;
  decided: number;
  pending: number;
  counts: Record<string, number>;
  early_skip_rate: number;
  skip_rate: number;
  completion_rate: number;
  like_rate: number;
  avg_early_skip_sec: number | null;
  by_source: (WaveFeedbackRates & { source: string })[];
  by_reason: (WaveFeedbackRates & { reason: string })[];
  by_reason_code?: (WaveFeedbackRates & { key: string })[];
  by_setting?: Record<string, (WaveFeedbackRates & { key: string })[]>;
  by_component?: {
    component: string;
    n_pos: number;
    n_neg: number;
    positive_avg: number;
    negative_avg: number;
    lift: number;
  }[];
  by_fallback?: (WaveFeedbackRates & { key: string })[];
  by_score: { bucket: string; served: number; early_skip_rate: number; completion_rate: number; like_rate: number }[];
  comparison?: {
    min_decided: number;
    reliable_decided: number;
    note: string;
    by_value?: Record<string, {
      value: string;
      served: number;
      decided: number;
      early_skip_rate: number;
      completion_rate: number;
      like_rate: number;
      avg_listened_sec: number | null;
      fallback_share: number;
      novelty_avg: number | null;
      reliable: boolean;
    }[]>;
    pairs?: {
      setting: string;
      a: string;
      b: string;
      decided_a: number;
      decided_b: number;
      early_skip_delta: number;
      completion_delta: number;
      like_delta: number;
      listened_delta_sec: number;
      reliable: boolean;
    }[];
  };
};

/** Точка продолжения прослушивания с другого устройства. */
export type WaveResume = {
  ok: boolean;
  available: boolean;
  stale: boolean;
  age_sec: number | null;
  device: string | null;
  device_id?: string | null;
  devices?: { device_id: string; device: string | null; age_sec: number; queue_len: number; paused: boolean }[];
  paused: boolean;
  reason?: string;
  track: {
    track_id: string; title: string; artist_name: string; album_name: string;
    cover_art_id: string | null; external_id: string | null; duration_sec: number | null;
  } | null;
  position_sec: number | null;
  position_ratio: number | null;
  queue: string[];
};

/** Крон-задача с полями наблюдаемости: что с последним запуском. */
export type CronJob = {
  id: string;
  name: string;
  kind: string;
  cron_expr: string;
  enabled: boolean;
  last_run_at?: string | null;
  last_status?: "ok" | "error" | "running" | null;
  last_error?: string | null;
  last_started_at?: string | null;
  last_finished_at?: string | null;
  next_run_at?: string | null;
  run_count?: number;
  fail_count?: number;
};

export type Playlist = {
  id: string;
  name: string;
  comment?: string | null;
  external_id?: string | null;
  in_navidrome?: boolean;
  is_public: boolean;
  is_auto_generated: boolean;
  is_hidden?: boolean;
  generated_for_date?: string | null;
  track_count: number;
  created_at: string;
  owner_user_id?: string | null;
  owner_username?: string | null;
};

export type PlaylistTrackDetail = Track & {
  position: number;
  mood?: string[];
  musical_key?: string | null;
  energy?: number | null;
  similarity?: number | null;
};

export type MediaUser = {
  id: string;
  external_id: string;
  username: string;
  is_admin: boolean;
  last_seen_at?: string | null;
};

export type ArtistEntry = {
  name: string;
  track_count: number;
  top_genres: string[];
  cover_track_id?: string | null;
  cover_art_id?: string | null;
  bridge_tags?: string[];
  bridge_bio?: string;
  bridge_similar?: string[];
  bridge_synced_at?: string | null;
};

const BASE = process.env.NEXT_PUBLIC_KUMAFLOW_API ?? "";

const TOKEN_KEY = "kumaflow_api_token";

export function getBrowserToken(): string {
  try {
    return localStorage.getItem(TOKEN_KEY) ?? "";
  } catch {
    return "";
  }
}

export function setBrowserToken(v: string) {
  try {
    if (v) localStorage.setItem(TOKEN_KEY, v);
    else localStorage.removeItem(TOKEN_KEY);
  } catch { /* приватный режим */ }
}

function authHeaders(): Record<string, string> {
  const t = getBrowserToken().trim();
  return t ? { authorization: `Bearer ${t}` } : {};
}

// Сколько ждём ответа, прежде чем сказать «сервис не отвечает».
// Раньше запрос висел до бесконечности и падал сырым
// «NetworkError when attempting to fetch resource» — невозможно было понять,
// backend это упал, перезапускается или просто не слушает.
// Долгие AI-эндпоинты (генерация плейлистов и т.п.) передают timeoutMs явно.
const HTTP_TIMEOUT_MS = 30000;
// Разбор источников (source-report) и план перелива (dry_run) читают всю
// библиотеку и на 150k треков/i3 могут считаться минутами — это read-only,
// поэтому ждём до 5 минут. Сам перелив (dry_run=false) уходит в фоновую
// задачу и отвечает сразу.
const RECANON_PLAN_TIMEOUT_MS = 300000;

async function http<T>(path: string, init?: RequestInit & { timeoutMs?: number }): Promise<T> {
  const timeoutMs = init?.timeoutMs ?? HTTP_TIMEOUT_MS;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  let res: Response;
  try {
    res = await fetch(`${BASE}${path}`, {
      ...init,
      signal: ctrl.signal,
      headers: { "content-type": "application/json", ...authHeaders(), ...(init?.headers ?? {}) },
      cache: "no-store",
    });
  } catch (e: unknown) {
    const aborted = e instanceof DOMException && e.name === "AbortError";
    throw new Error(
      aborted
        ? `Сервер не ответил за ${timeoutMs / 1000} c (${path}). Проверь, что backend запущен: docker compose ps backend`
        : `Сервер недоступен (${path}). Проверь, что backend запущен и доступен: docker compose ps backend, docker compose logs backend --tail=50`,
    );
  } finally {
    clearTimeout(timer);
  }
  if (res.status === 401) {
    // Токен мёртв (удалён/выключен в Токенах, база снесена, либо он от
    // другого backend) — хранить труп нельзя: чистим и просим LoginGate
    // перепроверить whoami, чтобы показать окно входа вместо вечных 401.
    // 403 НЕ трогаем: токен жив, просто не хватает скоупа (например,
    // не-админ дёрнул admin-эндпоинт) — разлогинивать тут нельзя.
    setBrowserToken("");
    try {
      window.dispatchEvent(new Event("kumaflow:unauthorized"));
    } catch { /* SSR */ }
  }
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    // backend обычно отдаёт JSON {ok:false,error} или {detail} — показываем его, а не HTML
    try {
      const j = JSON.parse(text);
      const msg = (j as { error?: string; detail?: string }).error ?? (j as { detail?: string }).detail ?? text;
      throw new Error(`${res.status}: ${String(msg).slice(0, 400)}`);
    } catch (e) {
      if (e instanceof Error && /^\d+:/.test(e.message)) throw e;
      throw new Error(`${res.status}: ${text.slice(0, 200)}`);
    }
  }
  return res.json() as Promise<T>;
}

export const api = {
  health: () => http<{ status: string }>("/api/health"),
  version: () => http<{ name: string; version: string; env?: string; tz?: string; utc_offset_sec?: number; now?: string }>("/api/version"),
  updates: () => http<{ ok: boolean; current: string; changelog: string; changelog_source?: string }>("/api/updates"),
  checkUpdates: () => http<{ ok: boolean; current: string; latest: string | null; update_available: boolean; notified?: boolean; note?: string }>(`/api/updates/check`, { method: "POST" }),

  overview: () =>
    http<{
      tracks: number;
      albums: number;
      artists: number;
      users: number;
      servers: number;
      active_server?: string | null;
      disk_tracks?: number;
      navidrome_tracks?: number;
      analyzed_tracks?: number;
      skipped_tracks?: number;
      pending_analysis?: number;
      clap_text_tracks?: number;
      clap_audio_tracks?: number;
      feedback_total?: number;
      feedback_decided?: number;
      feedback_early_skip?: number;
      ranker_ready?: boolean;
    }>("/api/library/overview"),
  servers: () =>
    http<{ servers: { id: string; type: string; name: string; url: string; enabled: boolean }[] }>(
      "/api/library/servers",
    ),
  genres: () => http<{ genres: string[] }>("/api/library/genres"),
  moods: () => http<{ moods: { name: string; count: number }[] }>("/api/library/moods"),
  countries: () => http<{ countries: { code: string; artists: number }[] }>("/api/library/countries"),
  libraryHealth: () =>
    http<{
      ok: boolean; total: number; low_bitrate: number; no_cover: number;
      no_lyrics: number; not_analyzed: number; no_genre: number;
      duplicate_groups: number; duplicate_tracks: number;
      samples: { low_bitrate: { track_id: string; title: string; artist_name?: string }[]; no_lyrics: { track_id: string; title: string; artist_name?: string }[] };
    }>(`/api/library/health`),
  artists: (params: { q?: string; genre?: string[]; limit?: number; offset?: number }) => {
    const qs = new URLSearchParams();
    if (params.q) qs.set("q", params.q);
    (params.genre ?? []).forEach((g) => qs.append("genre", g));
    if (params.limit) qs.set("limit", String(params.limit));
    if (params.offset) qs.set("offset", String(params.offset));
    const s = qs.toString();
    return http<{ items: ArtistEntry[]; total: number; limit: number; offset: number }>(
      `/api/library/artists${s ? `?${s}` : ""}`,
    );
  },
  artistDetails: (name: string) =>
    http<{
      ok: boolean; name: string; in_library: boolean;
      entry?: ArtistEntry; track_count: number;
      stats: { tracks?: number; plays?: number; likes?: number; albums?: number; last_played?: string };
      tracks: { track_id: string; title: string; album_name: string; genre: string; year?: number; plays: number; cover_art_id: string }[];
      albums: { external_id: string; title: string; year?: number; genre: string; cover_art_id: string }[];
      genres: { name: string; count: number }[];
      bridge: BridgeArtistMeta | null;
      similar: { name: string; track_count: number; from_bridge: boolean; bridge_synced_at?: string | null }[];
      error?: string;
    }>(`/api/library/artist?name=${encodeURIComponent(name)}`),
  similarArtists: (name: string, limit = 6) =>
    http<{ items: ArtistEntry[]; server_used: boolean }>(`/api/library/artists/similar?name=${encodeURIComponent(name)}&limit=${limit}`),
  seedTaste: (userId: string, body: { genres: string[]; artists: string[]; track_ids?: string[] }) =>
    http<{ ok: boolean; favorites_added: number; history_added: number; favorites_total: number; error?: string }>(
      `/api/users/${userId}/seed-taste`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  listTracks: (params: Record<string, string | number | undefined>) => {
    const qs = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v !== undefined) as [string, string][],
    ).toString();
    return http<{ items: Track[]; total: number; limit: number; offset: number }>(
      `/api/tracks/${qs ? `?${qs}` : ""}`,
    );
  },
  getTrack: (id: string) => http<TrackDetail>(`/api/tracks/${id}`),
  analyzeTrack: (id: string) =>
    http<{ queued: boolean; run_id: string; job_id: string }>(`/api/tracks/${id}/analyze`, { method: "POST" }),
  fetchTrackLyrics: (id: string) =>
    http<{ ok: boolean; error?: string }>(`/api/tracks/${id}/lyrics`, { method: "POST" }),
  trackCoverUrl: (id: string, size: number = 300) => {
    const t = getBrowserToken().trim();
    return `/api/covers/track/${id}?size=${size}${t ? `&token=${encodeURIComponent(t)}` : ""}`;
  },
  coverUrl: (coverId: string, size: number = 300) => {
    const t = getBrowserToken().trim();
    return `/api/covers/${encodeURIComponent(coverId)}?size=${size}${t ? `&token=${encodeURIComponent(t)}` : ""}`;
  },
  prefetchCovers: (artist_ids?: string[]) => http<{ fetched: number }>(`/api/covers/prefetch`, { method: "POST", body: JSON.stringify({ artist_ids: artist_ids ?? [] }) }),
  // yandex + ai + clap
  getYandexConfig: () => http<{ token: string; enabled: boolean; has_token: boolean }>(`/api/yandex/config`),
  saveYandexConfig: (p: Record<string, unknown>) => http<unknown>(`/api/yandex/config`, { method: "POST", body: JSON.stringify(p) }),
  testYandex: (p?: Record<string, unknown>) => http<{ ok: boolean; result?: unknown; error?: string }>(`/api/yandex/test`, { method: "POST", body: JSON.stringify(p ?? {}) }),
  yandexUserTokenSave: (user_id: string, token: string) =>
    http<{ ok: boolean; login?: string | null; error?: string }>(`/api/yandex/user-token`, { method: "POST", body: JSON.stringify({ user_id, token }) }),
  yandexUserTokenStatus: (user_id: string) =>
    http<{ ok: boolean; stored: boolean }>(`/api/yandex/user-token-status?user_id=${encodeURIComponent(user_id)}`),
  yandexUserTokenForget: (user_id: string) =>
    http<{ ok: boolean }>(`/api/yandex/user-token?user_id=${encodeURIComponent(user_id)}`, { method: "DELETE" }),
  yandexImportSettings: () =>
    http<{ ok: boolean; settings: { history_enabled: boolean; charts_enabled: boolean } }>(`/api/yandex/import-settings`),
  saveYandexImportSettings: (body: { history_enabled?: boolean; charts_enabled?: boolean; corrections_enabled?: boolean }) =>
    http<{ ok: boolean; settings: { history_enabled: boolean; charts_enabled: boolean } }>(`/api/yandex/import-settings`, { method: "PUT", body: JSON.stringify(body) }),
  yandexImportTaste: (user_id: string) =>
    http<{ ok: boolean; error?: string; [k: string]: unknown }>(`/api/yandex/import-taste`, { method: "POST", body: JSON.stringify({ user_id }) }),
  yandexImportHistory: (user_id: string, limit = 300) =>
    http<{ ok: boolean; error?: string; [k: string]: unknown }>(`/api/yandex/import-history`, { method: "POST", body: JSON.stringify({ user_id, limit }) }),
  yandexChartsRefresh: () =>
    http<{ ok: boolean; error?: string; tracks?: number; fetched_at?: string }>(`/api/yandex/charts/refresh`, { method: "POST" }),
  yandexCharts: () =>
    http<{ ok: boolean; fetched_at?: string | null; total: number; in_library: number; tracks: { artist?: string; title?: string; origin?: string; track_id?: string }[] }>(`/api/yandex/charts`),
  yandexCorrections: (limit = 50, offset = 0) =>
    http<{ ok: boolean; total: number; items: { track_id: string; title: string; artist_name?: string; album_name?: string | null; corrected: Record<string, [unknown, unknown]>; fetched_at?: string | null }[] }>(
      `/api/yandex/corrections?limit=${limit}&offset=${offset}`),
  yandexRevertCorrection: (track_id: string, fields?: string[]) =>
    http<{ ok: boolean; error?: string; restored?: Record<string, [unknown, unknown]> }>(
      `/api/yandex/corrections/revert`, { method: "POST", body: JSON.stringify({ track_id, fields }) }),
  yandexTrackMeta: (track_id: string) =>
    http<{ items: { source: string; data: Record<string, unknown>; fetched_at?: string | null }[] }>(`/api/yandex/track/${track_id}`),
  aiPull: (p?: Record<string, unknown>) => http<{ ok: boolean; error?: string; model?: string }>(`/api/settings/ai/pull`, { method: "POST", body: JSON.stringify(p ?? {}) }),
  recommendByTrack: (id: string) => http<{ items: Track[] }>(`/api/analysis/recommend/by-track/${id}`),
  coldStart: (n = 30) => http<{
    tracks: string[]; items: Track[];
    steps: { step: number; name: string; items: number }[];
    bridge_sources?: { artist_tags: number; track_moods: number };
  }>(`/api/analysis/cold-start?n=${n}`),

  startLibraryScan: () => http<{ queued: boolean; run_id: string }>(`/api/scan/library`, { method: "POST" }),
  startReconcile: () => http<{ queued: boolean; run_id: string }>(`/api/scan/reconcile`, { method: "POST" }),
  startAnalysis: (limit = 0, force = false) => http<{ queued: boolean; run_id: string }>(`/api/scan/analysis${limit || force ? `?limit=${limit}${force ? "&force=true" : ""}` : ""}`, { method: "POST" }),
  startLyrics: () => http<{ queued: boolean; run_id: string }>(`/api/scan/lyrics`, { method: "POST" }),
  startClusters: () => http<{ queued: boolean; run_id: string }>(`/api/scan/clusters`, { method: "POST" }),
  startCollab: () => http<{ queued: boolean; run_id: string }>(`/api/scan/collab`, { method: "POST" }),
  startSmart: () => http<{ queued: boolean; run_id: string }>(`/api/scan/smart`, { method: "POST" }),
  startClap: (limit = 0) => http<{ queued: boolean; run_id: string; limit: number }>(`/api/scan/clap${limit ? `?limit=${limit}` : ""}`, { method: "POST" }),
  startClapAudio: (limit = 0) => http<{ queued: boolean; run_id: string; limit: number }>(`/api/scan/clap-audio${limit ? `?limit=${limit}` : ""}`, { method: "POST" }),
  resumeScan: () =>
    http<{ queued: boolean; alive?: boolean; run_id: string; phase: string; resumed_from?: string }>(`/api/scan/resume`, { method: "POST" }),
  retryRun: (id: string) =>
    http<{ queued: boolean; run_id: string; phase: string; retried_from: string }>(`/api/scan/runs/${id}/retry`, { method: "POST" }),
  clapSelftest: () =>
    http<ClapSelftest>(`/api/analysis/clap-selftest`, { method: "POST", body: "{}" }),
  sonarStatus: () =>
    http<{ ok: boolean; enabled: boolean; coverage: { tracks_total: number; fingerprinted: number; hashes_total: number; coverage_pct: number }; coverage_error?: boolean; needs_rebuild?: boolean }>(`/api/sonar/`),
  sonarEnroll: (limit = 0, force = false) =>
    http<{ queued: boolean; run_id: string; limit?: number; rebuild?: boolean; cleared?: boolean }>(`/api/sonar/enroll?limit=${limit}${force ? "&force=true" : ""}`, { method: "POST" }),
  sonarDuplicates: (min_shared = 25) =>
    http<{ ok: boolean; groups: { track_a: string; track_b: string; shared: number }[] }>(`/api/sonar/duplicates?min_shared=${min_shared}`),
  sonarEnrich: () =>
    http<{ ok: boolean; tracks: number; pairs: number; genre: number; year: number; album_name: number }>(`/api/sonar/enrich`, { method: "POST" }),
  purgeRuns: (keep_last = 20) => http<{ ok: boolean; deleted_runs: number; deleted_logs: number }>(`/api/scan/runs?keep_last=${keep_last}`, { method: "DELETE" }),
  clearAllHistory: () => http<{ ok: boolean; cleared_history: number; cleared_events: number }>(`/api/users/history`, { method: "DELETE" }),
  clearUserHistory: (id: string) => http<{ ok: boolean }>(`/api/users/${id}/history`, { method: "DELETE" }),
  listRuns: () => http<{ runs: ScanRun[] }>(`/api/scan/runs`),
  currentRun: () => http<{ current: ScanRun | null }>(`/api/scan/runs/current`),
  getRun: (id: string) => http<{ run: ScanRun }>(`/api/scan/runs/${id}`),
  runLogs: (id: string, chain = true) =>
    http<{ logs: LogLine[] }>(`/api/scan/runs/${id}/logs${chain ? "?chain=true" : ""}`),
  cancelRun: (id: string) =>
    http<{ ok: boolean; error?: string }>(`/api/scan/runs/${id}/cancel`, { method: "POST" }),

  generateDailyPlaylist: (n = 30, user_id?: string) =>
    http<{ queued: boolean; playlist_id: string; tracks: number; steps: { step: number; name: string; items: number }[]; pushed?: boolean; push?: PushResult }>(
      `/api/playlists/generate-daily`,
      { method: "POST", body: JSON.stringify(user_id ? { n, user_id } : { n }) },
    ),
  generateDailyMixes: (user_id: string, n = 30, mixes = 4) =>
    http<{ ok: boolean; mode: string; mixes: number; seeds_used: number; playlists: { id: string; name: string; comment: string; tracks: number }[] }>(
      `/api/playlists/daily-mixes`,
      { method: "POST", body: JSON.stringify({ user_id, n, mixes }), timeoutMs: 120000 },
    ),
  weeklyDiscovery: (user_id: string, n = 30) =>
    http<{ playlist_id: string; tracks: number; mode: string; explanations: { track_id: string; score: number; because_of_title?: string | null; genre_match?: boolean; mood?: string | null; text: string }[]; steps: { step: number; name: string; items: number }[]; pushed?: boolean; push?: PushResult }>(
      `/api/playlists/weekly-discovery`,
      { method: "POST", body: JSON.stringify({ user_id, n }) },
    ),
  aiGenerate: (query: string, n = 30, user_id?: string) =>
    http<{ playlist_id: string; name: string; comment?: string; tracks: number; from_fallback?: boolean; pushed?: boolean; push?: PushResult }>(
      `/api/playlists/ai-generate`,
      { method: "POST", body: JSON.stringify({ query, n, user_id }), timeoutMs: 300000 },
    ),
  listPlaylists: (show_hidden = false) => http<{ playlists: Playlist[]; hidden_count?: number }>(`/api/playlists/${show_hidden ? "?show_hidden=true" : ""}`),
  getPlaylist: (id: string) => http<Playlist & { tracks: PlaylistTrackDetail[] }>(`/api/playlists/${id}`),
  deletePlaylist: (id: string) => http<{ ok: boolean }>(`/api/playlists/${id}`, { method: "DELETE" }),
  hidePlaylist: (id: string) => http<{ ok: boolean }>(`/api/playlists/${id}/hide`, { method: "POST" }),
  unhidePlaylist: (id: string) => http<{ ok: boolean }>(`/api/playlists/${id}/unhide`, { method: "POST" }),
  exportPlaylist: (id: string) =>
    http<{ ok: boolean; navidrome_id?: string; exported?: number; skipped?: number; error?: string }>(
      `/api/playlists/${id}/export`,
      { method: "POST" },
    ),

  listUsers: () => http<{ users: MediaUser[] }>(`/api/users/`),
  createUser: (body: { external_id: string; username: string; is_admin?: boolean }) =>
    http<{ user: MediaUser }>(`/api/users`, { method: "POST", body: JSON.stringify(body) }),
  createUserByCredentials: (body: { username: string; password: string; remember?: boolean }) =>
    http<{ ok: boolean; user?: MediaUser; import?: Record<string, unknown>; vault_stored?: boolean | string; error?: string }>(
      `/api/users/by-credentials`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  importTastes: (id: string, password: string, include_playlists = false) =>
    http<{ ok: boolean; favorites_total?: number; favorites_added?: number; playlists?: number; error?: string }>(
      `/api/users/${id}/import-tastes`,
      { method: "POST", body: JSON.stringify({ password, include_playlists }) },
    ),
  syncPlaylists: (id: string, password: string) =>
    http<{ ok: boolean; playlists?: number; playlist_tracks?: number; error?: string }>(
      `/api/users/${id}/sync-playlists`,
      { method: "POST", body: JSON.stringify({ password }) },
    ),
  nowPlaying: (userId?: string, n = 5, offset = 0, seed?: string) => {
    const qs = new URLSearchParams();
    if (userId) qs.set("user_id", userId);
    qs.set("n", String(n));
    if (offset) qs.set("offset", String(offset));
    if (seed) qs.set("seed", seed);
    return http<{
      playing: {
        external_id?: string | null; track_id?: string | null; title: string;
        artist_name: string; album_name?: string | null; username?: string | null;
        minutes_ago?: number | null; player?: string | null; cover_art_id?: string | null;
        live_age_sec?: number | null;
      } | null;
      next: {
        track_id: string; title: string; artist_name?: string; album_name?: string | null;
        genre?: string | null; score: number; reason: string; cover_art_id?: string | null;
      }[];
      source: string;
      offset?: number;
      idle_for_user?: string | null;
      other_sessions?: number;
      last_minutes_ago?: number | null;
      last_title?: string | null;
      stale_dropped?: boolean;
    }>(`/api/now-playing/?${qs.toString()}`);
  },
  userTastes: (id: string) =>
    http<{ user_id: string; favorites: number; playlists: number; playlist_tracks: number }>(
      `/api/users/${id}/tastes`,
    ),
  wrapped: (id: string, year?: number, month?: number) =>
    http<{
      ok: boolean; month: string; months: string[]; user_id: string;
      plays: number; minutes: number; active_days: number; peak_hour: number; hours: number[];
      top_tracks: { track_id: string; title: string; artist_name?: string; plays: number }[];
      top_artists: { name: string; plays: number }[];
      top_genres: { name: string; plays: number }[];
      discoveries: number; discoveries_sample: { track_id: string; title: string; artist_name?: string }[];
      new_likes: number; new_dislikes: number; new_bans: number;
      skips: number; replays: number; completes: number;
    }>(`/api/users/${id}/wrapped${year && month ? `?year=${year}&month=${month}` : ""}`),
  userProfile: (id: string) =>
    http<{
      ok: boolean; username: string;
      genres: { name: string; weight: number; likes: number; plays: number }[];
      artists: { name: string; weight: number; likes: number; plays: number; dislikes: number; banned: boolean }[];
      moods: { name: string; count: number }[];
      hours: number[]; days: number[];
      top_tracks: { track_id: string; title: string; artist_name?: string; score: number; like: boolean | null; plays: number; skips: number; replays: number; last_played?: string | null }[];
      mobile?: { synced_at?: string | null; counts?: Record<string, number>; genres_top?: [string, number][]; artists_top?: [string, number][] };
      likedSongs: string[]; dislikedSongs: string[]; bannedArtists: string[];
      bannedArtistsDetailed?: { name: string; external_id?: string; reason?: string; created_at?: string | null }[];
      artistDislikeCounts: Record<string, number>;
      counts: {
        likes: number; dislikes: number; banned: number; events: number; plays: number;
        /** 0.5.16: синтетика мастера холодного старта (source='onboarding') — не считается «реальными» лайками волны. */
        onboarding_likes?: number; onboarding_plays?: number; real_likes?: number;
        /** 0.5.17: плавный прогрев cold→warm (ramp/effective_likes/stage). */
        warm?: WarmProgress;
      };
    }>(`/api/users/${id}/profile`),
  drift: (id: string, weeks_ago = 4) =>
    http<{
      ok: boolean; summary?: string | null; snapshot_week?: string; weeks: string[];
      genres_up: { name: string; old: number; new: number; delta: number }[];
      genres_down: { name: string; old: number; new: number; delta: number }[];
      artists_up: { name: string; old: number; new: number; delta: number }[];
      artists_down: { name: string; old: number; new: number; delta: number }[];
      hint?: string;
    }>(`/api/users/${id}/drift?weeks_ago=${weeks_ago}`),
  takeDriftSnapshot: (id: string) =>
    http<{ ok: boolean; week?: string }>(`/api/users/${id}/drift/snapshot`, { method: "POST" }),
  userActivity: (id: string, year?: number) =>
    http<{ ok: boolean; user_id: string; year: number; days: Record<string, number>; total: number; active_days: number }>(
      `/api/users/${id}/activity${year ? `?year=${year}` : ""}`,
    ),
  rateTrack: (userId: string, track_id: string, like: boolean | null) =>
    http<{ ok: boolean; auto_banned_artist?: string | null }>(
      `/api/users/${userId}/rate`,
      { method: "POST", body: JSON.stringify({ track_id, like }) },
    ),
  pushEvents: (userId: string, events: { track_id: string; action: string; position_sec?: number }[]) =>
    http<{ ok: boolean; stored: number; auto_bans: string[] }>(
      `/api/users/${userId}/events`,
      { method: "POST", body: JSON.stringify({ events }) },
    ),
  banArtist: (userId: string, artist_name: string) =>
    http<{ ok: boolean }>(`/api/users/${userId}/ban-artist`, { method: "POST", body: JSON.stringify({ artist_name }) }),
  unbanArtist: (userId: string, artist_name: string) =>
    http<{ ok: boolean }>(`/api/users/${userId}/unban-artist`, { method: "POST", body: JSON.stringify({ artist_name }) }),
  unbanAuto: (userId: string) =>
    http<{ ok: boolean; removed: number; artists: string[] }>(`/api/users/${userId}/unban-auto`, { method: "POST" }),
  vaultStatus: (id: string) => http<{ stored: boolean; available: boolean; key_source?: string }>(`/api/users/${id}/vault`),
  vaultCheck: (id: string) =>
    http<{ stored: boolean; auth_ok: boolean | null; key_source?: string; error?: string }>(`/api/users/${id}/vault-check`),
  vaultStore: (id: string, password: string) =>
    http<{ ok: boolean; stored?: boolean; key_created?: boolean; error?: string }>(`/api/users/${id}/vault`, { method: "POST", body: JSON.stringify({ password }) }),
  vaultForget: (id: string) => http<{ ok: boolean }>(`/api/users/${id}/vault`, { method: "DELETE" }),
  refreshNow: (id: string) =>
    http<{ ok: boolean; favorites_total?: number; playlists?: number; error?: string }>(
      `/api/users/${id}/refresh-now`, { method: "POST" },
    ),
  refreshAsync: (id: string) =>
    http<{ ok: boolean; queued?: boolean; run_id?: string; job_id?: string; error?: string }>(
      `/api/users/${id}/refresh-async`, { method: "POST" },
    ),
  myWave: (user_id: string, n = 30, seed_track_id?: string, mood?: string) =>
    http<{ playlist_id: string; tracks: number; excluded_disliked: number; excluded_banned: number; pushed?: boolean; push?: PushResult }>(
      `/api/playlists/my-wave`,
      { method: "POST", body: JSON.stringify({ user_id, n, seed_track_id, mood }) },
    ),
  waveContinue: (body: {
    user_id: string; queue?: string[]; current_track_id?: string; count?: number;
    settings?: Record<string, string>; exclude_ids?: string[];
    recent_events?: { track_id: string; action: string; position_sec?: number }[];
    ratings_delta?: Record<string, unknown>[];
    card_id?: string; decade?: number; playlist_name?: string; rebuild_reason?: string;
  }) =>
    http<{
      ok: boolean; user_id: string;
      tracks: {
        track_id: string; title: string; artist_name?: string; score: number; reason: string;
        cover_art_id?: string | null; mood?: string | null;
        /** 0.5.16: какой канал вытянул трек + топ-3 канала (для чипов «почему»). */
        channel?: string; top_channels?: string[];
        /** 0.5.20: «Почему этот трек» — человеческие причины выбора. */
        reasons?: { code: string; text: string }[]; why?: string;
        score_breakdown?: Record<string, string | number>;
      }[];
      seeds: string[]; applied: Record<string, number>;
      drift?: { severity: string; consecutive_skips: number; temp_banned_genres: string[] } | null;
      count_requested?: number; count_effective?: number; adaptive?: string | null;
      /** 0.5.16: состояние opt-in коллаборации (по умолчанию выключена). */
      collab?: { enabled: boolean; applied: boolean; users: number; min_users: number; reason: string };
      /** 0.5.16: какие каналы реально собрали пул этой пачки. */
      pool?: { cold_profile: boolean; recall: boolean; radio_anchor: boolean; collab_tracks: number };
      /** 0.5.16: распределение треков пачки по ведущему каналу. */
      channel_mix?: Record<string, number>;
    }>(`/api/wave/continue`, { method: "POST", body: JSON.stringify(body) }),
  /** Каталог готовых волн: карточки-пресеты для веба и плееров. */
  waveCatalog: (user_id: string) => http<{
    ok: boolean; user_id: string; version: number; generated_at: string;
    sections: {
      id: string; title: string;
      cards: {
        id: string; title: string; subtitle: string; icon: string;
        palette: { from: string; to: string };
        ready: boolean; available?: number;
        play: { method: string; endpoint: string; body: Record<string, unknown> };
        playlist?: { method: string; endpoint: string; body: Record<string, unknown> };
        snapshot?: { id: string; name: string; track_count: number; created_at: string | null };
        name_alternatives?: string[];
      }[];
    }[];
  }>(`/api/wave/catalog?user_id=${encodeURIComponent(user_id)}`),
  generateByKind: (body: { kind: string; n?: number; user_id?: string; params?: Record<string, unknown> }) =>
    http<{ ok: boolean; kind: string; playlist_id?: string | null; name?: string | null; tracks?: number; message?: string }>(
      `/api/playlists/generate`, { method: "POST", body: JSON.stringify(body) },
    ),
  waveSeeds: (user_id: string, limit = 5) =>
    http<{ ok: boolean; user_id: string; seeds: string[] }>(
      `/api/wave/seeds?user_id=${encodeURIComponent(user_id)}&limit=${limit}`,
    ),
  /** Общие пилюли волны (одни на всех устройствах): mood/activity/characteristic/language. */
  waveSettings: (user_id: string) =>
    http<{ ok: boolean; user_id: string; settings: Record<string, string>; version: number; updated_at: string | null }>(
      `/api/wave/settings?user_id=${encodeURIComponent(user_id)}`,
    ),
  saveWaveSettings: (user_id: string, settings: Record<string, string>) =>
    http<{ ok: boolean; user_id: string; settings: Record<string, string>; version: number; updated_at: string | null }>(
      `/api/wave/settings`, { method: "PUT", body: JSON.stringify({ user_id, settings }) },
    ),
  // position_sec/duration_sec/device — это handoff: по ним другое устройство
  // продолжает прослушивание с того же места (GET /api/wave/resume).
  wavePublish: (body: { user_id: string; queue: string[]; current_track_id?: string | null; position_sec?: number | null; duration_sec?: number | null; device?: string; paused?: boolean; card_id?: string; playlist_name?: string }) =>
    http<{ ok: boolean; queued: number }>(`/api/wave/publish`, { method: "POST", body: JSON.stringify(body) }),
  /** Живой слот плеера. device_id — стабильный id плеера; без него — самый свежий слот. */
  waveLive: (user_id: string, device_id?: string | null) => {
    const q = new URLSearchParams({ user_id });
    if (device_id) q.set("device", device_id);
    return http<{
      ok: boolean; user_id: string; current: number; age_sec?: number | null; stale?: boolean;
      current_track_id?: string | null; position_sec?: number | null; duration_sec?: number | null;
      device?: string | null; device_id?: string | null; paused?: boolean;
      playlist_name?: string | null; card_id?: string | null; updated_at?: string | null;
      devices?: { device_id: string; device: string | null; display_name?: string; age_sec: number; queue_len: number; paused: boolean; playlist_name?: string | null; card_id?: string | null }[];
      queue: { track_id: string; title: string; artist_name?: string; album_name?: string | null; genre?: string | null; cover_art_id?: string | null; reason: string; mood?: string | null; moods?: string[]; energy?: number | null; tempo?: number | null; like?: boolean | null }[];
    }>(`/api/wave/live?${q.toString()}`);
  },
  waveFeedback: (params: { user_id?: string; days?: number; source?: string } = {}) => {
    const q = new URLSearchParams();
    if (params.user_id) q.set("user_id", params.user_id);
    if (params.days) q.set("days", String(params.days));
    if (params.source) q.set("source", params.source);
    const qs = q.toString();
    return http<WaveFeedback>(`/api/wave/feedback${qs ? `?${qs}` : ""}`);
  },
  /** 0.5.18: явные ручки вкуса — «больше такого / меньше такого / не в этом вайбе». */
  waveTasteFeedback: (user_id: string) =>
    http<{ ok: boolean; user_id: string; feedback: Record<string, Record<string, number>> }>(
      `/api/wave/taste-feedback?user_id=${encodeURIComponent(user_id)}`,
    ),
  sendTasteFeedback: (body: {
    user_id: string; kind: "artist" | "genre" | "mood" | "tag"; value: string;
    action: "more" | "less" | "clear";
  }) =>
    http<{ ok: boolean; user_id: string; kind: string; value: string; weight: number; feedback: Record<string, Record<string, number>> }>(
      `/api/wave/taste-feedback`, { method: "POST", body: JSON.stringify(body) },
    ),
  waveResume: (user_id: string, device_id?: string | null) => {
    const q = new URLSearchParams({ user_id });
    if (device_id) q.set("device", device_id);
    return http<WaveResume>(`/api/wave/resume?${q.toString()}`);
  },
  /** Записанный сид радио для капсулы («волна по Eminem»). */
  waveSeedGet: (user_id: string) =>
    http<{ ok: boolean; user_id: string; seed: { kind: string; ref: string; label: string; playlist_id?: string | null; created_at?: string | null } | null }>(
      `/api/wave/seed?user_id=${encodeURIComponent(user_id)}`),
  /** Старт радио по якорю. 0.5.16: artist|track|album|genre|mood|activity|decade.
   *  Якорь сохраняется на сервере (WaveSeed) и держит вайб следующих докруток. */
  waveSeedStart: (
    user_id: string,
    seed:
      | { kind: "artist"; artist_name: string }
      | { kind: "track"; track_id: string }
      | { kind: "album"; album_name: string; artist_name?: string }
      | { kind: "genre"; genre: string }
      | { kind: "mood"; mood: string }
      | { kind: "activity"; activity: string }
      | { kind: "decade"; decade: number },
  ) =>
    http<{
      ok: boolean; user_id: string;
      seed: { kind: string; label: string; playlist_id?: string | null } | null;
      playlist_id: string; tracks: string[];
      /** Обогащённые треки для очереди веба (0.5.16): порядок радио как есть. */
      items?: { track_id: string; title: string; artist_name?: string | null; album_name?: string | null; genre?: string | null; cover_art_id?: string | null; duration_sec?: number | null }[];
      similar_artists: string[]; similar_artists_2hop?: string[];
      server_used: boolean; pushed?: number | null;
    }>(
      `/api/wave/seed`, { method: "POST", body: JSON.stringify({ user_id, ...seed }) }),
  waveSeedClear: (user_id: string) =>
    http<{ ok: boolean }>(`/api/wave/seed?user_id=${encodeURIComponent(user_id)}`, { method: "DELETE" }),
  /** Мои устройства: живые слоты + имена + токены. user_id НЕ передаём —
   *  бэк берёт владельца из токена (чужие устройства не видны конструкцией).
   *  Слэш в конце обязателен: роут "/" без него даёт 307 с хостом backend,
   *  который браузер не резолвит (CORS). */
  myDevices: () =>
    http<{
      ok: boolean; user_id: string;
      devices: {
        device_id: string; raw_label: string; display_name: string; renamed: boolean;
        age_sec: number | null; queue_len: number; paused: boolean;
        now_playing: { title?: string | null; artist_name?: string | null; position_sec?: number | null; duration_sec?: number | null } | null;
      }[];
      tokens: { id: string; name: string; prefix: string; scopes: string[]; enabled: boolean; last_used_at?: string | null; name_duplicate: boolean }[];
      duplicate_token_names: string[];
      note?: string;
    }>(`/api/me/devices/`),
  renameDevice: (device_id: string, display_name: string) =>
    http<{ ok: boolean; device_id: string; display_name?: string | null; reset?: boolean }>(
      `/api/me/devices/${encodeURIComponent(device_id)}`,
      { method: "PATCH", body: JSON.stringify({ display_name }) },
    ),
  /** Свои токены: обычный юзер выпускает себе токен для плеера без админа. */
  myTokens: () =>
    http<{ ok: boolean; user_id: string; tokens: ApiToken[] }>(`/api/me/tokens/`),
  createMyToken: (body: { name: string; preset?: string; scopes?: string[] }) =>
    http<{ ok: boolean; user_id: string; id: string; name: string; prefix: string; scopes: string[]; token: string }>(
      `/api/me/tokens/`, { method: "POST", body: JSON.stringify(body) },
    ),
  deleteMyToken: (id: string) =>
    http<{ ok: boolean }>(`/api/me/tokens/${encodeURIComponent(id)}`, { method: "DELETE" }),
  listCron: () =>
    http<{ jobs: CronJob[] }>(`/api/cron/`),
  /** «Жив ли планировщик» — зовём, когда список задач не пришёл. */
  cronHealth: () =>
    http<{
      scheduler_alive: boolean;
      last_tick_at?: string | null;
      last_tick_age_sec?: number | null;
      tick_error?: string | null;
      jobs_total: number;
      jobs_enabled: number;
      jobs_never_run: string[];
      jobs_failed: { kind: string; error: string }[];
      broken_cron_exprs: { id: string; kind: string; cron_expr: string }[];
      missing_kinds: string[];
      hint: string;
    }>(`/api/cron/health`),
  recMetrics: (days = 30, user_id?: string) =>
    http<{
      ok: boolean; days: number; since: string;
      events: Record<string, number>;
      likes: number; dislikes: number; early_skips: number;
      early_skip_rate: number | null; completion_rate: number | null;
      by_day: { date: string; plays: number; skips: number; early_skips: number; completes: number; likes: number; dislikes: number }[];
      by_user: { user_id: string; username?: string; plays: number; skips: number; early_skips: number; completes: number; likes: number; dislikes: number; early_skip_rate: number | null; completion_rate: number | null }[];
      top_rejected_genres: { genre: string; skips: number; early_skips: number }[];
      top_rejected_artists: { artist: string; skips: number; early_skips: number }[];
    }>(`/api/rec-metrics?days=${days}${user_id ? `&user_id=${encodeURIComponent(user_id)}` : ""}`),
  updateCron: (id: string, body: { enabled?: boolean; cron_expr?: string; name?: string }) =>
    http<{ ok: boolean }>(`/api/cron/${id}`, { method: "PUT", body: JSON.stringify(body) }),
  runCron: (id: string) =>
    http<{ queued: boolean; job_id?: string; run_id?: string; error?: string }>(
      `/api/cron/${id}/run`, { method: "POST" },
    ),
  clapStatus: () =>
    http<{ available: boolean; files: { name: string; bytes: number }[]; embeddings: Record<string, number>; audio_stub: boolean; audio_available?: boolean; audio_enabled?: boolean; audio_weight?: number; flag_enabled?: boolean; models_dir?: string; text_file?: string | null; audio_file?: string | null }>(
      `/api/analysis/clap-status`,
    ),
  getSecurity: () =>
    http<{ ok: boolean; lan_admin_enabled: boolean; env_token_configured: boolean; tokens_count: number; auth_active: boolean }>(
      `/api/settings/security`,
    ),
  saveSecurity: (body: { lan_admin_enabled?: boolean }) =>
    http<{ ok: boolean; lan_admin_enabled: boolean }>(`/api/settings/security`, { method: "PUT", body: JSON.stringify(body) }),
  getAutomation: () =>
    http<{ ok: boolean; flags: { analysis_fetch_lyrics?: boolean; analysis_ai_mood?: boolean; playlists_push_navidrome?: boolean; clap_enabled?: boolean; clap_audio_enabled?: boolean; sonar_enabled?: boolean; wave_skip_non_music?: boolean } }>(`/api/settings/automation`),
  getDatabasePool: () =>
    http<DatabasePoolSettings>(`/api/settings/database-pool`),
  saveDatabasePool: (body: Partial<DatabasePoolConfig>) =>
    http<DatabasePoolSettings>(`/api/settings/database-pool`, { method: "PUT", body: JSON.stringify(body) }),
  checkDatabasePool: () =>
    http<DatabasePoolCheck>(`/api/settings/database-pool/check`, { method: "POST", body: "{}", timeoutMs: 45000 }),
  getTimezone: () =>
    http<{ ok: boolean; timezone: string; from_db: boolean; env_default: string; options: string[] }>(`/api/settings/timezone`),
  getRecTuning: (user_id?: string) =>
    http<{
      ok: boolean; user_id?: string | null;
      defaults: Record<string, Record<string, unknown>>;
      stored: Record<string, Record<string, unknown>>;
      user_stored: Record<string, Record<string, unknown>> | null;
      auto_log: { at?: string; tuned?: boolean; skip?: string; reasons?: string[]; changes?: Record<string, Record<string, [unknown, unknown]>>; signals?: Record<string, unknown> }[] | null;
      effective: Record<string, Record<string, unknown>>;
    }>(`/api/settings/rec-tuning${user_id ? `?user_id=${encodeURIComponent(user_id)}` : ""}`),
  saveRecTuning: (body: Record<string, unknown>) =>
    http<{ ok: boolean; reset?: boolean; user_id?: string | null; effective: Record<string, Record<string, unknown>> }>(
      `/api/settings/rec-tuning`, { method: "PUT", body: JSON.stringify(body) },
    ),
  saveTimezone: (timezone: string) =>
    http<{ ok: boolean; timezone?: string; error?: string }>(`/api/settings/timezone`, { method: "PUT", body: JSON.stringify({ timezone }) }),
  saveAutomation: (flags: { analysis_fetch_lyrics?: boolean; analysis_ai_mood?: boolean; playlists_push_navidrome?: boolean; clap_enabled?: boolean; clap_audio_enabled?: boolean; sonar_enabled?: boolean; wave_skip_non_music?: boolean }) =>
    http<{ ok: boolean; flags: Record<string, unknown> }>(
      `/api/settings/automation`, { method: "PUT", body: JSON.stringify(flags) },
    ),
  collabSimilar: (userId: string) =>
    http<{ users: { user_id: string; username: string; similarity: number; shared_likes: number; likes: number }[] }>(
      `/api/collab/similar-users/${userId}`,
    ),
  collabRecommend: (userId: string, n = 30) =>
    http<{ items: { track_id: string; title: string; artist_name?: string; score: number; because_of: string[] }[] }>(
      `/api/collab/recommend/${userId}?n=${n}`,
    ),
  collabCompare: (user_ids: string[], top_n = 12) =>
    http<{
      ok: boolean;
      users: { user_id: string; username: string; likes: number; genres_top: { name: string; weight: number }[]; artists_top: { name: string; weight: number }[] }[];
      shared_genres: { name: string; weights: Record<string, number>; avg: number }[];
      shared_artists: { name: string; weights: Record<string, number>; avg: number }[];
      shared_tracks: { track_id: string; title: string; artist_name?: string; liked_by: string[] }[];
      pairwise: { a: string; b: string; a_name: string; b_name: string; similarity: number; shared_likes: number }[];
    }>(`/api/collab/compare`, { method: "POST", body: JSON.stringify({ user_ids, top_n }) }),
  duplicates: () =>
    http<{ groups: { key: string; keep_id: string; tracks: { id: string; title: string; artist_name?: string; album_name?: string; duration_sec?: number; play_count: number; starred: boolean; source: string }[] }[]; group_count: number; duplicate_tracks: number }>(
      `/api/library/duplicates`,
    ),
  fingerprintDuplicates: (threshold = 0.985) =>
    http<{ groups: { type: string; score: number; keep_id: string; drop_ids: string[]; tracks: { id: string; title: string; artist_name?: string; duration_sec?: number }[] }[]; group_count: number; duplicate_tracks: number; threshold: number }>(
      `/api/library/duplicates/fingerprint?threshold=${threshold}`,
      { timeoutMs: RECANON_PLAN_TIMEOUT_MS },
    ),
  autoMergeFingerprint: (threshold = 0.985, dry_run = false) =>
    http<{ ok: boolean; groups: number; merged?: number; tracks?: number }>(
      `/api/library/duplicates/auto-fingerprint`,
      { method: "POST", body: JSON.stringify({ threshold, dry_run }), timeoutMs: RECANON_PLAN_TIMEOUT_MS },
    ),
  mergeDuplicates: (keep_id: string, drop_ids: string[]) =>
    http<{ ok: boolean; merged?: number; error?: string }>(
      `/api/library/duplicates/merge`,
      { method: "POST", body: JSON.stringify({ keep_id, drop_ids }) },
    ),
  autoMergeDuplicates: () =>
    http<{ ok: boolean; groups: number; merged: number; features_moved?: number; needs_review?: number }>(`/api/library/duplicates/auto`, { method: "POST" }),
  sourceReport: () =>
    http<{
      total: number;
      navidrome: number;
      local: number;
      local_with_navidrome_twin: number;
      local_orphans_no_twin: number;
      unmatchable: number;
      cross_source_groups: number;
      by_tier: { exact_meta?: number; norm_meta?: number };
      needs_review: number;
      pairs_without_duration: number;
      accounted: number;
      unaccounted: number;
      balances: boolean;
      with_features: number;
      orphan_samples: { id: string; title: string; artist_name: string }[];
      note: string;
    }>(`/api/library/source-report`, { timeoutMs: RECANON_PLAN_TIMEOUT_MS }),
  // 0.5.20: «Показать план» — фоновая задача (phase=recanonicalize_plan):
  // ответ сразу с run_id, готовый план лежит в run.result (RecannonicalizePlan).
  recannonicalizePlan: () =>
    http<RecannonicalizeQueued>(`/api/library/recannonicalize`, {
      method: "POST",
      body: JSON.stringify({ dry_run: true }),
    }),
  recannonicalizeApply: (expected_tracks?: number) =>
    http<RecannonicalizeQueued>(`/api/library/recannonicalize`, {
      method: "POST",
      body: JSON.stringify({ dry_run: false, expected_tracks }),
    }),
  getDedupSettings: () => http<{ auto_merge: boolean }>(`/api/library/dedup-settings`),
  saveDedupSettings: (auto_merge: boolean) =>
    http<{ ok: boolean }>(`/api/library/dedup-settings`, { method: "POST", body: JSON.stringify({ auto_merge }) }),
  updateUser: (id: string, body: { username?: string; is_admin?: boolean }) =>
    http<{ user: MediaUser }>(`/api/users/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteUser: (id: string) => http<{ ok: boolean }>(`/api/users/${id}`, { method: "DELETE" }),
  syncUsers: () =>
    http<{ ok: boolean; added?: number; updated?: number; total?: number; error?: string }>(
      `/api/users/sync`,
      { method: "POST" },
    ),

  buildClusters: () =>
    http<{ queued: boolean; run_id: string; job_id: string }>(`/api/clusters/build`, { method: "POST" }),
  listClusters: () =>
    http<{
      clusters: {
        id: number;
        algorithm: string;
        size: number;
        top_genres: string[];
        avg_energy: number | null;
        sample: { id: string; title: string; artist_name: string }[];
      }[];
    }>(`/api/clusters/`),

  fetchLyrics: () => http<{ queued: boolean }>(`/api/playlists/fetch-lyrics`, { method: "POST" }),

  settings: () =>
    http<{ runtime: Record<string, unknown>; db: Record<string, unknown> }>(`/api/settings/`),
  heavyFeatures: () => http<HeavyFeatures>(`/api/settings/heavy`),
  saveHeavyFeatures: (body: Record<string, unknown>) =>
    http<HeavyFeatures>(`/api/settings/heavy`, { method: "PUT", body: JSON.stringify(body) }),
  trainRanker: () =>
    http<{ ok: boolean; started: boolean }>(`/api/settings/heavy/ranker/train`, {
      method: "POST",
      body: "{}",
    }),
  reloadRecall: () =>
    http<{ ok: boolean }>(`/api/settings/heavy/recall/reload`, {
      method: "POST",
      body: "{}",
    }),
  verifyHeavy: () => http<HeavyVerify>(`/api/settings/heavy/verify`),
  backfillClapTags: (body: { limit?: number; force?: boolean; sync?: boolean } = {}) =>
    http<{ ok: boolean; started: boolean; result?: Record<string, unknown>; status?: Record<string, unknown> }>(
      `/api/settings/heavy/tags/backfill`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  clapMultiwinStatus: () => http<ClapMultiwinStatus>(`/api/settings/heavy/clap-mw`),
  runClapMultiwin: (body: { limit?: number; batch?: number; sync?: boolean } = {}) =>
    http<{ ok: boolean; started?: boolean; already_running?: boolean; result?: Record<string, unknown>; status?: ClapMultiwinStatus }>(
      `/api/settings/heavy/clap-mw`, { method: "POST", body: JSON.stringify(body) },
    ),
  heavyReplayStatus: () => http<WaveReplayStatus>(`/api/settings/heavy/replay`),
  runReplay: (body: {
    max_events?: number;
    top_k?: number;
    user_id?: string;
    save_baseline?: boolean;
    sync?: boolean;
  } = {}) =>
    http<{
      ok: boolean;
      started?: boolean;
      already_running?: boolean;
      result?: WaveReplayResult;
      status?: WaveReplayStatus;
    }>(`/api/settings/heavy/replay`, { method: "POST", body: JSON.stringify(body) }),
  saveReplayBaseline: (body: { clear?: boolean } = {}) =>
    http<{ ok: boolean; status: WaveReplayStatus }>(
      `/api/settings/heavy/replay/baseline`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  saveMediaServer: (body: Record<string, string>) =>
    http<{ ok: boolean; saved?: Record<string, string>; error?: string }>(`/api/settings/media-server`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getMediaServer: () => http<{ type?: string; url?: string; user?: string; has_password?: boolean; has_token?: boolean }>(`/api/settings/media-server`),
  testMediaServer: (body?: Record<string, string>) =>
    http<{ ok: boolean; error?: string; status?: number; body?: string }>(`/api/settings/media-server/test`, {
      method: "POST",
      body: JSON.stringify(body ?? {}),
    }),
  aiTest: (prompt: string) =>
    http<{ ok: boolean; response?: string; error?: string }>(`/api/settings/ai/test`, {
      method: "POST",
      body: JSON.stringify({ prompt }),
    }),
  aiModels: () =>
    http<{ provider: string; configured_model: string; available: string[] }>(`/api/settings/ai/models`),
  aiOpenCodeModels: (freeOnly = true, refresh = false) =>
    http<{
      ok: boolean; provider: string; free_only: boolean; total: number;
      models: { id: string; name: string; free: boolean; context?: number | null; chat_url: string; description?: string }[];
    }>(`/api/settings/ai/opencode-models?free_only=${freeOnly}&refresh=${refresh}`),
  getAi: () =>
    http<{
      saved: Record<string, string | boolean>;
      effective: Record<string, string>;
      configured: boolean;
    }>(`/api/settings/ai`),
  saveAi: (body: Record<string, string>) =>
    http<{ ok: boolean; error?: string }>(`/api/settings/ai`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // ---------- FCM push (нативные уведомления при закрытом приложении) ----------
  pushStatus: () =>
    http<{
      ok: boolean;
      enabled: boolean;
      configured: boolean;
      project_id: string;
      client_email: string;
      kinds: Record<string, boolean>;
      kind_labels: Record<string, string>;
      devices: Record<string, number>;
      updated_at?: string | null;
      secret_error?: string;
    }>(`/api/push/status`),
  pushSaveConfig: (body: {
    enabled?: boolean;
    project_id?: string;
    service_account?: string;
    kinds?: Record<string, boolean>;
  }) =>
    http<{ ok: boolean; error?: string }>(`/api/push/config`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  pushTest: (body?: { user_id?: string; token?: string; title?: string; body?: string }) =>
    http<{
      ok: boolean;
      sent?: number;
      failed?: number;
      error?: string;
      results?: { ok: boolean; error: string }[];
    }>(`/api/push/test`, {
      method: "POST",
      body: JSON.stringify(body ?? {}),
    }),

  getBridge: () => http<{ url: string; enabled: boolean; lastfm_user?: string }>(`/api/settings/bridge`),
  saveBridge: (body: { url: string; enabled: boolean; lastfm_user?: string }) =>
    http<{ ok: boolean; saved?: { url: string; enabled: boolean }; error?: string }>(
      `/api/settings/bridge`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  testBridge: (body?: { url: string }) =>
    http<{ ok: boolean; error?: string; status?: number; body?: unknown }>(`/api/settings/bridge/test`, {
      method: "POST",
      body: JSON.stringify(body ?? {}),
    }),
  getAudiobookshelf: () =>
    http<{ configured: boolean; enabled: boolean; url: string; has_token: boolean; source?: string }>(
      `/api/settings/audiobookshelf`,
    ),
  saveAudiobookshelf: (body: { url: string; token?: string; enabled?: boolean; clear_token?: boolean }) =>
    http<{
      ok: boolean;
      saved?: { configured: boolean; enabled: boolean; url: string; has_token: boolean };
      error?: string;
    }>(`/api/settings/audiobookshelf`, { method: "POST", body: JSON.stringify(body) }),
  testAudiobookshelf: (body?: { url?: string; token?: string }) =>
    http<{
      ok: boolean;
      error?: string;
      libraries?: { id: string; name: string; media_type?: string }[];
    }>(`/api/settings/audiobookshelf/test`, { method: "POST", body: JSON.stringify(body ?? {}) }),
  bridgeStatus: () =>
    http<{ enabled: boolean; url: string; reachable: boolean; error?: string }>(`/api/bridge/status`),
  bridgeArtistMeta: (name: string) =>
    http<{ ok: boolean; meta: BridgeArtistMeta | null }>(
      `/api/bridge/artist-meta?name=${encodeURIComponent(name)}`,
    ),
  bridgeEnrichStats: () =>
    http<{
      enabled: boolean; total_meta: number; ttl_days: number;
      tracks_meta?: number; albums_meta?: number;
    }>(`/api/bridge/enrich/stats`),
  bridgeEnrich: (body: { name?: string; limit?: number; kind?: "all" | "artist" | "track" | "album" }) =>
    http<{
      ok: boolean; fetched?: number; cached?: number; failed?: number;
      total_meta?: number; error?: string;
      meta?: BridgeArtistMeta | null;
      tracks?: { fetched: number; cached: number; failed: number };
      albums?: { fetched: number; cached: number; failed: number };
    }>(`/api/bridge/enrich`, { method: "POST", body: JSON.stringify(body) }),
  bridgeChartArtists: (limit = 50) =>
    http<{ ok: boolean; artists: ChartArtist[]; error?: string }>(`/api/bridge/chart-artists?limit=${limit}`),
  bridgeGeoArtists: (country = "Russian Federation", limit = 50) =>
    http<{ ok: boolean; country?: string; artists: ChartArtist[]; error?: string }>(
      `/api/bridge/geo-artists?country=${encodeURIComponent(country)}&limit=${limit}`,
    ),
  bridgeTopArtists: (period = "7day", limit = 50) =>
    http<{ ok: boolean; user?: string; period?: string; artists: ChartArtist[]; error?: string }>(
      `/api/bridge/top-artists?period=${encodeURIComponent(period)}&limit=${limit}`,
    ),

  getLibrarySync: () =>
    http<{ url: string; enabled: boolean; token_configured: boolean }>(`/api/library-sync/config`),
  saveLibrarySync: (body: { url: string; token?: string; enabled: boolean }) =>
    http<{ ok: boolean; saved?: Record<string, unknown>; error?: string }>(
      `/api/library-sync/config`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  testLibrarySync: (body?: { url: string; token?: string }) =>
    http<{ ok: boolean; error?: string; status?: number; version?: string }>(`/api/library-sync/config/test`, {
      method: "POST",
      body: JSON.stringify(body ?? {}),
    }),

  notifications: (limit = 50, all = true) =>
    http<{ notifications: { id: string; user_id?: string | null; kind: string; title: string; body?: string | null; link?: string | null; created_at?: string | null; read_at?: string | null }[] }>(
      `/api/notifications/?limit=${limit}${all ? "&all=true" : ""}`,
    ),
  unreadCount: (all = true) => http<{ unread: number }>(`/api/notifications/unread-count${all ? "?all=true" : ""}`),
  markNotificationRead: (id: string) =>
    http<{ ok: boolean }>(`/api/notifications/${id}/read`, { method: "POST" }),
  markAllNotificationsRead: (all = true) =>
    http<{ ok: boolean; marked: number }>(`/api/notifications/read-all${all ? "?all=true" : ""}`, { method: "POST" }),

  tokensMeta: () =>
    http<{
      scopes: Record<string, string>;
      presets: Record<string, { label: string; desc: string; scopes: string[] }>;
      env_token_configured: boolean; count: number;
    }>(`/api/settings/tokens/meta`),  listTokens: (owner_user_id?: string) =>
    http<{ tokens: ApiToken[] }>(`/api/settings/tokens${owner_user_id ? `?owner_user_id=${encodeURIComponent(owner_user_id)}` : ""}`),
  createToken: (body: { owner_user_id?: string | null; name: string; scopes: string[] }) =>
    http<{ ok: boolean; id: string; name: string; prefix: string; scopes: string[]; owner_user_id?: string | null; token: string }>(
      `/api/settings/tokens`, { method: "POST", body: JSON.stringify(body) },
    ),
  toggleToken: (id: string, enabled: boolean) =>
    http<{ ok: boolean; token: ApiToken }>(`/api/settings/tokens/${id}`, { method: "PATCH", body: JSON.stringify({ enabled }) }),
  deleteToken: (id: string) =>
    http<{ ok: boolean }>(`/api/settings/tokens/${id}`, { method: "DELETE" }),

  login: (body: { username: string; password: string; device?: string; remember?: boolean }) =>
    http<{
      ok: boolean; token?: string; user?: { id: string; username: string };
      is_admin?: boolean; scopes?: string[]; vault_stored?: boolean | string; error?: string;
    }>(`/api/settings/login`, { method: "POST", body: JSON.stringify(body) }),
  whoami: () =>
    http<{
      ok: boolean; logged_in: boolean; is_admin: boolean;
      owner_user_id?: string | null; prefix?: string;
      locked: boolean; tokens_exist: boolean; env_configured: boolean;
      bootstrap_required?: boolean;
    }>(`/api/settings/whoami`),
  bootstrap: (code: string) =>
    http<{ ok: boolean; token?: string; error?: string }>(
      `/api/settings/bootstrap`,
      { method: "POST", body: JSON.stringify({ code }) },
    ),

  // --- «Спасатель запроса»: как KumaFlow Brain чинит голосовые запросы ---
  resolveAliases: () =>
    http<{ ok: boolean; aliases: ResolveAlias[] }>(`/api/resolve/aliases?limit=1000`),
  resolveMisses: () =>
    http<{ ok: boolean; misses: ResolveMiss[] }>(`/api/resolve/misses?limit=500`),
  resolveHistory: (limit = 100, offset = 0, onlyHits = false) =>
    http<{ ok: boolean; total: number; items: ResolveHistoryItem[] }>(
      `/api/resolve/history?limit=${limit}&offset=${offset}${onlyHits ? "&only_hits=true" : ""}`),
  resolveConfirm: (q: string, name: string, kind = "artist") =>
    http<{ ok: boolean; alias: string; target: string; source: string }>(
      `/api/resolve/confirm`, { method: "POST", body: JSON.stringify({ q, name, kind }) }),
  resolveDelete: (alias: string, kind = "artist") =>
    http<{ ok: boolean; alias: string }>(
      `/api/resolve/aliases?alias=${encodeURIComponent(alias)}&kind=${encodeURIComponent(kind)}`,
      { method: "DELETE" }),
  resolveImport: (text: string, kind = "artist") =>
    http<{ ok: boolean; added: { alias: string; target: string }[]; failed: string[]; parsed: number; count: number }>(
      `/api/resolve/import`, { method: "POST", body: JSON.stringify({ text, kind }) }),
  // «any»: проба должна показывать и треки, и альбомы — как понимает станция.
  resolveQuery: (q: string, kind = "any", topK = 5) =>
    http<{
      ok: boolean; query: string; reason: string; confident: boolean;
      best: ResolveCandidate | null;
      candidates: ResolveCandidate[];
    }>(`/api/resolve/query`, { method: "POST", body: JSON.stringify({ q, kind, top_k: topK, source: "manual" }) }),
  resolveSuggest: (q: string, kind = "any", topK = 3) =>
    http<{ ok: boolean; query: string; kind: string; reason: string; suggestions: ResolveCandidate[] }>(
      `/api/resolve/suggest`, { method: "POST", body: JSON.stringify({ q, kind, top_k: topK }) }),
  resolveSuggestions: (status = "open") =>
    http<{ ok: boolean; suggestions: AiSuggestion[] }>(`/api/resolve/suggestions?status=${encodeURIComponent(status)}`),
  resolveDecide: (body: { id?: string; query: string; name?: string; accept: boolean }) =>
    http<{ ok: boolean; status?: string; alias?: string; target?: string }>(
      `/api/resolve/decide`, { method: "POST", body: JSON.stringify(body) }),

  // --- CLAP + микромодель вариантов алиасов (только фон) ---
  resolveModel: () => http<AliasModelState>("/api/resolve/model"),
  resolveModelProbe: (q: string, topK = 5) =>
    http<{ ok: boolean; query: string; variants: AliasVariant[];
           candidates?: ResolveCandidate[];
           clap_top: { name: string; score: number }[]; clap_ready?: boolean }>(
      `/api/resolve/model/probe`, { method: "POST", body: JSON.stringify({ q, top_k: topK }) }),
  resolveModelTrain: (force = true) =>
    http<{ ok: boolean; skipped?: boolean; error?: string; metrics?: Record<string, number>;
           weights?: Record<string, number> }>(
      `/api/resolve/model/train`, { method: "POST", body: JSON.stringify({ force }) }),
  resolveModelRule: (body: { src: string; dst: string; count?: number; remove?: boolean }) =>
    http<{ ok: boolean; removed?: boolean; action?: string }>(
      `/api/resolve/model/rule`, { method: "POST", body: JSON.stringify(body) }),
  resolveModelWeight: (source: string, weight: number) =>
    http<{ ok: boolean; weights: Record<string, number> }>(
      `/api/resolve/model/weight`, { method: "POST", body: JSON.stringify({ source, weight }) }),
  resolveModelEnabled: (enabled: boolean) =>
    http<{ ok: boolean; enabled: boolean }>(
      `/api/resolve/model/enabled`, { method: "POST", body: JSON.stringify({ enabled }) }),
  resolveClapRun: (limit = 12, train = true) =>
    http<{ ok: boolean; queued?: boolean; running?: boolean; job_id?: string | null;
           error?: string; result?: Record<string, unknown> }>(
      `/api/resolve/clap/run`, { method: "POST", body: JSON.stringify({ limit, train }) }),
  resolveClapStatus: () =>
    http<{ ok: boolean; running: boolean; started_at?: number | null;
           finished_at?: number | null; last?: Record<string, unknown> | null;
           error?: string | null }>(`/api/resolve/clap/status`),

  // --- Итоги года ---
  yearSummary: (year?: number) =>
    http<YearSummary>(`/api/me/year${year ? `?year=${year}` : ""}`),
  yearGenerate: (body: { year?: number; lang?: string; draft?: boolean; force?: boolean } = {}) =>
    http<YearSummary>(`/api/me/year/generate`, {
      method: "POST", body: JSON.stringify(body),
    }),
};

export type AliasVariant = { text: string; source: string; score: number };

export type AliasModelState = {
  ok: boolean; enabled: boolean; trained_at: string | null;
  trained_pairs: number; confirmed_pairs: number; manual_pairs?: number;
  new_pairs: number;
  weights: Record<string, number>; metrics: Record<string, number>;
  wins: Record<string, number>;
  rules: { sub: number; ins: number; del: number };
  edits: { at: string; action: string; [k: string]: unknown }[];
};

export type YearNumbers = {
  year: number; plays: number; unique_tracks: number; minutes: number;
  active_days: number; peak_hour: number | null; hours: number[];
  top_tracks: { track_id: string; title: string; artist_name?: string | null; plays: number }[];
  top_artists: { name: string; plays: number }[];
  top_genres: { name: string; plays: number }[];
  discoveries: number; top_months: { month: number; plays: number }[];
  new_likes: number; skips: number; replays: number; completes: number;
  /** "year" — точные даты за год, "all_time" — по счётчикам плееров. */
  basis?: "year" | "all_time";
  /** Доля прослушиваний с точными датами (0..1). */
  coverage?: number;
  /** Есть ли датированные данные для часов/месяцев/дней. */
  has_time_data?: boolean;
  /** Сколько треков библиотеки не включали ни разу. */
  unheard_tracks?: number;
  /** Сколько треков бросали/скипали (кандидаты на второй шанс). */
  abandoned_tracks?: number;
};

export type YearSummary = {
  ok: boolean; user_id: string; year: number; numbers: YearNumbers;
  story: string; story_lang: string; model: string; status: string;
  draft: boolean; generated_at?: string | null;
  /** Старый «плоский» ответ без numbers — оставлен для совместимости. */
  [k: string]: unknown;
};

export type AiSuggestion = {
  id: string; query: string; kind: string;
  suggestions: ResolveCandidate[];
  status: string; created_at?: string | null;
};

export type ResolveAlias = {
  alias: string; target: string; kind: string; source: string;
  scope?: "shared" | "personal"; is_new?: boolean;
  score: number; hits: number; created_at?: string | null; updated_at?: string | null;
};

export type ResolveMiss = {
  query: string; kind: string; source: string; created_at?: string | null;
};

export type ResolveHistoryItem = {
  query: string; target: string; kind: string; source: string;
  outcome: string; score: number; confident: boolean;
  created_at?: string | null;
};

export type ResolveCandidate = {
  name: string; external_id?: string; score: number; why: string;
  kind?: string; source?: string;
  /** Чистое название (без «— Исполнитель») — им и ищем в каталоге. */
  title?: string; sub?: string;
  /** Доказательства CLAP+LLM комитета (только фон, см. /api/resolve/clap/run). */
  committee?: string; clap_score?: number; variant?: string; variant_source?: string;
};

export type ApiToken = {
  id: string; name: string; prefix: string; scopes: string[];
  owner_user_id?: string | null; enabled: boolean;
  created_at?: string | null; last_used_at?: string | null;
};
