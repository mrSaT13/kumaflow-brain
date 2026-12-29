"use client";

import Link from "next/link";
import useSWR from "swr";
import { useEffect, useRef, useState } from "react";
import { ChevronLeft, ChevronRight, Database, RefreshCw } from "lucide-react";
import { Badge, Button, EmptyState, Input, PageHeader, Section } from "@/components/ui";
import { useConfirm } from "@/components/dialog";
import { useToast, fmtErr } from "@/components/toasts";
import { api, type Track, type RecannonicalizePlan } from "@/lib/api";
import { useIsAdmin } from "@/lib/useIsAdmin";
import { warmCovers } from "@/lib/coverWarm";
import { fmtDuration } from "@/lib/format";

const PAGE_SIZE = 100;

const SOURCE_LABELS: Record<string, string> = {
  navidrome: "Navidrome",
  disk: "Файлы",
  demo: "Демо",
};

function HealthStat({ label, value, hint }: { label: string; value: number; hint: string }) {
  return (
    <div className="kuma-card p-4">
      <div className="text-xs uppercase tracking-wider text-muted">{label}</div>
      <div className="mt-1 text-2xl font-semibold tabular-nums">{value.toLocaleString("ru-RU")}</div>
      <div className="text-xs text-muted">{hint}</div>
    </div>
  );
}

export default function LibraryPage() {
  const [confirmNode] = useConfirm();
  const toast = useToast();
  const [q, setQ] = useState("");
  const [qDebounced, setQDebounced] = useState("");
  const [genre, setGenre] = useState<string>("");
  const [mood, setMood] = useState<string>("");
  const [country, setCountry] = useState<string>("");
  const [source, setSource] = useState<string>("");
  const [page, setPage] = useState(0);
  // Дубли/перелив вынесены в отдельную вкладку: треки и разбор двух
  // источников — разные задачи, и раньше перелив прятался под длинным списком.
  const [tab, setTab] = useState<"tracks" | "duplicates">("tracks");

  useEffect(() => {
    const t = setTimeout(() => {
      setQDebounced(q);
      setPage(0);
    }, 400);
    return () => clearTimeout(t);
  }, [q]);

  useEffect(() => {
    setPage(0);
  }, [genre, mood, country, source]);

  const offset = page * PAGE_SIZE;

  // Активная задача спрашивается ПЕРЕД списком треков: от неё теперь зависит
  // частота опроса (см. refreshInterval ниже). Порядок хуков это позволяет.
  const { data: current } = useSWR("/api/scan/runs/current", () => api.currentRun(), { refreshInterval: 2000 });
  const isRunning = current?.current?.status === "running" || current?.current?.status === "queued";

  const { data, isLoading, mutate } = useSWR(
    ["tracks", qDebounced, genre, mood, country, source, page],
    () =>
      api.listTracks({
        q: qDebounced || undefined,
        genre: genre || undefined,
        mood: mood || undefined,
        country: country || undefined,
        source: source || undefined,
        limit: PAGE_SIZE,
        offset,
      }),
    {
      keepPreviousData: true,
      // Пока идёт скан/анализ — список наполняется, и без опроса новые треки
      // появлялись бы только после ручного обновления страницы. В покое не
      // опрашиваем совсем, чтобы не жечь БД на пустом месте.
      refreshInterval: isRunning ? 10000 : 0,
    },
  );
  // Жанры, как и настроения ниже, должны подхватывать новые после скана:
  // раньше здесь интервала не было, поэтому в фильтре оставался старый список.
  const { data: genresData } = useSWR("/api/library/genres", () => api.genres(), { refreshInterval: 60000 });
  // Список настроений обновляется сам: TTL-кэш 120с на бэке + поллинг тут —
  // новые настроения после скана появятся без перезагрузки страницы.
  const { data: moodsData } = useSWR("/api/library/moods", () => api.moods(), { refreshInterval: 60000 });
  const { data: countriesData } = useSWR("/api/library/countries", () => api.countries(), { refreshInterval: 60000 });
  const { data: media } = useSWR("/api/settings/media-server", () => api.getMediaServer());
  // Счётчики обзора — единственное, что меняется при сканировании. Раньше
  // оба висели без интервала: прогресс шёл, а «Треков: N» стоял на месте.
  const { data: overview, mutate: mutateOverview } = useSWR("/api/library/overview", () => api.overview(), { refreshInterval: 30000 });
  const { data: health, mutate: mutateHealth } = useSWR("/api/library/health", () => api.libraryHealth(), { refreshInterval: 30000 });

  const isReal = Boolean(media?.url && media.url !== "http://localhost" && media.url !== "https://localhost" && media.url.trim() !== "");
  const [busy, setBusy] = useState(false);
  // После перелива/слияний обновляем и счётчики шапки, и здоровье, и список.
  function refreshLibrary() {
    mutate();
    mutateOverview();
    mutateHealth();
  }
  // POST /scan/library и все dedup-мутации — require_admin, отчёт виден всем.
  const { isAdmin } = useIsAdmin();

  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const hasFilter = Boolean(qDebounced || genre || mood || country || source);

  function resetFilters() {
    setQ("");
    setQDebounced("");
    setGenre("");
    setMood("");
    setCountry("");
    setSource("");
    setPage(0);
  }

  // prefetch обложек: очередь 8 (умный прогрев, server кэширует + 304 + LRU-touch)
  useEffect(() => {
    if (!data?.items?.length) return;
    const ids = data.items.slice(0, 40).map((t: Track) => t.id);
    warmCovers(ids, 100, 8);
    // также дергаем server prefetch для артистов (фон)
    api.prefetchCovers().catch(() => {});
  }, [data?.items]);

  async function syncReal() {
    if (isRunning) {
      toast(`Уже выполняется: ${current?.current?.phase} — подождите`, "info");
      return;
    }
    setBusy(true);
    try {
      await api.startLibraryScan();
      setTimeout(() => mutate(), 1500);
      setTimeout(() => mutate(), 4000);
      toast("Сканирование запущено.", "ok");
    } catch (e: unknown) {
      const msg = fmtErr(e);
      if (msg.includes("409")) toast("Задача уже выполняется — подождите завершения", "info");
      else toast(msg, "err");
    } finally {
      setBusy(false);
    }
  }

  async function seedAndScan() {
    setBusy(true);
    try {
      await api.startLibraryScan();
      setTimeout(() => mutate(), 800);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      {confirmNode}
      <PageHeader
        title="Библиотека"
        subtitle={
          isReal
            ? `Подключён ${media?.url} — всего ${overview?.tracks ?? 0} треков (Navidrome: ${overview?.navidrome_tracks ?? "—"}, файлы: ${overview?.disk_tracks ?? "—"})`
            : `Все треки вашей коллекции — ${overview?.tracks ?? 0} (файлы: ${overview?.disk_tracks ?? "—"})`
        }
        actions={
          tab === "tracks" ? (
          <>
            <Input
              className="w-64 kuma-input-inline"
              placeholder="Поиск по названию, артисту…"
              value={q}
              onChange={(e) => setQ(e.target.value)}
            />
            <select
              className="kuma-input kuma-input-inline w-40"
              value={genre}
              onChange={(e) => setGenre(e.target.value)}
            >
              <option value="">Все жанры</option>
              {(genresData?.genres ?? []).map((g) => (
                <option key={g} value={g}>
                  {g}
                </option>
              ))}
            </select>
            <select
              className="kuma-input kuma-input-inline w-40"
              value={mood}
              onChange={(e) => setMood(e.target.value)}
              title="Настроение из sonic-анализа — список пополняется по мере анализа"
            >
              <option value="">Все настроения</option>
              {(moodsData?.moods ?? []).map((m) => (
                <option key={m.name} value={m.name}>
                  {m.name} · {m.count}
                </option>
              ))}
            </select>
            <select
              className="kuma-input kuma-input-inline w-40"
              value={country}
              onChange={(e) => setCountry(e.target.value)}
              title="Страна артиста из метаданных моста (нужна синхронизация)"
            >
              <option value="">Все страны</option>
              {(countriesData?.countries ?? []).map((c) => (
                <option key={c.code} value={c.code}>
                  {c.code} · {c.artists} арт.
                </option>
              ))}
            </select>
            <select
              className="kuma-input kuma-input-inline w-36"
              value={source}
              onChange={(e) => setSource(e.target.value)}
              title="Источник треков"
            >
              <option value="">Все источники</option>
              <option value="navidrome">Navidrome</option>
              <option value="disk">Файлы с диска</option>
              <option value="demo">Демо</option>
            </select>
            {isAdmin && (isReal ? (
              <Button onClick={syncReal} disabled={busy || isRunning}>
                <RefreshCw className={`w-4 h-4 ${busy || isRunning ? "animate-spin" : ""}`} />
                {isRunning ? "Выполняется…" : busy ? "Синхронизация…" : "Синхронизировать"}
              </Button>
            ) : (
              <Button variant="ghost" onClick={seedAndScan} disabled={busy || isRunning}>
                <Database className="w-4 h-4" /> {busy ? "Загрузка…" : "Загрузить демо"}
              </Button>
            ))}
          </>
          ) : undefined
        }
      />

      <div className="flex gap-1 mb-5 border-b border-border">
        {(["tracks", "duplicates"] as const).map((t) => (
          <button
            key={t}
            onClick={() => setTab(t)}
            className={`px-4 py-2 text-sm border-b-2 -mb-px ${
              tab === t ? "border-accent text-text" : "border-transparent text-muted hover:text-text"
            }`}
          >
            {t === "tracks"
              ? `Треки${overview?.tracks != null ? ` · ${overview.tracks.toLocaleString("ru-RU")}` : ""}`
              : "Дубли и перелив"}
          </button>
        ))}
      </div>

      {tab === "tracks" && (
        <>
      {health && (
        <Section title="Здоровье библиотеки">
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3 kuma-fade-in">
            <HealthStat label="Низкий битрейт" value={health.low_bitrate} hint="<192 kbps" />
            <HealthStat label="Без обложки" value={health.no_cover} hint="треков" />
            <HealthStat label="Без текста" value={health.no_lyrics} hint="треков" />
            <HealthStat label="Без анализа" value={health.not_analyzed} hint="sonic" />
            <HealthStat label="Без жанра" value={health.no_genre} hint="треков" />
            <HealthStat label="Дубли" value={health.duplicate_tracks} hint={`${health.duplicate_groups} групп`} />
          </div>
        </Section>
      )}

      <Section
        title={`Треков: ${total} · страница ${page + 1} из ${totalPages}`}
        action={
          <div className="flex items-center gap-2 text-xs">
            <button
              className="kuma-pill disabled:opacity-40"
              disabled={page <= 0}
              onClick={() => setPage((p) => Math.max(0, p - 1))}
            >
              <ChevronLeft className="w-3 h-3" /> назад
            </button>
            <span className="text-muted tabular-nums">
              {offset + 1}–{Math.min(offset + PAGE_SIZE, total)} из {total}
            </span>
            <button
              className="kuma-pill disabled:opacity-40"
              disabled={page + 1 >= totalPages}
              onClick={() => setPage((p) => Math.min(totalPages - 1, p + 1))}
            >
              вперёд <ChevronRight className="w-3 h-3" />
            </button>
          </div>
        }
      >
        <div className="kuma-card overflow-hidden">
          {isLoading ? (
            <div className="p-6 text-sm text-muted">Загрузка…</div>
          ) : (data?.items ?? []).length === 0 ? (
            hasFilter ? (
              <EmptyState
                message={
                  <>
                    По заданным фильтрам ничего не найдено. Попробуйте смягчить условия или сбросьте фильтры.
                  </>
                }
                action={
                  <button className="kuma-pill hover:text-text" onClick={resetFilters}>
                    Сбросить фильтры
                  </button>
                }
              />
            ) : isReal ? (
              <EmptyState
                message={
                  <>
                    В библиотеке пусто. Нажмите <span className="font-medium">«Синхронизировать»</span> — сканирование пройдёт полностью за один запуск (Navidrome + файлы с диска, если примонтирован MUSIC_DIR).
                  </>
                }
              />
            ) : (
              <EmptyState
                message={
                  <>
                    В библиотеке пусто. Нажмите <span className="font-medium">«Загрузить демо»</span>, чтобы добавить тестовые треки, или подключите Navidrome в Настройках.
                  </>
                }
              />
            )
          ) : (
            <div className="overflow-x-auto">
              <table className="kuma-table w-full min-w-[900px] table-fixed">
                <thead>
                  <tr>
                    <th className="w-[28%]">Название</th>
                    <th className="w-[18%]">Артист</th>
                    <th className="w-[18%]">Альбом</th>
                    <th className="w-[10%]">Жанр</th>
                    <th className="w-[6%]">Год</th>
                    <th className="w-[8%] text-right">Длит.</th>
                    <th className="w-[6%] text-right">Просл.</th>
                    <th className="w-[6%]">Ист.</th>
                  </tr>
                </thead>
                <tbody>
                  {(data?.items ?? []).map((t: Track) => (
                    <tr key={t.id} className="hover:bg-surface/60">
                      <td>
                        <div className="flex items-center gap-2 min-w-0">
                          {/* eslint-disable-next-line @next/next/no-img-element */}
                          <img
                            src={api.trackCoverUrl(t.id, 100)}
                            alt=""
                            loading="lazy"
                            decoding="async"
                            className="w-8 h-8 rounded object-cover border border-border shrink-0"
                            onError={(e) => ((e.target as HTMLImageElement).style.display = "none")}
                          />
                          <Link href={`/track/${t.id}`} className="kuma-link truncate" title={t.title}>
                            {t.title}
                          </Link>
                        </div>
                      </td>
                      <td className="text-muted truncate" title={t.artist_name ?? ""}>{t.artist_name ?? "—"}</td>
                      <td className="text-muted truncate" title={t.album_name ?? ""}>{t.album_name ?? "—"}</td>
                      <td>{t.genre ? <span className="kuma-pill max-w-full truncate inline-block align-middle">{t.genre}</span> : "—"}</td>
                      <td className="text-muted tabular-nums">{t.year ?? "—"}</td>
                      <td className="text-right tabular-nums text-muted">
                        {fmtDuration(t.duration_sec)}
                      </td>
                      <td className="text-right tabular-nums text-muted">{t.play_count ?? 0}</td>
                      <td>
                        <span className="kuma-pill" title={t.source ?? ""}>
                          {SOURCE_LABELS[t.source ?? ""] ?? (t.source || "—")}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
        {totalPages > 1 && (
          <div className="flex items-center justify-center gap-2 mt-3 text-xs">
            <button
              className="kuma-pill disabled:opacity-40"
              disabled={page <= 0}
              onClick={() => setPage(0)}
            >
              в начало
            </button>
            <button
              className="kuma-pill disabled:opacity-40"
              disabled={page <= 0}
              onClick={() => setPage((p) => Math.max(0, p - 1))}
            >
              <ChevronLeft className="w-3 h-3" /> назад
            </button>
            <span className="text-muted tabular-nums px-2">
              {page + 1} / {totalPages}
            </span>
            <button
              className="kuma-pill disabled:opacity-40"
              disabled={page + 1 >= totalPages}
              onClick={() => setPage((p) => Math.min(totalPages - 1, p + 1))}
            >
              вперёд <ChevronRight className="w-3 h-3" />
            </button>
          </div>
        )}
      </Section>
        </>
      )}
      {tab === "duplicates" && <DuplicatesSection refreshTracks={refreshLibrary} />}
    </>
  );
}

function DuplicatesSection({ refreshTracks }: { refreshTracks: () => void }) {
  const [confirmNode, confirm] = useConfirm();
  const toast = useToast();
  // Все мутации дедупа — require_admin, отчёт виден всем.
  const { isAdmin } = useIsAdmin();
  const { data, mutate } = useSWR("/api/library/duplicates", () => api.duplicates());
  // Аудио-дубли — тяжёлый проход по фичам всей библиотеки. Раньше он
  // запускался сам при каждом открытии вкладки с таймаутом 30с: браузер
  // обрывал запрос, сервер продолжал считать, SWR повторял — и несколько
  // таких запросов подряд вешали backend на минуты. Теперь только по кнопке.
  const [showFp, setShowFp] = useState(false);
  const {
    data: fp,
    error: fpError,
    isLoading: fpLoading,
    mutate: mutateFp,
  } = useSWR(showFp ? "/api/library/duplicates/fingerprint" : null, () => api.fingerprintDuplicates(0.985), {
    revalidateOnFocus: false,
  });
  const { data: settings, mutate: mutateSettings } = useSWR("/api/library/dedup-settings", () => api.getDedupSettings());
  const {
    data: src,
    error: srcError,
    isLoading: srcLoading,
    mutate: mutateSrc,
  } = useSWR("/api/library/source-report", () => api.sourceReport());
  const { data: current, mutate: refreshCurrent } = useSWR("/api/scan/runs/current", () => api.currentRun(), { refreshInterval: 2000 });
  const [busy, setBusy] = useState(false);
  const [showAll, setShowAll] = useState(false);
  // План починки: сколько треков переедет на Navidrome-версию и сколько
  // локальных копий останутся нетронутыми (у них нет двойника — это единственные
  // носители файла, стирать их нельзя).
  const [plan, setPlan] = useState<RecannonicalizePlan | null>(null);
  // Перелив идёт фоновой задачей (ScanRun): после запуска опрашиваем её статус.
  const [recanRunId, setRecanRunId] = useState<string | null>(null);
  const recanNotified = useRef<string | null>(null);
  // 0.5.20: «Показать план» тоже фоновая задача (phase=recanonicalize_plan).
  const [planRunId, setPlanRunId] = useState<string | null>(null);
  const planNotified = useRef<string | null>(null);

  // Подхватить уже идущий перелив после перезагрузки страницы или запуска
  // из «Задач и логов» (там та же фаза recanonicalize).
  useEffect(() => {
    const cur = current?.current;
    if (cur?.phase === "recanonicalize" && (cur.status === "queued" || cur.status === "running") && !recanRunId) {
      setRecanRunId(cur.id);
    }
  }, [current, recanRunId]);

  // 0.5.20: фоновая задача плана — опрос статуса и подхват после перезагрузки.
  const { data: planData } = useSWR(
    planRunId ? ["plan-run", planRunId] : null,
    () => api.getRun(planRunId as string),
    {
      refreshInterval: (latest) => {
        const st = latest?.run?.status;
        return st === "queued" || st === "running" ? 1500 : 0;
      },
    },
  );
  const planRun = planData?.run ?? null;
  const activePlanFromCurrent =
    current?.current?.phase === "recanonicalize_plan" &&
    (current.current.status === "queued" || current.current.status === "running")
      ? current.current
      : null;
  const planView = planRun ?? activePlanFromCurrent;
  const planActive = planView?.status === "queued" || planView?.status === "running";
  const planBusy = planActive || (planRunId !== null && !planRun);
  useEffect(() => {
    const cur = current?.current;
    if (cur?.phase === "recanonicalize_plan" && (cur.status === "queued" || cur.status === "running") && !planRunId) {
      setPlanRunId(cur.id);
    }
  }, [current, planRunId]);
  useEffect(() => {
    if (!planRunId || !planRun) return;
    const st = planRun.status;
    if (st !== "success" && st !== "failure" && st !== "partial") return;
    if (planNotified.current === planRunId) return;
    planNotified.current = planRunId;
    if (st === "success") {
      const res = planRun.result as unknown as RecannonicalizePlan | undefined;
      if (res && res.dry_run) {
        setPlan(res);
        toast(
          `План: ${res.groups} групп, перелить треков ${res.tracks_to_merge ?? 0}` +
          `${res.same_file ? `, по одному файлу ${res.same_file}` : ""}.`,
          "info",
        );
      } else {
        toast("План готов, но результат пуст — смотри логи задачи.", "err");
      }
    } else if (st === "failure") {
      const err = planRun.error ?? "";
      if (err.includes("Отменено")) toast("Построение плана остановлено.", "info");
      else toast(`План не удался: ${err || "смотри логи задачи"}`, "err");
    } else {
      toast("Построение плана остановлено.", "info");
    }
    refreshCurrent();
    setPlanRunId(null);
  }, [planRunId, planRun, refreshCurrent, toast]);

  const { data: recanData } = useSWR(
    recanRunId ? ["recanon-run", recanRunId] : null,
    () => api.getRun(recanRunId as string),
    {
      refreshInterval: (latest) => {
        const st = latest?.run?.status;
        return st === "queued" || st === "running" ? 2000 : 0;
      },
    },
  );
  const recanRun = recanData?.run ?? null;
  const activeFromCurrent =
    current?.current?.phase === "recanonicalize" && (current.current.status === "queued" || current.current.status === "running")
      ? current.current
      : null;
  const recanView = recanRun ?? activeFromCurrent;
  const recanActive = recanView?.status === "queued" || recanView?.status === "running";
  // Пока после запуска не пришёл первый статус — кнопку «Перелить» уже не жмём.
  const recanLocked = recanActive || (recanRunId !== null && !recanRun);
  const recanStatus = recanRun?.status;

  useEffect(() => {
    if (!recanRunId || !recanStatus) return;
    if (recanStatus !== "success" && recanStatus !== "failure" && recanStatus !== "partial") return;
    if (recanNotified.current === recanRunId) return;
    recanNotified.current = recanRunId;
    const res = recanRun?.result;
    if (recanStatus === "success") {
      toast(
        `Перелив завершён: сшито ${(res?.tracks_merged ?? 0).toLocaleString("ru-RU")} треков` +
        `${res?.features_moved ? `, перенесено фич ${res.features_moved.toLocaleString("ru-RU")}` : ""}.`,
        "ok",
      );
    } else if (recanStatus === "failure") {
      const err = recanRun?.error ?? "";
      if (err.includes("Отменено")) {
        toast("Перелив остановлен. Уже слитые пары сохранены — при повторном запуске остаток доберётся.", "info");
      } else {
        toast(`Перелив не удался: ${err || "смотри логи задачи"}`, "err");
      }
    } else {
      toast(
        `Перелив завершён частично: сшито ${(res?.tracks_merged ?? 0).toLocaleString("ru-RU")}` +
        `${res?.failed ? `, ошибок ${res.failed}` : ""}.`,
        "info",
      );
    }
    setPlan(null);
    mutate();
    mutateFp();
    mutateSrc();
    refreshTracks();
    refreshCurrent();
    setRecanRunId(null);
  }, [recanRunId, recanStatus, recanRun, mutate, mutateFp, mutateSrc, refreshTracks, refreshCurrent, toast]);

  async function cancelRecan() {
    if (!recanRunId) return;
    if (!(await confirm({
      title: "Остановить перелив дублей?",
      message: "Воркер завершит текущую пару и остановится. Уже слитые треки останутся слитыми — повторный запуск продолжит с остатка.",
      confirmText: "Остановить",
      danger: true,
    }))) return;
    try {
      await api.cancelRun(recanRunId);
      toast("Остановка запрошена — прогресс сохранится.", "info");
      refreshCurrent();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    }
  }

  async function mergeGroup(keep_id: string, ids: string[]) {
    if (!(await confirm({ title: `Сшить ${ids.length} дубля в один?`, message: "Статистика и лайки переедут.", confirmText: "Сшить", danger: true }))) return;
    setBusy(true);
    try {
      const r = await api.mergeDuplicates(keep_id, ids);
      if (!r.ok) toast(`Ошибка: ${r.error ?? "неизвестная"}`, "err");
      else toast("Сшито.", "ok");
      mutate();
      refreshTracks();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  function startRecan(runId: string) {
    recanNotified.current = null;
    setRecanRunId(runId);
    refreshCurrent();
    toast("Перелив запущен в фоне. Прогресс — в карточке выше, можно закрыть вкладку.", "info");
  }

  async function autoAll() {
    if (!(await confirm({ title: "Сшить ВСЕ точные дубли?", message: "Точные совпадения (артист + название + длительность) сольются в фоне в пользу Navidrome. Live/remix-версии не тронутся.", confirmText: "Сшить все", danger: true }))) return;
    setBusy(true);
    try {
      // Тот же массовый путь, что и «Перелить», но сразу без плана — и тоже
      // фоновой задачей: на 65k пар синхронный HTTP всё равно не успевал.
      const r = await api.recannonicalizeApply(plan?.tracks_to_merge);
      startRecan(r.run_id);
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function autoFp() {
    if (!(await confirm({ title: "Сшить аудио-дубли?", message: "Косинус фингерпринта ≥0.985 + длительность ±3с. Live/remix не трогаем.", confirmText: "Сшить", danger: true }))) return;
    setBusy(true);
    try {
      const r = await api.autoMergeFingerprint(0.985, false);
      toast(`Аудио-дубли: групп ${r.groups}, сшито ${r.merged ?? 0}`, "ok");
      mutate();
      mutateFp();
      refreshTracks();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function toggleAuto(v: boolean) {
    try {
      await api.saveDedupSettings(v);
      mutateSettings();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    }
  }

  const groups = data?.groups ?? [];
  const shown = showAll ? groups : groups.slice(0, 10);
  const fpGroups = fp?.groups ?? [];

  async function previewFix() {
    setBusy(true);
    try {
      // 0.5.20: план считается в фоне (phase=recanonicalize_plan), ответ — run_id.
      const r = await api.recannonicalizePlan();
      planNotified.current = null;
      setPlanRunId(r.run_id);
      refreshCurrent();
      toast("План строится в фоне (только чтение). Прогресс — ниже, вкладку можно закрыть.", "info");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function cancelPlan() {
    const rid = planRunId || activePlanFromCurrent?.id || null;
    if (!rid) return;
    try {
      await api.cancelRun(rid);
      toast("Остановка построения плана запрошена.", "info");
      refreshCurrent();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    }
  }

  async function applyFix() {
    if (!(await confirm({
      title: "Перелить дубли в Navidrome-треки?",
      message: "Аудио-фичи, лайки, история и плейлисты переедут на треки, которые видит плеер. Локальные копии без двойника в Navidrome останутся на месте. Перелив идёт в фоне: можно закрыть вкладку, прогресс будет виден здесь и в «Задачах».",
      confirmText: "Перелить",
      danger: true,
    }))) return;
    setBusy(true);
    try {
      const r = await api.recannonicalizeApply(plan?.tracks_to_merge);
      recanNotified.current = null;
      setRecanRunId(r.run_id);
      refreshCurrent();
      toast("Перелив запущен в фоне. Прогресс — в карточке выше, можно закрыть вкладку.", "info");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      {confirmNode}
    <Section
      title={src
        ? `Перелив · слить ${src.local_with_navidrome_twin} · проверить ${src.needs_review} · сирот ${src.local_orphans_no_twin}`
        : `Дубликаты · групп ${data?.group_count ?? 0}, лишних треков ${data?.duplicate_tracks ?? 0}`}
      action={
        isAdmin ? (
        <div className="flex items-center gap-2 text-xs">
          <label className="flex items-center gap-1.5 text-muted">
            <input type="checkbox" checked={settings?.auto_merge ?? false} onChange={(e) => toggleAuto(e.target.checked)} />
            автоматом после сканирования
          </label>
          <button className="kuma-pill hover:text-text" onClick={autoAll} disabled={busy || recanLocked || groups.length === 0}>
            Сшить все точные
          </button>
        </div>
        ) : undefined
      }
    >
      {recanView && (
        <div className="kuma-card p-4 mb-3">
          <div className="flex items-center gap-2 flex-wrap text-sm">
            <span className="font-medium">Перелив дублей в Navidrome</span>
            <Badge
              tone={
                recanView.status === "success" ? "ok"
                  : recanView.status === "failure" ? "err"
                    : recanView.status === "partial" ? "warn"
                      : "info"
              }
            >
              {recanView.status === "queued" ? "в очереди"
                : recanView.status === "running" ? "выполняется"
                  : recanView.status === "success" ? "готово"
                    : recanView.status === "failure" ? "остановлен"
                      : "частично"}
            </Badge>
            <span className="flex-1" />
            {isAdmin && recanActive && (
              <button className="kuma-pill hover:text-rose-600 !border-rose-300" onClick={cancelRecan}>
                Остановить
              </button>
            )}
          </div>
          <div className="mt-3 h-2 w-full rounded-full bg-border overflow-hidden">
            <div
              className="h-full bg-accent transition-all"
              style={{
                width: `${
                  recanView.total_items > 0
                    ? Math.min(100, Math.round((recanView.processed_items / recanView.total_items) * 100))
                    : 0
                }%`,
              }}
            />
          </div>
          <div className="mt-1.5 text-xs text-muted">
            {recanView.total_items > 0
              ? `Сшито ${recanView.processed_items.toLocaleString("ru-RU")} из ${recanView.total_items.toLocaleString("ru-RU")} треков`
              : recanView.status === "queued"
                ? "В очереди…"
                : "Строю план по библиотеке…"}
            <span> · задача идёт на сервере, вкладку можно закрыть.</span>
          </div>
          {recanView.error && <div className="mt-1 text-xs text-rose-600">{recanView.error}</div>}
        </div>
      )}
      {/* Блок виден всегда, когда отчёт загружен — без условий на числа.
          Условие «показывать, только если что-то найдено» прятало блок ровно
          тогда, когда он был нужнее всего (нули вместо ожидаемых тысяч). */}
      {src && (
        <div className="mb-3 rounded-lg border border-warn/30 bg-warn/5 p-4 text-sm">
          <div className="font-medium text-text mb-1">
            Две библиотеки в одной: {src.navidrome} треков Navidrome и {src.local} локальных файлов
          </div>
          {/* Все числа подряд. Первый прогон показывал 204 и 1519 при 77912
              файлах — и выглядело это как правда, потому что 76 тысяч молча
              не попадали ни в одну категорию. Расхождение должно быть видно
              сразу, а не через месяц. */}
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-2 mb-3 text-xs">
            <div className="rounded border border-line px-2 py-1">
              <div className="text-muted">Слить автоматом</div>
              <div className="text-text font-medium">{src.local_with_navidrome_twin}</div>
            </div>
            <div className="rounded border border-line px-2 py-1">
              <div className="text-muted">Требует решения</div>
              <div className="text-text font-medium">{src.needs_review}</div>
            </div>
            <div className="rounded border border-line px-2 py-1">
              <div className="text-muted">Сироты (файла нет в Navidrome)</div>
              <div className="text-text font-medium">{src.local_orphans_no_twin}</div>
            </div>
            <div className="rounded border border-line px-2 py-1" title="Нет артиста или названия — сопоставить нельзя в принципе, чинится правкой тегов">
              <div className="text-muted">Битые теги</div>
              <div className="text-text font-medium">{src.unmatchable ?? "—"}</div>
            </div>
            <div className={`rounded border px-2 py-1 ${src.balances === false ? "border-warn" : "border-line"}`}>
              <div className="text-muted">Не учтено (норма — 0)</div>
              <div className="text-text font-medium">{src.unaccounted ?? "—"}</div>
            </div>
          </div>
          {src.by_tier && (
            <div className="text-xs text-muted mb-3">
              Уровни совпадения: точных {src.by_tier.exact_meta ?? 0}, близких {src.by_tier.norm_meta ?? 0}
              {src.pairs_without_duration ? `, без длительности у Navidrome ${src.pairs_without_duration}` : ""}.
            </div>
          )}
          <div className="text-muted mb-3">
            Локальные файлы нужны только ради аудио-фичей, которые Navidrome не отдаёт. Но у них нет
            его id, поэтому при выгрузке плейлиста они молча выбрасываются — вот откуда «создал 30,
            плеер получил 23». Перелив переносит фичи на Navidrome-трек, и тот начинает играть.
            Без двойника в Navidrome остаётся {src.local_orphans_no_twin} треков — их не трогаем,
            это единственные носители файла.
          </div>
          {src.local_orphans_no_twin > 0 && (
            <div className="text-muted mb-3">
              Эти файлы в плеер не попадут (у плеера нет их id). Если это та же коллекция, что в
              Navidrome, — проверьте, что Navidrome просканировал эти файлы, и что метаданные
              совпадают (артист + название + длительность ±2с; live/remix-версии не считаются дублями).
              {(src.orphan_samples ?? []).length > 0 && (
                <> Примеры: {(src.orphan_samples ?? []).slice(0, 10).map((o) => `${o.artist_name ?? "—"} — ${o.title}`).join("; ")}.</>
              )}
            </div>
          )}
        </div>
      )}
      {!src && (
        <div className="mb-3 rounded-lg border border-line p-4 text-sm">
          {srcError ? (
            <div className="flex items-center gap-3 flex-wrap">
              <span className="text-rose-600">
                Не удалось загрузить разбор источников: {fmtErr(srcError)}
              </span>
              <button className="kuma-pill hover:text-text" onClick={() => mutateSrc()}>
                Повторить
              </button>
            </div>
          ) : (
            <div className="text-muted">
              {srcLoading ? "Считаю разбор источников…" : "Разбор источников пока не загружен."}
              <span className="block text-xs mt-1">
                Это read-only проход по всей библиотеке; на 150 тыс. треков может занять пару минут. Кнопка «Показать план» уже доступна ниже.
              </span>
            </div>
          )}
        </div>
      )}
      {isAdmin && (
        <div className="mb-3 rounded-lg border border-line p-4 text-sm">
          <div className="flex items-center gap-2 flex-wrap">
            <button className="kuma-pill hover:text-text" onClick={previewFix} disabled={busy || recanActive || planBusy}>
              {planBusy ? "Строю план…" : plan ? "Пересчитать план" : "Показать план"}
            </button>
            {plan?.dry_run && (
              <button
                className="kuma-pill hover:text-text"
                onClick={applyFix}
                disabled={busy || recanLocked || planBusy || !(plan.tracks_to_merge ?? 0)}
              >
                {recanLocked ? "Перелив уже идёт…" : `Перелить ${(plan.tracks_to_merge ?? 0).toLocaleString("ru-RU")} треков`}
              </button>
            )}
            {planActive && (
              <button className="kuma-pill hover:text-rose-600 !border-rose-300" onClick={cancelPlan}>
                Остановить план
              </button>
            )}
            {recanActive && (
              <span className="text-xs text-muted">Перелив идёт в фоне — прогресс в карточке выше.</span>
            )}
          </div>
          {planBusy && (
            <div className="mt-2 text-xs text-muted">
              {planView && planView.total_items > 0
                ? `Строю план в фоне (только чтение): шаг ${planView.processed_items} из ${planView.total_items} — ` +
                  (planView.processed_items >= 4
                    ? "готово."
                    : planView.processed_items >= 3
                      ? "ищу дубли по одинаковому пути…"
                      : planView.processed_items >= 2
                        ? "считаю пары для перелива…"
                        : "поиск кандидатов по библиотеке…")
                : "План строится в фоне (только чтение). Вкладку можно закрыть — результат подхватится при возврате."}
            </div>
          )}
          {plan?.dry_run && (
            <div className="mt-3 rounded border border-line p-3 text-xs">
              <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                <div><span className="text-muted">Групп: </span>{(plan.groups ?? 0).toLocaleString("ru-RU")}</div>
                <div><span className="text-muted">Слить треков: </span>{(plan.tracks_to_merge ?? 0).toLocaleString("ru-RU")}</div>
                <div><span className="text-muted">Перенести фич: </span>{(plan.features_to_move ?? 0).toLocaleString("ru-RU")}</div>
                <div><span className="text-muted">Требует решения: </span>{(plan.needs_review ?? 0).toLocaleString("ru-RU")}</div>
              </div>
              <div className="mt-1.5 text-muted">
                По одному файлу (same_file): {(plan.same_file ?? 0).toLocaleString("ru-RU")} ·
                локальные копии (drop_local): {(plan.drop_local ?? 0).toLocaleString("ru-RU")} ·
                сирот не трогаем: {(plan.local_orphans ?? 0).toLocaleString("ru-RU")}
                {plan.by_tier
                  ? ` · точных ${(plan.by_tier.exact_meta ?? 0).toLocaleString("ru-RU")}, близких ${(plan.by_tier.norm_meta ?? 0).toLocaleString("ru-RU")}`
                  : ""}.
              </div>
              {(plan.plan ?? []).length > 0 && (
                <details className="mt-2">
                  <summary className="cursor-pointer text-muted hover:text-text">
                    Первые {Math.min(plan.plan.length, 20)} пар из плана (всего в плане {plan.groups.toLocaleString("ru-RU")} групп)
                  </summary>
                  <div className="mt-1.5 space-y-1">
                    {plan.plan.slice(0, 20).map((p, i) => (
                      <div key={`${p.keep_id ?? "keep"}-${i}`} className="flex items-center gap-2 flex-wrap">
                        <span className="text-text truncate">{p.artist_name ?? "—"} — {p.title ?? "—"}</span>
                        <span className="kuma-pill">{p.tier ?? p.action ?? "merge"}</span>
                        {(p.drop_count ?? 1) > 1 && <span className="text-muted">−{p.drop_count}</span>}
                      </div>
                    ))}
                  </div>
                </details>
              )}
            </div>
          )}
        </div>
      )}
      {groups.length === 0 ? (
        <div className="kuma-card p-5 text-sm text-muted">Дублей не найдено. Точным считается совпадение артист + название + длительность ±2с (live/remix-версии не трогаем).</div>
      ) : (
        <div className="space-y-2">
          {/* Это старый точный список (первые 200) для ручной поштучной
              склейки — безопасное подмножество плана выше: сюда попадают
              только пары, которые план тоже слил бы. Полная картина и
              массовое слияние — кнопками «Показать план» / «Перелить». */}
          <div className="text-xs text-muted">
            Точные совпадения (первые {groups.length}) для ручной склейки по одной. Массово — кнопкой «Перелить» выше.
          </div>
          {shown.map((g) => (
            <div key={g.keep_id} className="kuma-card p-4">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="text-sm font-medium">{g.key}</span>
                <span className="kuma-pill">{g.tracks.length} шт.</span>
                <span className="flex-1" />
                {isAdmin && (
                <button
                  className="kuma-pill hover:text-text"
                  disabled={busy}
                  onClick={() => mergeGroup(g.keep_id, g.tracks.map((t) => t.id).filter((x) => x !== g.keep_id))}
                >
                  Объединить в один
                </button>
                )}
              </div>
              <div className="mt-2 space-y-1">
                {g.tracks.map((t) => (
                  <div key={t.id} className={`flex items-center gap-2 text-xs ${t.id === g.keep_id ? "" : "text-muted"}`}>
                    {t.id === g.keep_id && <span className="kuma-pill">останется</span>}
                    <Link href={`/track/${t.id}`} className="kuma-link truncate">{t.album_name ?? "—"}</Link>
                    <span className="tabular-nums">{t.duration_sec != null ? `${Math.floor(t.duration_sec / 60)}:${String(t.duration_sec % 60).padStart(2, "0")}` : "—"}</span>
                    <span>▶ {t.play_count}{t.starred ? " ★" : ""}</span>
                    <span className="kuma-pill">{t.source}</span>
                  </div>
                ))}
              </div>
            </div>
          ))}
          {groups.length > 10 && (
            <button className="kuma-pill hover:text-text text-xs" onClick={() => setShowAll((v) => !v)}>
              {showAll ? "Скрыть" : `Показать все (${groups.length})`}
            </button>
          )}
        </div>
      )}
    </Section>
    <Section
      title={`Аудио-дубли${fp ? ` · групп ${fp.group_count}` : ""} (фингерпринт ≥0.985)`}
      action={
        isAdmin && fp ? (
        <button className="kuma-pill hover:text-text text-xs" onClick={autoFp} disabled={busy || fpGroups.length === 0}>
          Сшить аудио-дубли
        </button>
        ) : undefined
      }
    >
      {!showFp ? (
        <div className="kuma-card p-4 text-sm flex items-center gap-3 flex-wrap">
          <span className="text-muted">
            Проверка по звуковому отпечатку (mfcc/chroma) идёт по всей библиотеке и на слабом CPU может занять время.
          </span>
          <button className="kuma-pill hover:text-text" onClick={() => setShowFp(true)}>
            Проверить аудио-дубли
          </button>
        </div>
      ) : fpError ? (
        <div className="kuma-card p-4 text-sm flex items-center gap-3 flex-wrap">
          <span className="text-rose-600">Не удалось проверить аудио-дубли: {fmtErr(fpError)}</span>
          <button className="kuma-pill hover:text-text" onClick={() => mutateFp()}>Повторить</button>
        </div>
      ) : fpLoading && !fp ? (
        <div className="kuma-card p-4 text-sm text-muted">
          Считаю аудио-дубли по всей библиотеке… Это read-only, может занять минуту.
        </div>
      ) : fpGroups.length === 0 ? (
        <div className="kuma-card p-5 text-sm text-muted">Аудио-дублей не найдено. Нужен sonic-анализ (mfcc/chroma) — без него сравнивать нечего.</div>
      ) : (
        <div className="space-y-2">
          {fpGroups.slice(0, 10).map((g) => (
            <div key={g.keep_id} className="kuma-card p-4">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="kuma-pill">схожесть {(g.score * 100).toFixed(1)}%</span>
                <span className="kuma-pill">{g.tracks.length} шт.</span>
                <span className="flex-1" />
                {isAdmin && (
                <button className="kuma-pill hover:text-text" disabled={busy} onClick={() => mergeGroup(g.keep_id, g.drop_ids)}>
                  Объединить в один
                </button>
                )}
              </div>
              <div className="mt-2 space-y-1">
                {g.tracks.map((t) => (
                  <div key={t.id} className={`flex items-center gap-2 text-xs ${t.id === g.keep_id ? "" : "text-muted"}`}>
                    {t.id === g.keep_id && <span className="kuma-pill">останется</span>}
                    <Link href={`/track/${t.id}`} className="kuma-link truncate">{t.artist_name ? `${t.artist_name} — ` : ""}{t.title}</Link>
                  </div>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}
    </Section>
    </>
  );
}
