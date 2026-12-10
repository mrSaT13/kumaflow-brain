"use client";

import { useEffect, useState } from "react";
import useSWR from "swr";
import { KeyRound, LogIn, UserRound } from "lucide-react";
import { Button, Card, Input } from "@/components/ui";
import { useToast, fmtErr } from "@/components/toasts";
import { api, setBrowserToken } from "@/lib/api";
import KumaSplash from "@/components/KumaSplash";
import { useT } from "@/lib/i18n";

/** Gate: если API закрыт токенами, а у браузера токена нет — окно логина. */
export default function LoginGate({ children }: { children: React.ReactNode }) {
  const t = useT();
  // shouldRetryOnError: false — критично. Без него SWR на любой ошибке
  // (включая 403) повторяет запрос по экспоненциальной задержке, и при
  // закрытом API страница выглядит «постоянно перезагружающейся».
  const { data, error, isLoading, mutate } = useSWR("/api/settings/whoami", () => api.whoami(), {
    refreshInterval: 60000,
    shouldRetryOnError: false,
    revalidateOnFocus: false,
  });
  const [mode, setMode] = useState<"navidrome" | "token">("navidrome");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [remember, setRemember] = useState(true);
  const [token, setToken] = useState("");
  const [bootstrapCode, setBootstrapCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const toast = useToast();

  // Любой API-запрос получил 401 (токен умер уже после входа: удалён,
  // выключен, база пересоздана) — whoami мог остаться закэшированным
  // «logged_in», и юзер сидит на битой странице с вечными 401 вместо входа.
  // Перепроверяем whoami сразу, без ожидания 60-секундного интервала.
  useEffect(() => {
    const onUnauthorized = () => {
      try {
        void mutate();
      } catch { /* ignore */ }
    };
    window.addEventListener("kumaflow:unauthorized", onUnauthorized);
    return () => window.removeEventListener("kumaflow:unauthorized", onUnauthorized);
  }, [mutate]);

  async function doLogin() {
    setBusy(true);
    setErr(null);
    try {
      const r = await api.login({ username: username.trim(), password, device: "web", remember });
      if (!r.ok || !r.token) {
        setErr(r.error ?? t("Не получилось войти"));
        return;
      }
      setBrowserToken(r.token);
      if (remember && r.vault_stored !== true) {
        toast(`${t("Привет")}, ${r.user?.username ?? username}! ${t("Токен сохранён в этот браузер. Вкусы ночью сами не обновятся:")} ${typeof r.vault_stored === "string" ? r.vault_stored : t("сейф недоступен")}`, "info");
      } else {
        toast(`${t("Привет")}, ${r.user?.username ?? username}! ${t("Токен сохранён в этот браузер")}${remember ? ` + ${t("вкусы будут обновляться ночью сами")}` : ""}.`, "ok");
      }
      mutate();
    } catch (e: unknown) {
      setErr(fmtErr(e));
    } finally {
      setBusy(false);
    }
  }

  async function applyToken() {
    if (!token.trim()) {
      setErr(t("Вставьте токен"));
      return;
    }
    setBrowserToken(token.trim());
    setToken("");
    setErr(null);
    toast(t("Токен сохранён, проверяю…"), "info");
    mutate();
  }

  async function doBootstrap() {
    const code = bootstrapCode.trim();
    if (!code) {
      setErr(t("Введите код из лога backend"));
      return;
    }
    setBusy(true);
    setErr(null);
    try {
      const r = await api.bootstrap(code);
      if (!r.ok || !r.token) {
        setErr(r.error ?? t("Неверный или просроченный код"));
        return;
      }
      setBrowserToken(r.token);
      setBootstrapCode("");
      toast(t("Admin-токен создан и сохранён в этот браузер"), "ok");
      mutate();
    } catch (e: unknown) {
      setErr(fmtErr(e));
    } finally {
      setBusy(false);
    }
  }

  if (isLoading) {
    return <KumaSplash status={t("Загрузка…")} />;
  }
  // бэкенд недоступен — не лочим весь UI, страницы сами покажут ошибки
  if (error || !data) return <>{children}</>;
  // Первый запуск: токенов ещё нет, но API уже не «доверенная LAN».
  // Одноразовый код печатается в лог backend при старте.
  if (data.bootstrap_required && !data.logged_in) {
    return (
      <div className="min-h-screen flex items-center justify-center p-4">
        <Card className="w-full max-w-sm">
          <div className="flex items-center gap-2 mb-1">
            <KeyRound className="w-5 h-5" />
            <span className="font-semibold text-lg">{t("Первый запуск")}</span>
          </div>
          <div className="text-xs text-muted mb-4">
            {t("Введите одноразовый код из лога backend:")}
            <code className="block mt-1 text-[10px] break-all">docker compose logs backend | grep BOOTSTRAP</code>
            {t("После этого будет создан admin-токен для этого браузера.")}
          </div>
          <label className="block mb-3">
            <div className="text-xs text-muted mb-1">{t("Одноразовый код")}</div>
            <Input
              value={bootstrapCode}
              onChange={(e) => setBootstrapCode(e.target.value)}
              placeholder="AB12-CD34"
              autoComplete="one-time-code"
              onKeyDown={(e) => { if (e.key === "Enter") void doBootstrap(); }}
            />
          </label>
          {err && <div className="text-xs text-red-500 mb-3">{err}</div>}
          <Button onClick={doBootstrap} disabled={busy || !bootstrapCode.trim()} className="w-full">
            <KeyRound className="w-4 h-4" /> {busy ? t("Проверяю…") : t("Создать admin-токен")}
          </Button>
          <div className="text-[11px] text-muted mt-2">
            {t("Код действует 30 минут. Если истёк — перезапустите backend и возьмите новый из лога.")}
          </div>
          <div className="border-t border-border mt-4 pt-3">
            <div className="text-xs text-muted mb-1">{t("Уже есть токен?")}</div>
            <div className="flex gap-2">
              <Input
                value={token}
                onChange={(e) => setToken(e.target.value)}
                placeholder={t("вставьте токен")}
                type="password"
                onKeyDown={(e) => { if (e.key === "Enter") void applyToken(); }}
              />
              <Button onClick={applyToken} disabled={!token.trim()}>{t("Войти")}</Button>
            </div>
          </div>
        </Card>
      </div>
    );
  }
  // открыто по LAN — gate не нужен
  if (!data.locked || data.logged_in) return <>{children}</>;

  return (
    <div className="min-h-screen flex items-center justify-center p-4">
      <Card className="w-full max-w-sm">
        <div className="flex items-center gap-2 mb-1">
          <KeyRound className="w-5 h-5" />
          <span className="font-semibold text-lg">KumaFlow Brain</span>
        </div>
        <div className="text-xs text-muted mb-4">
          {t("API закрыт токенами. Войдите логином Navidrome — браузер получит свой токен сам.")}
        </div>
        <div className="flex gap-1 mb-4 border-b border-border">
          {(["navidrome", "token"] as const).map((m) => (
            <button
              key={m}
              onClick={() => { setMode(m); setErr(null); }}
              className={`px-3 py-2 text-sm border-b-2 -mb-px ${mode === m ? "border-accent text-text" : "border-transparent text-muted hover:text-text"}`}
            >
              {m === "navidrome" ? t("Логин Navidrome") : t("У меня есть токен")}
            </button>
          ))}
        </div>
        {mode === "navidrome" ? (
          <div className="space-y-3">
            <label className="block">
              <div className="text-xs text-muted mb-1">{t("Логин в Navidrome")}</div>
              <Input value={username} onChange={(e) => setUsername(e.target.value)} placeholder="admin" autoComplete="username" />
            </label>
            <label className="block">
              <div className="text-xs text-muted mb-1">{t("Пароль")}</div>
              <Input
                value={password} onChange={(e) => setPassword(e.target.value)} placeholder="••••••••"
                type="password" autoComplete="current-password"
                onKeyDown={(e) => { if (e.key === "Enter") void doLogin(); }}
              />
            </label>
            {err && <div className="text-xs text-red-500">{err}</div>}
            <label className="flex items-start gap-2 text-xs cursor-pointer">
              <input
                type="checkbox"
                checked={remember}
                onChange={(e) => setRemember(e.target.checked)}
                className="w-4 h-4 accent-black dark:accent-white shrink-0 mt-0.5"
              />
              <span>
                <span className="font-medium">{t("Запомнить пароль для автовкусов")}</span>
                <span className="text-muted block">
                  {t("Ночью вкусы подтянутся сами (шифром в сейф). Без галочки пароль используется один раз и не хранится.")}
                </span>
              </span>
            </label>
            <Button onClick={doLogin} disabled={busy || !username.trim() || !password} className="w-full">
              <LogIn className="w-4 h-4" /> {busy ? t("Проверяю…") : t("Войти")}
            </Button>
            <div className="text-[11px] text-muted">
              {t("Админы Navidrome получают полный доступ, остальные — свой.")}
            </div>
          </div>
        ) : (
          <div className="space-y-3">
            <label className="block">
              <div className="text-xs text-muted mb-1">{t("API-токен")}</div>
              <Input
                value={token} onChange={(e) => setToken(e.target.value)} placeholder={t("вставьте токен")}
                type="password"
                onKeyDown={(e) => { if (e.key === "Enter") void applyToken(); }}
              />
            </label>
            {err && <div className="text-xs text-red-500">{err}</div>}
            <Button onClick={applyToken} className="w-full">
              <UserRound className="w-4 h-4" /> {t("Использовать токен")}
            </Button>
            <div className="text-[11px] text-muted">
              {t("Токен создаётся в Настройки → Токены (нужен вход админа) или в плеере после логина.")}
            </div>
          </div>
        )}
      </Card>
    </div>
  );
}
