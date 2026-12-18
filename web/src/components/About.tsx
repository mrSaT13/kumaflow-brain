"use client";

import useSWR from "swr";
import { useState } from "react";
import { RefreshCw } from "lucide-react";
import { Badge, Button, Card } from "@/components/ui";
import { useToast, fmtErr } from "@/components/toasts";
import { api } from "@/lib/api";
import { useI18n, useT } from "@/lib/i18n";
import { useIsAdmin } from "@/lib/useIsAdmin";
import LocaleSelect from "@/components/LocaleSelect";
import ThemeSelect from "@/components/ThemeSelect";

/** Вкладка «Сервер» (раньше «О программе»): версия KumaFlow Brain, что нового,
 *  проверка обновлений, язык сервера и тема оформления.
 *  Проверка — POST /api/updates/check (KumaFlow Brain сверяется с GitHub сам,
 *  о новой версии пишет в колокольчик; повторных спам-уведомлений нет).
 *  Чейнджлог берётся с GitHub raw (как и версия), локальный файл — фолбек. */
export default function About() {
  const t = useT();
  const { locale, available, serverLocale, setServerLocale } = useI18n();
  const { isAdmin } = useIsAdmin();
  const { data, mutate } = useSWR("/api/updates", () => api.updates());
  const [busy, setBusy] = useState(false);
  const [check, setCheck] = useState<{ latest: string | null; update_available: boolean; note?: string } | null>(null);
  const toast = useToast();

  async function onCheck() {
    setBusy(true);
    try {
      const r = await api.checkUpdates();
      setCheck(r);
      mutate();
      if (r.latest === null) {
        toast(r.note ?? t("GitHub недоступен — попробуй позже"), "info");
      } else if (r.update_available) {
        toast(t("Доступна версия {latest} (стоит {current}) — детали в колокольчике",
          { latest: r.latest ?? "—", current: r.current ?? "—" }), "ok");
      } else {
        toast(t("У тебя последняя версия ({current}) ✓", { current: r.current ?? "—" }), "ok");
      }
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function onChangeServerLocale(next: string) {
    try {
      await setServerLocale(next);
      toast(t("Язык сервера") + ": " + next, "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    }
  }

  const current = data?.current ?? "—";
  const latest = check?.latest;
  const availableUpdate = check?.update_available ?? false;

  return (
    <>
      <Card>
        <div className="flex items-center gap-2 flex-wrap mb-2">
          <span className="font-medium text-sm">KumaFlow Brain</span>
          <Badge tone="default">{current}</Badge>
          {latest != null && (
            availableUpdate
              ? <Badge tone="ok">{t("доступна {latest}", { latest })}</Badge>
              : <Badge tone="default">{t("последняя ✓")}</Badge>
          )}
        </div>
        <div className="text-xs text-muted mb-3">
          {t("KumaFlow Brain проверяет обновления сам раз в день (крон check_updates) и пишет в колокольчик. Кнопка — та же проверка, но сразу.")}
        </div>
        <Button onClick={onCheck} disabled={busy}>
          <RefreshCw className="w-4 h-4" /> {busy ? t("Проверяю…") : t("Проверить обновления")}
        </Button>
      </Card>

      <Card>
        <div className="font-medium text-sm mb-2">{t("Что нового")}</div>
        {!data ? (
          <div className="text-xs text-muted">{t("Загрузка…")}</div>
        ) : data.changelog ? (
          <>
            <div className="text-[11px] text-muted mb-2">
              {data.changelog_source === "github"
                ? t("Источник: GitHub")
                : t("Источник: локальный CHANGELOG.md")}
            </div>
            <pre className="text-xs text-muted whitespace-pre-wrap max-h-96 overflow-auto">{data.changelog}</pre>
          </>
        ) : (
          <div className="text-xs text-muted">{t("Чейнджлог недоступен (нет CHANGELOG.md на сервере).")}</div>
        )}
      </Card>

      <Card>
        <div className="font-medium text-sm mb-2">{t("Язык интерфейса")}</div>
        <div className="flex items-center gap-4 flex-wrap text-xs text-muted">
          <div className="flex items-center gap-2">
            <span>{t("Мой язык")}:</span>
            <LocaleSelect compact />
          </div>
          {isAdmin && (
            <div className="flex items-center gap-2">
              <span>{t("Язык сервера")}:</span>
              <select
                className="kuma-input !w-auto !py-1 text-xs"
                value={serverLocale}
                onChange={(e) => void onChangeServerLocale(e.target.value)}
                aria-label={t("Язык сервера")}
              >
                {available.map((code) => (
                  <option key={code} value={code}>
                    {code === "ru" ? t("Русский") : code === "en" ? "English" : code}
                  </option>
                ))}
              </select>
              <span className="text-[11px]">— {t("По умолчанию для всех пользователей")}</span>
            </div>
          )}
          <div className="text-[11px] w-full">{t("Только для этого браузера")}: {locale}.</div>
        </div>
      </Card>

      <Card>
        <div className="font-medium text-sm mb-2">{t("Тема оформления")}</div>
        <ThemeSelect />
      </Card>
    </>
  );
}
