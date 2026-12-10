"use client";

import { Bell, Menu } from "lucide-react";
import Link from "next/link";
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import useSWR from "swr";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import PwaInstall from "@/components/PwaInstall";
import { useT } from "@/lib/i18n";

const KIND_DOT: Record<string, string> = {
  success: "bg-green-500",
  warn: "bg-amber-500",
  error: "bg-red-500",
  info: "bg-sky-500",
};

function BellBox() {
  const t = useT();
  const [open, setOpen] = useState(false);
  const { data: count, mutate: mutateCount } = useSWR("/api/notifications/unread-count?all", () => api.unreadCount(true), { refreshInterval: 15000 });
  const { data: list, error: listError, isLoading: listLoading, mutate: mutateList } = useSWR(open ? "/api/notifications?all" : null, () => api.notifications(30, true));
  const unread = count?.unread ?? 0;
  const items = list?.notifications ?? [];

  async function openBox() {
    setOpen((v) => !v);
  }

  async function readAll() {
    await api.markAllNotificationsRead(true);
    mutateCount();
    mutateList();
  }

  async function readOne(id: string) {
    await api.markNotificationRead(id);
    mutateCount();
    mutateList();
  }

  // Открыли колокол — обновили счётчик (прочитанным помечаем явно по кнопке/клику)
  useEffect(() => {
    if (open) mutateCount();
  }, [open, mutateCount]);

  // Закрытие по Escape — оверлей ниже ловит клики, но клавиатуру надо отдельно.
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open ]);

  return (
    <div className="relative shrink-0">
      <button onClick={openBox} className="kuma-pill relative" aria-label={t("Уведомления")} aria-expanded={open}>
        <Bell className="w-3 h-3" />
        {unread > 0 && (
          <span className="absolute -top-1.5 -right-1.5 min-w-4 h-4 px-1 rounded-full bg-red-500 text-white text-[10px] font-bold flex items-center justify-center tabular-nums">
            {unread > 99 ? "99+" : unread}
          </span>
        )}
      </button>
      {/* Портал в body: топбар висит на backdrop-blur, который становится
          containing-block для fixed-потомков — без портала оверлей покрывал
          только полоску топбара и клик «мимо» панель не закрывал. */}
      {open && typeof document !== "undefined" && createPortal(
        <>
          <div className="fixed inset-0 z-50" onClick={() => setOpen(false)} />
          <div className="fixed top-[60px] right-2 sm:right-4 z-50 w-80 max-w-[90vw] kuma-card p-2 max-h-96 overflow-auto shadow-xl">
            <div className="flex items-center justify-between px-2 py-1">
              <span className="text-sm font-medium">{t("Уведомления")}</span>
              <button className="kuma-pill text-xs" onClick={readAll}>{t("Прочитать все")}</button>
            </div>
            {(listLoading || (!list && !listError)) && (
              <div className="text-xs text-muted px-2 py-4 text-center">{t("Загрузка…")}</div>
            )}
            {!listLoading && listError && (
              <div className="text-xs text-red-500 px-2 py-4 text-center">
                {t("Не смог загрузить:")} {String(listError instanceof Error ? listError.message : listError)}
                <div className="mt-2">
                  <button className="kuma-pill" onClick={() => mutateList()}>{t("Повторить")}</button>
                </div>
              </div>
            )}
            {!listLoading && !listError && items.length === 0 && (
              <div className="text-xs text-muted px-2 py-4 text-center">{t("Пока тихо — итоги ночных задач появятся здесь.")}</div>
            )}
            {items.map((n) => (
              <div
                key={n.id}
                onClick={() => { if (!n.read_at) readOne(n.id); }}
                className={`px-2 py-2 rounded-lg text-sm flex gap-2 items-start ${n.read_at ? "opacity-60" : "cursor-pointer hover:bg-surface"}`}
              >
                <span className={`mt-1.5 w-2 h-2 rounded-full shrink-0 ${KIND_DOT[n.kind] ?? KIND_DOT.info}`} />
                <div className="min-w-0">
                  <div className="font-medium leading-tight">{n.title}</div>
                  {n.body && <div className="text-xs text-muted leading-snug mt-0.5">{n.body}</div>}
                  <div className="flex items-center gap-2 mt-1">
                    {n.created_at && <span className="text-[10px] text-muted">{fmtDate(n.created_at)}</span>}
                    {n.link && (
                      <Link href={n.link as never} className="kuma-link text-[11px]" onClick={() => setOpen(false)}>
                        {t("Открыть →")}
                      </Link>
                    )}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </>,
        document.body,
      )}
    </div>
  );
}

export function Topbar({ onMenu }: { onMenu?: () => void } = {}) {
  const t = useT();
  return (
    <div className="h-14 border-b border-border kuma-glass sticky top-0 z-10 flex items-center justify-between px-4 md:px-8 gap-2">
      <div className="flex items-center gap-2 min-w-0">
        <button onClick={onMenu} className="md:hidden kuma-pill p-2 shrink-0" aria-label={t("Меню")}>
          <Menu className="w-4 h-4" />
        </button>
        <div className="text-sm text-muted truncate hidden sm:block">{t("Музыкальная аналитика и рекомендации для вашей библиотеки")}</div>
        <div className="text-sm text-muted truncate sm:hidden">{t("Музыкальная аналитика")}</div>
      </div>
      {/* Тема и язык перенесены в Настройки → Сервер, чтобы не загромождать угол рядом с колокольчиком. */}
      <div className="flex items-center gap-2 shrink-0">
        <BellBox />
        <PwaInstall />
      </div>
    </div>
  );
}