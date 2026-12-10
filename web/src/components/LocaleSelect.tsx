"use client";

import { Languages } from "lucide-react";
import { useI18n, useT } from "@/lib/i18n";

/** Персональный язык интерфейса. Лежит в сайдбаре — не в углу возле колокольчика.
 *  Выбор сохраняется только в этом браузере; серверный дефолт правит админ
 *  на странице «Настройки → Сервер». */
export default function LocaleSelect({ compact = false }: { compact?: boolean }) {
  const { locale, available, setLocale } = useI18n();
  const t = useT();

  return (
    <label
      className={compact ? "flex items-center gap-2 text-xs text-muted px-3 py-2" : "kuma-pill cursor-pointer shrink-0"}
      title={t("Язык интерфейса")}
    >
      <Languages className="w-3.5 h-3.5 shrink-0" />
      <select
        value={locale}
        onChange={(e) => setLocale(e.target.value)}
        aria-label={t("Язык интерфейса")}
        className={compact ? "bg-transparent outline-none cursor-pointer text-xs" : "bg-transparent outline-none cursor-pointer text-xs"}
      >
        {available.map((code) => (
          <option key={code} value={code}>{code === "ru" ? t("Русский") : code === "en" ? "English" : code}</option>
        ))}
      </select>
    </label>
  );
}
