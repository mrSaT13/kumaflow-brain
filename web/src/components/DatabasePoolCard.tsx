"use client";

import useSWR from "swr";
import { useEffect, useState } from "react";
import { Check, Save } from "lucide-react";
import { Badge, Button, Card, Input } from "@/components/ui";
import { api } from "@/lib/api";
import type { DatabasePoolCheck, DatabasePoolConfig, DatabasePoolSettings } from "@/lib/api";
import { fmtErr, useToast } from "@/components/toasts";

type NumberFieldProps = {
  label: string;
  hint: string;
  value: string;
  min: number;
  onChange: (value: string) => void;
};

function NumberField({ label, hint, value, min, onChange }: NumberFieldProps) {
  return (
    <label className="block">
      <div className="text-xs text-muted mb-1">{label}</div>
      <Input
        type="number"
        min={min}
        step={1}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
      <div className="text-[11px] text-muted mt-1">{hint}</div>
    </label>
  );
}

function Mini({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="rounded-lg border border-border p-2">
      <div className="text-[11px] text-muted">{label}</div>
      <div className="text-sm font-semibold">{value}</div>
    </div>
  );
}

function parseInteger(label: string, raw: string, min: number): number {
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) throw new Error(`${label}: нужно целое число >= ${min}`);
  const value = Number(trimmed);
  if (!Number.isSafeInteger(value) || value < min) throw new Error(`${label}: нужно целое число >= ${min}`);
  return value;
}

/** Пустое поле = 0 = снять веб-потолок. */
function parseCap(raw: string): number {
  const trimmed = raw.trim();
  return trimmed ? parseInteger("DB_POOL_MAX_TOTAL / max_total", trimmed, 0) : 0;
}

function num(v: number | null | undefined): string {
  return v == null ? "—" : String(v);
}

function age(seconds: number | null | undefined): string {
  return seconds == null ? "—" : `${seconds}s`;
}

export default function DatabasePoolCard() {
  const { data, mutate } = useSWR<DatabasePoolSettings>(
    "/api/settings/database-pool",
    () => api.getDatabasePool(),
    { refreshInterval: 5000, shouldRetryOnError: false },
  );
  const [poolSize, setPoolSize] = useState("10");
  const [maxOverflow, setMaxOverflow] = useState("20");
  const [poolTimeout, setPoolTimeout] = useState("30");
  const [maxTotal, setMaxTotal] = useState("");
  const [dirty, setDirty] = useState(false);
  const [saveBusy, setSaveBusy] = useState(false);
  const [checkBusy, setCheckBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [checkResult, setCheckResult] = useState<DatabasePoolCheck | null>(null);
  const toast = useToast();

  useEffect(() => {
    if (!data || dirty) return;
    setPoolSize(String(data.pool_size ?? data.configured?.pool_size ?? 10));
    setMaxOverflow(String(data.max_overflow ?? data.configured?.max_overflow ?? 20));
    setPoolTimeout(String(data.pool_timeout ?? data.configured?.pool_timeout ?? 30));
    setMaxTotal(data.max_total_saved == null ? "" : String(data.max_total_saved));
  }, [data, dirty]);

  function change(setter: (value: string) => void, value: string) {
    setDirty(true);
    setMessage(null);
    setter(value);
  }

  async function save() {
    let body: DatabasePoolConfig;
    try {
      body = {
        pool_size: parseInteger("DB_POOL_SIZE / pool size", poolSize, 1),
        max_overflow: parseInteger("DB_POOL_MAX_OVERFLOW / overflow", maxOverflow, 0),
        pool_timeout: parseInteger("DB_POOL_TIMEOUT / timeout", poolTimeout, 1),
        max_total: parseCap(maxTotal),
      };
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
      return;
    }

    setSaveBusy(true);
    setMessage(null);
    try {
      const saved = await api.saveDatabasePool(body);
      setDirty(false);
      setPoolSize(String(saved.pool_size));
      setMaxOverflow(String(saved.max_overflow));
      setPoolTimeout(String(saved.pool_timeout));
      setMaxTotal(saved.max_total_saved == null ? "" : String(saved.max_total_saved));
      setMessage("Сохранено в базе и применено без перезапуска контейнера. Остальные workers подхватят настройки автоматически.");
      toast("Настройки DB pool сохранены ✓", "ok");
      await mutate(saved, { revalidate: true });
    } catch (e: unknown) {
      const error = fmtErr(e);
      setMessage(error);
      toast(error, "err");
    } finally {
      setSaveBusy(false);
    }
  }

  async function check() {
    setCheckBusy(true);
    setMessage(null);
    try {
      const result = await api.checkDatabasePool();
      setCheckResult(result);
      if (!result.ok) toast("Проверка DB pool нашла проблему", "err");
      else toast("DB pool: проверка пройдена", "ok");
      await mutate();
    } catch (e: unknown) {
      const error = fmtErr(e);
      setMessage(error);
      toast(error, "err");
    } finally {
      setCheckBusy(false);
    }
  }

  const pool = data?.pool;
  const active = data?.active;
  const saved = data?.saved ?? {};
  const env = data?.env_defaults;
  const supported = data?.pool_settings_supported !== false;
  const checkedin = pool?.checkedin;
  const checkedout = pool?.checkedout;
  const overflow = pool?.overflow;
  const size = pool?.size ?? active?.pool_size;
  const total = pool?.total_connections ?? ((checkedin ?? 0) + (checkedout ?? 0));
  const syncSeconds = data?.sync_interval_seconds ?? 3;

  return (
    <Card className="mt-4">
      <div className="flex items-start justify-between gap-3 flex-wrap mb-3">
        <div>
          <h3 className="text-sm font-semibold">DB pool — из веба, без контейнера</h3>
          <p className="text-xs text-muted mt-1">
            Правки сохраняются в app_settings и применяются без рестарта. Они перекрывают{" "}
            <code className="kuma-pill">DB_POOL_SIZE</code>, <code className="kuma-pill">DB_POOL_MAX_OVERFLOW</code>,{" "}
            <code className="kuma-pill">DB_POOL_TIMEOUT</code>.
          </p>
          {data?.max_total != null && (
            <p className="text-xs text-muted mt-1">
              Потолок на процесс: <code className="kuma-pill">DB_POOL_MAX_TOTAL={data.max_total}</code>
              {data.capped ? " — сохранённые значения обрезаны до потолка." : " — значения в пределах потолка."}
            </p>
          )}
        </div>
        <Badge tone={supported ? "ok" : "warn"}>{supported ? "runtime resize" : "недоступно для этого engine"}</Badge>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-4 gap-2 mb-4">
        <Mini label="Checked in / свободно" value={num(checkedin)} />
        <Mini label="Checked out / занято" value={num(checkedout)} />
        <Mini label="Overflow / сверх pool" value={num(overflow)} />
        <Mini label="Total / всего" value={num(total)} />
        <Mini label="Pool size / лимит" value={num(size)} />
        <Mini label="Max overflow" value={num(active?.max_overflow ?? data?.max_overflow)} />
        <Mini label="Checkout timeout" value={active?.pool_timeout == null ? "—" : `${active.pool_timeout}s`} />
        <Mini label="Idle-in-tx timeout (env)" value={data?.idle_in_tx_timeout_ms == null ? "не задан" : `${data.idle_in_tx_timeout_ms} ms`} />
        <Mini label="Pool type" value={pool?.pool_type ?? "—"} />
      </div>

      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <NumberField
          label="DB_POOL_SIZE"
          hint={`pool_size · минимум 1 · saved ${saved.pool_size ?? "—"} · env ${env?.pool_size ?? "—"}`}
          value={poolSize}
          min={1}
          onChange={(v) => change(setPoolSize, v)}
        />
        <NumberField
          label="DB_POOL_MAX_OVERFLOW"
          hint={`max_overflow · минимум 0 · saved ${saved.max_overflow ?? "—"} · env ${env?.max_overflow ?? "—"}`}
          value={maxOverflow}
          min={0}
          onChange={(v) => change(setMaxOverflow, v)}
        />
        <NumberField
          label="DB_POOL_TIMEOUT"
          hint={`pool_timeout, секунды · минимум 1 · saved ${saved.pool_timeout ?? "—"} · env ${env?.pool_timeout ?? "—"}`}
          value={poolTimeout}
          min={1}
          onChange={(v) => change(setPoolTimeout, v)}
        />
        <NumberField
          label="DB_POOL_MAX_TOTAL"
          hint={`потолок pool_size + max_overflow на процесс · 0 или пусто = без веб-потолка · env ${data?.max_total_env ?? "—"} · сейчас ${data?.max_total ?? "—"}`}
          value={maxTotal}
          min={0}
          onChange={(v) => change(setMaxTotal, v)}
        />
      </div>

      <div className="flex gap-2 flex-wrap mt-4">
        <Button onClick={save} disabled={saveBusy || checkBusy}>
          <Save className="w-4 h-4" /> {saveBusy ? "Сохранение…" : "Сохранить"}
        </Button>
        <Button variant="ghost" onClick={check} disabled={checkBusy || saveBusy}>
          <Check className="w-4 h-4" /> {checkBusy ? "Проверка…" : "Проверить"}
        </Button>
      </div>

      {message && <div className="text-xs text-muted mt-3 whitespace-pre-wrap">{message}</div>}

      {checkResult && (
        <div className="mt-3 rounded-lg border border-border p-3 text-xs space-y-1">
          <div className="font-semibold">{checkResult.ok ? "✓ Проверка пройдена" : "✗ Проверка не пройдена"}</div>
          <div>DB connected: {checkResult.database?.connected ? "yes" : "no"}</div>
          {checkResult.database?.max_connections != null && <div>Postgres max_connections: {checkResult.database.max_connections}</div>}
          {checkResult.database?.total_connections != null && <div>Postgres connections total/active/idle: {checkResult.database.total_connections} / {checkResult.database.active_connections ?? "—"} / {checkResult.database.idle_connections ?? "—"}</div>}
          {((checkResult.database?.idle_in_transaction ?? 0) + (checkResult.database?.idle_in_transaction_aborted ?? 0)) > 0 && (
            <div>
              Idle in transaction: {checkResult.database?.idle_in_transaction_total ?? ((checkResult.database?.idle_in_transaction ?? 0) + (checkResult.database?.idle_in_transaction_aborted ?? 0))}
              {(checkResult.database?.idle_in_transaction_aborted ?? 0) > 0 ? ` (aborted: ${checkResult.database?.idle_in_transaction_aborted})` : ""}
            </div>
          )}
          {checkResult.database?.per_worker_capacity != null && <div>Pool + overflow per worker: {checkResult.database.per_worker_capacity}</div>}
          {checkResult.database?.error && <div className="text-red-500 whitespace-pre-wrap">{checkResult.database.error}</div>}
          {(checkResult.warnings ?? []).map((w) => <div key={w} className="text-amber-500">⚠ {w}</div>)}

          {(checkResult.database?.idle_in_transaction_details ?? []).length > 0 && (
            <div className="mt-3 space-y-2 max-h-96 overflow-auto">
              <div className="font-semibold">Кто держит idle transactions</div>
              {(checkResult.database.idle_in_transaction_details ?? []).map((txn, index) => {
                const pid = txn.pid;
                const locks = (checkResult.database.idle_in_transaction_locks ?? []).filter((l) => l.pid === pid);
                return (
                  <div key={`${pid ?? "unknown"}-${index}`} className="rounded border border-border p-2 space-y-1">
                    <div>
                      <span className="font-semibold">PID {pid ?? "—"}</span>
                      {" · "}{txn.state ?? "idle in transaction"}
                      {" · "}age {age(txn.xact_age_seconds)}
                      {" · idle "}{age(txn.idle_age_seconds)}
                    </div>
                    <div>
                      app {txn.application_name || "—"} · user {txn.usename || "—"} · client {txn.client_addr || "—"}
                      {txn.wait_event ? ` · wait ${txn.wait_event}` : ""}
                    </div>
                    <div className="text-muted">query_start {txn.query_start || "—"}</div>
                    <pre className="whitespace-pre-wrap break-all rounded bg-surface p-2">{txn.query || "—"}</pre>
                    {locks.length > 0 && (
                      <div className="space-y-1">
                        <div className="font-semibold">Locks held: {locks.length}</div>
                        {locks.map((lock, lockIndex) => (
                          <div key={`${lock.pid ?? pid}-${lock.locktype ?? ""}-${lock.relation ?? ""}-${lock.mode ?? ""}-${lockIndex}`}>
                            {lock.locktype || "lock"} · {lock.relation || "non-table"} · {lock.mode || "—"} · {lock.granted === false ? "waiting" : "granted"}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {(checkResult.database?.blocked ?? []).length > 0 && (
            <div className="mt-3 space-y-2 max-h-72 overflow-auto">
              <div className="font-semibold">Кого блокируют</div>
              {(checkResult.database.blocked ?? []).map((blocked, index) => (
                <div key={`${blocked.blocked_pid ?? "unknown"}-${index}`} className="rounded border border-border p-2 space-y-1">
                  <div>
                    PID {blocked.blocked_pid ?? "—"} waiting {age(blocked.wait_seconds)}
                    {blocked.wait_event ? ` · ${blocked.wait_event}` : ""}
                  </div>
                  <div>blocked by PIDs: {(blocked.blocking_pids ?? []).join(", ") || "—"}</div>
                  <pre className="whitespace-pre-wrap break-all rounded bg-surface p-2">{blocked.blocked_query || "—"}</pre>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      <p className="text-[11px] text-muted mt-3">
        Pool счётчики — для текущего backend-worker; настройки общие для всех workers/containers и синхронизируются примерно каждые {syncSeconds} сек.
        Уменьшение лимита не закрывает уже занятые соединения, оно освобождается по мере возврата; проверьте Postgres <code className="kuma-pill">max_connections</code>, если увеличиваете pool.
      </p>
    </Card>
  );
}
