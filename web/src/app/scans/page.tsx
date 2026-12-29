"use client";

import useSWR from "swr";
import { useEffect, useRef, useState } from "react";
import { Activity, AudioWaveform, FileText, GitMerge, RefreshCw, Sparkles, XCircle, Zap, Trash2, Play } from "lucide-react";
import { Badge, Button, Card, EmptyState, PageHeader, Section } from "@/components/ui";
import { useConfirm } from "@/components/dialog";
import { useToast, fmtErr } from "@/components/toasts";
import { api, type LogLine } from "@/lib/api";
import { useIsAdmin } from "@/lib/useIsAdmin";
import { fmtDate, fmtProgress, PHASE_LABELS, STATUS_LABELS, STATUS_TONE } from "@/lib/format";

function ProgressBar({ value, total }: { value: number; total: number }) {
  const pct = total > 0 ? Math.min(100, Math.round((value / total) * 100)) : 0;
  return (
    <div className="h-2 w-full rounded-full bg-border overflow-hidden">
      <div className="h-full bg-accent transition-all" style={{ width: `${pct}%` }} />
    </div>
  );
}

function LogView({ runId }: { runId: string | null }) {
  const [logs, setLogs] = useState<LogLine[]>([]);
  const [live, setLive] = useState(false);
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!runId) return;
    setLogs([]);
    // initial fetch
    api.runLogs(runId).then((r) => setLogs(r.logs));

    const es = new EventSource(`/api/scan/runs/${runId}/logs/stream`);
    setLive(true);
    es.onmessage = (e) => {
      try {
        const line = JSON.parse(e.data) as LogLine;
        // SSE присылает и начальный снапшот, который уже пришёл через
        // runLogs(chain=true) — не дублируем строки.
        setLogs((prev) => (prev.some((x) => x.id === line.id) ? prev : [...prev, line]));
      } catch {}
    };
    es.addEventListener("done", () => {
      setLive(false);
      es.close();
    });
    es.onerror = () => {
      setLive(false);
      es.close();
    };
    return () => es.close();
  }, [runId]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [logs]);

  if (!runId) return <div className="text-sm text-muted">Выберите задачу из списка ниже чтобы увидеть логи.</div>;

  return (
    <div>
      <div className="flex items-center gap-2 mb-2">
        <FileText className="w-4 h-4 text-muted" />
        <span className="text-sm font-medium">Логи · {runId.slice(0, 8)}</span>
        {live && <Badge tone="warn">live</Badge>}
      </div>
      <div className="kuma-card !p-0 overflow-hidden">
        <pre className="text-xs leading-relaxed max-h-96 overflow-auto p-4 font-mono whitespace-pre-wrap">
          {logs.length === 0 ? "логов пока нет…" : logs.map((l) => `[${fmtDate(l.created_at)}] ${l.level.toUpperCase().padEnd(5)}  ${l.message}`).join("\n")}
          <div ref={bottomRef} />
        </pre>
      </div>
    </div>
  );
}

export default function ScansPage() {
  const [confirmNode, confirm] = useConfirm();
  const toast = useToast();
  const { data: current, mutate: refreshCurrent } = useSWR("/api/scan/runs/current", () => api.currentRun(), {
    refreshInterval: 2000,
  });
  const { data: runs, mutate: refreshRuns } = useSWR("/api/scan/runs", () => api.listRuns(), {
    refreshInterval: 3000,
  });
  const [selectedRun, setSelectedRun] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState<string | null>(null);
  const [retrying, setRetrying] = useState<string | null>(null);
  const [tab, setTab] = useState<"active" | "history" | "logs">("active");
  // Бэк на мутациях уже отдаёт 403 не-админам — кнопки прячем, списки/логи видны всем.
  const { isAdmin } = useIsAdmin();

  async function cancel(id: string) {
    if (!(await confirm({ title: "Отменить задачу?", message: "Воркер остановится на ближайшем чекпоинте.", confirmText: "Отменить", danger: true }))) return;
    setCancelling(id);
    try {
      await api.cancelRun(id);
      refreshRuns();
      refreshCurrent();
    } catch (e) {
      toast(fmtErr(e), "err");
    } finally {
      setCancelling(null);
    }
  }

  async function start(kind: "library" | "reconcile" | "analysis" | "lyrics" | "clusters" | "smart" | "sonar" | "clap" | "clap-audio") {
    try {
      let res: { run_id: string };
      if (kind === "library") res = await api.startLibraryScan();
      else if (kind === "reconcile") res = await api.startReconcile();
      else if (kind === "analysis") res = await api.startAnalysis();
      else if (kind === "lyrics") res = await api.startLyrics();
      else if (kind === "smart") res = await api.startSmart();
      else if (kind === "sonar") {
        let fingerprinted = 0;
        let mustRebuild = false;
        let statusUnknown = false;
        try {
          const st = await api.sonarStatus();
          fingerprinted = st.coverage?.fingerprinted ?? 0;
          mustRebuild = !!st.needs_rebuild || !!st.coverage_error;
        } catch {
          // 0.5.20.1: статус недоступен — не запускаем обычный enroll вслепую
          // (он бы пропустил старые несовместимые отпечатки). Предлагаем
          // пересборку с удалением старых.
          statusUnknown = true;
        }
        if (statusUnknown || fingerprinted > 0 || mustRebuild) {
          const ok = await confirm({
            title: "Пересобрать отпечатки Сонара?",
            message: statusUnknown
              ? "Не удалось проверить статус отпечатков. Будут удалены все старые отпечатки и библиотека просканируется заново. Пока идёт сканирование, распознавание треков работать не будет."
              : `Будут удалены все старые отпечатки (${fingerprinted}) и библиотека просканируется заново. Пока идёт сканирование, распознавание треков работать не будет.`,
            confirmText: "Удалить и пересобрать",
            danger: true,
          });
          if (!ok) return;
          const enr = await api.sonarEnroll(0, true);
          res = enr;
          if (enr.cleared === false) {
            toast("Сонар: ВНИМАНИЕ — не удалось удалить старые отпечатки, пересборка может быть неполной.", "err");
          } else {
            toast("Сонар: старые отпечатки удалены, полная пересборка запущена.", "ok");
          }
        } else {
          res = await api.sonarEnroll(0, false);
        }
      }
      else if (kind === "clap") res = await api.startClap();
      else if (kind === "clap-audio") res = await api.startClapAudio();
      else res = await api.startClusters();
      setSelectedRun(res.run_id);
      refreshRuns();
      refreshCurrent();
      toast("Задача поставлена в очередь.", "ok");
    } catch (e) {
      toast(fmtErr(e), "err");
    }
  }

  async function resumeTask() {
    // «Продолжить» = поднять ту задачу, которая реально встала. Фазу выбирает
    // сервер (последний прерванный CLAP/Сонар/Sonic/тексты), а не всегда Sonic.
    try {
      const res = await api.resumeScan();
      setSelectedRun(res.run_id);
      refreshRuns();
      refreshCurrent();
      const phase = PHASE_LABELS[res.phase] ?? res.phase;
      toast(res.alive ? `${phase}: задача ещё выполняется.` : `${phase}: продолжаю с места остановки.`, "ok");
    } catch (e) {
      toast(fmtErr(e), "err");
    }
  }

  async function retryRun(id: string) {
    setRetrying(id);
    try {
      const res = await api.retryRun(id);
      setSelectedRun(res.run_id);
      refreshRuns();
      refreshCurrent();
      toast(`${PHASE_LABELS[res.phase] ?? res.phase}: перезапущено.`, "ok");
    } catch (e) {
      toast(fmtErr(e), "err");
    } finally {
      setRetrying(null);
    }
  }

  async function purge() {
    if (!(await confirm({ title: "Очистить историю задач?", message: "Удалит завершённые задачи и их логи, оставит 20 последних.", confirmText: "Очистить", danger: true }))) return;
    try {
      const r = await api.purgeRuns(20);
      toast(`Очищено: задач ${r.deleted_runs}, логов ${r.deleted_logs}.`, "ok");
      refreshRuns();
    } catch (e) {
      toast(fmtErr(e), "err");
    }
  }

  async function clearHistory() {
    if (!(await confirm({ title: "Очистить историю прослушиваний?", message: "Сотрёт PlayHistory + события у всех пользователей. Лайки и плейлисты не тронет.", confirmText: "Очистить", danger: true }))) return;
    try {
      const r = await api.clearAllHistory();
      toast(`История очищена: ${r.cleared_history} записей.`, "ok");
    } catch (e) {
      toast(fmtErr(e), "err");
    }
  }

  return (
    <>
      {confirmNode}
      <PageHeader
        title="Задачи и логи"
        subtitle="История и live-статус всех фоновых задач"
        actions={
          <div className="flex items-center gap-2 flex-wrap">
            {isAdmin ? (
              <>
            <Button variant="ghost" onClick={() => start("library")}>
              <RefreshCw className="w-4 h-4" /> Библиотека
            </Button>
            <Button variant="ghost" onClick={() => start("reconcile")} title="Сшить старые и новые ID Navidrome в один трек">
              <GitMerge className="w-4 h-4" /> Сверка ID
            </Button>
            <Button variant="ghost" onClick={() => start("analysis")}>
              <Sparkles className="w-4 h-4" /> Sonic
            </Button>
            <Button variant="ghost" onClick={() => start("clap")} title="CLAP-текст: эмбеддинги для поиска по смыслу">
              <Sparkles className="w-4 h-4" /> CLAP текст
            </Button>
            <Button variant="ghost" onClick={() => start("clap-audio")} title="CLAP-аудио: backfill звуковых эмбеддингов для треков, которые уже прошли Sonic">
              <Sparkles className="w-4 h-4" /> CLAP аудио
            </Button>
            <Button variant="ghost" onClick={resumeTask} title="Продолжить последнюю прерванную задачу (CLAP/Сонар/Sonic/тексты)">
              <Play className="w-4 h-4" /> Продолжить
            </Button>
            <Button variant="ghost" onClick={() => start("lyrics")}>
              <FileText className="w-4 h-4" /> Тексты + AI
            </Button>
            <Button onClick={() => start("clusters")}>
              <Zap className="w-4 h-4" /> Кластеры
            </Button>
            <Button variant="ghost" onClick={() => start("smart")}>
              <Sparkles className="w-4 h-4" /> Умные плейлисты
            </Button>
            <Button variant="ghost" onClick={() => start("sonar")} title="Снять аудио-отпечатки: вся библиотека пачками, с автопродолжением">
              <AudioWaveform className="w-4 h-4" /> Сонар
            </Button>
            <Button variant="ghost" onClick={purge} title="Удалить завершённые задачи и логи">
              <Trash2 className="w-4 h-4" /> Очистить логи
            </Button>
            <Button variant="ghost" onClick={clearHistory} title="Стереть историю прослушиваний">
              <Trash2 className="w-4 h-4" /> Очистить историю
            </Button>
              </>
            ) : (
              <span className="text-xs text-muted">Запуск и отмена задач доступны админу</span>
            )}
          </div>
        }
      />

      <div className="flex gap-1 mb-4 border-b border-border">
        {(["active", "history", "logs"] as const).map((t) => (
          <button key={t} onClick={() => setTab(t)} className={`px-4 py-2 text-sm border-b-2 -mb-px ${tab === t ? "border-accent text-text" : "border-transparent text-muted hover:text-text"}`}>
            {t === "active" ? "Активные" : t === "history" ? "История" : "Логи"}
          </button>
        ))}
      </div>

      {tab === "active" && (
        <Section title="Текущая задача">
          <Card>
            {(() => {
              const cur = current?.current ?? null;
              if (!cur) return <EmptyState message="Нет активных задач." />;
              return (
                <div className="space-y-3">
                  <div className="flex items-center gap-2 text-sm flex-wrap">
                    <Activity className="w-4 h-4 text-muted" />
                    <span className="font-medium">{PHASE_LABELS[cur.phase] ?? cur.phase}</span>
                    <Badge tone={STATUS_TONE[cur.status]}>{STATUS_LABELS[cur.status]}</Badge>
                    <span className="ml-auto text-xs text-muted">старт {fmtDate(cur.started_at)}</span>
                    {isAdmin && (
                    <Button
                      variant="ghost"
                      className="!text-rose-600 !border-rose-300"
                      onClick={() => cancel(cur.id)}
                      disabled={cancelling === cur.id}
                    >
                      <XCircle className="w-4 h-4" />
                      {cancelling === cur.id ? "Отмена…" : "Отменить задание"}
                    </Button>
                    )}
                  </div>
                  <ProgressBar value={cur.processed_items} total={cur.total_items} />
                  <div className="text-xs text-muted">
                    {fmtProgress(cur.processed_items, cur.total_items)}
                  </div>
                  {cur.error && <div className="text-xs text-rose-600">{cur.error}</div>}
                </div>
              );
            })()}
          </Card>
        </Section>
      )}

      {tab === "history" && (
        <Section title="История">
          <div className="kuma-card overflow-hidden">
            <div className="overflow-x-auto">
            {(runs?.runs ?? []).length === 0 ? (
              <EmptyState message="Задач ещё не было." />
            ) : (
              <table className="kuma-table w-full">
                <thead>
                  <tr>
                    <th>Фаза</th>
                    <th>Статус</th>
                    <th>Прогресс</th>
                    <th>Старт</th>
                    <th>Финиш</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {runs!.runs.map((r) => (
                    <tr key={r.id} className={selectedRun === r.id ? "bg-surface" : ""}>
                      <td className="font-medium">
                        {PHASE_LABELS[r.phase] ?? r.phase}
                        {(r.batches ?? 0) > 1 && (
                          <span className="ml-2 text-[11px] font-normal text-muted">
                            пачек: {r.batches}
                          </span>
                        )}
                      </td>
                      <td>
                        <Badge tone={STATUS_TONE[r.status]}>{STATUS_LABELS[r.status]}</Badge>
                      </td>
                      <td className="tabular-nums text-muted">
                        {fmtProgress(r.processed_items, r.total_items)}
                      </td>
                      <td className="text-muted text-xs">{fmtDate(r.started_at)}</td>
                      <td className="text-muted text-xs">{fmtDate(r.finished_at)}</td>
                      <td className="text-right whitespace-nowrap">
                        <button className="kuma-pill hover:text-text" onClick={() => { setSelectedRun(r.id); setTab("logs"); }}>
                          <FileText className="w-3 h-3" /> логи
                        </button>
                        {(r.status === "queued" || r.status === "running") && isAdmin && (
                          <button
                            className="kuma-pill hover:text-rose-600 !border-rose-300 ml-2"
                            onClick={() => cancel(r.id)}
                            disabled={cancelling === r.id}
                          >
                            <XCircle className="w-3 h-3" />
                            {cancelling === r.id ? "отмена…" : "отменить"}
                          </button>
                        )}
                        {(r.status === "failure" || r.status === "partial") && isAdmin && (
                          <button
                            className="kuma-pill hover:text-text ml-2"
                            onClick={() => retryRun(r.id)}
                            disabled={retrying === r.id}
                            title="Запустить эту же задачу с теми же параметрами и продолжить с места остановки"
                          >
                            <Play className="w-3 h-3" />
                            {retrying === r.id ? "запуск…" : "продолжить"}
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            </div>
          </div>
        </Section>
      )}

      {tab === "logs" && (
        <Section title="Логи">
          <LogView runId={selectedRun} />
        </Section>
      )}
    </>
  );
}
