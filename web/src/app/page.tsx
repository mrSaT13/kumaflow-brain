"use client";

import useSWR from "swr";
import Link from "next/link";
import { useState } from "react";
import type { ReactNode } from "react";
import { Activity, AlertTriangle, Disc3, ListMusic, Sparkles, Users, Library, Scan } from "lucide-react";
import { Badge, Card, PageHeader, Section, Stat, Button, CountUp } from "@/components/ui";
import { api } from "@/lib/api";
import { useIsAdmin } from "@/lib/useIsAdmin";
import { fmtErr, useToast } from "@/components/toasts";
import { fmtNumber, fmtProgress, PHASE_LABELS, STATUS_LABELS, STATUS_TONE, fmtDate } from "@/lib/format";

function Meter({ done, total, tone = "accent" }: { done: number; total: number; tone?: "accent" | "ok" | "warn" }) {
  const pct = total > 0 ? Math.min(100, Math.max(0, (done / total) * 100)) : 0;
  return (
    <div className="mt-3 h-1.5 rounded-full bg-border overflow-hidden" aria-hidden>
      <div
        className={`h-full rounded-full transition-all ${
          tone === "warn" ? "bg-amber-500" : tone === "ok" ? "bg-emerald-500" : "bg-accent"
        }`}
        style={{ width: `${pct}%` }}
      />
    </div>
  );
}

function ProgressStat({
  label,
  done,
  total,
  hint,
  tone,
}: {
  label: string;
  done: number;
  total: number;
  hint?: ReactNode;
  tone?: "accent" | "ok" | "warn";
}) {
  const pct = total > 0 ? Math.round((done / total) * 100) : 0;
  return (
    <div className="kuma-card p-4">
      <div className="flex items-center justify-between gap-2 text-xs uppercase tracking-wider text-muted">
        <span>{label}</span>
        <span className="tabular-nums">{pct}%</span>
      </div>
      <div className="mt-2 text-xl font-semibold tracking-tight tabular-nums">
        {fmtNumber(done)} <span className="text-sm font-normal text-muted">/ {fmtNumber(total)}</span>
      </div>
      <Meter done={done} total={total} tone={tone} />
      {hint && <div className="mt-2 text-[11px] text-muted">{hint}</div>}
    </div>
  );
}

type TaskKind = "analysis" | "clap" | "clap_audio";

export default function HomePage() {
  const toast = useToast();
  const [busy, setBusy] = useState<TaskKind | null>(null);
  // Один запрос на весь обзор. Раньше здесь же висел NowPlaying со своим
  // polling'ом и отдельный /runs/current — лишние дубли запросов каждые 2-15с.
  const { data: overview } = useSWR("/api/library/overview", () => api.overview(), { refreshInterval: 30000 });
  const { data: runs, mutate: mutateRuns } = useSWR("/api/scan/runs", () => api.listRuns(), {
    refreshInterval: 5000,
  });

  const total = overview?.tracks ?? 0;
  const analyzed = overview?.analyzed_tracks ?? 0;
  const skipped = overview?.skipped_tracks ?? 0;
  const pending = overview?.pending_analysis ?? 0;
  const clapText = overview?.clap_text_tracks ?? 0;
  const clapAudio = overview?.clap_audio_tracks ?? 0;
  const fbTotal = overview?.feedback_total ?? 0;
  const fbDecided = overview?.feedback_decided ?? 0;
  const rankerReady = !!overview?.ranker_ready;
  const { isAdmin } = useIsAdmin();

  // Текущая задача — из уже загруженного списка run'ов, без /runs/current.
  const current =
    (runs?.runs ?? []).find((r) => r.status === "queued" || r.status === "running") ?? null;

  async function runTask(kind: TaskKind) {
    setBusy(kind);
    try {
      if (kind === "analysis") await api.startAnalysis();
      else if (kind === "clap") await api.startClap();
      else await api.startClapAudio();
      toast("Задача поставлена в очередь — смотри «Текущая задача»", "ok");
      await mutateRuns();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(null);
    }
  }

  const alerts: {
    key: string;
    text: string;
    action?: { label: string; kind: TaskKind; disabled?: boolean };
  }[] = [];
  if (pending > 0) {
    alerts.push({
      key: "analysis",
      text: `Sonic-анализ: осталось ${fmtNumber(pending)} треков`,
      action: { label: "Продолжить", kind: "analysis", disabled: current?.phase === "analysis" },
    });
  }
  if (total > 0 && clapText === 0) {
    alerts.push({
      key: "clap-text",
      text: "CLAP-текст не заполнен — поиск по смыслу пока работает на ключевых словах",
      action: { label: "Запустить CLAP текст", kind: "clap", disabled: current?.phase === "clap" },
    });
  }
  if (total > 0 && clapAudio === 0) {
    alerts.push({
      key: "clap-audio",
      text: "CLAP-аудио не заполнен — k-NN и гибрид «похожего» не работают",
      action: { label: "Запустить CLAP аудио", kind: "clap_audio", disabled: current?.phase === "clap_audio" },
    });
  }
  if (!rankerReady) {
    alerts.push({
      key: "ranker",
      text: `Ранкеру мало данных: ${fmtNumber(fbDecided)} / 1 500 размеченных показов`,
    });
  }
  if (skipped > 0) {
    alerts.push({
      key: "skipped",
      text: `Пропущено при анализе: ${fmtNumber(skipped)} (длинные/битые/нет файла)`,
    });
  }

  return (
    <>
      <PageHeader
        title="Главная"
        subtitle="Библиотека, покрытие анализа и активные задачи — без переходов по разделам"
      />

      <Section title="Обзор">
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-4 kuma-fade-in">
          <Stat label="Треков" value={<CountUp value={total} format={fmtNumber} />} icon={<Library className="w-3 h-3" />}
            hint={overview ? `Navidrome ${fmtNumber(overview.navidrome_tracks ?? 0)} · с диска ${fmtNumber(overview.disk_tracks ?? 0)}` : undefined} />
          <Stat label="Альбомов" value={<CountUp value={overview?.albums ?? 0} format={fmtNumber} />} />
          <Stat label="Артистов" value={<CountUp value={overview?.artists ?? 0} format={fmtNumber} />} />
          <Stat
            label="Пользователей"
            value={<CountUp value={overview?.users ?? 0} format={fmtNumber} />}
            hint="источник для коллаборативной фильтрации"
            icon={<Users className="w-3 h-3" />}
          />
        </div>
      </Section>

      <Section title="Анализ и рекомендации">
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-4">
          <ProgressStat
            label="Sonic-анализ"
            done={analyzed}
            total={total}
            tone={pending > 0 ? "warn" : "ok"}
            hint={`осталось ${fmtNumber(pending)} · пропущено ${fmtNumber(skipped)}`}
          />
          <ProgressStat
            label="CLAP текст"
            done={clapText}
            total={total}
            tone={clapText === 0 && total > 0 ? "warn" : "accent"}
            hint="поиск по смыслу и «Открытия недели»"
          />
          <ProgressStat
            label="CLAP аудио"
            done={clapAudio}
            total={total}
            tone={clapAudio === 0 && total > 0 ? "warn" : "accent"}
            hint="k-NN и гибрид «похожего» по звуку"
          />
          <div className="kuma-card p-4">
            <div className="flex items-center justify-between gap-2 text-xs uppercase tracking-wider text-muted">
              <span>Feedback / ранкер</span>
              <Badge tone={rankerReady ? "ok" : "warn"}>{rankerReady ? "READY" : "WAIT"}</Badge>
            </div>
            <div className="mt-2 text-xl font-semibold tracking-tight tabular-nums">
              {fmtNumber(fbDecided)} <span className="text-sm font-normal text-muted">/ {fmtNumber(fbTotal)}</span>
            </div>
            <Meter done={fbDecided} total={fbTotal} tone={rankerReady ? "ok" : "warn"} />
            <div className="mt-2 text-[11px] text-muted">
              размечено показов · нужно ≥ 1 500 для обучения
            </div>
          </div>
        </div>
      </Section>

      <Section title="Текущая задача">
        <Card>
          {current ? (
            <div className="flex items-center gap-3 flex-wrap">
              <Activity className="w-4 h-4 text-muted" />
              <div className="text-sm">
                <span className="font-medium">{PHASE_LABELS[current.phase] ?? current.phase}</span>
              </div>
              <Badge tone={STATUS_TONE[current.status]}>
                {STATUS_LABELS[current.status]}
              </Badge>
              <div className="ml-auto text-xs text-muted">
                {fmtProgress(current.processed_items, current.total_items)}
              </div>
              <Link href="/scans" className="kuma-link text-sm">Открыть логи →</Link>
            </div>
          ) : (
            <div className="text-sm text-muted flex items-center gap-2">
              <Sparkles className="w-4 h-4" /> Нет активных задач. Запустите сканирование или анализ во вкладке «Задачи и логи».
            </div>
          )}
          {current && current.total_items > 0 && (
            <Meter done={current.processed_items} total={current.total_items} tone="accent" />
          )}
        </Card>
      </Section>

      {alerts.length > 0 && (
        <Section title="Требует внимания">
          <Card>
            <div className="space-y-2">
              {alerts.map((a) => (
                <div key={a.key} className="flex items-center gap-3 text-sm flex-wrap">
                  <AlertTriangle className="w-3.5 h-3.5 text-amber-500 shrink-0" />
                  <span className="min-w-0">{a.text}</span>
                  {a.action && isAdmin && (
                    <Button
                      variant="ghost"
                      className="ml-auto"
                      disabled={a.action.disabled || busy === a.action.kind}
                      onClick={() => void runTask(a.action!.kind)}
                    >
                      {a.action.label}
                    </Button>
                  )}
                </div>
              ))}
            </div>
          </Card>
        </Section>
      )}

      <Section title="Быстрые действия">
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          {isAdmin && (
            <>
          <Button onClick={() => api.startLibraryScan().then(() => location.reload())}>
            <Library className="w-4 h-4" /> Сканировать
          </Button>
          <Button variant="ghost" onClick={() => void runTask("analysis")} disabled={busy === "analysis"}>
            <Sparkles className="w-4 h-4" /> Sonic-анализ
          </Button>
          <Button variant="ghost" onClick={() => api.startLyrics()}>
            <Disc3 className="w-4 h-4" /> Тексты + AI
          </Button>
            </>
          )}
          <Button variant="ghost" onClick={() => api.generateDailyPlaylist(30)}>
            <ListMusic className="w-4 h-4" /> Создать плейлист
          </Button>
        </div>
      </Section>

      <Section title="Последние задачи" action={<Link href="/scans" className="kuma-link text-xs">Все задачи →</Link>}>
        <Card>
          <div className="divide-y divide-border">
            {(runs?.runs ?? []).slice(0, 6).map((r) => (
              <div key={r.id} className="py-3 flex items-center gap-3 text-sm">
                <Scan className="w-4 h-4 text-muted" />
                <span className="font-medium">{PHASE_LABELS[r.phase] ?? r.phase}</span>
                <Badge tone={STATUS_TONE[r.status]}>{STATUS_LABELS[r.status]}</Badge>
                {r.total_items > 0 && (
                  <span className="text-xs text-muted tabular-nums">{fmtProgress(r.processed_items, r.total_items)}</span>
                )}
                <span className="ml-auto text-xs text-muted">{fmtDate(r.started_at)}</span>
              </div>
            ))}
            {(!runs?.runs || runs.runs.length === 0) && (
              <div className="py-6 text-sm text-muted">Задач ещё не было.</div>
            )}
          </div>
        </Card>
      </Section>
    </>
  );
}
