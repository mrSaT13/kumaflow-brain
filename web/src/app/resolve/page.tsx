"use client";

import { useEffect, useMemo, useState, type ReactNode } from "react";
import useSWR from "swr";
import { Badge, Button, Card, EmptyState, Input, PageHeader, Section, Stat } from "@/components/ui";
import { fmtErr, useToast } from "@/components/toasts";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import AliasModelCard from "@/components/AliasModelCard";
import { useT } from "@/lib/i18n";

const SOURCE_LABELS: Record<string, string> = {
  auto: "догадался сам",
  behavior: "вывел из твоих действий",
  confirmed: "ты подтвердил",
  clap_llm: "предложил CLAP+LLM",
};

const SOURCE_TONE: Record<string, "ok" | "warn" | "info" | "default"> = {
  auto: "info",
  behavior: "warn",
  confirmed: "ok",
  clap_llm: "info",
};

const OUTCOME_LABELS: Record<string, string> = {
  hit_library: "нашёл в библиотеке",
  hit_alias: "по алиасу",
  learned: "выучил и нашёл",
  miss: "промах",
};

const KIND_LABELS: Record<string, string> = {
  artist: "артист",
  track: "трек",
  album: "альбом",
};

function kindLabel(kind?: string): string {
  return KIND_LABELS[kind ?? ""] ?? "вид?";
}

function CollapsibleSection({
  title,
  action,
  defaultOpen = true,
  children,
}: {
  title: ReactNode;
  action?: ReactNode;
  defaultOpen?: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <Section
      title={title}
      action={
        <div className="flex items-center gap-2">
          {action}
          <button
            type="button"
            className="text-xs underline text-muted"
            onClick={() => setOpen((o) => !o)}
          >
            {open ? "Свернуть" : "Развернуть"}
          </button>
        </div>
      }
    >
      {open ? children : null}
    </Section>
  );
}

function usePaged<T>(items: T[], perPage = 15, resetKey?: unknown) {
  const [page, setPage] = useState(1);
  useEffect(() => {
    setPage(1);
  }, [resetKey]);
  const pages = Math.max(1, Math.ceil(items.length / perPage));
  const cur = Math.min(page, pages);
  return {
    page: cur,
    pages,
    setPage,
    total: items.length,
    slice: items.slice((cur - 1) * perPage, cur * perPage),
  };
}

function Pager({
  page,
  pages,
  total,
  onPage,
}: {
  page: number;
  pages: number;
  total: number;
  onPage: (p: number) => void;
}) {
  if (total === 0) return null;
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs text-muted border-t border-black/5 dark:border-white/10">
      <span>Всего: {total}</span>
      {pages > 1 && (
        <div className="flex items-center gap-2">
          <button
            type="button"
            className="underline disabled:opacity-40"
            disabled={page <= 1}
            onClick={() => onPage(page - 1)}
          >
            Назад
          </button>
          <span className="tabular-nums">стр. {page} из {pages}</span>
          <button
            type="button"
            className="underline disabled:opacity-40"
            disabled={page >= pages}
            onClick={() => onPage(page + 1)}
          >
            Вперёд
          </button>
        </div>
      )}
    </div>
  );
}

export default function ResolvePage() {
  const t = useT();
  const toast = useToast();
  const { data: aliasData, mutate: reloadAliases } = useSWR(
    "/api/resolve/aliases",
    () => api.resolveAliases(),
  );
  const { data: missData, mutate: reloadMisses } = useSWR(
    "/api/resolve/misses",
    () => api.resolveMisses(),
  );
  const { data: historyData, mutate: reloadHistory } = useSWR(
    "/api/resolve/history-hits",
    () => api.resolveHistory(300, 0, true),
  );

  const aliases = aliasData?.aliases ?? [];
  const misses = missData?.misses ?? [];
  const historyHits = historyData?.items ?? [];
  const { data: aiData, mutate: reloadAi } = useSWR(
    "/api/resolve/suggestions",
    () => api.resolveSuggestions("open"),
  );
  const aiSuggestions = aiData?.suggestions ?? [];

  const [word, setWord] = useState("");
  const [target, setTarget] = useState("");
  const [bulk, setBulk] = useState("");
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<{ alias: string; target: string } | null>(null);
  const [probe, setProbe] = useState("");
  const [probeResult, setProbeResult] = useState<Awaited<ReturnType<typeof api.resolveQuery>> | null>(null);
  const [aliasTab, setAliasTab] = useState<"all" | "shared" | "new">("all");

  const selfLearned = useMemo(
    () => aliases.filter((a) => a.source === "auto" || a.source === "behavior").length,
    [aliases],
  );
  const sharedCount = useMemo(
    () => aliases.filter((a) => a.scope === "shared").length,
    [aliases],
  );
  const newCount = useMemo(
    () => aliases.filter((a) => a.is_new).length,
    [aliases],
  );

  const filteredAliases = useMemo(() => {
    if (aliasTab === "shared") return aliases.filter((a) => a.scope === "shared");
    if (aliasTab === "new") return aliases.filter((a) => a.is_new);
    return aliases;
  }, [aliases, aliasTab]);

  const aliasesPaged = usePaged(filteredAliases, 15, aliasTab);
  const missesPaged = usePaged(misses, 15);
  const aiPaged = usePaged(aiSuggestions, 5);
  const historyPaged = usePaged(historyHits, 15);

  async function reloadAll() {
    await Promise.all([reloadAliases(), reloadMisses(), reloadAi(), reloadHistory()]);
  }

  async function saveAlias(q: string, name: string) {
    if (!q.trim() || !name.trim()) return;
    setBusy(true);
    try {
      await api.resolveConfirm(q.trim(), name.trim());
      toast(`Запомнил: «${q.trim()}» → ${name.trim()}`, "ok");
      setWord("");
      setTarget("");
      setEditing(null);
      await reloadAll();
    } catch (e) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function removeAlias(alias: string) {
    setBusy(true);
    try {
      await api.resolveDelete(alias);
      toast(`Забыл: «${alias}»`, "info");
      setEditing(null);
      await reloadAll();
    } catch (e) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function runImport() {
    if (!bulk.trim()) return;
    setBusy(true);
    try {
      const res = await api.resolveImport(bulk);
      toast(`Добавлено соответствий: ${res.count}`, "ok");
      setBulk("");
      await reloadAll();
    } catch (e) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  function exportText() {
    const text = aliases.map((a) => `${a.alias} = ${a.target}`).join("\n");
    setBulk(text);
    toast(`Собрано строк: ${aliases.length}. Можно скачать или отредактировать.`, "info");
  }

  function downloadText() {
    const text = aliases.map((a) => `${a.alias} = ${a.target}`).join("\n");
    const blob = new Blob([text ? text + "\n" : ""], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "kumaflow-aliases.txt";
    a.click();
    URL.revokeObjectURL(url);
  }

  async function runProbe() {
    if (!probe.trim()) return;
    setBusy(true);
    try {
      setProbeResult(await api.resolveQuery(probe.trim()));
      await reloadHistory();
    } catch (e) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function askAi() {
    if (!probe.trim()) return;
    setBusy(true);
    try {
      const res = await api.resolveSuggest(probe.trim());
      if (res.suggestions.length === 0) {
        toast("ИИ не нашёл вариантов", "info");
      } else {
        toast(`ИИ предложил: ${res.suggestions.map((s) => s.name).join(", ")}`, "ok");
      }
      setProbeResult({
        ok: true,
        query: res.query,
        reason: res.reason,
        confident: false,
        best: null,
        candidates: res.suggestions,
      });
      await reloadAi();
    } catch (e) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function decide(item: { id: string; query: string }, name: string, accept: boolean) {
    setBusy(true);
    try {
      await api.resolveDecide({ id: item.id, query: item.query, name, accept });
      toast(accept ? `Запомнил: «${item.query}» → ${name}` : `Отклонил: «${item.query}»`, accept ? "ok" : "info");
      await reloadAll();
    } catch (e) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <PageHeader
        title="Умный поиск"
        subtitle="Слова, которые прилетели с голоса, и то, чему KumaFlow Brain научился их понимать"
        actions={
          <Button variant="ghost" onClick={() => { void reloadAll(); }}>
            Обновить
          </Button>
        }
      />

      <div className="grid grid-cols-1 sm:grid-cols-4 gap-4 mb-8">
        <Stat label="Выучено слов" value={aliases.length} hint="KumaFlow Brain знает, что ты имеешь в виду" />
        <Stat label="Из них догадался сам" value={selfLearned} hint="без твоих подтверждений" />
        <Stat label="Не понято пока" value={misses.length} hint="ждут, когда KumaFlow Brain разберётся" />
        <Stat label="Удачных запросов" value={historyHits.length} hint="записаны и участвуют в обучении" />
      </div>

      <AliasModelCard onChanged={() => { void reloadAll(); }} />

      <CollapsibleSection
        title={`Предложения ИИ (${aiSuggestions.length})`}
        defaultOpen={true}
      >
        {aiSuggestions.length === 0 ? (
          <EmptyState message="Пока пусто. KumaFlow Brain спрашивает модель про слова, которые не смог разобрать сам — предложения появятся здесь." />
        ) : (
          <>
            <div className="space-y-4">
              {aiPaged.slice.map((item) => (
                <Card key={item.id}>
                  <div className="text-sm">
                    Ты сказал(а): <span className="font-semibold">{item.query}</span>
                  </div>
                  <div className="mt-3 space-y-2">
                    {item.suggestions.map((s) => (
                      <div
                        key={s.name}
                        className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-black/10 px-3 py-2 dark:border-white/10"
                      >
                        <div className="min-w-0">
                          <span className="font-medium">{s.name}</span>
                          <span className="text-xs text-muted ml-2">
                            уверенность {Math.round((s.score ?? 0) * 100)}%
                          </span>
                          {s.committee && (
                            <Badge tone={s.committee === "agree" ? "ok" : "warn"}>
                              {s.committee === "agree" ? t("согласие CLAP+LLM") : t("сомнение")}
                            </Badge>
                          )}
                          {s.clap_score != null && (
                            <span className="text-xs text-muted ml-2">CLAP {s.clap_score.toFixed(2)}</span>
                          )}
                          {s.variant && <span className="text-xs text-muted ml-2">{t("вариант:")} {s.variant}</span>}
                          {s.why && <div className="text-xs text-muted">{s.why}</div>}
                        </div>
                        <div className="flex gap-3 shrink-0">
                          <button
                            className="text-sm underline"
                            onClick={() => decide(item, s.name, true)}
                            disabled={busy}
                          >
                            Это оно
                          </button>
                          <button
                            className="text-sm text-rose-600 underline"
                            onClick={() => decide(item, s.name, false)}
                            disabled={busy}
                          >
                            Не то
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </Card>
              ))}
            </div>
            <div className="kuma-card mt-2 overflow-hidden">
              <Pager page={aiPaged.page} pages={aiPaged.pages} total={aiPaged.total} onPage={aiPaged.setPage} />
            </div>
          </>
        )}
      </CollapsibleSection>

      <CollapsibleSection
        title={`Удачные запросы (${historyHits.length})`}
        defaultOpen={true}
      >
        {historyHits.length === 0 ? (
          <EmptyState message="Пока пусто. Скажи название голосом — удачный запрос запишется сюда и попадёт в обучение." />
        ) : (
          <div className="kuma-card overflow-hidden">
            <table className="kuma-table w-full">
              <thead>
                <tr>
                  <th>Сказал(а)</th>
                  <th>Понял как</th>
                  <th>Как нашёл</th>
                  <th>Уверенность</th>
                  <th>Когда</th>
                </tr>
              </thead>
              <tbody>
                {historyPaged.slice.map((h, i) => (
                  <tr key={`${h.query}-${h.created_at}-${i}`}>
                    <td className="font-medium">{h.query}</td>
                    <td>{h.target || "—"} {h.kind && <span className="text-xs text-muted">· {kindLabel(h.kind)}</span>}</td>
                    <td>
                      <Badge tone={h.outcome === "learned" ? "ok" : h.outcome === "hit_alias" ? "info" : "default"}>
                        {OUTCOME_LABELS[h.outcome] ?? h.outcome}
                      </Badge>
                    </td>
                    <td className="tabular-nums text-muted">{Math.round((h.score || 0) * 100)}%</td>
                    <td className="text-xs text-muted">{fmtDate(h.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <Pager page={historyPaged.page} pages={historyPaged.pages}
                   total={historyPaged.total} onPage={historyPaged.setPage} />
          </div>
        )}
      </CollapsibleSection>

      <CollapsibleSection
        title={`Что KumaFlow Brain выучил (${aliases.length})`}
        defaultOpen={true}
      >
        {aliases.length === 0 ? (
          <EmptyState message="Пока пусто. Скажи что-нибудь голосом — не найдётся, и KumaFlow Brain начнёт запоминать." />
        ) : (
          <>
            <div className="flex flex-wrap gap-2 mb-3">
              {([
                ["all", `Все (${aliases.length})`],
                ["shared", `Общие (${sharedCount})`],
                ["new", `Новые (${newCount})`],
              ] as const).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  onClick={() => setAliasTab(key)}
                  className={`rounded-full border px-3 py-1 text-xs ${
                    aliasTab === key
                      ? "border-sky-400 bg-sky-50 text-sky-800 dark:bg-sky-900/30 dark:text-sky-200"
                      : "border-black/10 text-muted dark:border-white/10"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
            <div className="kuma-card overflow-hidden">
              <table className="kuma-table w-full">
                <thead>
                  <tr>
                    <th>Слово</th>
                    <th>Как правильно</th>
                    <th>Откуда</th>
                    <th>Уверенность</th>
                    <th>Сработало</th>
                    <th>Когда</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {aliasesPaged.slice.map((a) => {
                    const isEditing = editing?.alias === a.alias;
                    return (
                      <tr key={`${a.alias}-${a.kind}-${a.scope ?? ""}`}>
                        <td className="font-medium">
                          {a.alias}
                          {a.scope === "shared" && (
                            <span className="ml-2 text-[10px] uppercase text-muted">общий</span>
                          )}
                          {a.is_new && (
                            <span className="ml-2 text-[10px] uppercase text-sky-600">новый</span>
                          )}
                        </td>
                        <td>
                          {isEditing ? (
                            <Input
                              value={editing.target}
                              autoFocus
                              onChange={(e) => {
                                const value = e.target.value;
                                setEditing((prev) => (prev ? { ...prev, target: value } : prev));
                              }}
                              onKeyDown={(e) => {
                                if (e.key === "Enter") {
                                  saveAlias(editing.alias, editing.target);
                                }
                              }}
                            />
                          ) : (
                            a.target
                          )}
                        </td>
                        <td>
                          <Badge tone={SOURCE_TONE[a.source] ?? "default"}>
                            {SOURCE_LABELS[a.source] ?? a.source}
                          </Badge>
                        </td>
                        <td className="tabular-nums text-muted">{Math.round(a.score * 100)}%</td>
                        <td className="tabular-nums text-muted">{a.hits ?? 0}</td>
                        <td className="text-xs text-muted">{fmtDate(a.created_at)}</td>
                        <td className="text-right whitespace-nowrap">
                          {isEditing ? (
                            <>
                              <button
                                className="text-sm underline mr-3"
                                onClick={() => saveAlias(editing.alias, editing.target)}
                                disabled={busy}
                              >
                                Сохранить
                              </button>
                              <button className="text-sm text-muted underline" onClick={() => setEditing(null)}>
                                Отмена
                              </button>
                            </>
                          ) : (
                            <>
                              <button
                                className="text-sm underline mr-3"
                                onClick={() => setEditing({ alias: a.alias, target: a.target })}
                              >
                                Править
                              </button>
                              <button
                                className="text-sm text-rose-600 underline"
                                onClick={() => removeAlias(a.alias)}
                                disabled={busy}
                              >
                                Забыть
                              </button>
                            </>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                  {aliasesPaged.slice.length === 0 && (
                    <tr>
                      <td colSpan={7} className="text-center text-sm text-muted py-6">
                        В этой вкладке пока пусто.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
              <Pager page={aliasesPaged.page} pages={aliasesPaged.pages}
                     total={aliasesPaged.total} onPage={aliasesPaged.setPage} />
            </div>
          </>
        )}
      </CollapsibleSection>

      <CollapsibleSection
        title={`Что прилетало и не нашлось (${misses.length})`}
        defaultOpen={true}
      >
        {misses.length === 0 ? (
          <EmptyState message="Неразобранных слов нет." />
        ) : (
          <div className="kuma-card overflow-hidden">
            <table className="kuma-table w-full">
              <thead>
                <tr>
                  <th>Слово</th>
                  <th>Откуда</th>
                  <th>Когда</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {missesPaged.slice.map((m, i) => (
                  <tr key={`${m.query}-${i}`}>
                    <td className="font-medium">{m.query}</td>
                    <td className="text-xs text-muted">{m.source === "voice" ? "голос" : m.source}</td>
                    <td className="text-xs text-muted">{fmtDate(m.created_at)}</td>
                    <td className="text-right">
                      <button
                        className="text-sm underline"
                        onClick={() => {
                          setWord(m.query);
                          setTarget("");
                          window.scrollTo({ top: 0, behavior: "smooth" });
                        }}
                      >
                        Научить
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            <Pager page={missesPaged.page} pages={missesPaged.pages}
                   total={missesPaged.total} onPage={missesPaged.setPage} />
          </div>
        )}
      </CollapsibleSection>

      <Section title="Научить слову">
        <Card>
          <div className="grid grid-cols-1 md:grid-cols-[1fr_1fr_auto] gap-3 items-end">
            <label className="block">
              <span className="text-xs uppercase tracking-wider text-muted">Как говоришь</span>
              <Input
                value={word}
                placeholder="эминем"
                onChange={(e) => setWord(e.target.value)}
                className="mt-1"
              />
            </label>
            <label className="block">
              <span className="text-xs uppercase tracking-wider text-muted">Как на самом деле</span>
              <Input
                value={target}
                placeholder="Eminem"
                onChange={(e) => setTarget(e.target.value)}
                className="mt-1"
              />
            </label>
            <Button onClick={() => saveAlias(word, target)} disabled={busy || !word.trim() || !target.trim()}>
              Запомнить
            </Button>
          </div>
        </Card>
      </Section>

      <Section title="Проверить слово">
        <Card>
          <div className="grid grid-cols-1 md:grid-cols-[1fr_auto] gap-3 items-end">
            <label className="block">
              <span className="text-xs uppercase tracking-wider text-muted">Что услышала колонка</span>
              <Input
                value={probe}
                placeholder="эминем или лусе юрселф"
                onChange={(e) => setProbe(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") runProbe();
                }}
                className="mt-1"
              />
            </label>
            <div className="flex gap-2">
              <Button onClick={runProbe} disabled={busy || !probe.trim()}>
                Что поймёт KumaFlow Brain
              </Button>
              <Button variant="ghost" onClick={askAi} disabled={busy || !probe.trim()}>
                Спросить ИИ
              </Button>
            </div>
          </div>
          {probeResult && (
            <div className="mt-4 text-sm">
              {probeResult.best ? (
                <>
                  <div>
                    Понял как: <span className="font-semibold">{probeResult.best.title ?? probeResult.best.name}</span>{" "}
                    {probeResult.best.sub && (
                      <span className="text-muted">· {probeResult.best.sub}</span>
                    )}{" "}
                    <Badge tone="info">{kindLabel(probeResult.best.kind)}</Badge>{" "}
                    <Badge tone={probeResult.confident ? "ok" : "warn"}>
                      {probeResult.confident ? "уверенно" : "неуверенно"}
                    </Badge>{" "}
                    <span className="text-muted">({probeResult.best.why})</span>
                  </div>
                  {probeResult.candidates.length > 1 && (
                    <ul className="mt-2 text-muted space-y-1">
                      {probeResult.candidates.slice(1, 5).map((c, i) => (
                        <li key={`${c.name}-${i}`}>
                          {c.title ?? c.name}
                          {c.sub ? ` · ${c.sub}` : ""}{" "}
                          <Badge tone="info">{kindLabel(c.kind)}</Badge>{" "}
                          — {c.why} ({Math.round(c.score * 100)}%)
                        </li>
                      ))}
                    </ul>
                  )}
                </>
              ) : (
                <div className="text-muted">Ничего не нашёл — слово уйдёт в «не понял».</div>
              )}
            </div>
          )}
        </Card>
      </Section>

      <Section
        title="Массово: файлом или текстом"
        action={
          <div className="flex gap-2">
            <Button variant="ghost" onClick={exportText}>
              Собрать из выученного
            </Button>
            <Button variant="ghost" onClick={downloadText}>
              Скачать .txt
            </Button>
          </div>
        }
      >
        <Card>
          <p className="text-xs text-muted mb-2">
            По одной паре на строку: <code className="text-muted">слово = как правильно</code>.
            Поддерживаются разделители <code className="text-muted">=</code>, <code className="text-muted">-&gt;</code>,{" "}
            <code className="text-muted">→</code>, запятая и таб. Строки с <code className="text-muted">#</code> — мимо.
          </p>
          <textarea
            value={bulk}
            onChange={(e) => setBulk(e.target.value)}
            placeholder={"эминем = Eminem\nпиано гайс = The Piano Guys"}
            className="kuma-input h-40 w-full font-mono text-sm"
          />
          <div className="mt-3">
            <Button onClick={runImport} disabled={busy || !bulk.trim()}>
              Импортировать
            </Button>
          </div>
        </Card>
      </Section>
    </>
  );
}
