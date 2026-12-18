"use client";

import useSWR from "swr";
import { useEffect, useState } from "react";
import { Bell, KeyRound, Send, ShieldCheck } from "lucide-react";
import { Badge, Button, Card, Input } from "@/components/ui";
import { api } from "@/lib/api";

const KIND_ORDER = ["discovery", "year", "playlists", "drift", "system"] as const;

function Toggle({
  label,
  hint,
  checked,
  onChange,
}: {
  label: string;
  hint?: string;
  checked: boolean;
  onChange: (v: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      onClick={() => onChange(!checked)}
      className={`flex w-full items-center justify-between gap-4 rounded-xl border px-4 py-3 text-left transition ${
        checked
          ? "border-accent/60 bg-accent/10"
          : "border-border bg-transparent hover:border-border/80"
      }`}
    >
      <span>
        <span className="block text-sm font-medium">{label}</span>
        {hint ? <span className="mt-0.5 block text-[11px] text-muted">{hint}</span> : null}
      </span>
      <span
        className={`relative h-6 w-11 shrink-0 rounded-full transition ${
          checked ? "bg-accent" : "bg-white/15"
        }`}
      >
        <span
          className={`absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-all ${
            checked ? "left-[22px]" : "left-0.5"
          }`}
        />
      </span>
    </button>
  );
}

export default function PushSettings() {
  const { data, mutate } = useSWR("/api/push/status", () => api.pushStatus(), {
    shouldRetryOnError: false,
  });
  const [enabled, setEnabled] = useState(false);
  const [projectId, setProjectId] = useState("");
  const [serviceAccount, setServiceAccount] = useState("");
  const [kinds, setKinds] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState<string | null>(null);

  useEffect(() => {
    if (!data) return;
    setEnabled(Boolean(data.enabled));
    setProjectId(data.project_id ?? "");
    setKinds({ ...(data.kinds ?? {}) });
  }, [data]);

  async function save() {
    setBusy(true);
    setResult(null);
    try {
      const r = await api.pushSaveConfig({
        enabled,
        project_id: projectId.trim(),
        kinds,
        ...(serviceAccount.trim() ? { service_account: serviceAccount.trim() } : {}),
      });
      if (!r.ok) throw new Error(r.error || "не сохранилось");
      setServiceAccount("");
      await mutate();
      setResult("Сохранено. Сервисный ключ зашифрован в KumaFlow Brain.");
    } catch (e) {
      setResult(`Ошибка: ${String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function test() {
    setTesting(true);
    setResult(null);
    try {
      const r = await api.pushTest({});
      if (!r.ok) throw new Error(r.error || "не отправлено");
      setResult(`Отправлено: ${r.sent ?? 0}, ошибок: ${r.failed ?? 0}`);
    } catch (e) {
      setResult(`Ошибка: ${String(e)}`);
    } finally {
      setTesting(false);
    }
  }

  const devices = Object.values(data?.devices ?? {}).reduce((a, b) => a + b, 0);

  return (
    <div className="space-y-4">
      <Card>
        <div className="flex flex-wrap items-center gap-2">
          <Bell className="h-5 w-5 text-accent" />
          <div className="text-base font-semibold">Push при закрытом приложении (FCM)</div>
          <Badge tone={data?.configured ? "ok" : "warn"}>
            {data?.configured ? "ключ сохранён" : "ключ не задан"}
          </Badge>
          {data?.client_email ? (
            <span className="text-xs text-muted">{data.client_email}</span>
          ) : null}
        </div>
        <p className="mt-2 text-xs text-muted">
          Firebase Console → Project settings → Service accounts → Generate new private key.
          Вставь JSON целиком: он будет зашифрован тем же Fernet-ключом, что и taste vault.
          В вебе и API сам ключ больше не показывается.
        </p>
        <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-[1fr_180px]">
          <label className="block">
            <div className="mb-1 text-xs text-muted">Service account JSON</div>
            <textarea
              className="kuma-input min-h-[150px] w-full font-mono text-xs"
              value={serviceAccount}
              onChange={(e) => setServiceAccount(e.target.value)}
              placeholder={data?.configured ? "Ключ уже сохранён — вставь новый, чтобы заменить" : '{"type":"service_account", ... }'}
            />
          </label>
          <div className="space-y-3">
            <label className="block">
              <div className="mb-1 text-xs text-muted">Project ID (если нет в JSON)</div>
              <Input value={projectId} onChange={(e) => setProjectId(e.target.value)} placeholder="my-firebase-project" />
            </label>
            <Toggle
              label="Push включён"
              hint="Главный выключатель"
              checked={enabled}
              onChange={setEnabled}
            />
            <div className="rounded-xl border border-border px-4 py-3 text-xs text-muted">
              Устройств зарегистрировано: <b className="text-text">{devices}</b>
            </div>
          </div>
        </div>
      </Card>

      <Card>
        <div className="flex items-center gap-2">
          <ShieldCheck className="h-5 w-5 text-accent" />
          <div className="text-base font-semibold">Что присылать</div>
        </div>
        <div className="mt-3 grid grid-cols-1 gap-2 md:grid-cols-2">
          {KIND_ORDER.map((key) => (
            <Toggle
              key={key}
              label={data?.kind_labels?.[key] ?? key}
              hint={
                key === "year"
                  ? "Открывает нативные «Итоги года»"
                  : key === "playlists"
                    ? "Готовые плейлисты KumaFlow Brain"
                    : key === "system"
                      ? "Сканы, ошибки, обновления"
                      : undefined
              }
              checked={Boolean(kinds[key])}
              onChange={(v) => setKinds((prev) => ({ ...prev, [key]: v }))}
            />
          ))}
        </div>
      </Card>

      <div className="flex flex-wrap items-center gap-2">
        <Button onClick={save} disabled={busy}>
          <KeyRound className="mr-2 h-4 w-4" />
          {busy ? "Сохраняем…" : "Сохранить"}
        </Button>
        <Button variant="ghost" onClick={test} disabled={testing || !data?.configured}>
          <Send className="mr-2 h-4 w-4" />
          {testing ? "Отправляем…" : "Отправить тест на все устройства"}
        </Button>
        {data?.secret_error ? (
          <span className="text-xs text-red-400">Ключ не расшифровывается: {data.secret_error}</span>
        ) : null}
      </div>

      {result ? <div className="text-sm text-muted">{result}</div> : null}
    </div>
  );
}
