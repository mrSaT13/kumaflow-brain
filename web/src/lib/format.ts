import { serverInstant } from "@/lib/serverTime";

export function fmtDuration(s?: number) {
  if (!s || s < 0) return "—";
  const m = Math.floor(s / 60);
  const sec = s % 60;
  return `${m}:${sec.toString().padStart(2, "0")}`;
}

export function fmtDate(iso?: string | null) {
  if (!iso) return "—";
  try {
    return new Date(serverInstant(iso)).toLocaleString("ru-RU", {
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

export function fmtTime(iso?: string | null) {
  if (!iso) return "—";
  try {
    return new Date(serverInstant(iso)).toLocaleTimeString("ru-RU", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return iso;
  }
}

export function fmtNumber(n?: number | null) {
  if (n === undefined || n === null) return "—";
  return new Intl.NumberFormat("ru-RU").format(n);
}

/** «Готово / всего». Если total ещё неизвестен — только «готово». */
export function fmtProgress(value?: number | null, total?: number | null) {
  const done = value ?? 0;
  const all = total ?? 0;
  if (all > 0) return `${fmtNumber(done)} / ${fmtNumber(all)}`;
  return done > 0 ? fmtNumber(done) : "—";
}

export const PHASE_LABELS: Record<string, string> = {
  library: "Сканирование библиотеки",
  navidrome_reconcile: "Сверка ID Navidrome",
  recanonicalize: "Перелив дублей в Navidrome",
  recanonicalize_plan: "План перелива (только чтение)",
  analysis: "Sonic-анализ",
  lyrics: "Тексты и AI-настроение",
  clusters: "Кластеризация",
  collab: "Коллаборативная фильтрация",
  smart: "Умные плейлисты",
  taste_refresh: "Обновление вкусов",
  sonar: "Сонар-отпечатки",
  clap: "CLAP текст (эмбеддинги)",
  clap_audio: "CLAP аудио (эмбеддинги)",
};

export const STATUS_LABELS: Record<string, string> = {
  queued: "в очереди",
  running: "выполняется",
  success: "успех",
  failure: "ошибка",
  partial: "частично",
};

export const STATUS_TONE: Record<string, "ok" | "warn" | "err" | "info" | "default"> = {
  queued: "info",
  running: "warn",
  success: "ok",
  failure: "err",
  partial: "warn",
};
