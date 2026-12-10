"use client";

/** Лёгкий i18n без внешних зависимостей.
 *
 * Ключ — РУССКИЙ ТЕКСТ, который уже есть в интерфейсе. Значение — перевод.
 * Если перевода нет (или язык 'ru'), t() возвращает ключ как есть:
 * текущий русский интерфейс никогда не пропадает, даже если словарь
 * недоступен или новый язык ещё не переведён.
 *
 * Источники (по приоритету):
 *   1. правки админа из БД (/api/i18n/overrides);
 *   2. встроенный словарь web/src/locales/<lang>.json;
 *   3. сам ключ (русский).
 *
 * Язык: серверный дефолт (/api/i18n/config), но пользователь может
 * переопределить его у себя в браузере (localStorage: 'kuma-locale').
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import en from "@/locales/en.json";
import ru from "@/locales/ru.json";
import { getBrowserToken } from "@/lib/api";

export type Dict = Record<string, string>;
export type Locale = string;

const BUILTIN: Record<string, Dict> = { ru, en };
const LOCALE_KEY = "kuma-locale";

type Ctx = {
  locale: Locale;
  available: string[];
  serverLocale: string;
  ready: boolean;
  t: (key: string, params?: Record<string, string | number>) => string;
  setLocale: (locale: Locale) => void;
  setServerLocale: (locale: Locale) => Promise<void>;
  saveOverride: (locale: Locale, key: string, value: string) => Promise<void>;
  refresh: () => Promise<void>;
};

const I18nContext = createContext<Ctx | null>(null);

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const token = getBrowserToken();
  const res = await fetch(path, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      "Accept-Language": typeof navigator === "undefined" ? "ru" : navigator.language,
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(init?.headers || {}),
    },
  });
  if (!res.ok) throw new Error(`${res.status}: ${(await res.text()).slice(0, 200)}`);
  return res.json() as Promise<T>;
}

export function I18nProvider({ children }: { children: React.ReactNode }) {
  // SSR и первый клиентский рендер — русский. После монтирования подтягиваем
  // язык сервера/браузера: никакого гидратационного расхождения и потери RU.
  const [locale, setLocaleState] = useState<Locale>("ru");
  const [serverLocale, setServerLocaleState] = useState<Locale>("ru");
  const [available, setAvailable] = useState<string[]>(["ru", "en"]);
  const [overrides, setOverrides] = useState<Record<string, Dict>>({});
  const [ready, setReady] = useState(false);

  const refresh = useCallback(async () => {
    try {
      const [cfg, ov] = await Promise.all([
        apiFetch<{ locale: string; available: string[] }>("/api/i18n/config"),
        apiFetch<{ overrides: Record<string, Dict> }>("/api/i18n/overrides"),
      ]);
      const server = cfg.locale || "ru";
      setServerLocaleState(server);
      setAvailable(cfg.available?.length ? cfg.available : ["ru", "en"]);
      setOverrides(ov.overrides || {});
      let saved: string | null = null;
      try { saved = localStorage.getItem(LOCALE_KEY); } catch { /* ignore */ }
      const next = saved && (cfg.available?.includes(saved) || saved === "ru")
        ? saved : server;
      setLocaleState(next);
      document.documentElement.lang = next;
    } catch {
      // Сервер недоступен — остаёмся на русском, словари встроены в бандл.
    } finally {
      setReady(true);
    }
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  const setLocale = useCallback((next: Locale) => {
    setLocaleState(next);
    try { localStorage.setItem(LOCALE_KEY, next); } catch { /* ignore */ }
    document.documentElement.lang = next;
  }, []);

  const setServerLocale = useCallback(async (next: Locale) => {
    await apiFetch("/api/i18n/config", { method: "PUT", body: JSON.stringify({ locale: next }) });
    setServerLocaleState(next);
    setAvailable((prev) => prev.includes(next) ? prev : [...prev, next]);
  }, []);

  const saveOverride = useCallback(async (lang: Locale, key: string, value: string) => {
    await apiFetch("/api/i18n/overrides", {
      method: "PUT",
      body: JSON.stringify({ locale: lang, strings: { [key]: value } }),
    });
    setOverrides((prev) => ({ ...prev, [lang]: { ...(prev[lang] || {}), [key]: value } }));
  }, []);

  const t = useCallback((key: string, params?: Record<string, string | number>): string => {
    let out = key;
    if (locale !== "ru") {
      out = overrides[locale]?.[key] ?? BUILTIN[locale]?.[key] ?? key;
    }
    if (params) {
      for (const [name, val] of Object.entries(params)) {
        out = out.replaceAll(`{${name}}`, String(val));
      }
    }
    return out;
  }, [locale, overrides]);

  const value = useMemo<Ctx>(() => ({
    locale, available, serverLocale, ready, t,
    setLocale, setServerLocale, saveOverride, refresh,
  }), [locale, available, serverLocale, ready, t, setLocale, setServerLocale, saveOverride, refresh]);

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

/** Функция перевода. Возвращает ключ (русский), если перевода нет.*/
export function useT(): (key: string, params?: Record<string, string | number>) => string {
  const ctx = useContext(I18nContext);
  return ctx?.t ?? ((key: string) => key);
}

export function useI18n(): Ctx {
  const ctx = useContext(I18nContext);
  if (!ctx) throw new Error("useI18n must be used inside I18nProvider");
  return ctx;
}
