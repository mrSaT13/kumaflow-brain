"use client";

import Link from "next/link";
import useSWR from "swr";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, ArrowRight, Heart, Loader2, Play, Radio, RotateCcw, Sparkles, ThumbsDown } from "lucide-react";
import { Button, Card, PageHeader, Section } from "@/components/ui";
import { useToast, fmtErr } from "@/components/toasts";
import { api } from "@/lib/api";
import { useCurrentUser } from "@/lib/useCurrentUser";
import TrackCover from "@/components/TrackCover";
import { moodLook } from "@/lib/moodStyle";

type WaveComp = {
  audio?: number; genre?: number; artist?: number;
  behavior?: number; collab?: number; novelty?: number;
  timbre?: number; knn?: number; clap?: number; anchor_sim?: number;
};

/** 0.5.17: zero-shot CLAP-тег трека (жанр/настроение/инструмент/…). */
type WaveTag = { key: string; cat: string; label: string; score: number };

type WaveTrack = {
  track_id: string; title: string; artist_name?: string; genre?: string | null; score: number; reason: string;
  mood?: string | null; moods?: string[]; energy?: number | null; tempo?: number | null;
  cover_art_id?: string | null; comp?: WaveComp | null; like?: boolean | null;
  /** 0.5.16: ведущий канал скоринга + топ-3 канала и их веса (чипы «почему»). */
  channel?: string; top_channels?: string[]; channels?: Record<string, number>;
  score_breakdown?: Record<string, string | number>;
  /** 0.5.17: CLAP-теги для чипов «почему». */
  tags?: WaveTag[];
  /** 0.5.20: «Почему этот трек» — человеческие причины выбора. */
  reasons?: { code: string; text: string }[]; why?: string;
  /** 0.5.18: канонический код настроения — для ручек вкуса. */
  mood_code?: string | null;
};

type WaveCollabMeta = { enabled: boolean; applied: boolean; users: number; min_users: number; reason: string };
type WavePoolMeta = {
  cold_profile: boolean; recall: boolean; radio_anchor: boolean; collab_tracks: number;
  /** 0.5.17: сколько соседей якоря по CLAP / смысловых кандидатов / оценок сходства. */
  clap_anchor?: number; extra_pool?: number; anchor_scores?: number;
};
type WaveWarmMeta = {
  ramp: number; effective_likes: number; real_likes: number; onboarding_likes: number;
  threshold: number; onboarding_weight: number; stage: string;
};
type WaveMeta = {
  collab?: WaveCollabMeta; pool?: WavePoolMeta; channel_mix?: Record<string, number>;
  warm?: WaveWarmMeta;
};
type SeedKind = "artist" | "album" | "track" | "genre" | "mood" | "activity" | "decade";

type WaveEvent = { track_id: string; action: string; position_sec?: number };

const REFILL_THRESHOLD = 3;

function fmtSec(s: number | null | undefined): string {
  if (s == null) return "—";
  const m = Math.floor(s / 60);
  return `${m}:${String(Math.round(s % 60)).padStart(2, "0")}`;
}

// Дедуп при добавлении: сервер уже режет очередь/дизлайки/баны, но при
// параллельных докрутках или дублях одной песни под разными row id клиент
// обязан не клеить повтор — ни по track_id, ни по «артист — название».
function songKey(t: { artist_name?: string | null; title?: string | null }): string {
  return `${(t.artist_name ?? "").toLowerCase().trim()} — ${(t.title ?? "").toLowerCase().trim()}`;
}

function appendFresh(prev: WaveTrack[], incoming: WaveTrack[]): WaveTrack[] {
  const seenIds = new Set(prev.map((t) => t.track_id));
  const seenSongs = new Set(prev.map(songKey));
  const fresh = incoming.filter((t) => {
    if (seenIds.has(t.track_id)) return false;
    const k = songKey(t);
    if (seenSongs.has(k)) return false;
    seenIds.add(t.track_id);
    seenSongs.add(k);
    return true;
  });
  return [...prev, ...fresh];
}

// Очередь из GET /api/wave/live в формат страницы (как есть, без докрутки).
function mapLiveQueue(q: { track_id: string }[]): WaveTrack[] {
  return (q as WaveTrack[]).map((t) => ({ ...t, score: 1 }));
}

// Интра-дедуп зеркала телефона: сервер уже режет повторы, но телефон
// может прислать одну песню дважды (разные row id). Режем и по track_id,
// и по «артист — название», current пересчитываем по track_id.
function dedupLive(tracks: WaveTrack[]): WaveTrack[] {
  const seenIds = new Set<string>();
  const seenSongs = new Set<string>();
  const out: WaveTrack[] = [];
  for (const t of tracks) {
    if (seenIds.has(t.track_id)) continue;
    const k = songKey(t);
    if (k !== " — " && seenSongs.has(k)) continue;
    seenIds.add(t.track_id);
    if (k !== " — ") seenSongs.add(k);
    out.push(t);
  }
  return out;
}

function liveCurrentIdx(live: { queue?: { track_id: string }[]; current?: number | null }, deduped: WaveTrack[]): number {
  const q = live.queue ?? [];
  const rawCur = typeof live.current === "number" ? q[live.current] : null;
  if (rawCur && deduped.length > 0) {
    const idx = deduped.findIndex((t) => t.track_id === rawCur.track_id);
    if (idx >= 0) return idx;
  }
  return Math.max(0, Math.min(live.current ?? 0, deduped.length - 1));
}

const COMP_LABELS: { key: keyof WaveComp; label: string }[] = [
  { key: "audio", label: "аудио" },
  { key: "genre", label: "жанр" },
  { key: "artist", label: "артист" },
  { key: "behavior", label: "поведение" },
  { key: "collab", label: "коллаб" },
  { key: "novelty", label: "новизна" },
  { key: "timbre", label: "тембр" },
  { key: "knn", label: "k-NN" },
  { key: "clap", label: "clap" },
  { key: "anchor_sim", label: "сходство с якорем" },
];

// 0.5.16: человекочитаемые названия каналов скоринга (channel / top_channels / channel_mix).
const CHANNEL_LABEL: Record<string, string> = {
  audio: "аудио", genre: "жанр", artist: "артист", behavior: "поведение",
  collab: "коллаб", novelty: "новизна", explore: "разведка",
  timbre: "тембр", knn: "k-NN", clap: "clap", anchor_sim: "сходство с якорем",
};

const SEED_KIND_LABEL: Record<string, string> = {
  artist: "артист", track: "трек", album: "альбом", genre: "жанр",
  mood: "настроение", activity: "занятие", decade: "десятилетие",
};

const ACTIVITY_OPTIONS: { code: string; label: string }[] = [
  { code: "work", label: "Работаю" },
  { code: "study", label: "Глубокая работа" },
  { code: "workout", label: "Тренировка" },
  { code: "rest", label: "Медитация" },
  { code: "sleep", label: "Сон" },
  { code: "walk", label: "Прогулка" },
  { code: "commute", label: "В дороге" },
  { code: "party", label: "Вечеринка" },
];

const DECADE_OPTIONS = [2020, 2010, 2000, 1990, 1980, 1970, 1960, 1950];

export default function WavePage() {
  const { users, userId, setUserId, isMine } = useCurrentUser();
  const [mood, setMood] = useState("");
  const [country, setCountry] = useState("");
  const [queue, setQueue] = useState<WaveTrack[]>([]);
  const [playingIdx, setPlayingIdx] = useState(0);
  const [busy, setBusy] = useState(false);
  // 0.5.18: ручки вкуса из волны (больше/меньше такого, не в этом вайбе).
  const [fbBusy, setFbBusy] = useState(false);
  const [liveRefill, setLiveRefill] = useState(true);
  // Зеркало телефона: очередь пришла свежей публикацией с телефона —
  // показываем как есть, серверная докрутка её НЕ трогает (ни авто-рефилл,
  // ни перестройка по Navidrome). Любое локальное действие (Докрутить, клик
  // по треку, смена юзера/настроения) возвращает управление KumaFlow Brain.
  const [phoneMirror, setPhoneMirror] = useState(false);
  const [followNavidrome, setFollowNavidrome] = useState(true);
  const [followPhone, setFollowPhone] = useState(true);
  const [phoneAge, setPhoneAge] = useState<number | null>(null);
  const [drift, setDrift] = useState<{ severity: string; consecutive_skips: number; temp_banned_genres: string[] } | null>(null);
  const [adaptive, setAdaptive] = useState<string | null>(null);
  const [lastBatch, setLastBatch] = useState<number | null>(null);
  // 0.5.16: видимость каналов — состояние opt-in коллаборации, пул и раскладка пачки.
  const [meta, setMeta] = useState<WaveMeta>({});
  // 0.5.16: якорь радио (артист/альбом/трек/жанр/настроение/занятие/десятилетие).
  const [seedKind, setSeedKind] = useState<SeedKind>("artist");
  const [seedArtist, setSeedArtist] = useState("");
  const [seedAlbum, setSeedAlbum] = useState("");
  const [seedTrack, setSeedTrack] = useState("");
  const [seedGenre, setSeedGenre] = useState("");
  const [seedMood, setSeedMood] = useState("");
  const [seedActivity, setSeedActivity] = useState("work");
  const [seedDecade, setSeedDecade] = useState("2010");
  const [seedBusy, setSeedBusy] = useState(false);
  const toast = useToast();
  const itemRefs = useRef<Map<number, HTMLDivElement>>(new Map());
  const listRef = useRef<HTMLDivElement>(null);
  const [showJump, setShowJump] = useState(false);
  const pendingEvents = useRef<WaveEvent[]>([]);
  const lastSyncedExternal = useRef<string>("");
  const bootRef = useRef<string>("");
  // Когда локально меняли очередь (докрутка/клик) — слепок телефона старше
  // этого момента её не затирает (иначе тик каждые 10с возвращал очередь
  // телефона 44-сек давности и "волна не обновлялась").
  const lastLocalEdit = useRef<number>(0);
  function touchLocal() {
    lastLocalEdit.current = Date.now();
  }
  const busyRef = useRef(false);
  busyRef.current = busy;
  // Снапшот для единого тика: без них тик видел stale queue/idx из замыкания
  // и либо не находил трек, либо перезапускался на каждое изменение очереди.
  const queueRef = useRef<WaveTrack[]>([]);
  queueRef.current = queue;
  const idxRef = useRef(0);
  idxRef.current = playingIdx;

  const ids = useMemo(() => users ?? [], [users]);

  const { data: profile } = useSWR(userId ? ["wave-moods", userId] : null, () => api.userProfile(userId));
  // 0.5.16: активный якорь радио (WaveSeed) — капсула «Волна по …» + сброс.
  const { data: seedData, mutate: mutateSeed } = useSWR(
    userId ? ["wave-seed", userId] : null,
    () => api.waveSeedGet(userId).catch(() => null),
    { refreshInterval: 30000 },
  );
  const activeSeed = seedData?.seed ?? null;
  // Handoff из того же слепка /live (без отдельного поллинга /resume:
  // два поллинга видели разные снапшоты и «Сейчас» спорил с «Продолжить»).
  const [liveMeta, setLiveMeta] = useState<{ position_sec?: number | null; device?: string | null; paused?: boolean }>({});
  // Плеер, за которым следим: null = авто (самый свежий слот), иначе device_id.
  // Гонка «много устройств — KumaFlow Brain не знает что показать» решается именно тут:
  // каждый плеер пишет в СВОЙ слот, веб зеркалит один выбранный.
  const [deviceSel, setDeviceSel] = useState<string | null>(null);
  const [devices, setDevices] = useState<{ device_id: string; device: string | null; age_sec: number; queue_len: number; paused: boolean }[]>([]);
  // Свои имена устройств (профиль → Мои устройства): в селекторе вместо UUID.
  // Только для своего юзера: слоты чужих пользователей под теми же id не значат то же.
  const { data: myDev } = useSWR(
    isMine ? "/api/me/devices-names" : null,
    () => api.myDevices().catch(() => null),
  );
  const devNames = useMemo(() => {
    const m: Record<string, string> = {};
    for (const d of myDev?.devices ?? []) {
      if (d.renamed) m[d.device_id] = d.display_name;
    }
    return m;
  }, [myDev]);
  // Сырая метка плеера (UUID) → своё имя. Нормализация та же, что _norm_device
  // на бэке: lower + [a-z0-9_-] + 32 символа. Без имени — сырая метка как была.
  function devLabel(raw: string | null | undefined): string {
    const s = (raw ?? deviceSel ?? "").toLowerCase().replace(/[^a-z0-9_-]/g, "").slice(0, 32);
    if (s && devNames[s]) return devNames[s];
    return raw || deviceSel || "плеер";
  }
  // Причина «очередь плеера/телефона» (бэк) → с именем устройства, иначе
  // очередь безымянная, хотя плеер известен (был хардкод «телефона»).
  function queueReason(reason: string | null | undefined): string {
    if (reason === "очередь плеера" || reason === "очередь телефона") {
      return `очередь «${devLabel(liveMeta.device || deviceSel).slice(0, 24)}»`;
    }
    return reason || "—";
  }
  useEffect(() => {
    try {
      const v = localStorage.getItem(`wave-device:${userId}`);
      setDeviceSel(v || null);
    } catch { setDeviceSel(null); }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId]);
  function pinDevice(id: string | null) {
    setDeviceSel(id);
    try {
      if (id) localStorage.setItem(`wave-device:${userId}`, id);
      else localStorage.removeItem(`wave-device:${userId}`);
    } catch { /* приватный режим */ }
    lastLocalEdit.current = 0; // смена плеера — разрешаем свежий слепок сразу
  }
  const moodOptions = useMemo(() => (profile?.moods ?? []).map((m) => m.name), [profile]);
  const { data: countriesData } = useSWR("/api/library/countries", () => api.countries(), { refreshInterval: 60000 });
  // Общие пилюли волны: выбрал на мобильном — веб подхватит (и наоборот).
  // Поллинг 30с: сброс на другом устройстве станет виден без перезагрузки.
  const { data: sharedSettings, mutate: mutateShared } = useSWR(
    userId ? ["wave-settings", userId] : null,
    () => api.waveSettings(userId),
    { refreshInterval: 30000 },
  );
  const moodTouched = useRef(false);
  useEffect(() => { moodTouched.current = false; }, [userId]);
  // Серверная пилюля первична, пока юзер тут ничего не трогал.
  useEffect(() => {
    if (!moodTouched.current && sharedSettings && !mood) {
      const m = sharedSettings.settings?.mood ?? "";
      if (m) setMood(m);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sharedSettings]);
  const countryTouched = useRef(false);
  useEffect(() => { countryTouched.current = false; }, [userId]);
  useEffect(() => {
    if (!countryTouched.current && sharedSettings && !country) {
      const c = sharedSettings.settings?.country ?? "";
      if (c) setCountry(c);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sharedSettings]);
  async function changeCountry(v: string) {
    countryTouched.current = true;
    setCountry(v);
    setPhoneMirror(false);
    if (!userId) return;
    try {
      const r = await api.saveWaveSettings(userId, { country: v });
      mutateShared(r, false);
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    }
  }
  async function changeMood(v: string) {
    moodTouched.current = true;
    setMood(v);
    setPhoneMirror(false);
    if (!userId) return;
    try {
      const r = await api.saveWaveSettings(userId, v ? { mood: v } : { mood: "" });
      mutateShared(r, false);
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    }
  }

  function noteMeta(r: WaveMeta) {
    if (r && (r.collab || r.pool || r.channel_mix || r.warm)) {
      setMeta({ collab: r.collab, pool: r.pool, channel_mix: r.channel_mix, warm: r.warm });
    }
  }

  async function sendTasteFeedback(
    kind: "artist" | "genre" | "mood" | "tag",
    value: string | null | undefined,
    action: "more" | "less" | "clear",
    toastText?: string,
  ) {
    if (!userId || !value || fbBusy) return;
    setFbBusy(true);
    try {
      await api.sendTasteFeedback({ user_id: userId, kind, value, action });
      toast(toastText || (action === "more" ? "Будет больше такого" : "Будет меньше такого"), "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setFbBusy(false);
    }
  }

  async function notMyVibe(track: WaveTrack) {
    if (!userId || fbBusy) return;
    setFbBusy(true);
    try {
      const calls: Promise<unknown>[] = [];
      const mood = (track.mood_code || track.mood || "").trim();
      if (track.genre) {
        calls.push(api.sendTasteFeedback({ user_id: userId, kind: "genre", value: track.genre, action: "less" }));
      }
      if (mood) {
        calls.push(api.sendTasteFeedback({ user_id: userId, kind: "mood", value: mood, action: "less" }));
      }
      if (!calls.length && track.artist_name) {
        calls.push(api.sendTasteFeedback({ user_id: userId, kind: "artist", value: track.artist_name, action: "less" }));
      }
      if (calls.length) {
        await Promise.all(calls);
        toast("Понял: меньше такого вайба", "ok");
      }
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setFbBusy(false);
    }
  }

  async function startSeed() {
    if (!userId || seedBusy) return;
    const kind = seedKind;
    let payload: Parameters<typeof api.waveSeedStart>[1];
    if (kind === "artist") {
      const a = seedArtist.trim();
      if (!a) { toast("Укажите артиста", "err"); return; }
      payload = { kind, artist_name: a };
    } else if (kind === "album") {
      const al = seedAlbum.trim();
      if (!al) { toast("Укажите альбом", "err"); return; }
      payload = { kind, album_name: al, artist_name: seedArtist.trim() || undefined };
    } else if (kind === "track") {
      const t = seedTrack.trim();
      if (!t) { toast("Укажите ID трека", "err"); return; }
      payload = { kind, track_id: t };
    } else if (kind === "genre") {
      const g = seedGenre.trim();
      if (!g) { toast("Укажите жанр", "err"); return; }
      payload = { kind, genre: g };
    } else if (kind === "mood") {
      const m = seedMood.trim();
      if (!m) { toast("Выберите или введите настроение", "err"); return; }
      payload = { kind, mood: m };
    } else if (kind === "activity") {
      payload = { kind, activity: seedActivity };
    } else {
      payload = { kind, decade: Number(seedDecade) };
    }
    setSeedBusy(true);
    try {
      const r = await api.waveSeedStart(userId, payload);
      const label = r.seed?.label ?? "якорь";
      void mutateSeed();
      // Очередь сразу строим по якорю: альбом держит трек-лист, настроение/
      // занятие/десятилетие — порядок движка волны с фильтрами пилюли.
      const items = r.items ?? [];
      if (items.length) {
        const tracks: WaveTrack[] = items.map((it) => ({
          track_id: it.track_id,
          title: it.title,
          artist_name: it.artist_name ?? undefined,
          cover_art_id: it.cover_art_id ?? null,
          score: 1,
          reason: `радио по якорю: ${label}`,
        }));
        setQueue(tracks);
        setPlayingIdx(0);
        setPhoneMirror(false);
        touchLocal();
      }
      toast(`Радио: ${label} · ${items.length || r.tracks.length} треков ✓`, "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setSeedBusy(false);
    }
  }

  async function clearSeed() {
    if (!userId) return;
    setSeedBusy(true);
    try {
      await api.waveSeedClear(userId);
      void mutateSeed();
      toast("Якорь снят — волна снова по вкусу", "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setSeedBusy(false);
    }
  }

  const cur = queue[Math.min(playingIdx, queue.length - 1)] ?? null;
  const nxt = queue[Math.min(playingIdx + 1, queue.length - 1)] ?? null;

  // Автоскролл при смене playingIdx УБРАН: он и был «перепрыгиванием списка» —
  // два тика (телефон 10с + Navidrome 15с) дёргали playingIdx туда-сюда и тянули
  // за собой ленту. Скролл только по кнопке «К текущему».
  const scrollToCurrent = useCallback(() => {
    const el = itemRefs.current.get(playingIdx);
    if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
    else listRef.current?.scrollTo({ top: 0, behavior: "smooth" });
  }, [playingIdx]);

  // Кнопка «К текущему»: показываем, только если активный трек вне видимости списка.
  useEffect(() => {
    const root = listRef.current;
    if (!root || queue.length === 0) {
      setShowJump(false);
      return;
    }
    const check = () => {
      const el = itemRefs.current.get(playingIdx);
      if (!el) {
        setShowJump(false);
        return;
      }
      const r = el.getBoundingClientRect();
      const c = root.getBoundingClientRect();
      const out = r.top < c.top + 8 || r.bottom > c.bottom - 8;
      setShowJump(out);
    };
    check();
    root.addEventListener("scroll", check, { passive: true });
    window.addEventListener("resize", check);
    const id = setInterval(check, 1000);
    return () => {
      root.removeEventListener("scroll", check);
      window.removeEventListener("resize", check);
      clearInterval(id);
    };
  }, [playingIdx, queue.length]);

  function drainEvents(): WaveEvent[] {
    const out = pendingEvents.current;
    pendingEvents.current = [];
    return out;
  }

  const more = useCallback(async (reset = false) => {
    if (!userId) {
      toast("Выберите пользователя", "err");
      return;
    }
    if (busyRef.current) return;
    setBusy(true);
    try {
      const q = reset ? [] : queue.map((t) => t.track_id);
      const events = drainEvents().slice(-50);
      const r = await api.waveContinue({
        user_id: userId,
        queue: q,
        current_track_id: q.length > 0 ? q[q.length - 1] : undefined,
        count: 10,
        settings: { ...(mood ? { mood } : {}), ...(country ? { country } : {}) },
        recent_events: events,
      });
      noteMeta(r);
      const tracks = (r.tracks ?? []) as WaveTrack[];
      setQueue((prev) => (reset ? tracks : appendFresh(prev, tracks)).slice(0, 100));
      touchLocal();
      setPhoneMirror(false); // явная докрутка = управление у KumaFlow Brain, не у зеркала
      setDrift(r.drift ?? null);
      setAdaptive(r.adaptive ?? null);
      setLastBatch(tracks.length || null);
      if (reset) {
        setPlayingIdx(0);
        lastSyncedExternal.current = "";
      }
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId, queue, mood, toast]);

  // Холодный вход: очередь пуста. Сначала — свежее зеркало телефона
  // (показать как есть, НЕ строить волну поверх), иначе строим волну от
  // того, что реально играет во внешнем плеере. Жать «Запустить» не надо.
  useEffect(() => {
    if (!userId || queue.length > 0 || busyRef.current) return;
    if (bootRef.current === `${userId}:${mood}`) return;
    bootRef.current = `${userId}:${mood}`;
    (async () => {
      try {
        if (followPhone) {
          try {
            const live = await api.waveLive(userId);
            if (live.queue?.length && (live.age_sec == null || live.age_sec <= 300)) {
              const deduped = dedupLive(mapLiveQueue(live.queue).slice(0, 100));
              setQueue(deduped);
              setPlayingIdx(liveCurrentIdx(live, deduped));
              setPhoneAge(live.age_sec ?? null);
              setLiveMeta({
                position_sec: live.position_sec ?? null,
                device: live.device ?? null,
                paused: live.paused ?? false,
              });
              setPhoneMirror(true);
              return;
            }
            setPhoneAge(live.age_sec ?? null);
          } catch {
            /* телефона нет в сети — дальше по Navidrome */
          }
        }
        if (!followNavidrome) return;
        const np = await api.nowPlaying(userId, 1);
        const tid = np.playing?.track_id;
        if (!tid) return;
        setBusy(true);
        const r = await api.waveContinue({
          user_id: userId,
          queue: [],
          current_track_id: tid,
          count: 10,
          settings: { ...(mood ? { mood } : {}), ...(country ? { country } : {}) },
          recent_events: [{ track_id: tid, action: "play" }],
        });
        noteMeta(r);
        const tracks = (r.tracks ?? []) as WaveTrack[];
        if (tracks.length > 0) {
          setQueue(tracks.slice(0, 100));
          setPlayingIdx(0);
          setPhoneMirror(false);
          touchLocal();
        }
      } catch {
        /* внешний плеер молчит — ждём ручного запуска */
      } finally {
        setBusy(false);
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId, followNavidrome, followPhone, mood]);

  // Клик по строке = «это сейчас играет во внешнем плеере»: помечаем и копим play-событие.
  function markCurrent(i: number) {
    if (queue.length === 0) return;
    const clamped = Math.max(0, Math.min(i, queue.length - 1));
    const t = queue[clamped];
    if (t && clamped !== playingIdx) {
      pendingEvents.current.push({ track_id: t.track_id, action: "play" });
    }
    setPlayingIdx(clamped);
    setPhoneMirror(false); // ручной выбор = управление у KumaFlow Brain
    touchLocal();
  }

  // Авто-докрутка хвоста: осталось мало — добрать +10 с накопленными событиями.
  // Зеркало телефона НЕ докручиваем — иначе серверная пачка затирает/разбавляет
  // список телефона (пин-понг 10→20→10 по тику). Вернуть докрутку: «Докрутить»
  // или клик по треку.
  useEffect(() => {
    if (!liveRefill || phoneMirror || queue.length === 0 || busy) return;
    if (queue.length - 1 - playingIdx <= REFILL_THRESHOLD) void more(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [playingIdx, queue.length, liveRefill, phoneMirror]);

  // ЕДИНЫЙ тик внешних плееров: live + nowPlaying одним снапшотом раз в 10с.
  // Слот плеера выбирается селектором (deviceSel) или авто (самый свежий).
  // Каждый плеер пишет в СВОЙ слот — слоты друг друга не затирают, поэтому
  // «Сейчас #6 vs Продолжить #1» больше невозможно: веб зеркалит один слот.
  // Приоритет внутри слота:
  //   свежий слот (<60с) — владелец очереди, его current побеждает;
  //   слот 60–300с — очередь его, но current может поправить Navidrome,
  //     если трек из Navidrome есть в очереди;
  //   слота нет — Navidrome подсвечивает/перестраивает как раньше.
  // Локальные правки (докрутка/клик) свежее публикации — слепок не затирает.
  const deviceSelRef = useRef<string | null>(null);
  deviceSelRef.current = deviceSel;
  useEffect(() => {
    if ((!followPhone && !followNavidrome) || !userId) return;
    let stop = false;
    const tick = async () => {
      try {
        const sel = deviceSelRef.current;
        const [live, np] = await Promise.all([
          followPhone ? api.waveLive(userId, sel).catch(() => null) : Promise.resolve(null),
          followNavidrome ? api.nowPlaying(userId, 1).catch(() => null) : Promise.resolve(null),
        ]);
        if (stop) return;
        if (live?.devices) setDevices(live.devices);
        // Закреплённый плеер протух, а другой жив — уходим в авто,
        // иначе веб вечно показывает мёртвый слот («KumaFlow Brain не знает что показать»).
        if (sel && (!live?.queue?.length) && (live?.devices?.length ?? 0) > 0) {
          const other = (live?.devices ?? []).find((d) => d.device_id !== sel && d.age_sec <= 300);
          if (other) {
            pinDevice(null);
            return;
          }
        }
        if (stop) return;
        const snapQueue = queueRef.current;
        const snapIdx = idxRef.current;

        let nextQueue: WaveTrack[] | null = null;
        let nextIdx: number | null = null;
        let mirror = false;

        if (live && live.queue?.length && (live.age_sec == null || live.age_sec <= 300)) {
          setPhoneAge(live.age_sec ?? null);
          setLiveMeta({
            position_sec: live.position_sec ?? null,
            device: live.device ?? null,
            paused: live.paused ?? false,
          });
          const phoneTs = Date.now() - (live.age_sec ?? 0) * 1000;
          if (lastLocalEdit.current <= phoneTs) {
            const deduped = dedupLive(mapLiveQueue(live.queue));
            const ids = deduped.map((t) => t.track_id).join("|");
            if (snapQueue.map((t) => t.track_id).join("|") !== ids) {
              nextQueue = deduped;
            }
            const base = nextQueue ?? snapQueue;
            const baseIds = (nextQueue ?? deduped).map((t) => t.track_id).join("|");
            void baseIds;
            nextIdx = liveCurrentIdx(live, nextQueue ?? deduped);
            void base;
            mirror = true;
            // Navidrome-коррекция при несвежем телефоне: плеер мог уйти вперёд,
            // а телефон публикует редко. Только если трек Navidrome есть в очереди.
            const extId = np?.playing?.track_id;
            if (
              extId && (live.age_sec ?? 0) > 60 &&
              extId !== lastSyncedExternal.current
            ) {
              const target = (nextQueue ?? deduped).findIndex((t) => t.track_id === extId);
              if (target >= 0 && target !== nextIdx) {
                lastSyncedExternal.current = extId;
                pendingEvents.current.push({ track_id: extId, action: "play" });
                nextIdx = target;
              }
            } else if (extId) {
              lastSyncedExternal.current = extId;
            }
          }
        } else {
          // Телефон молчит/протух — зеркалить нечего.
          setPhoneAge(live?.age_sec ?? null);
          if (live && !live.queue?.length) setLiveMeta({});
          const extId = np?.playing?.track_id;
          if (extId && extId !== lastSyncedExternal.current && snapQueue.length > 0) {
            const idx = snapQueue.findIndex((t) => t.track_id === extId);
            lastSyncedExternal.current = extId;
            if (idx >= 0) {
              if (idx !== snapIdx) {
                pendingEvents.current.push({ track_id: extId, action: "play" });
                nextIdx = idx;
              }
            } else if (!mirror) {
              // Трека нет в очереди и это не зеркало — перестроить хвост.
              try {
                const r = await api.waveContinue({
                  user_id: userId,
                  queue: snapQueue.map((t) => t.track_id),
                  current_track_id: extId,
                  count: 10,
                  settings: { ...(mood ? { mood } : {}), ...(country ? { country } : {}) },
                  recent_events: [...drainEvents(), { track_id: extId, action: "play" }],
                });
                if (stop) return;
                noteMeta(r);
                nextQueue = appendFresh(snapQueue, (r.tracks ?? []) as WaveTrack[]).slice(0, 100);
                touchLocal();
              } catch {
                /* внешний плеер молчит — очередь живёт сама */
              }
            }
          }
        }

        if (nextQueue) setQueue(nextQueue);
        if (nextIdx != null && nextIdx !== idxRef.current) setPlayingIdx(nextIdx);
        setPhoneMirror(mirror);
      } catch {
        /* сеть молчит — очередь живёт сама */
      }
    };
    const id = setInterval(tick, 10000);
    void tick();
    return () => { stop = true; clearInterval(id); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [followPhone, followNavidrome, userId, mood, deviceSel]);

  const curLook = moodLook(cur?.mood ?? "");
  const CurIcon = curLook.icon;

  return (
    <>
      <PageHeader
        title="Моя волна"
        subtitle="Что KumaFlow Brain поставит дальше и на чём выбор сделан — та же очередь, что уйдёт в плеер клиента"
        actions={
          <div className="flex items-center gap-2 flex-wrap">
            <select
              className="kuma-input kuma-input-inline w-48"
              value={userId}
              onChange={(e) => { setUserId(e.target.value); setQueue([]); setPlayingIdx(0); setPhoneMirror(false); setMeta({}); pendingEvents.current = []; lastLocalEdit.current = 0; }}
            >
              {ids.map((u) => (
                <option key={u.id} value={u.id}>{u.username}</option>
              ))}
            </select>
            <select
              className="kuma-input kuma-input-inline w-40"
              value={mood}
              onChange={(e) => void changeMood(e.target.value)}
              title="Настроение волны — общее для всех устройств: выбрал здесь — мобила и ПК подхватят; «авто» снимает пилюлю везде"
            >
              <option value="">Настроение: авто</option>
              {moodOptions.map((m) => (
                <option key={m} value={m}>{m}</option>
              ))}
            </select>
            <select
              className="kuma-input kuma-input-inline w-40"
              value={country}
              onChange={(e) => void changeCountry(e.target.value)}
              title="Страна артиста (из моста): слушать только своё. Пусто — без ограничения"
            >
              <option value="">Страна: любая</option>
              {(countriesData?.countries ?? []).map((c) => (
                <option key={c.code} value={c.code}>{c.code} · {c.artists}</option>
              ))}
            </select>
              <Button onClick={() => more(queue.length === 0)} disabled={busy || !userId}>
                {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4" />}
                {queue.length === 0 ? "Запустить волну" : phoneMirror ? `Взять управление +${lastBatch ?? 10}` : `Докрутить +${lastBatch ?? 10}`}
              </Button>
          </div>
        }
      />

      {(profile?.counts?.onboarding_likes ?? 0) > 0 && (
        <Card className="!py-3 mb-3">
          <div className="flex items-start gap-2 text-xs text-muted">
            <Sparkles className="w-4 h-4 shrink-0 mt-0.5" />
            <span>
              Вкус обучен мастером холодного старта: <b>{profile?.counts?.onboarding_likes ?? 0}</b> стартовых лайков помечены как <code>onboarding</code> и не считаются «реальными» для тёплого порога
              ({(profile?.counts?.real_likes ?? 0) === 0 ? "настоящих лайков пока 0" : `настоящих: ${profile?.counts?.real_likes}`}).
              Волна опирается на жанры и артистов из мастера (вес ×0.5) и теплеет по мере реальных прослушиваний — плавно, без ступеньки на пороге.
            </span>
          </div>
        </Card>
      )}

      {(() => {
        const w = profile?.counts?.warm;
        if (!w || w.ramp >= 0.999) return null;
        const pct = Math.max(0, Math.min(100, Math.round(w.ramp * 100)));
        const stageLabel = w.stage === "cold" ? "холодная волна" : w.stage === "warm" ? "тёплая волна" : "прогрев";
        return (
          <Card className="!py-3 mb-3">
            <div className="flex items-center justify-between gap-3 text-xs mb-1.5">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <Sparkles className="w-4 h-4" /> Прогрев вкуса: {stageLabel} · {pct}%
              </span>
              <span className="text-muted tabular-nums">
                {w.effective_likes.toFixed(1)} / {w.threshold} условных лайков
              </span>
            </div>
            <div className="h-1.5 rounded-full bg-border overflow-hidden" title="Плавный переход весов от холодной волны к тёплой">
              <div className="h-full rounded-full bg-accent transition-all" style={{ width: `${Math.max(3, pct)}%` }} />
            </div>
            <div className="text-[11px] text-muted mt-1.5">
              реальные лайки: <b>{w.real_likes}</b> + стартовые: <b>{w.onboarding_likes}</b> × {w.onboarding_weight} (вес мастера) = <b>{w.effective_likes.toFixed(1)}</b>.
              На {w.threshold} веса становятся полностью тёплыми; до этого холодные и тёплые веса смешиваются пропорционально.
            </div>
          </Card>
        );
      })()}

      <Section title="Радио по якорю">
        <Card className="!py-3">
          <div className="flex items-center gap-2 sm:gap-3 flex-wrap">
            <span className="inline-flex items-center gap-1.5 text-sm font-medium shrink-0">
              <Radio className="w-4 h-4" /> Якорь:
            </span>
            <select
              className="kuma-input kuma-input-inline w-36"
              value={seedKind}
              onChange={(e) => setSeedKind(e.target.value as SeedKind)}
              disabled={seedBusy}
              title="Что станет якорем радио"
            >
              <option value="artist">Артист</option>
              <option value="album">Альбом</option>
              <option value="track">Трек (ID)</option>
              <option value="genre">Жанр</option>
              <option value="mood">Настроение</option>
              <option value="activity">Занятие</option>
              <option value="decade">Десятилетие</option>
            </select>
            {seedKind === "artist" && (
              <>
                <input
                  className="kuma-input kuma-input-inline w-44" list="wave-seed-artists"
                  placeholder="Артист" value={seedArtist}
                  onChange={(e) => setSeedArtist(e.target.value)} disabled={seedBusy}
                />
                <datalist id="wave-seed-artists">
                  {(profile?.artists ?? []).slice(0, 40).map((a) => <option key={a.name} value={a.name} />)}
                </datalist>
              </>
            )}
            {seedKind === "album" && (
              <>
                <input
                  className="kuma-input kuma-input-inline w-44" placeholder="Альбом" value={seedAlbum}
                  onChange={(e) => setSeedAlbum(e.target.value)} disabled={seedBusy}
                />
                <input
                  className="kuma-input kuma-input-inline w-40" list="wave-seed-artists"
                  placeholder="Артист (необяз.)" value={seedArtist}
                  onChange={(e) => setSeedArtist(e.target.value)} disabled={seedBusy}
                />
              </>
            )}
            {seedKind === "track" && (
              <input
                className="kuma-input kuma-input-inline w-64" placeholder="ID трека (внутренний или внешний)"
                value={seedTrack} onChange={(e) => setSeedTrack(e.target.value)} disabled={seedBusy}
                title="Внутренний id KumaFlow Brain или external_id из медиасервера"
              />
            )}
            {seedKind === "genre" && (
              <>
                <input
                  className="kuma-input kuma-input-inline w-44" list="wave-seed-genres"
                  placeholder="Жанр" value={seedGenre}
                  onChange={(e) => setSeedGenre(e.target.value)} disabled={seedBusy}
                />
                <datalist id="wave-seed-genres">
                  {(profile?.genres ?? []).slice(0, 40).map((g) => <option key={g.name} value={g.name} />)}
                </datalist>
              </>
            )}
            {seedKind === "mood" && (
              <>
                <input
                  className="kuma-input kuma-input-inline w-44" list="wave-seed-moods"
                  placeholder="Настроение" value={seedMood}
                  onChange={(e) => setSeedMood(e.target.value)} disabled={seedBusy}
                />
                <datalist id="wave-seed-moods">
                  {moodOptions.map((m) => <option key={m} value={m} />)}
                </datalist>
              </>
            )}
            {seedKind === "activity" && (
              <select
                className="kuma-input kuma-input-inline w-44" value={seedActivity}
                onChange={(e) => setSeedActivity(e.target.value)} disabled={seedBusy}
              >
                {ACTIVITY_OPTIONS.map((a) => <option key={a.code} value={a.code}>{a.label}</option>)}
              </select>
            )}
            {seedKind === "decade" && (
              <select
                className="kuma-input kuma-input-inline w-32" value={seedDecade}
                onChange={(e) => setSeedDecade(e.target.value)} disabled={seedBusy}
              >
                {DECADE_OPTIONS.map((d) => <option key={d} value={String(d)}>{d}-е</option>)}
              </select>
            )}
            <Button onClick={() => void startSeed()} disabled={seedBusy || !userId}>
              {seedBusy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Radio className="w-4 h-4" />}
              Запустить радио
            </Button>
            {activeSeed && (
              <span className="inline-flex items-center gap-1.5 rounded-full border border-border pl-2.5 pr-1 py-1 text-xs bg-surface max-w-full">
                <span
                  className="truncate max-w-[220px]"
                  title={`Якорь: ${SEED_KIND_LABEL[activeSeed.kind] ?? activeSeed.kind} · ${activeSeed.ref}`}
                >
                  Волна по: <b>{activeSeed.label}</b>
                </span>
                {activeSeed.playlist_id && (
                  <Link href={`/playlists/${activeSeed.playlist_id}` as any} className="kuma-link text-[11px] shrink-0">
                    плейлист
                  </Link>
                )}
                <button
                  onClick={() => void clearSeed()} disabled={seedBusy}
                  className="rounded-full hover:bg-border p-1 shrink-0"
                  title="Снять якорь — волна снова по вкусу" aria-label="Снять якорь"
                >
                  <RotateCcw className="w-3 h-3" />
                </button>
              </span>
            )}
          </div>
          <div className="text-[11px] text-muted mt-2">
            {activeSeed
              ? `Активный якорь (${SEED_KIND_LABEL[activeSeed.kind] ?? activeSeed.kind}) держит вайб следующих докруток; «Запустить радио» сразу строит очередь по якорю. Снять — кнопка ↺ на капсуле.`
              : "Якорь задаёт стиль волны: артист, альбом, трек, жанр, настроение, занятие или десятилетие. Пока якорь активен, докрутки держат его вайб; снять можно в любой момент."}
          </div>
        </Card>
      </Section>

      {cur && (
        <Section title="Сейчас играет">
          <Card className="!p-3 sm:!p-4 shadow-md">
            <div className="flex items-center gap-3 min-w-0">
              <button
                onClick={scrollToCurrent}
                className="flex items-center gap-3 min-w-0 flex-1 text-left group"
                title="Показать текущий в списке"
              >
                <div className="relative shrink-0">
                  <TrackCover
                    trackId={cur.track_id}
                    coverArtId={cur.cover_art_id}
                    size={200}
                    className="w-12 h-12 sm:w-14 sm:h-14 rounded-xl"
                  />
                  <span className="absolute -bottom-1 -right-1 kuma-eq !h-3 bg-bg rounded-full px-1" aria-label="сейчас">
                    <span /><span /><span />
                  </span>
                </div>
                <div className="min-w-0 flex-1">
                  <div className="text-[11px] uppercase tracking-wider text-muted flex items-center gap-2">
                    <span className="inline-flex items-center gap-1">
                      <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
                      #{playingIdx + 1} из {queue.length}
                      {phoneMirror
                        ? ` · ${devLabel(liveMeta.device || deviceSel).slice(0, 24)}${phoneAge != null ? ` · ${phoneAge} сек назад` : ""}`
                        : " · KumaFlow Brain"}
                      {liveMeta.position_sec != null && phoneMirror
                        ? ` · с ${fmtSec(liveMeta.position_sec)}${liveMeta.device ? ` · ${devLabel(liveMeta.device)}` : ""}${liveMeta.paused ? " · пауза" : ""}`
                        : ""}
                    </span>
                  </div>
                  <div className="truncate font-semibold leading-tight group-hover:underline underline-offset-4">
                    {cur.artist_name ? `${cur.artist_name} — ` : ""}{cur.title}
                  </div>
                  <div className="text-[11px] text-muted truncate" title={queueReason(cur.reason)}>
                    {queueReason(cur.reason)} · скор {cur.score?.toFixed(2)}
                  </div>
                  {(cur.tags?.length ?? 0) > 0 && (
                    <div className="mt-1 flex flex-wrap gap-1">
                      {(cur.tags ?? []).slice(0, 5).map((tg) => (
                        <span
                          key={`cur-tag-${tg.key || tg.label}`}
                          className="rounded-full border border-border/70 bg-surface px-1.5 py-0.5 text-[10px] text-muted"
                          title={`CLAP-тег · ${tg.cat} · ${Number(tg.score).toFixed(2)}`}
                        >
                          {tg.label}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              </button>
              <span
                className="inline-flex items-center gap-2 rounded-full px-3 py-1.5 text-xs font-semibold text-white shadow shrink-0"
                style={{ background: curLook.bg }}
              >
                <CurIcon className="w-3.5 h-3.5" />
                {cur.mood ?? "без настроения"}
                {cur.energy != null && <span className="opacity-80 tabular-nums">⚡{cur.energy.toFixed(2)}</span>}
              </span>
              <ArrowRight className="w-4 h-4 text-muted shrink-0 hidden md:block" />
              {nxt && nxt.track_id !== cur.track_id && (
                <button onClick={() => markCurrent(playingIdx + 1)} className="hidden md:flex items-center gap-2 min-w-0 max-w-[260px] text-left opacity-80 hover:opacity-100 transition-opacity" title="Следующий — клик чтобы перейти">
                  <TrackCover trackId={nxt.track_id} coverArtId={nxt.cover_art_id} size={100} className="w-9 h-9 rounded-lg" />
                  <span className="min-w-0">
                    <span className="block text-[10px] uppercase tracking-wider text-muted">Дальше</span>
                    <span className="block truncate text-sm font-medium">{nxt.artist_name ? `${nxt.artist_name} — ` : ""}{nxt.title}</span>
                  </span>
                </button>
              )}
            </div>
            <div className="mt-2 h-1 rounded-full bg-border overflow-hidden" title={`Трек ${playingIdx + 1} из ${queue.length}`}>
              <div
                className="h-full rounded-full transition-all"
                style={{ width: `${queue.length ? ((playingIdx + 1) / queue.length) * 100 : 0}%`, background: curLook.bg }}
              />
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px]">
              <span className="text-muted">Настроить волну:</span>
              <button
                type="button"
                disabled={fbBusy || !cur.artist_name}
                onClick={() => void sendTasteFeedback("artist", cur.artist_name, "more", "Будет больше такого артиста")}
                className="rounded-full border border-border px-2 py-0.5 hover:bg-border/50 disabled:opacity-50"
                title="Чаще поднимать этого артиста в волне"
              >
                + Больше такого
              </button>
              <button
                type="button"
                disabled={fbBusy || !cur.artist_name}
                onClick={() => void sendTasteFeedback("artist", cur.artist_name, "less", "Будет меньше такого артиста")}
                className="rounded-full border border-border px-2 py-0.5 hover:bg-border/50 disabled:opacity-50"
                title="Реже поднимать этого артиста в волне"
              >
                − Меньше такого
              </button>
              <button
                type="button"
                disabled={fbBusy}
                onClick={() => void notMyVibe(cur)}
                className="rounded-full border border-amber-300 px-2 py-0.5 text-amber-700 dark:text-amber-300 hover:bg-amber-50/50 disabled:opacity-50"
                title="Штраф жанру и настроению текущего трека (не бан)"
              >
                Не в этом вайбе
              </button>
            </div>
            <div className="mt-2 flex items-center gap-2 flex-wrap">
              <span className="text-[11px] text-muted">
                {cur.mood && nxt?.mood && nxt.track_id !== cur.track_id
                  ? cur.mood === nxt.mood
                    ? "держим вайб"
                    : `переход: ${cur.mood} → ${nxt.mood}`
                  : phoneMirror
                    ? `очередь «${devLabel(liveMeta.device || deviceSel).slice(0, 24)}» — KumaFlow Brain не докручивает, пока не возьмёшь управление`
                    : "KumaFlow Brain подбирает по аудио + вкусу (+ коллаборация, если включена)"}
              </span>
              {followPhone && phoneMirror && phoneAge != null && phoneAge > 60 && (
                <span className="text-[11px] rounded-full border border-amber-300 px-2 py-0.5 text-amber-700 dark:text-amber-300" title="Плеер давно не публиковал очередь — текущий трек может уже смениться">
                  очередь {phoneAge} сек назад — возможно устарело
                </span>
              )}
              {drift?.severity && (
                <span className="text-[11px] rounded-full border border-amber-300 px-2 py-0.5 text-amber-700 dark:text-amber-300" title={drift.temp_banned_genres.length ? `Временно мимо: ${drift.temp_banned_genres.join(", ")}` : undefined}>
                  остываем: {drift.consecutive_skips} скипа подряд — энергию вниз
                </span>
              )}
              {adaptive && (
                <span className="text-[11px] rounded-full border border-sky-300 px-2 py-0.5 text-sky-700 dark:text-sky-300" title="KumaFlow Brain урезал пачку, чтобы новый вайб был слышен быстрее">
                  быстрая пачка{lastBatch ? ` · +${lastBatch}` : ""}: {adaptive}
                </span>
              )}
              {meta.collab && (
                <span
                  className={`text-[11px] rounded-full border px-2 py-0.5 ${
                    meta.collab.applied
                      ? "border-emerald-300 text-emerald-700 dark:text-emerald-300"
                      : meta.collab.enabled
                        ? "border-amber-300 text-amber-700 dark:text-amber-300"
                        : "border-border text-muted"
                  }`}
                  title={
                    meta.collab.applied
                      ? `Коллаборация включена (opt-in): на сервере ${meta.collab.users} слушателей с сигналами (порог ${meta.collab.min_users}).`
                      : meta.collab.enabled
                        ? `Коллаборация включена, но сигналов мало: ${meta.collab.users} из ${meta.collab.min_users} слушателей. Волна остаётся личной.`
                        : "Коллаборация выключена (opt-in по умолчанию): только личный вкус. Включить — Настройки → Волна → Коллаборация."
                  }
                >
                  {meta.collab.applied
                    ? `коллаб: вкл · ${meta.collab.users} слуш.`
                    : meta.collab.enabled
                      ? `коллаб: мало сигналов (${meta.collab.users}/${meta.collab.min_users})`
                      : "коллаб: выкл (opt-in)"}
                </span>
              )}
              {meta.pool?.cold_profile && (
                <span
                  className="text-[11px] rounded-full border border-sky-300 px-2 py-0.5 text-sky-700 dark:text-sky-300"
                  title="Холодный профиль: пул собран из топ-жанров и топ-артистов (включая вкус из мобильного приложения ×0.5)"
                >
                  пул: холодный профиль (жанры + артисты)
                </span>
              )}
              {meta.pool?.radio_anchor && (
                <span
                  className="text-[11px] rounded-full border border-violet-300 px-2 py-0.5 text-violet-700 dark:text-violet-300"
                  title="В пуле есть соседи активного якоря радио"
                >
                  пул: якорь радио
                </span>
              )}
              {(meta.pool?.clap_anchor ?? 0) > 0 && (
                <span
                  className="text-[11px] rounded-full border border-violet-300 px-2 py-0.5 text-violet-700 dark:text-violet-300"
                  title="Соседи активного якоря по CLAP kNN / тегам — главный сигнал сходства в радио"
                >
                  CLAP-якорь ×{meta.pool?.clap_anchor}
                </span>
              )}
              {(meta.pool?.extra_pool ?? 0) > 0 && (
                <span
                  className="text-[11px] rounded-full border border-sky-300 px-2 py-0.5 text-sky-700 dark:text-sky-300"
                  title="Смысловой добор (настроение/занятие/эпоха) по CLAP-тексту или тегам"
                >
                  смысловой пул ×{meta.pool?.extra_pool}
                </span>
              )}
              {(meta.pool?.collab_tracks ?? 0) > 0 && (
                <span
                  className="text-[11px] rounded-full border border-emerald-300 px-2 py-0.5 text-emerald-700 dark:text-emerald-300"
                  title="Коллаборативные треки в пуле этой пачки"
                >
                  +{meta.pool?.collab_tracks} коллаб-треков в пуле
                </span>
              )}
              {meta.channel_mix && Object.keys(meta.channel_mix).length > 0 && (
                <span className="text-[11px] text-muted" title="Чем вытянута эта пачка: сколько треков по ведущему каналу">
                  пачка: {Object.entries(meta.channel_mix).map(([k, v]) => `${CHANNEL_LABEL[k] ?? k} ×${v}`).join(" · ")}
                </span>
              )}
            </div>
          </Card>
          <Card className="!py-3 mt-3">
            <div className="flex items-center gap-4 flex-wrap text-xs text-muted">
              <label className="flex items-center gap-1.5 cursor-pointer">
                <input type="checkbox" checked={liveRefill} onChange={(e) => setLiveRefill(e.target.checked)} />
                Авто-докрутка (≤{REFILL_THRESHOLD} — +{lastBatch ?? 10})
              </label>
              <label className="flex items-center gap-1.5 cursor-pointer" title="Каждый плеер шлёт очередь в POST /api/wave/publish в СВОЙ слот (device) — страница зеркалит выбранный ниже плеер">
                <input type="checkbox" checked={followPhone} onChange={(e) => setFollowPhone(e.target.checked)} />
                Плееры{phoneAge != null && phoneAge <= 300 ? ` · ${phoneAge} сек назад` : ""}
              </label>
              {devices.length > 0 && (
                <span className="flex items-center gap-1.5 flex-wrap" title="Каждый плеер — свой слот очереди. Авто = самый свежий слот (все устройства учтены). Клик — закрепить плеер">
                  <button
                    onClick={() => pinDevice(null)}
                    className={`kuma-pill transition-colors ${deviceSel == null ? "!bg-text !text-bg font-semibold" : "hover:text-text"}`}
                  >
                    Авто
                  </button>
                  {devices.map((d) => (
                    <button
                      key={d.device_id}
                      onClick={() => pinDevice(d.device_id)}
                      className={`kuma-pill transition-colors ${deviceSel === d.device_id ? "!bg-text !text-bg font-semibold" : "hover:text-text"}`}
                      title={`${d.queue_len} треков · ${d.age_sec} сек назад${d.paused ? " · пауза" : ""}`}
                    >
                      {/* Своё имя устройства вместо сырого UUID (профиль → Мои устройства). */}
                      {(devNames[d.device_id] || d.device || d.device_id).slice(0, 18)}{d.age_sec <= 300 ? ` · ${d.age_sec}с` : " · молчит"}
                    </button>
                  ))}
                </span>
              )}
              <label className="flex items-center gap-1.5 cursor-pointer" title="Раз в 10 сек смотрим, что играет во внешнем плеере, и подсвечиваем">
                <input type="checkbox" checked={followNavidrome} onChange={(e) => setFollowNavidrome(e.target.checked)} />
                Navidrome
              </label>
              {busy && <span className="inline-flex items-center gap-1"><Loader2 className="w-3 h-3 animate-spin" /> KumaFlow Brain докладывает…</span>}
            </div>
          </Card>
        </Section>
      )}

      <Section
        title={queue.length > 0 ? `Что дальше · ${queue.length}` : "Что дальше"}
        action={
          queue.length > 0 ? (
            <button onClick={scrollToCurrent} className="kuma-pill hover:text-text transition-colors" title="Прокрутить к текущему треку">
              <ArrowDown className="w-3 h-3" /> К текущему · #{playingIdx + 1}
            </button>
          ) : undefined
        }
      >
        <Card className="relative !p-2 sm:!p-3">
          {queue.length === 0 ? (
            <div className="text-sm text-muted text-center py-8">
              Пусто — нажми «Запустить волну» или включи «Подсвечивать…» и запусти трек во внешнем плеере: страница подхватит его сама.
            </div>
          ) : (
            <>
              <div ref={listRef} className="kuma-queue-scroll relative pl-6 max-h-[620px] overflow-y-auto pr-1 py-1">
                <div className="absolute left-[9px] top-2 bottom-2 w-px bg-border" aria-hidden />
                <div className="space-y-1">
                  {queue.map((t, i) => {
                    const active = i === playingIdx;
                    const past = i < playingIdx;
                    const look = moodLook(t.mood ?? "");
                    const Icon = look.icon;
                    return (
                      <div
                        key={`${t.track_id}-${i}`}
                        ref={(el) => {
                          if (el) itemRefs.current.set(i, el);
                          else itemRefs.current.delete(i);
                        }}
                        onClick={() => markCurrent(i)}
                        className={`kuma-wave-item group relative flex items-center gap-3 rounded-xl px-2 py-2 -ml-2 cursor-pointer transition-all border ${
                          active
                            ? "bg-[color-mix(in_srgb,var(--surface)_60%,transparent)] border-[color-mix(in_srgb,var(--accent)_25%,transparent)] shadow-md"
                            : "border-transparent hover:bg-border/40 hover:border-border/60"
                        } ${past ? "opacity-55" : ""}`}
                        style={{ animationDelay: `${Math.min(i, 12) * 45}ms` }}
                        title="Клик — пометить как «сейчас играет»"
                      >
                        <span className={`absolute -left-4 w-[19px] h-[19px] rounded-full text-[10px] flex items-center justify-center border tabular-nums ${active ? "bg-text text-bg border-text font-bold" : "border-border bg-bg text-muted"}`}>
                          {i + 1}
                        </span>
                        <div className="relative shrink-0">
                          <TrackCover
                            trackId={t.track_id}
                            coverArtId={t.cover_art_id}
                            size={100}
                            className="w-10 h-10 rounded-lg"
                          />
                          <span className="absolute inset-0 rounded-lg bg-black/45 opacity-0 group-hover:opacity-100 transition-opacity flex items-center justify-center">
                            <Play className="w-4 h-4 text-white" />
                          </span>
                        </div>
                        <div className="min-w-0 flex-1">
                          <Link
                            href={`/track/${t.track_id}`}
                            onClick={(e) => e.stopPropagation()}
                            className="kuma-link truncate block font-medium leading-tight"
                          >
                            {t.artist_name ? `${t.artist_name} — ` : ""}{t.title}
                          </Link>
                          {/* На чём выбор сделан: причина + скор + покомпонентный скоринг */}
                          <div className="flex items-center gap-2 min-w-0">
                            {t.channel && (
                              <span
                                className="shrink-0 rounded-full border border-border px-1.5 py-0.5 text-[10px] text-muted bg-bg"
                                title={`Канал, вытянувший трек: ${CHANNEL_LABEL[t.channel] ?? t.channel}`}
                              >
                                {CHANNEL_LABEL[t.channel] ?? t.channel}
                              </span>
                            )}
                            <div className="text-[11px] text-muted truncate flex-1" title={queueReason(t.reason)}>
                              {queueReason(t.reason)}
                            </div>
                            <div className="hidden sm:flex items-center gap-1.5 shrink-0" title={`Скор ${t.score?.toFixed(2)}`}>
                              <div className="w-10 h-1 rounded-full bg-border overflow-hidden">
                                <div className="h-full rounded-full bg-text/60" style={{ width: `${Math.min(100, Math.max(4, (t.score ?? 0) * 100))}%` }} />
                              </div>
                              <span className="text-[10px] tabular-nums text-muted">{t.score?.toFixed(2)}</span>
                            </div>
                          </div>
                          {(t.reasons?.length ?? 0) > 0 && (
                            <div className="mt-1 flex flex-wrap gap-1">
                              {(t.reasons ?? []).slice(0, active ? 3 : 1).map((rs, ri) => (
                                <span
                                  key={`why-${t.track_id}-${ri}`}
                                  className="rounded-full border border-border bg-surface px-1.5 py-0.5 text-[10px] font-medium text-text/80"
                                  title={rs.text}
                                >
                                  почему: {rs.text}
                                </span>
                              ))}
                            </div>
                          )}
                          {(t.tags?.length ?? 0) > 0 && (
                            <div className="mt-1 flex flex-wrap gap-1">
                              {(t.tags ?? []).slice(0, active ? 5 : 3).map((tg) => (
                                <span
                                  key={`tag-${t.track_id}-${tg.key || tg.label}`}
                                  className="rounded-full border border-border/70 bg-surface px-1.5 py-0.5 text-[10px] text-muted"
                                  title={`CLAP-тег · ${tg.cat} · ${Number(tg.score).toFixed(2)}`}
                                >
                                  {tg.label}
                                </span>
                              ))}
                            </div>
                          )}
                          {active && t.comp ? (
                            <div className="mt-1 flex flex-wrap gap-1">
                              {(t.top_channels ?? []).slice(0, 4).map((c) => (
                                <span
                                  key={`ch-${c}`}
                                  className="rounded-full border border-border px-1.5 py-0.5 text-[10px] font-medium text-muted bg-surface"
                                  title={`Ведущий канал: ${CHANNEL_LABEL[c] ?? c}${t.channels?.[c] != null ? ` · вес ${t.channels[c].toFixed(3)}` : ""}`}
                                >
                                  канал: {CHANNEL_LABEL[c] ?? c}
                                </span>
                              ))}
                              {COMP_LABELS.map(({ key, label }) => {
                                const v = t.comp?.[key];
                                if (v == null) return null;
                                return (
                                  <span
                                    key={key}
                                    className="rounded-full border border-border px-1.5 py-0.5 text-[10px] tabular-nums text-muted bg-bg"
                                    title={`${label}: ${v.toFixed(2)}`}
                                  >
                                    {label} {v.toFixed(2)}
                                  </span>
                                );
                              })}
                            </div>
                          ) : null}
                        </div>
                        {t.like === true && (
                          <span
                            className="inline-flex items-center justify-center w-6 h-6 rounded-full bg-rose-500/15 text-rose-500 shrink-0"
                            title="В избранном — лайк с плеера долетел"
                          >
                            <Heart className="w-3.5 h-3.5 fill-current" />
                          </span>
                        )}
                        {t.like === false && (
                          <span
                            className="inline-flex items-center justify-center w-6 h-6 rounded-full bg-border text-muted shrink-0"
                            title="Дизлайк — KumaFlow Brain учтёт в следующих докрутках"
                          >
                            <ThumbsDown className="w-3.5 h-3.5" />
                          </span>
                        )}
                        {t.mood && (
                          <span
                            className="hidden sm:inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[11px] font-medium text-white shrink-0 shadow-sm"
                            style={{ background: look.bg }}
                            title={[...(t.moods ?? [])].join(", ")}
                          >
                            <Icon className="w-3 h-3" />
                            {t.mood}
                          </span>
                        )}
                        {active && (
                          <span className="kuma-eq shrink-0" aria-label="сейчас">
                            <span /><span /><span />
                          </span>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
              {/* Плавающая кнопка «вернуться к текущему» — видна только когда текущий вне экрана */}
              {showJump && cur && (
                <button
                  onClick={scrollToCurrent}
                  className="kuma-jump-btn absolute bottom-4 left-1/2 -translate-x-1/2 inline-flex items-center gap-2 rounded-full px-4 py-2 text-sm font-medium shadow-lg border border-border bg-text text-bg hover:opacity-90 transition-all max-w-[90%]"
                >
                  <ArrowDown className="w-4 h-4 shrink-0" />
                  <span className="truncate">
                    К текущему · #{playingIdx + 1} — {cur.artist_name ? `${cur.artist_name} — ` : ""}{cur.title}
                  </span>
                </button>
              )}
            </>
          )}
        </Card>
      </Section>
    </>
  );
}
