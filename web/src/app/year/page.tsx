"use client";

import useSWR from "swr";
import Link from "next/link";
import { useEffect, useState } from "react";
import { BarChart3, Clock3, Heart, Music2, RefreshCw, Sparkles, Users } from "lucide-react";
import { Button, Card, PageHeader } from "@/components/ui";
import { api, type YearSummary } from "@/lib/api";
import { useT, useI18n } from "@/lib/i18n";
import { useToast, fmtErr } from "@/components/toasts";

const MONTHS_RU = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
const MONTHS_EN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

function StatBox({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="kuma-card p-4">
      <div className="text-[11px] uppercase tracking-wider text-muted">{label}</div>
      <div className="text-2xl font-semibold tabular-nums mt-1">{value}</div>
      {hint && <div className="text-[11px] text-muted mt-1">{hint}</div>}
    </div>
  );
}

function RankList({ title, items, unit }: {
  title: string; items: { name: string; plays: number }[]; unit: string;
}) {
  const t = useT();
  if (!items.length) return null;
  const max = Math.max(...items.map((i) => i.plays), 1);
  return (
    <Card>
      <div className="font-medium text-sm mb-3">{title}</div>
      <div className="space-y-2">
        {items.map((it, i) => (
          <div key={`${it.name}-${i}`} className="grid grid-cols-[1.5rem_1fr_auto] gap-2 items-center text-xs">
            <span className="text-muted tabular-nums">{i + 1}.</span>
            <div className="min-w-0">
              <div className="truncate">{it.name}</div>
              <div className="h-1 rounded bg-surface mt-1 overflow-hidden">
                <div className="h-full bg-accent" style={{ width: `${(it.plays / max) * 100}%` }} />
              </div>
            </div>
            <span className="text-muted tabular-nums">{it.plays} {unit}</span>
          </div>
        ))}
      </div>
      {!items.length && <div className="text-xs text-muted">{t("Нет прослушиваний за этот год")}</div>}
    </Card>
  );
}

export default function YearPage() {
  const t = useT();
  const { locale } = useI18n();
  const toast = useToast();
  const [year, setYear] = useState<number | null>(null);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const q = new URLSearchParams(window.location.search).get("year");
    if (q && /^\d{4}$/.test(q)) { setYear(Number(q)); setInput(q); }
  }, []);

  const key = `/api/me/year${year ? `?year=${year}` : ""}`;
  const { data, mutate, isLoading, error } = useSWR<YearSummary>(key, () => api.yearSummary(year ?? undefined));
  // Старый ответ «на лету» приходил плоским (без numbers) — веб тогда рисовал
  // пустую страницу. Сервер уже отдаёт numbers всегда, но читаем оба формата:
  // так страница не сломается и на старом бэкенде.
  const n = (data?.numbers ?? data) as YearSummary["numbers"] | undefined;
  const fmt = (v: number) => v.toLocaleString(locale === "en" ? "en-US" : "ru-RU");
  const months = locale === "en" ? MONTHS_EN : MONTHS_RU;
  // «264 ч — это 11 суток»: не хардкод, а минуты / 1440.
  const days = n?.minutes ? Math.floor(n.minutes / 1440) : 0;
  const daysLine = days >= 1
    ? (locale === "en"
        ? `That is ${days} full days of music`
        : `Это ${days} ${days === 1 ? "полный день" : days < 5 ? "полных дня" : "полных дней"} в музыке`)
    : "";
  const basisNote = n?.basis === "all_time"
    ? (locale === "en"
        ? "Based on player counters (exact dates are incomplete)"
        : "По счётчикам плееров — точные даты есть не за весь год")
    : "";

  async function regenerate() {
    setBusy(true);
    try {
      await api.yearGenerate({ year: year ?? data?.year, lang: locale, force: true });
      toast(t("Итоги подготовлены"), "ok");
      await mutate();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <PageHeader
        title={t("Итоги года")}
        subtitle={t("Твой год в музыке")}
        actions={
          <div className="flex items-center gap-2 flex-wrap">
            <input
              className="kuma-input !w-24"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder={String(new Date().getFullYear())}
              aria-label={t("Год")}
            />
            <Button onClick={() => {
              if (/^\d{4}$/.test(input)) { setYear(Number(input)); }
            }}>{t("Показать")}</Button>
            <Button onClick={regenerate} disabled={busy || !data}>
              <RefreshCw className="w-4 h-4" /> {busy ? t("Пересчитываю…") : t("Пересчитать")}
            </Button>
          </div>
        }
      />

      {isLoading && <Card><div className="text-sm text-muted">{t("Загрузка…")}</div></Card>}
      {error && <Card><div className="text-sm text-red-500">{fmtErr(error)}</div></Card>}

      {data && n && (
        <>
          <Card className="mb-4 kuma-glass">
            <div className="flex items-baseline justify-between gap-3 flex-wrap">
              <div>
                <div className="text-5xl font-bold tracking-tight">{data.year}</div>
                <div className="text-sm text-muted mt-1">
                  {t("Итоги года")} · {data.draft ? t("Черновик") : t("Финальная версия")}
                </div>
              </div>
              <Sparkles className="w-8 h-8 text-accent" />
            </div>
            {daysLine && (
              <div className="mt-4 text-lg font-medium">
                {fmt(n.minutes)} {locale === "en" ? "min" : "мин"} · {daysLine}
              </div>
            )}
            {basisNote && (
              <div className="mt-2 text-[11px] text-muted">{basisNote}</div>
            )}
            {data.story && (
              <div className="mt-5 text-base leading-relaxed border-l-2 border-accent pl-4">
                {data.story}
              </div>
            )}
            {!data.story && (
              <div className="mt-5 text-xs text-muted">
                {t("LLM не настроена — показываем точные цифры")}
              </div>
            )}
          </Card>

          <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mb-4">
            <StatBox label={t("Прослушиваний")} value={fmt(n.plays)} />
            <StatBox label={t("Уникальных треков")} value={fmt(n.unique_tracks)} />
            <StatBox label={t("Минут музыки")} value={fmt(n.minutes)} />
            {/* Дни и пиковый час считаются только по датированным данным:
                без них честнее прочерк, чем ложный ноль. */}
            <StatBox
              label={t("Активных дней")}
              value={n.has_time_data ? fmt(n.active_days) : "—"}
              hint={n.has_time_data ? undefined : t("Нужны точные даты")}
            />
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-3 mb-4">
            <RankList title={t("Любимые артисты")}
              items={n.top_artists.map((a) => ({ name: a.name, plays: a.plays }))}
              unit={t("Прослушиваний").toLowerCase()} />
            <RankList title={t("Топ треков")}
              items={n.top_tracks.map((x) => ({ name: `${x.title}${x.artist_name ? ` — ${x.artist_name}` : ""}`, plays: x.plays }))}
              unit={t("Прослушиваний").toLowerCase()} />
            <RankList title={t("Жанры")}
              items={n.top_genres.map((g) => ({ name: g.name, plays: g.plays }))}
              unit={t("Прослушиваний").toLowerCase()} />
          </div>

          {/* Крючок возврата: не «отчёт», а повод вернуться в плеер. */}
          {((n.unheard_tracks ?? 0) > 0 || (n.abandoned_tracks ?? 0) > 0) && (
            <Card className="mb-4">
              <div className="flex items-center justify-between gap-3 flex-wrap">
                <div className="text-sm">
                  {(n.unheard_tracks ?? 0) > 0 && (
                    <div>
                      {locale === "en"
                        ? `${fmt(n.unheard_tracks ?? 0)} tracks in the library you have not played yet`
                        : `${fmt(n.unheard_tracks ?? 0)} треков в библиотеке ты ещё не включал`}
                    </div>
                  )}
                  {(n.abandoned_tracks ?? 0) > 0 && (
                    <div className="text-muted mt-1 text-xs">
                      {locale === "en"
                        ? `${fmt(n.abandoned_tracks ?? 0)} tracks you kept skipping — maybe give them another chance`
                        : `${fmt(n.abandoned_tracks ?? 0)} треков ты бросал — им можно дать второй шанс`}
                    </div>
                  )}
                </div>
                <Link href="/wave" className="kuma-pill text-xs px-3 py-1.5">
                  {locale === "en" ? "Play my wave" : "Включить мою волну"}
                </Link>
              </div>
            </Card>
          )}

          <div className="grid grid-cols-1 md:grid-cols-2 gap-3 mb-4">
            {n.has_time_data ? (
              <>
                <Card>
                  <div className="flex items-center gap-2 font-medium text-sm mb-3">
                    <Clock3 className="w-4 h-4" /> {t("Часы прослушивания")}
                  </div>
                  <div className="flex items-end gap-1 h-24">
                    {(n.hours || []).map((v, h) => {
                      const max = Math.max(...(n.hours || [1]), 1);
                      return (
                        <div key={h} className="flex-1 flex flex-col items-center gap-1" title={`${h}:00 — ${v}`}>
                          <div className="w-full bg-accent/70 rounded-t" style={{ height: `${Math.max(2, (v / max) * 100)}%` }} />
                          <span className="text-[9px] text-muted">{h % 4 === 0 ? h : ""}</span>
                        </div>
                      );
                    })}
                  </div>
                  <div className="text-xs text-muted mt-2">
                    {t("Пик активности")}: {n.peak_hour != null ? `${n.peak_hour}:00` : "—"}
                  </div>
                </Card>
                <Card>
                  <div className="flex items-center gap-2 font-medium text-sm mb-3">
                    <BarChart3 className="w-4 h-4" /> {t("Любимые месяцы")}
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {(n.top_months || []).map((m) => (
                      <span key={m.month} className="kuma-pill text-xs">
                        {months[(m.month - 1) % 12]} · {m.plays}
                      </span>
                    ))}
                    {!n.top_months?.length && <span className="text-xs text-muted">{t("Нет прослушиваний за этот год")}</span>}
                  </div>
                  <div className="grid grid-cols-3 gap-2 mt-4 text-xs">
                    <div className="flex items-center gap-1"><Heart className="w-3 h-3" /> {t("Новые лайки")}: {n.new_likes}</div>
                    <div className="flex items-center gap-1"><Music2 className="w-3 h-3" /> {t("Скипы")}: {n.skips}</div>
                    <div className="flex items-center gap-1"><Users className="w-3 h-3" /> {t("Повторы")}: {n.replays}</div>
                  </div>
                  <div className="text-xs text-muted mt-3">{t("Открытия")}: {n.discoveries}</div>
                </Card>
              </>
            ) : (
              <>
                <Card>
                  <div className="flex items-center gap-2 font-medium text-sm mb-2">
                    <Clock3 className="w-4 h-4" /> {t("Часы прослушивания")}
                  </div>
                  <div className="text-xs text-muted">
                    {locale === "en"
                      ? "Hour-by-hour and monthly breakdowns need exact play dates — they are still being collected."
                      : "Разбивка по часам и месяцам требует точных дат прослушиваний — они ещё собираются."}
                  </div>
                </Card>
                <Card>
                  <div className="flex items-center gap-2 font-medium text-sm mb-3">
                    <Heart className="w-4 h-4" /> {t("Вкусы и активность")}
                  </div>
                  <div className="grid grid-cols-3 gap-2 text-xs">
                    <div>{t("Новые лайки")}: {n.new_likes}</div>
                    <div>{t("Скипы")}: {n.skips}</div>
                    <div>{t("Повторы")}: {n.replays}</div>
                  </div>
                </Card>
              </>
            )}
          </div>
        </>
      )}
    </>
  );
}
