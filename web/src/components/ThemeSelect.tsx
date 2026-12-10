"use client";

import { Palette } from "lucide-react";
import { useEffect, useState } from "react";
import { applyTheme, readTheme, type ThemeId } from "@/lib/theme";
import { useT } from "@/lib/i18n";

const THEME_LABEL: Record<ThemeId, string> = {
  "polar-dark": "Полар тёмная",
  "polar-light": "Полар светлая",
  dark: "Тёмная",
  light: "Светлая",
};

/** Переключатель темы. Раньше висел в шапке рядом с колокольчиком —
 *  теперь живёт на странице «Настройки → Сервер». */
export default function ThemeSelect() {
  const t = useT();
  const [theme, setTheme] = useState<ThemeId>("polar-dark");
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
    setTheme(readTheme());
  }, []);

  function change(next: ThemeId) {
    setTheme(next);
    applyTheme(next);
  }

  return (
    <label className="kuma-pill shrink-0 cursor-pointer" aria-label={t("Тема оформления")} suppressHydrationWarning>
      <Palette className="w-3 h-3" />
      <select
        value={mounted ? theme : "polar-dark"}
        onChange={(e) => change(e.target.value as ThemeId)}
        className="bg-transparent outline-none cursor-pointer text-xs max-w-32"
        aria-label={t("Тема оформления")}
      >
        {(Object.keys(THEME_LABEL) as ThemeId[]).map((id) => (
          <option key={id} value={id}>{t(THEME_LABEL[id])}</option>
        ))}
      </select>
    </label>
  );
}
