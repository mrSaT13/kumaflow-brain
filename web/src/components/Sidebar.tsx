"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import clsx from "clsx";
import useSWR from "swr";
import { useEffect, useMemo, useState } from "react";
import {
  LayoutDashboard,
  Library,
  History,
  Languages,
  ListMusic,
  Sparkles,
  Users,
  Settings as Cog,
  UserRound,
  Activity,
  Radio,
  BarChart3,
  ChevronsLeft,
  ChevronsRight,
  LogOut,
} from "lucide-react";
import { setBrowserToken } from "@/lib/api";
import { api } from "@/lib/api";
import { useT } from "@/lib/i18n";
import LocaleSelect from "@/components/LocaleSelect";

type NavItem = { href: string; label: string; icon: typeof LayoutDashboard };

const sections: { title: string; items: NavItem[] }[] = [
  { title: "Библиотека", items: [
    { href: "/", label: "Главная", icon: LayoutDashboard },
    { href: "/library", label: "Библиотека", icon: Library },
    { href: "/playlists", label: "Плейлисты", icon: ListMusic },
    { href: "/wave", label: "Моя волна", icon: Radio },
    { href: "/cold-start", label: "Холодный старт", icon: Sparkles },
  ]},
  { title: "Задачи", items: [
    { href: "/scans", label: "Задачи и логи", icon: Activity },
    { href: "/history", label: "История", icon: History },
    { href: "/resolve", label: "Умный поиск", icon: Languages },
  ]},
  { title: "Замеры", items: [
    { href: "/stats", label: "Статистика волны", icon: BarChart3 },
    { href: "/year", label: "Итоги года", icon: Sparkles },
  ]},
  { title: "Управление", items: [
    { href: "/users", label: "Пользователи", icon: Users },
    { href: "/settings", label: "Настройки", icon: Cog },
  ]},
];
const items: NavItem[] = sections.flatMap(s => s.items);

export function Sidebar({ open, onClose }: { open?: boolean; onClose?: () => void } = {}) {
  const t = useT();
  // usePathname() может вернуть null на первом клиентском рендере —
  // приводим к строке, чтобы серверный и клиентский HTML совпадали,
  // а подсветка активного пункта включается только после монтирования.
  const pathname = usePathname() ?? "";
  const [mounted, setMounted] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  // Версия — живая с backend (/api/version, без авторизации), а не хардкод:
  // иначе после bump в config.py сайдбар врёт, пока не поправят строку.
  const { data: ver } = useSWR("/api/version", () => api.version().catch(() => null), {
    refreshInterval: 60000,
    shouldRetryOnError: false,
  });
  const verLabel = `brain${ver?.version ? ` · v${ver.version}` : ""}`;
  // 0.5.16: обычный (не-админ) слушатель тоже должен попасть в свой профиль —
  // там «Мои токены» (самостоятельная выдача токена) и личные устройства.
  const { data: whoami } = useSWR("/api/settings/whoami", () => api.whoami().catch(() => null), {
    refreshInterval: 60000,
    shouldRetryOnError: false,
    revalidateOnFocus: false,
  });
  const ownerForMe = whoami && !whoami.is_admin && whoami.owner_user_id ? String(whoami.owner_user_id) : null;
  const navSections = useMemo(() => {
    if (!ownerForMe) return sections;
    const me: NavItem = { href: `/users/${ownerForMe}`, label: "Мой профиль", icon: UserRound };
    return sections.map((sec) => sec.title === "Управление"
      ? { ...sec, items: [me, ...sec.items] }
      : sec);
  }, [ownerForMe]);
  useEffect(() => {
    setMounted(true);
    try {
      setCollapsed(localStorage.getItem("sidebar-collapsed") === "1");
    } catch { /* ignore */ }
  }, []);
  function toggleCollapsed() {
    setCollapsed((v) => {
      const next = !v;
      try {
        localStorage.setItem("sidebar-collapsed", next ? "1" : "0");
      } catch { /* ignore */ }
      return next;
    });
  }
  // десктопный сайдбар + мобильный дровер
  return (
    <>
      {/* desktop */}
      <aside
        className={clsx(
          "border-r border-border bg-bg sticky top-0 h-screen hidden md:flex md:flex-col shrink-0 transition-[width] duration-200",
          collapsed ? "w-[68px]" : "w-[240px]",
        )}
      >
      <div className={clsx("py-6 flex items-center gap-2", collapsed ? "px-0 justify-center" : "px-6")}>
        <img src="/app-icon.png" alt="KumaFlow" className="w-6 h-6 rounded-full shrink-0" />
        {!collapsed && (
          <div className="min-w-0">
            <div className="font-semibold tracking-tight">KumaFlow</div>
            <div className="text-[11px] text-muted">{verLabel}</div>
          </div>
        )}
        {!collapsed && (
          <button
            onClick={toggleCollapsed}
            className="ml-auto kuma-pill !px-2 py-1"
            title={t("Свернуть сайдбар")}
            aria-label={t("Свернуть сайдбар")}
          >
            <ChevronsLeft className="w-3.5 h-3.5" />
          </button>
        )}
      </div>
      {collapsed && (
        <button
          onClick={toggleCollapsed}
          className="mx-auto mb-2 kuma-pill !px-2 py-1"
          title={t("Развернуть сайдбар")}
          aria-label={t("Развернуть сайдбар")}
        >
          <ChevronsRight className="w-3.5 h-3.5" />
        </button>
      )}
      <nav suppressHydrationWarning className={clsx("flex-1 space-y-3 overflow-y-auto overflow-x-hidden", collapsed ? "px-2" : "px-3")}>
        {navSections.map((sec) => (
          <div key={t(sec.title)}>
            {!collapsed ? (
              <div className="px-3 py-1 text-[10px] uppercase tracking-wider text-muted">{t(sec.title)}</div>
            ) : (
              <div className="mx-3 my-1 h-px bg-border" aria-hidden />
            )}
            <div className="space-y-1">
              {sec.items.map((it) => {
                const active = mounted ? pathname === it.href || (it.href !== "/" && pathname.startsWith(it.href)) : false;
                const Icon = it.icon;
                return (
                  <Link
                    key={it.href}
                    href={it.href as any}
                    title={collapsed ? t(it.label) : undefined}
                    className={clsx(
                      "flex items-center gap-3 px-3 py-2 rounded-lg text-sm transition-colors",
                      collapsed && "justify-center px-0",
                      active ? "bg-surface text-text shadow-sm ring-1 ring-border" : "text-muted hover:text-text hover:bg-surface/60",
                    )}
                  >
                    <Icon className="w-4 h-4 shrink-0" />
                    {!collapsed && <span className="truncate">{t(it.label)}</span>}
                  </Link>
                );
              })}
            </div>
          </div>
        ))}
      </nav>
      {!collapsed && <div className="px-6 py-2 text-[11px] text-muted">{t("made with ♥ для аудиофилов")}</div>}
      {!collapsed && <div className="px-4 pb-2"><LocaleSelect compact /></div>}
      <div className={clsx("pb-4", collapsed ? "px-2" : "px-3")}>
        <button
          onClick={() => { setBrowserToken(""); window.location.reload(); }}
          title={collapsed ? t("Выйти (убрать токен браузера)") : undefined}
          className={clsx(
            "flex items-center gap-3 px-3 py-2 rounded-lg text-sm transition-colors w-full",
            collapsed && "justify-center px-0",
            "text-muted hover:text-text hover:bg-surface/60",
          )}
        >
          <LogOut className="w-4 h-4 shrink-0" />
          {!collapsed && <span className="truncate">{t("Выйти")}</span>}
        </button>
      </div>
    </aside>
      {/* mobile drawer */}
      {open && (
        <div className="fixed inset-0 z-40 md:hidden">
          <div className="absolute inset-0 bg-black/40" onClick={onClose} />
          <aside className="relative w-[280px] max-w-[85vw] h-full bg-bg border-r border-border flex flex-col">
            <div className="px-6 py-6 flex items-center gap-2 border-b border-border">
              <img src="/app-icon.png" alt="KumaFlow" className="w-6 h-6 rounded-full" />
              <div>
                <div className="font-semibold tracking-tight">KumaFlow</div>
                <div className="text-[11px] text-muted">{verLabel}</div>
              </div>
              <button onClick={onClose} className="ml-auto kuma-pill text-xs">✕</button>
            </div>
            <nav className="flex-1 px-3 py-4 space-y-4 overflow-y-auto">
              {navSections.map((sec) => (
                <div key={t(sec.title)}>
                  <div className="px-3 py-1 text-[10px] uppercase tracking-wider text-muted">{t(sec.title)}</div>
                  <div className="space-y-1">
                    {sec.items.map((it) => {
                      const active = mounted ? pathname === it.href || (it.href !== "/" && pathname.startsWith(it.href)) : false;
                      const Icon = it.icon;
                      return (
                        <Link
                          key={it.href}
                          href={it.href as any}
                          onClick={onClose}
                          className={clsx(
                            "flex items-center gap-3 px-3 py-3 rounded-lg text-[15px] transition-colors",
                            active ? "bg-surface text-text" : "text-muted hover:text-text hover:bg-surface/60",
                          )}
                        >
                          <Icon className="w-5 h-5" />
                          {t(it.label)}
                        </Link>
                      );
                    })}
                  </div>
                </div>
              ))}
            </nav>
            <div className="px-3 pb-4">
              <div className="px-0 pb-2"><LocaleSelect compact /></div>
              <button
                onClick={() => { setBrowserToken(""); window.location.reload(); onClose?.(); }}
                className="flex items-center gap-3 px-3 py-3 rounded-lg text-[15px] transition-colors w-full text-muted hover:text-text hover:bg-surface/60"
              >
                <LogOut className="w-5 h-5" />
                {t("Выйти")}
              </button>
            </div>
          </aside>
        </div>
      )}
    </>
  );
}
