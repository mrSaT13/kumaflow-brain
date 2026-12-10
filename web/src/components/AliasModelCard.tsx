"use client";

import useSWR from "swr";
import { useState } from "react";
import { BrainCircuit, RefreshCw, Sparkles } from "lucide-react";
import { Badge, Button, Card, Input } from "@/components/ui";
import { fmtErr, useToast } from "@/components/toasts";
import { api, type AliasModelState } from "@/lib/api";
import { useIsAdmin } from "@/lib/useIsAdmin";
import { useT } from "@/lib/i18n";

type Probe = Awaited<ReturnType<typeof api.resolveModelProbe>>;

/** Панель микромодели вариантов и CLAP+LLM комитета.
 *  Всё работает в фоне: онлайн-поиск не вызывается и не меняется. */
export default function AliasModelCard() {
  const t = useT();
  const toast = useToast();
  const { isAdmin } = useIsAdmin();
  const { data, mutate } = useSWR<AliasModelState>("/api/resolve/model", () => api.resolveModel());
  const [word, setWord] = useState("");
  const [probe, setProbe] = useState<Probe | null>(null);
  const [ruleSrc, setRuleSrc] = useState("");
  const [ruleDst, setRuleDst] = useState("");
  const [busy, setBusy] = useState(false);

  async function run(action: () => Promise<unknown>, ok: string) {
    setBusy(true);
    try {
      await action();
      toast(ok, "ok");
      await mutate();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  const m = data;

  return (
    <Card className="mb-4">
      <div className="flex items-center justify-between gap-3 flex-wrap mb-3">
        <div className="flex items-center gap-2">
          <BrainCircuit className="w-4 h-4" />
          <span className="font-medium text-sm">{t("Микромодель вариантов алиасов")}</span>
          <Badge tone={m?.enabled ? "warn" : "default"}>
            {m?.enabled ? t("Автозапись включена") : t("Shadow-режим")}
          </Badge>
        </div>
        <div className="flex gap-2 flex-wrap">
          <Button variant="ghost" onClick={() => run(() => api.resolveModelTrain(true), t("Модель обучена"))} disabled={busy || !isAdmin}>
            <RefreshCw className="w-4 h-4" /> {t("Обучить")}
          </Button>
          <Button variant="ghost" onClick={() => run(() => api.resolveClapRun(12, true), t("Пакет разобран"))} disabled={busy || !isAdmin}>
            <Sparkles className="w-4 h-4" /> {t("Разобрать промахи")}
          </Button>
        </div>
      </div>

      <div className="text-xs text-muted mb-3">
        {t("Модель учится на подтверждённых алиасах и предлагает варианты написания. Онлайн-поиск не меняется.")}
      </div>

      {m && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-2 text-xs mb-4">
          <div><span className="text-muted">{t("Подтверждено пар")}: </span>{m.confirmed_pairs}</div>
          <div><span className="text-muted">{t("Обучено на")}: </span>{m.trained_pairs}</div>
          <div><span className="text-muted">{t("Новых с обучения")}: </span>{m.new_pairs}</div>
          <div><span className="text-muted">{t("Точность holdout")}: </span>
            {m.metrics?.accuracy != null ? `${Math.round(m.metrics.accuracy * 100)}%` : "—"}</div>
        </div>
      )}

      {m && Object.keys(m.weights || {}).length > 0 && (
        <div className="mb-4">
          <div className="text-xs text-muted mb-2">{t("Веса роутера")}</div>
          <div className="flex flex-wrap gap-3">
            {Object.entries(m.weights).map(([source, weight]) => (
              <label key={source} className="flex items-center gap-2 text-xs">
                <span className="w-14">{source}</span>
                <input
                  type="range" min={0} max={1} step={0.05}
                  value={weight}
                  disabled={busy || !isAdmin}
                  onChange={(e) => {
                    const value = Number(e.target.value);
                    void run(() => api.resolveModelWeight(source, value), t("Вес обновлён"));
                  }}
                  className="w-24"
                />
                <span className="tabular-nums w-8">{weight.toFixed(2)}</span>
              </label>
            ))}
          </div>
        </div>
      )}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div>
          <div className="text-xs text-muted mb-2">{t("Проверить вариант")}</div>
          <div className="flex gap-2 mb-2">
            <Input value={word} onChange={(e) => setWord(e.target.value)}
              placeholder={t("пиано гайс")}
              onKeyDown={(e) => { if (e.key === "Enter" && word.trim()) void run(async () => {
                setProbe(await api.resolveModelProbe(word.trim()));
              }, t("Проверено")); }} />
            <Button onClick={() => run(async () => {
              setProbe(await api.resolveModelProbe(word.trim()));
            }, t("Проверено"))} disabled={busy || !word.trim()}>{t("Показать")}</Button>
          </div>
          {probe && (
            <div className="text-xs space-y-1">
              <div className="text-muted">
                {t("CLAP готов")}: {probe.clap_ready ? "✓" : "—"}
              </div>
              {probe.variants.map((v, i) => (
                <div key={`${v.text}-${i}`} className="flex justify-between gap-2">
                  <span>{v.text} <Badge tone="info">{v.source}</Badge></span>
                  <span className="text-muted tabular-nums">{v.score.toFixed(2)}</span>
                </div>
              ))}
              {probe.clap_top.length > 0 && (
                <div className="mt-2 text-muted">
                  {t("CLAP-имена")}: {probe.clap_top.map((x) => `${x.name} (${x.score.toFixed(2)})`).join(", ")}
                </div>
              )}
            </div>
          )}
        </div>

        <div>
          <div className="text-xs text-muted mb-2">{t("Править правила вручную")}</div>
          <div className="grid grid-cols-[1fr_1fr_auto] gap-2 mb-2">
            <Input value={ruleSrc} onChange={(e) => setRuleSrc(e.target.value)} placeholder="a" />
            <Input value={ruleDst} onChange={(e) => setRuleDst(e.target.value)} placeholder="e" />
            <Button onClick={() => run(() => api.resolveModelRule({ src: ruleSrc, dst: ruleDst }), t("Правило добавлено"))}
              disabled={busy || !isAdmin || !ruleSrc.trim() || !ruleDst.trim()}>
              {t("Добавить")}
            </Button>
          </div>
          <div className="flex gap-2">
            <Button variant="ghost" onClick={() => run(() => api.resolveModelRule({ src: ruleSrc, dst: ruleDst, remove: true }), t("Правило удалено"))}
              disabled={busy || !isAdmin || !ruleSrc.trim() || !ruleDst.trim()}>
              {t("Удалить правило")}
            </Button>
            <Button variant="ghost" onClick={() => run(() => api.resolveModelEnabled(!m?.enabled), t("Режим изменён"))}
              disabled={busy || !isAdmin}>
              {m?.enabled ? t("Выключить автозапись") : t("Включить автозапись")}
            </Button>
          </div>
          {m?.edits && m.edits.length > 0 && (
            <div className="mt-3 text-[11px] text-muted max-h-24 overflow-auto">
              {m.edits.slice(-5).reverse().map((e, i) => (
                <div key={i}>{e.at?.slice(0, 16)} · {e.action}</div>
              ))}
            </div>
          )}
        </div>
      </div>
    </Card>
  );
}
