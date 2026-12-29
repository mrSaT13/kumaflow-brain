"use client";

import useSWR from "swr";
import { useEffect, useState } from "react";
import { Badge, Button, Card, Input } from "@/components/ui";
import { api } from "@/lib/api";
import type { ClapSelftest, HeavyFeatureGroup, HeavyFeatures, HeavyTagsGroup, HeavyVerify } from "@/lib/api";
import { fmtErr, useToast } from "@/components/toasts";

function Toggle({
  checked,
  disabled,
  onChange,
}: {
  checked: boolean;
  disabled?: boolean;
  onChange: (value: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition ${
        checked ? "bg-accent" : "bg-border"
      } ${disabled ? "cursor-not-allowed opacity-50" : ""}`}
    >
      <span
        className={`inline-block h-4 w-4 transform rounded-full bg-white transition ${
          checked ? "translate-x-6" : "translate-x-1"
        }`}
      />
    </button>
  );
}

function Meta({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="rounded-lg border border-border p-2">
      <div className="text-[11px] text-muted">{label}</div>
      <div className="text-sm font-semibold">{value}</div>
    </div>
  );
}

function GroupHeader({
  title,
  hint,
  group,
  busy,
  running,
  onToggle,
}: {
  title: string;
  hint: string;
  group: HeavyFeatureGroup;
  busy: boolean;
  running?: boolean;
  onToggle: (value: boolean) => void;
}) {
  return (
    <div className="flex items-start justify-between gap-4">
      <div>
        <div className="flex items-center gap-2">
          <div className="text-sm font-semibold">{title}</div>
          {!group.available ? (
            <Badge tone="err">не установлено</Badge>
          ) : group.enabled ? (
            <Badge tone="ok">включено</Badge>
          ) : (
            <Badge>выключено</Badge>
          )}
          {group.training || running ? (
            <Badge tone="info">{running ? "идёт" : "обучается"}</Badge>
          ) : null}
        </div>
        <div className="text-xs text-muted mt-1">{hint}</div>
        {!group.available && group.error ? (
          <div className="text-[11px] text-rose-500 mt-1 break-all">{group.error}</div>
        ) : null}
      </div>
      <Toggle
        checked={!!group.enabled}
        disabled={!group.available || busy}
        onChange={onToggle}
      />
    </div>
  );
}

export default function HeavyFeaturesCard() {
  const toast = useToast();
  const { data, error, mutate } = useSWR<HeavyFeatures>(
    "/api/settings/heavy",
    () => api.heavyFeatures(),
    { refreshInterval: 10000, shouldRetryOnError: false },
  );
  const [busy, setBusy] = useState<string | null>(null);
  const [verify, setVerify] = useState<HeavyVerify | null>(null);
  const [verifyBusy, setVerifyBusy] = useState(false);
  const [clapTest, setClapTest] = useState<ClapSelftest | null>(null);
  const [clapTestBusy, setClapTestBusy] = useState(false);
  const [editing, setEditing] = useState(false);
  const [weight, setWeight] = useState("0.25");
  const [knn, setKnn] = useState("150");
  const [cooccur, setCooccur] = useState("100");
  // 0.5.17: zero-shot CLAP-теги.
  const [tagsLimit, setTagsLimit] = useState("0");
  const [tagsForce, setTagsForce] = useState(false);
  const [tagsBusy, setTagsBusy] = useState(false);

  useEffect(() => {
    if (!data || editing) return;
    const r = (data.recall?.flags ?? {}) as Record<string, unknown>;
    const k = (data.ranker?.flags ?? {}) as Record<string, unknown>;
    if (r.knn != null) setKnn(String(r.knn));
    if (r.cooccur != null) setCooccur(String(r.cooccur));
    if (k.weight != null) setWeight(String(k.weight));
  }, [data, editing]);

  async function save(group: "recall" | "ranker" | "warm" | "tags", patch: Record<string, unknown>) {
    setBusy(group);
    try {
      await api.saveHeavyFeatures({ [group]: patch });
      toast("Сохранено ✓", "ok");
      mutate();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(null);
    }
  }

  async function trainRanker() {
    setBusy("ranker-train");
    try {
      const r = await api.trainRanker();
      toast(r.started ? "Обучение запущено в фоне" : "Обучение уже идёт", "ok");
      mutate();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(null);
    }
  }

  async function reloadRecall() {
    setBusy("recall-reload");
    try {
      await api.reloadRecall();
      toast("Кэш recall сброшен, перезагрузится в фоне", "ok");
      mutate();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(null);
    }
  }

  async function backfillTags() {
    setTagsBusy(true);
    try {
      const lim = Math.max(0, Number(tagsLimit) || 0);
      const r = await api.backfillClapTags({ limit: lim, force: tagsForce });
      toast(r.started ? "Разметка тегов запущена в фоне" : "Разметка тегов уже идёт", "ok");
      mutate();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setTagsBusy(false);
    }
  }

  async function runVerify() {
    setVerifyBusy(true);
    try {
      const r = await api.verifyHeavy();
      setVerify(r);
      toast("Проверка готовности завершена", "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setVerifyBusy(false);
    }
  }

  async function runClapTest() {
    setClapTestBusy(true);
    try {
      const r = await api.clapSelftest();
      setClapTest(r);
      toast(r.ok ? "CLAP: текстовый эмбеддинг получен" : "CLAP: тест не прошёл", r.ok ? "ok" : "err");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setClapTestBusy(false);
    }
  }

  if (error) {
    return (
      <Card>
        <div className="text-sm text-rose-500">Не удалось загрузить: {fmtErr(error)}</div>
      </Card>
    );
  }
  if (!data) {
    return (
      <Card>
        <div className="text-sm text-muted">Загрузка…</div>
      </Card>
    );
  }

  const recall = data.recall;
  const ranker = data.ranker;
  const warm = data.warm;
  const tags: HeavyTagsGroup = data.tags ?? { available: false, enabled: false };
  const rankerMetrics = (ranker.metrics ?? {}) as Record<string, unknown>;
  const tagsLast = (tags.last ?? null) as Record<string, unknown> | null;

  return (
    <div className="space-y-4">
      <Card>
        <div className="text-xs text-muted mb-3">
          Всё по умолчанию выключено. Включайте по одному и смотрите на
          «Статистику волны»; выключение применяется без перезапуска (≈30 с).
        </div>

        <div className="flex flex-wrap items-center gap-3 mb-3">
          <Button variant="ghost" onClick={runVerify} disabled={verifyBusy}>
            {verifyBusy ? "Проверяю…" : "Проверить готовность"}
          </Button>
          <Button variant="ghost" onClick={runClapTest} disabled={clapTestBusy}>
            {clapTestBusy ? "Тестирую…" : "Тест CLAP"}
          </Button>
          <span className="text-[11px] text-muted">
            Лёгкая проверка: покрытие, CLAP, feedback, Redis. Полная
            (матрица/k-NN/co-occurrence) — только в консоли с `--full`.
          </span>
        </div>
        {verify ? (
          <div className="rounded-lg border border-border p-3 mb-4">
            <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
              <Meta label="треков" value={verify.tracks.total} />
              <Meta label="Sonic-анализ" value={`${verify.tracks.analyzed_pct}%`} />
              <Meta label="CLAP текст" value={`${verify.clap.text_count ?? 0} (${verify.clap.text_coverage_pct ?? 0}%)`} />
              <Meta label="CLAP аудио" value={`${verify.clap.count} (${verify.clap.coverage_pct}%)`} />
              <Meta
                label="CLAP-теги"
                value={`${verify.tags?.tagged ?? 0} (${verify.tags?.coverage_pct ?? 0}%)`}
              />
              <Meta label="RAM CLAP, ~МБ" value={verify.clap.ram_mb_est} />
              <Meta
                label="feedback размечено"
                value={`${verify.feedback.decided} / ${verify.feedback.total}`}
              />
              <Meta
                label="ранкер"
                value={verify.feedback.ranker_ready ? "READY" : "WAIT"}
              />
              <Meta
                label="Redis"
                value={verify.redis.ok ? `${verify.redis.ping_ms ?? 0} ms` : "нет"}
              />
            </div>
            {verify.warnings.length ? (
              <ul className="text-[11px] text-amber-600 mt-2 space-y-1">
                {verify.warnings.map((w) => (
                  <li key={w}>• {w}</li>
                ))}
              </ul>
            ) : (
              <div className="text-[11px] text-emerald-600 mt-2">Всё готово.</div>
            )}
          </div>
        ) : null}
        {clapTest ? (
          <div className={`text-[11px] rounded-lg border p-2 mb-3 ${
            clapTest.ok
              ? "border-emerald-300 text-emerald-700 dark:text-emerald-300"
              : "border-amber-300 text-amber-700 dark:text-amber-300"
          }`}>
            CLAP: флаг {clapTest.available ? "on" : "off"}, ONNX{" "}
            {clapTest.session ? "загрузилась" : "не загрузилась"}, токенизатор{" "}
            {clapTest.tokenizer ? "ok" : "нет"}, audio-модель{" "}
            {clapTest.audio_session ? "ok" : "нет"}, текст{" "}
            {clapTest.ok ? `ok (${clapTest.dim})` : "FAIL"}
            {clapTest.error ? <div className="mt-1 break-all">{clapTest.error}</div> : null}
          </div>
        ) : null}

        <GroupHeader
          title="Recall — k-NN по CLAP"
          hint="Кандидаты из всей библиотеки: звуковые соседи, «звучало рядом», коллаборативка. Главный прирост точности, но ест RAM."
          group={recall}
          busy={busy === "recall"}
          onToggle={(v) => save("recall", { enabled: v })}
        />
        <div className="grid grid-cols-2 md:grid-cols-4 gap-2 mt-3">
          <Meta label="треков в матрице" value={recall.matrix_rows ?? 0} />
          <Meta label="RAM матрицы, МБ" value={recall.matrix_ram_mb ?? 0} />
          <Meta label="co-occurrence" value={recall.cooccur_items ?? 0} />
          <Meta label="playable id" value={recall.playable_ids ?? 0} />
        </div>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3 mt-3">
          <label className="block">
            <div className="text-xs text-muted mb-1">k-NN кандидатов</div>
            <Input
              type="number"
              min={0}
              max={2000}
              value={knn}
              onChange={(e) => setKnn(e.target.value)}
              onFocus={() => setEditing(true)}
              onBlur={() => {
                save("recall", { knn: Number(knn) });
                setEditing(false);
              }}
              disabled={!recall.available}
            />
          </label>
          <label className="block">
            <div className="text-xs text-muted mb-1">co-occurrence кандидатов</div>
            <Input
              type="number"
              min={0}
              max={2000}
              value={cooccur}
              onChange={(e) => setCooccur(e.target.value)}
              onFocus={() => setEditing(true)}
              onBlur={() => {
                save("recall", { cooccur: Number(cooccur) });
                setEditing(false);
              }}
              disabled={!recall.available}
            />
          </label>
          <div className="flex items-end">
            <Button
              variant="ghost"
              onClick={reloadRecall}
              disabled={!recall.available || busy === "recall-reload"}
            >
              Перезагрузить кэш
            </Button>
          </div>
        </div>
      </Card>

      <Card>
        <GroupHeader
          title="CLAP-теги — zero-shot жанр/настроение/инструменты"
          hint="Считаются из готовых аудио-эмбеддингов (clap_audio) по ~109 текстовым промптам: без декодирования аудио. Нужны для чипов «почему» и запасного пула радио по якорю; без них волна работает как раньше."
          group={tags}
          busy={tagsBusy || busy === "tags"}
          running={!!tags.running}
          onToggle={(v) => save("tags", { enabled: v })}
        />
        <div className="grid grid-cols-2 md:grid-cols-4 gap-2 mt-3">
          <Meta label="эмбеддингов clap_audio" value={tags.embeddings ?? 0} />
          <Meta label="размечено треков" value={tags.tagged ?? 0} />
          <Meta
            label="покрытие эмбеддингов"
            value={`${tags.coverage_pct ?? 0}%`}
          />
          <Meta label="среднее тегов на трек" value={tags.avg_tags ?? 0} />
          <Meta label="промптов" value={tags.prompt_count ?? 0} />
          <Meta label="строк в tag-индексе" value={tags.index_rows ?? 0} />
          <Meta
            label="последний запуск"
            value={
              tagsLast
                ? `+${Number(tagsLast.created ?? 0)} за ${Math.round(Number(tagsLast.ms ?? 0) / 100) / 10} с`
                : "—"
            }
          />
          <Meta
            label="промпты CLAP"
            value={tags.prompt_ready ? "готовы" : tags.running ? "считаются…" : "не собраны"}
          />
        </div>
        {tags.prompt_error && !tags.prompt_ready ? (
          <div className="text-[11px] text-amber-600 mt-2 break-all">
            {tags.prompt_error}. Нужен настоящий CLAP-текст (ONNX + токенизатор): теги из хеш-фолбэка были бы случайными.
          </div>
        ) : null}
        {tags.error ? (
          <div className="text-[11px] text-rose-500 mt-2 break-all">{tags.error}</div>
        ) : null}
        <div className="flex flex-wrap items-end gap-3 mt-3">
          <label className="block w-36">
            <div className="text-xs text-muted mb-1">Лимит (0 = все)</div>
            <Input
              type="number"
              min={0}
              value={tagsLimit}
              onChange={(e) => setTagsLimit(e.target.value)}
              disabled={!tags.available || !!tags.running}
            />
          </label>
          <label className="flex items-center gap-1.5 text-xs text-muted pb-2 cursor-pointer">
            <input
              type="checkbox"
              checked={tagsForce}
              onChange={(e) => setTagsForce(e.target.checked)}
              disabled={!tags.available || !!tags.running}
            />
            пересчитать уже размеченные
          </label>
          <Button
            variant="ghost"
            onClick={backfillTags}
            disabled={!tags.available || !!tags.running || tagsBusy}
          >
            {tags.running ? "Размечаю…" : "Собрать теги"}
          </Button>
          <span className="text-[11px] text-muted pb-2">
            Только чтение готовых эмбеддингов → {tags.prompt_count ?? 0} промптов; аудио не декодируется.
          </span>
        </div>
      </Card>

      <Card>
        <GroupHeader
          title="Ranker — GBDT на rec_feedback"
          hint="Учит порядок внутри пула по вашим ранним скипам. Включать только когда данных ≥1500 показов / ≥150 скипов; обучение идёт в фоне."
          group={ranker}
          busy={busy === "ranker" || busy === "ranker-train"}
          onToggle={(v) => save("ranker", { enabled: v })}
        />
        <div className="grid grid-cols-2 md:grid-cols-4 gap-2 mt-3">
          <Meta label="active" value={rankerMetrics.active == null ? "—" : String(rankerMetrics.active)} />
          <Meta label="AUC holdout" value={rankerMetrics.auc_holdout == null ? "—" : String(rankerMetrics.auc_holdout)} />
          <Meta label="строк" value={rankerMetrics.n == null ? "—" : String(rankerMetrics.n)} />
          <Meta label="скипов" value={rankerMetrics.pos == null ? "—" : String(rankerMetrics.pos)} />
        </div>
        {rankerMetrics.reason ? (
          <div className="text-[11px] text-muted mt-2">{String(rankerMetrics.reason)}</div>
        ) : null}
        <div className="flex flex-wrap items-end gap-3 mt-3">
          <label className="block w-40">
            <div className="text-xs text-muted mb-1">Вес штрафа (0…0.6)</div>
            <Input
              type="number"
              min={0}
              max={0.6}
              step={0.05}
              value={weight}
              onChange={(e) => setWeight(e.target.value)}
              onFocus={() => setEditing(true)}
              onBlur={() => {
                save("ranker", { weight: Number(weight) });
                setEditing(false);
              }}
              disabled={!ranker.available}
            />
          </label>
          <Button
            variant="ghost"
            onClick={trainRanker}
            disabled={!ranker.available || busy === "ranker-train"}
          >
            Переобучить сейчас
          </Button>
        </div>
      </Card>

      <Card>
        <GroupHeader
          title="Warm batches — тёплые пачки в Redis"
          hint="Предрасчёт следующей выдачи, пока играет пачка. Смотрите hit/miss: если hit почти 0 — клиент просит refill в другом состоянии, тогда выключите."
          group={warm}
          busy={busy === "warm"}
          onToggle={(v) => save("warm", { enabled: v })}
        />
        <div className="grid grid-cols-2 md:grid-cols-4 gap-2 mt-3">
          <Meta label="hit" value={warm.stats?.hit ?? 0} />
          <Meta label="miss" value={warm.stats?.miss ?? 0} />
          <Meta label="put" value={warm.stats?.put ?? 0} />
          <Meta label="speculate" value={warm.stats?.speculate ?? 0} />
        </div>
        {warm.dry_run_unsupported ? (
          <div className="text-[11px] text-amber-500 mt-2">
            dry_run не найден в wave_continue — спекуляция отключена сама.
          </div>
        ) : null}
      </Card>
    </div>
  );
}
