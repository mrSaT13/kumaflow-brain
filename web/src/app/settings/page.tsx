"use client";

import useSWR from "swr";
import { useEffect, useState } from "react";
import { Check, RefreshCw, Sparkles, Trash2, Wifi } from "lucide-react";
import { Badge, Button, Card, Input, PageHeader, Section } from "@/components/ui";
import Automation from "@/components/Automation";
import About from "@/components/About";
import DatabasePoolCard from "@/components/DatabasePoolCard";
import HeavyFeaturesCard from "@/components/HeavyFeaturesCard";
import RecTuning from "@/components/RecTuning";
import ApiTokens from "@/components/ApiTokens";
import YandexImport from "@/components/YandexImport";
import PushSettings from "@/components/PushSettings";
import { useToast, fmtErr } from "@/components/toasts";
import { api } from "@/lib/api";
import { useT } from "@/lib/i18n";

// Ключи — русский текст: перевод живёт в web/src/locales, отсутствующий
// перевод означает «оставить как есть».
const TAB_LABEL: Record<string, string> = {
  connections: "Подключения", yandex: "Яндекс", ai: "AI", bridge: "Мост",
  sync: "Library Sync", tokens: "Токены", auto: "Автоматизация",
  wave: "Волна", heavy: "Эксперименты", diag: "Диагностика",
  push: "Push",
  about: "Сервер",
};

function Field({ label, value, onChange, placeholder, type = "text" }: { label: string; value: string; onChange: (v: string) => void; placeholder?: string; type?: string }) {
  return (
    <label className="block">
      <div className="text-xs text-muted mb-1">{label}</div>
      <Input type={type} value={value} placeholder={placeholder} onChange={(e) => onChange(e.target.value)} />
    </label>
  );
}

function Row({ k, v }: { k: string; v: unknown }) {
  return (
    <div className="flex items-center justify-between">
      <dt className="text-muted">{k}</dt>
      <dd>{v === undefined || v === null || v === "" ? "—" : String(v)}</dd>
    </div>
  );
}

function DiagRow({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex items-start gap-3 py-1.5 border-b border-border last:border-0">
      <span className="text-xs text-muted w-40 shrink-0">{k}</span>
      <span className="text-xs font-mono break-all">{v}</span>
    </div>
  );
}

function MetricBox({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="rounded-lg border border-border p-3">
      <div className="text-xs text-muted">{label}</div>
      <div className="text-lg font-semibold">{value}</div>
    </div>
  );
}

function TimezoneCard() {
  const { data, mutate } = useSWR("/api/settings/timezone", () => api.getTimezone());
  const [val, setVal] = useState("");
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  useEffect(() => {
    if (data?.timezone) setVal(data.timezone);
  }, [data]);
  async function save() {
    if (!val.trim()) { toast("Выберите часовой пояс", "info"); return; }
    setBusy(true);
    try {
      const r = await api.saveTimezone(val.trim());
      if (!r.ok) { toast(r.error ?? "Не сохранилось", "err"); return; }
      toast(`Часовой пояс: ${r.timezone} — применён без перезапуска`, "ok");
      mutate();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }
  const opts = data?.options?.length ? data.options : ["UTC"];
  return (
    <Section title="Время">
      <Card>
        <div className="text-sm text-muted mb-3">
          «Домашнее» время сервера: границы суток daily-плейлистов, срабатывание крона,
          контекст утро/вечер в волне и подписи времени. Сейчас:{" "}
          <span className="kuma-pill">{data ? data.timezone : "…"}</span>
          {!data?.from_db && <span className="text-xs"> (из compose, в вебе не менялся)</span>}
        </div>
        <div className="flex gap-2 flex-wrap items-end">
          <label className="block min-w-52">
            <div className="text-xs text-muted mb-1">Часовой пояс</div>
            <select className="kuma-input kuma-input-inline w-64" value={val} onChange={(e) => setVal(e.target.value)}>
              {!opts.includes(val) && val && <option value={val}>{val}</option>}
              {opts.map((o) => (
                <option key={o} value={o}>{o}</option>
              ))}
            </select>
          </label>
          <Button onClick={save} disabled={busy}>
            <Check className="w-4 h-4" /> {busy ? "Сохранение…" : "Сохранить"}
          </Button>
        </div>
        <div className="text-xs text-muted mt-2">
          Для UTC+4 подойдут <code className="kuma-pill">Europe/Samara</code> или просто <code className="kuma-pill">+4</code>.
          Применяется сразу, перезапуск контейнеров не нужен.
        </div>
      </Card>
    </Section>
  );
}

export default function SettingsPage() {
  const t = useT();
  const { data, mutate } = useSWR("/api/settings", () => api.settings());
  const { data: media, mutate: mutateMedia } = useSWR("/api/settings/media-server", () => api.getMediaServer());
  const { data: bridge, mutate: mutateBridge } = useSWR("/api/settings/bridge", () => api.getBridge());
  const { data: absCfg, mutate: mutateAbs } = useSWR("/api/settings/audiobookshelf", () => api.getAudiobookshelf());
  const { data: bridgeStats, mutate: mutateBridgeStats } = useSWR("bridge-enrich-stats", () => api.bridgeEnrichStats());
  const { data: syncCfg, mutate: mutateSync } = useSWR("/api/library-sync/config", () => api.getLibrarySync());
  // Диагностика крона: «работает ли планировщик». Раньше ответ на этот вопрос
  // приходилось искать в логах docker — здесь он сразу на странице.
  const { data: cronHealth } = useSWR("/api/cron/health", () => api.cronHealth(), {
    refreshInterval: 15000,
    shouldRetryOnError: false,
  });
  const { data: recMetrics } = useSWR("/api/rec-metrics?days=30", () => api.recMetrics(30), {
    refreshInterval: 60000,
    shouldRetryOnError: false,
  });
  // Проверка «а не открыт ли API наружу». Пока нет ни BRAIN_API_TOKEN, ни
  // токенов в БД — require_admin пропускает любого, кто дотянулся до порта 8000.
  const { data: whoami } = useSWR("/api/settings/whoami", () => api.whoami(), {
    refreshInterval: 60000,
    shouldRetryOnError: false,
  });
  const { data: security, mutate: mutateSecurity } = useSWR("/api/settings/security", () => api.getSecurity(), {
    refreshInterval: 60000,
    shouldRetryOnError: false,
  });

  const [type, setType] = useState("navidrome");
  const [url, setUrl] = useState("");
  const [user, setUser] = useState("");
  const [password, setPassword] = useState("");
  const [token, setToken] = useState("");
  const [hasPassword, setHasPassword] = useState(false);
  const [hasToken, setHasToken] = useState(false);
  const [aiProvider, setAiProvider] = useState("NONE");
  const [aiModel, setAiModel] = useState("");
  const [aiModels, setAiModels] = useState<string[]>([]);
  const [openaiKey, setOpenaiKey] = useState("");
  const [openaiUrl, setOpenaiUrl] = useState("");
  const [ollamaUrl, setOllamaUrl] = useState("");
  const [ollamaCloudKey, setOllamaCloudKey] = useState("");
  const [geminiKey, setGeminiKey] = useState("");
  const [mistralKey, setMistralKey] = useState("");
  const [opencodeUrl, setOpencodeUrl] = useState("https://opencode.ai/zen/v1");
  const [opencodeKey, setOpencodeKey] = useState("");
  const [opencodeChatUrl, setOpencodeChatUrl] = useState("https://opencode.ai/inference/openai/v1/chat/completions");
  const [lmstudioUrl, setLmstudioUrl] = useState("http://localhost:1234/v1/chat/completions");
  const [lmstudioKey, setLmstudioKey] = useState("");
  const [opencodeFree, setOpencodeFree] = useState<{ id: string; name: string; free: boolean; context?: number | null; description?: string }[]>([]);
  const [aiBusy, setAiBusy] = useState(false);
  const [modelsBusy, setModelsBusy] = useState(false);
  const [aiPrompt, setAiPrompt] = useState("Скажи ok одним словом");
  const [aiResult, setAiResult] = useState<string | null>(null);
  const { data: aiCfg, mutate: mutateAi } = useSWR("/api/settings/ai", () => api.getAi());
  const [testResult, setTestResult] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [testBusy, setTestBusy] = useState(false);
  const [bridgeUrl, setBridgeUrl] = useState("");
  const [bridgeEnabled, setBridgeEnabled] = useState(false);
  const [lastfmUser, setLastfmUser] = useState("");
  const [bridgeResult, setBridgeResult] = useState<string | null>(null);
  const [bridgeBusy, setBridgeBusy] = useState(false);
  const [absUrl, setAbsUrl] = useState("");
  const [absToken, setAbsToken] = useState("");
  const [absEnabled, setAbsEnabled] = useState(false);
  const [absResult, setAbsResult] = useState<string | null>(null);
  const [absBusy, setAbsBusy] = useState(false);
  const [enrichBusy, setEnrichBusy] = useState(false);
  const [enrichLimit, setEnrichLimit] = useState(25);
  const [enrichKind, setEnrichKind] = useState<"all" | "artist" | "track" | "album">("all");
  const [syncUrl, setSyncUrl] = useState("");
  const [syncToken, setSyncToken] = useState("");
  const [syncEnabled, setSyncEnabled] = useState(false);
  const [syncResult, setSyncResult] = useState<string | null>(null);
  const [syncBusy, setSyncBusy] = useState(false);
  const toast = useToast();

  useEffect(() => {
    if (!media) return;
    if (media.type) setType(media.type);
    if (media.url) setUrl(media.url);
    if (media.user) setUser(media.user);
    setHasPassword(Boolean(media.has_password));
    setHasToken(Boolean(media.has_token));
  }, [media]);

  useEffect(() => {
    if (!bridge) return;
    if (bridge.url) setBridgeUrl(bridge.url);
    setBridgeEnabled(Boolean(bridge.enabled));
    setLastfmUser(bridge.lastfm_user ?? "");
  }, [bridge]);

  useEffect(() => {
    if (!absCfg) return;
    setAbsUrl(absCfg.url ?? "");
    setAbsEnabled(Boolean(absCfg.enabled));
  }, [absCfg]);

  async function saveAbs() {
    setAbsBusy(true);
    setAbsResult(null);
    try {
      const r = await api.saveAudiobookshelf({
        url: absUrl.trim(),
        token: absToken.trim() || undefined,
        enabled: absEnabled,
      });
      if (r.ok) {
        setAbsToken("");
        setAbsResult("✓ Сохранено");
        await mutateAbs();
      } else {
        setAbsResult(`✗ Ошибка: ${r.error ?? "не удалось сохранить"}`);
      }
    } catch (e) {
      setAbsResult(`✗ Ошибка: ${String(e)}`);
    } finally {
      setAbsBusy(false);
    }
  }

  async function testAbs() {
    setAbsBusy(true);
    setAbsResult(null);
    try {
      const r = await api.testAudiobookshelf({
        url: absUrl.trim() || undefined,
        token: absToken.trim() || undefined,
      });
      if (r.ok) {
        const names = (r.libraries ?? []).map((l) => l.name).join(", ");
        setAbsResult(`✓ Audiobookshelf отвечает${names ? ` · ${names}` : ""}`);
      } else {
        setAbsResult(`✗ Ошибка: ${r.error ?? "не удалось подключиться"}`);
      }
    } catch (e) {
      setAbsResult(`✗ Ошибка: ${String(e)}`);
    } finally {
      setAbsBusy(false);
    }
  }

  useEffect(() => {
    if (!syncCfg) return;
    if (syncCfg.url) setSyncUrl(syncCfg.url);
    setSyncEnabled(Boolean(syncCfg.enabled));
  }, [syncCfg]);

  useEffect(() => {
    if (!aiCfg?.saved) return;
    const s = aiCfg.saved;
    if (typeof s.provider === "string" && s.provider) setAiProvider(s.provider);
    if (typeof s.model === "string" && s.model) setAiModel(s.model);
    if (typeof s.openai_api_key === "string" && s.openai_api_key) setOpenaiKey(s.openai_api_key);
    if (typeof s.openai_server_url === "string" && s.openai_server_url) setOpenaiUrl(s.openai_server_url);
    if (typeof s.ollama_server_url === "string" && s.ollama_server_url) setOllamaUrl(s.ollama_server_url);
    if (typeof s.ollama_cloud_api_key === "string" && s.ollama_cloud_api_key) setOllamaCloudKey(s.ollama_cloud_api_key);
    if (typeof s.gemini_api_key === "string" && s.gemini_api_key) setGeminiKey(s.gemini_api_key);
    if (typeof s.mistral_api_key === "string" && s.mistral_api_key) setMistralKey(s.mistral_api_key);
    if (typeof s.opencode_server_url === "string" && s.opencode_server_url) setOpencodeUrl(s.opencode_server_url);
    if (typeof s.opencode_api_key === "string" && s.opencode_api_key) setOpencodeKey(s.opencode_api_key);
    if (typeof s.opencode_chat_url === "string" && s.opencode_chat_url) setOpencodeChatUrl(s.opencode_chat_url);
    if (typeof s.lmstudio_server_url === "string" && s.lmstudio_server_url) setLmstudioUrl(s.lmstudio_server_url);
    if (typeof s.lmstudio_api_key === "string" && s.lmstudio_api_key) setLmstudioKey(s.lmstudio_api_key);
  }, [aiCfg]);

  async function saveMedia() {
    if (!url.trim()) { toast("Укажите URL сервера", "info"); return; }
    if (!user.trim()) { toast("Укажите пользователя", "info"); return; }
    setBusy(true);
    setTestResult(null);
    try {
      const r = await api.saveMediaServer({ type, url: url.trim(), user: user.trim(), password, token: token.trim() });
      if (!r.ok) { toast(r.error ?? "Ошибка сохранения", "err"); return; }
      await Promise.all([mutate(), mutateMedia()]);
      toast("Сохранено ✓", "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function clearToken() {
    if (!hasToken) { toast("Сохранённого токена нет", "info"); return; }
    setBusy(true);
    setTestResult(null);
    try {
      const r = await api.saveMediaServer({
        type,
        url: url.trim(),
        user: user.trim(),
        password,
        token: "",
        clear_token: "1",
      });
      if (!r.ok) { toast(r.error ?? "Не удалось удалить токен", "err"); return; }
      setToken("");
      setHasToken(false);
      await Promise.all([mutate(), mutateMedia()]);
      toast("Токен удалён — будет использован логин и пароль", "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBusy(false);
    }
  }

  async function testConnection() {
    setTestBusy(true);
    setTestResult(null);
    try {
      const r = await api.testMediaServer({ type, url: url.trim(), user: user.trim(), password, token: token.trim() });
      if (r.ok) setTestResult(`✓ Подключение успешно${r.status ? ` (HTTP ${r.status})` : ""}`);
      else setTestResult(`✗ Ошибка: ${r.error ?? "неизвестная ошибка"}${r.status ? ` (HTTP ${r.status})` : ""}`);
    } catch (e: unknown) {
      setTestResult(`✗ Ошибка: ${String(e)}`);
    } finally {
      setTestBusy(false);
    }
  }

  async function saveAi() {
    setAiBusy(true);
    try {
      const r = await api.saveAi({
        provider: aiProvider,
        model: aiModel.trim(),
        openai_api_key: openaiKey.trim(),
        openai_server_url: openaiUrl.trim(),
        ollama_server_url: ollamaUrl.trim(),
        ollama_cloud_api_key: ollamaCloudKey.trim(),
        gemini_api_key: geminiKey.trim(),
        mistral_api_key: mistralKey.trim(),
        opencode_server_url: opencodeUrl.trim() || "https://opencode.ai/zen/v1",
        opencode_chat_url: opencodeChatUrl.trim() || "https://opencode.ai/inference/openai/v1/chat/completions",
        opencode_api_key: opencodeKey.trim(),
        lmstudio_server_url: lmstudioUrl.trim() || "http://localhost:1234/v1/chat/completions",
        lmstudio_api_key: lmstudioKey.trim(),
      });
      if (!r.ok) { toast(r.error ?? "Ошибка сохранения", "err"); return; }
      await Promise.all([mutate(), mutateAi()]);
      toast("Сохранено ✓", "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setAiBusy(false);
    }
  }

  async function loadModels() {
    setModelsBusy(true);
    try {
      if (aiProvider === "OPENCODE") {
        const r = await api.aiOpenCodeModels(true, false);
        setOpencodeFree(r.models ?? []);
        setAiModels((r.models ?? []).map((m) => m.id));
        if (!r.models?.length) toast("Free-модели не найдены — проверьте URL каталога OpenCode Zen", "info");
      } else {
        const r = await api.aiModels();
        setAiModels(r.available ?? []);
        if (!r.available?.length) toast("Список моделей пуст — проверьте ключ/URL и сохраните настройки (для OLLAMA_CLOUD нужен токен с ollama.com/settings)", "info");
      }
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setModelsBusy(false);
    }
  }

  useEffect(() => {
    if (aiProvider === "LMSTUDIO" && aiCfg?.effective?.provider === "LMSTUDIO") {
      void loadModels();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [aiProvider, aiCfg?.effective?.provider]);

  async function pullModel() {
    setModelsBusy(true);
    try {
      const r = await api.aiPull({ model: aiModel.trim() || undefined });
      if (r.ok) toast(`Модель ${r.model ?? aiModel} скачана ✓ — теперь проверьте AI`, "ok");
      else toast(`Ошибка скачки: ${r.error}`, "err");
      await loadModels();
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setModelsBusy(false);
    }
  }

  async function testAi() {
    setBusy(true);
    setAiResult(null);
    try {
      const r = await api.aiTest(aiPrompt);
      setAiResult(r.ok ? (r.response ?? "ok") : `Ошибка: ${r.error}`);
    } catch (e: unknown) {
      setAiResult(`Ошибка: ${String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function saveBridge() {
    if (bridgeEnabled && !bridgeUrl.trim()) { toast("Укажите URL моста или выключите его", "info"); return; }
    setBridgeBusy(true);
    setBridgeResult(null);
    try {
      const r = await api.saveBridge({ url: bridgeUrl.trim(), enabled: bridgeEnabled, lastfm_user: lastfmUser.trim() });
      if (!r.ok) { toast(r.error ?? "Ошибка сохранения", "err"); return; }
      await Promise.all([mutate(), mutateBridge()]);
      toast("Сохранено ✓", "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setBridgeBusy(false);
    }
  }

  async function testBridge() {
    setBridgeBusy(true);
    setBridgeResult(null);
    try {
      const r = await api.testBridge(bridgeUrl.trim() ? { url: bridgeUrl.trim() } : undefined);
      if (r.ok) {
        const b = r.body as { version?: string; providers?: Record<string, boolean> } | undefined;
        const provs = b?.providers ? Object.entries(b.providers).map(([k, v]) => `${k}: ${v ? "✓" : "—"}`).join(", ") : "";
        setBridgeResult(`✓ Мост отвечает${b?.version ? ` (v${b.version})` : ""}${provs ? ` · ${provs}` : ""}`);
      } else {
        setBridgeResult(`✗ Ошибка: ${r.error ?? "неизвестная ошибка"}`);
      }
    } catch (e: unknown) {
      setBridgeResult(`✗ Ошибка: ${String(e)}`);
    } finally {
      setBridgeBusy(false);
    }
  }

  async function runEnrich() {
    setEnrichBusy(true);
    setBridgeResult(null);
    try {
      const r = await api.bridgeEnrich({ limit: enrichLimit, kind: enrichKind });
      if (r.ok) {
        const parts = [
          `артисты: +${r.fetched ?? 0} / кэш ${r.cached ?? 0} / ошибки ${r.failed ?? 0}`,
          `треки: +${r.tracks?.fetched ?? 0} / кэш ${r.tracks?.cached ?? 0}`,
          `альбомы: +${r.albums?.fetched ?? 0} / кэш ${r.albums?.cached ?? 0}`,
        ];
        setBridgeResult(`✓ ${parts.join(" · ")}`);
        void mutateBridgeStats();
      } else {
        setBridgeResult(`✗ Синхронизация: ${r.error ?? "неизвестная ошибка"}`);
      }
    } catch (e: unknown) {
      setBridgeResult(`✗ Ошибка: ${String(e)}`);
    } finally {
      setEnrichBusy(false);
    }
  }

  async function saveSync() {
    if (syncEnabled && !syncUrl.trim()) { toast("Укажите адрес сервиса или выключите его", "info"); return; }
    setSyncBusy(true);
    setSyncResult(null);
    try {
      const body: { url: string; enabled: boolean; token?: string } =
        { url: syncUrl.trim(), enabled: syncEnabled };
      if (syncToken.trim()) body.token = syncToken.trim();
      const r = await api.saveLibrarySync(body);
      if (!r.ok) { toast(r.error ?? "Ошибка сохранения", "err"); return; }
      setSyncToken("");
      await mutateSync();
      toast("Сохранено ✓", "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setSyncBusy(false);
    }
  }

  async function testSync() {
    setSyncBusy(true);
    setSyncResult(null);
    try {
      const body: { url: string; token?: string } | undefined =
        syncUrl.trim() ? { url: syncUrl.trim(), ...(syncToken.trim() ? { token: syncToken.trim() } : {}) } : undefined;
      const r = await api.testLibrarySync(body);
      if (r.ok) {
        setSyncResult(`✓ Сервис отвечает${r.version ? ` (v${r.version})` : ""}`);
      } else {
        setSyncResult(`✗ Ошибка: ${r.error ?? "неизвестная ошибка"}`);
      }
    } catch (e: unknown) {
      setSyncResult(`✗ Ошибка: ${String(e)}`);
    } finally {
      setSyncBusy(false);
    }
  }

  const [tab, setTab] = useState<"connections" | "ai" | "bridge" | "sync" | "tokens" | "auto" | "wave" | "heavy" | "diag" | "yandex" | "push" | "about">("connections");
  const rt = (data?.runtime ?? {}) as Record<string, unknown>;

  return (
    <>
      <PageHeader title={t("Настройки")} subtitle={t("Подключения, токены и провайдеры")} />
      {whoami && !whoami.is_admin && (
        <Card>
          <div className="text-sm text-muted">{t("Настройки доступны только админу. Твои персональные штуки — в своём профиле: устройства, токены, вкусы.")}</div>
        </Card>
      )}
      {(!whoami || whoami.is_admin) && (
      <>
      <div className="flex gap-1 mb-4 border-b border-border overflow-x-auto">
        {(["connections", "yandex", "ai", "bridge", "sync", "tokens", "auto", "wave", "heavy", "diag", "push", "about"] as const).map((tabId) => (
          <button key={tabId} onClick={() => setTab(tabId)} className={`px-4 py-2 text-sm border-b-2 -mb-px whitespace-nowrap ${tab === tabId ? "border-accent text-text" : "border-transparent text-muted hover:text-text"}`}>
            {t(TAB_LABEL[tabId] ?? "Диагностика")}
          </button>
        ))}
      </div>

      {tab === "connections" && <Section title="Медиа-сервер">
        <Card>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <label className="block">
              <div className="text-xs text-muted mb-1">Тип сервера</div>
              <select className="kuma-input" value={type} onChange={(e) => setType(e.target.value)}>
                <option value="navidrome">Navidrome</option>
                <option value="jellyfin">Jellyfin</option>
                <option value="emby">Emby</option>
                <option value="lyrion">Lyrion</option>
                <option value="none">Нет</option>
              </select>
            </label>
            <Field label="URL сервера *" value={url} onChange={setUrl} placeholder="https://navidrome.example.com" />
            <Field label="Пользователь *" value={user} onChange={setUser} placeholder="admin" />
            <Field label="Пароль" value={password} onChange={setPassword} type="password" placeholder={hasPassword ? "Сохранён — введите новый, чтобы заменить" : "••••••••"} />
            <Field label="Subsonic токен (опционально)" value={token} onChange={setToken} placeholder={hasToken ? "Сохранён — введите новый, чтобы заменить" : "если используете token вместо пароля"} />
          </div>
          <div className="mt-4 flex gap-2 flex-wrap">
            <Button onClick={saveMedia} disabled={busy}>
              <Check className="w-4 h-4" /> {busy ? "Сохранение…" : "Сохранить"}
            </Button>
            <Button variant="ghost" onClick={testConnection} disabled={testBusy || !url || !user}>
              <Wifi className="w-4 h-4" /> {testBusy ? "Проверяю…" : "Проверить подключение"}
            </Button>
            {hasToken && (
              <Button variant="ghost" onClick={clearToken} disabled={busy}>
                <Trash2 className="w-4 h-4" /> {busy ? "Удаляю…" : "Удалить токен"}
              </Button>
            )}
            <span className="text-xs text-muted self-center">
              ENV: {(rt["media_server_type"] as string) ?? "—"} · {(rt["navidrome_url"] as string) ?? "—"}
            </span>
          </div>
          {testResult && (
            <div className={`mt-3 text-sm p-3 rounded-lg border ${testResult.startsWith("✓") ? "border-emerald-300 text-emerald-700 bg-emerald-50 dark:bg-emerald-950" : "border-rose-300 text-rose-700 bg-rose-50 dark:bg-rose-950"}`}>
              {testResult}
            </div>
          )}
          <div className="text-xs text-muted mt-3">
            URL можно указывать как <code className="kuma-pill">https://navidrome.example.com</code>, <code className="kuma-pill">navidrome.example.com</code> или LAN-адрес <code className="kuma-pill">http://192.168.1.10:4533</code> — префикс добавится автоматически. Для Navidrome достаточно логина и пароля; поле «токен» нужно только если вы используете готовый Subsonic-t. Чтобы вернуться к логину и паролю, нажмите «Удалить токен»: пустое поле само по себе сохранённый токен не очищает.
            <br />
            Важно: проверка и сканирование выполняются из backend-контейнера в Docker, где <code className="kuma-pill">localhost</code> — это сам контейнер. Если Navidrome стоит на том же хосте, укажите LAN-IP машины (например <code className="kuma-pill">http://192.168.1.10:4533</code>), а не <code className="kuma-pill">localhost:4533</code>. Сохранение — только здесь, в веб-интерфейсе; править compose-файл не нужно.
          </div>
        </Card>
      </Section>
      }

      {tab === "connections" && <Section title="Аудиокниги (Audiobookshelf)">
        <Card>
          <div className="text-sm text-muted mb-3">
            Статус:{" "}
            <Badge tone={absCfg?.configured && absCfg?.enabled ? "ok" : "warn"}>
              {absCfg?.configured ? (absCfg.enabled ? "включено" : "выключено") : "не настроено"}
            </Badge>{" "}
            {absCfg?.url && <span className="text-xs">· {absCfg.url}</span>}
            {absCfg?.source === "env" && <span className="text-xs"> · из env</span>}
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Field label="URL Audiobookshelf *" value={absUrl} onChange={setAbsUrl} placeholder="http://192.168.1.10:13378" />
            <Field
              label="API-токен"
              value={absToken}
              onChange={setAbsToken}
              type="password"
              placeholder={absCfg?.has_token ? "Сохранён — введите новый, чтобы заменить" : "токен из настроек Audiobookshelf"}
            />
            <label className="block">
              <div className="text-xs text-muted mb-1">Состояние</div>
              <select className="kuma-input" value={absEnabled ? "on" : "off"} onChange={(e) => setAbsEnabled(e.target.value === "on")}>
                <option value="on">Включено</option>
                <option value="off">Выключено</option>
              </select>
            </label>
          </div>
          <div className="mt-4 flex gap-2 flex-wrap">
            <Button onClick={saveAbs} disabled={absBusy || !absUrl.trim()}>
              <Check className="w-4 h-4" /> {absBusy ? "Сохранение…" : "Сохранить"}
            </Button>
            <Button variant="ghost" onClick={testAbs} disabled={absBusy || !absUrl.trim()}>
              <Wifi className="w-4 h-4" /> {absBusy ? "Проверяю…" : "Проверить подключение"}
            </Button>
          </div>
          {absResult && (
            <div className={`mt-3 text-sm p-3 rounded-lg border ${absResult.startsWith("✓") ? "border-emerald-300 text-emerald-700 bg-emerald-50 dark:bg-emerald-950" : "border-rose-300 text-rose-700 bg-rose-50 dark:bg-rose-950"}`}>
              {absResult}
            </div>
          )}
          <div className="text-xs text-muted mt-3">
            Токен хранится на сервере (шифр Fernet) и на устройства не попадает — плееры ходят в KumaFlow Brain
            через <code className="kuma-pill">/api/audiobooks/*</code>. Книги не попадают в библиотеку
            треков, Sonic/CLAP-анализ и рекомендации. В мобильном плеере виджет «Книги» на главной
            появляется сам, когда интеграция активна. Из Docker-контейнера <code className="kuma-pill">localhost</code> —
            это сам контейнер: укажите LAN-IP машины с Audiobookshelf.
          </div>
        </Card>
      </Section>}

      {tab === "connections" && <TimezoneCard />}

      {tab === "yandex" && <Section title="Яндекс Музыка — вкус, история, чарты">
        <YandexImport />
      </Section>
      }

      {tab === "ai" && <Section title="AI — провайдер и модели">
        <Card>
          <div className="text-sm text-muted mb-3">
            Статус:{" "}
            <Badge tone={aiCfg?.configured ? "ok" : "warn"}>
              {aiCfg ? (aiCfg.configured ? "настроен" : "не настроен") : "…"}
            </Badge>{" "}
            {aiCfg?.effective?.provider && aiCfg.effective.provider !== "NONE" && (
              <span className="text-xs">
                · {aiCfg.effective.provider} · модель: {aiCfg.effective.model || "—"}
              </span>
            )}
            <span className="text-xs"> · используется для анализа настроения текстов и cold-start описаний</span>
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <label className="block">
              <div className="text-xs text-muted mb-1">Провайдер</div>
              <select className="kuma-input" value={aiProvider} onChange={(e) => setAiProvider(e.target.value)}>
                <option value="NONE">Выключен</option>
                <option value="OLLAMA">Ollama (локальная)</option>
                <option value="OLLAMA_CLOUD">Ollama Cloud</option>
                <option value="OPENAI">OpenAI-совместимый</option>
                <option value="LMSTUDIO">LM Studio (локальная)</option>
                <option value="GEMINI">Google Gemini</option>
                <option value="MISTRAL">Mistral</option>
                <option value="OPENCODE">OpenCode Zen (Free)</option>
              </select>
            </label>
            <div className="block">
              <div className="text-xs text-muted mb-1">Модель {aiModels.length > 0 && <span className="font-normal">({aiModels.length} найдено — можно выбрать или вписать вручную)</span>}</div>
              <Input
                className="flex-1"
                value={aiModel}
                onChange={(e) => setAiModel(e.target.value)}
                placeholder="llama3.1 / gpt-4o-mini / gemini-2.0-flash — впишите вручную если нет в списке"
                list="ai-models-list"
              />
              <datalist id="ai-models-list">
                {aiModels.map((m) => (
                  <option key={m} value={m} />
                ))}
              </datalist>
              <div className="flex gap-2 mt-2">
                <Button variant="ghost" onClick={loadModels} disabled={modelsBusy} className="flex-1">
                  {modelsBusy ? "Загрузка…" : `Загрузить список моделей${aiModels.length ? ` (${aiModels.length})` : ""}`}
                </Button>
                {aiProvider === "OLLAMA" && (
                  <Button variant="ghost" onClick={pullModel} disabled={modelsBusy || !aiModel.trim()}>
                    Скачать модель
                  </Button>
                )}
              </div>
              {aiModels.length > 0 && (
                <div className="mt-2">
                  <div className="text-[11px] text-muted mb-1">Быстрый выбор из списка:</div>
                  <select className="kuma-input w-full" value={aiModel} onChange={(e) => setAiModel(e.target.value)}>
                    <option value="">— выбрать из загруженных —</option>
                    {aiModels.map((m) => {
                      const free = opencodeFree.find((x) => x.id === m)?.free;
                      return <option key={m} value={m}>{free ? "FREE · " : ""}{m}</option>;
                    })}
                  </select>
                </div>
              )}
            </div>
            {(aiProvider === "OPENAI") && (
              <>
                <Field label="API-ключ" value={openaiKey} onChange={setOpenaiKey} type="password" placeholder={aiCfg?.saved?.has_openai_api_key ? "Сохранён — введите новый, чтобы заменить" : "sk-…"} />
                <Field label="Server URL (опционально)" value={openaiUrl} onChange={setOpenaiUrl} placeholder="https://api.openai.com/v1/chat/completions" />
              </>
            )}
            {aiProvider === "LMSTUDIO" && (
              <>
                <Field label="LM Studio URL" value={lmstudioUrl} onChange={setLmstudioUrl} placeholder="http://localhost:1234/v1/chat/completions" />
                <Field label="API-ключ (опционально)" value={lmstudioKey} onChange={setLmstudioKey} type="password" placeholder={aiCfg?.saved?.has_lmstudio_api_key ? "Сохранён — введите новый, чтобы заменить" : "обычно не нужен"} />
                <div className="text-xs text-muted -mt-2">
                  Запустите LM Studio и включите Local Server. Кнопка «Загрузить список моделей» подтянет доступные модели автоматически.
                </div>
              </>
            )}
            {aiProvider === "OLLAMA" && (
              <Field label="Ollama URL" value={ollamaUrl} onChange={setOllamaUrl} placeholder="http://localhost:11434" />
            )}
            {aiProvider === "OLLAMA_CLOUD" && (
              <Field label="Ollama Cloud API key" value={ollamaCloudKey} onChange={setOllamaCloudKey} type="password" placeholder={aiCfg?.saved?.has_ollama_cloud_api_key ? "Сохранён — введите новый, чтобы заменить" : "взять на ollama.com/settings → API keys"} />
            )}
            {aiProvider === "GEMINI" && (
              <Field label="Gemini API key" value={geminiKey} onChange={setGeminiKey} type="password" placeholder={aiCfg?.saved?.has_gemini_api_key ? "Сохранён — введите новый, чтобы заменить" : "AIza…"} />
            )}
            {aiProvider === "MISTRAL" && (
              <Field label="Mistral API key" value={mistralKey} onChange={setMistralKey} type="password" placeholder={aiCfg?.saved?.has_mistral_api_key ? "Сохранён — введите новый, чтобы заменить" : "…"} />
            )}
            {aiProvider === "OPENCODE" && (
              <>
                <Field label="Каталог моделей" value={opencodeUrl} onChange={setOpencodeUrl} placeholder="https://opencode.ai/zen/v1" />
                <Field label="Chat URL" value={opencodeChatUrl} onChange={setOpencodeChatUrl} placeholder="https://opencode.ai/inference/openai/v1/chat/completions" />
                <Field label="API-ключ (опционально)" value={opencodeKey} onChange={setOpencodeKey} type="password" placeholder={aiCfg?.saved?.has_opencode_api_key ? "Сохранён — введите новый, чтобы заменить" : "если нужен для инференса"} />
                {!!opencodeFree.length && (
                  <div className="text-[11px] text-muted mt-1 flex flex-wrap gap-1">
                    <span className="font-semibold">Free ({opencodeFree.length}):</span>
                    {opencodeFree.slice(0, 12).map((m) => (
                      <button key={m.id} className="kuma-pill hover:text-text" onClick={() => setAiModel(m.id)} title={m.description}>
                        {m.name}
                      </button>
                    ))}
                  </div>
                )}
              </>
            )}
          </div>
          <div className="mt-4 flex gap-2 flex-wrap">
            <Button onClick={saveAi} disabled={aiBusy}>
              <Check className="w-4 h-4" /> {aiBusy ? "Сохранение…" : "Сохранить"}
            </Button>
          </div>
          <div className="text-xs text-muted mt-3">
            Сохраняется в базе — перезапуск и правки compose/env не нужны. Кнопка «Модели» подтягивает актуальный список с сервера провайдера.
          </div>
          <div className="flex gap-2 mt-3">
            <Input className="flex-1" value={aiPrompt} onChange={(e) => setAiPrompt(e.target.value)} placeholder="Промпт для теста" />
            <Button variant="ghost" onClick={testAi} disabled={busy}>
              <Sparkles className="w-4 h-4" /> Проверить AI
            </Button>
          </div>
          {aiResult && (
            <pre className="mt-3 p-3 rounded-lg bg-surface border border-border text-sm whitespace-pre-wrap">
              {aiResult}
            </pre>
          )}
        </Card>
      </Section>
      }

      {tab === "auto" && <Section title="Автоматизация">
        <Automation />
      </Section>
      }

      {tab === "wave" && <Section title="Волна и рекомендации — per-user тюнинг">
        <RecTuning />
      </Section>
      }

      {tab === "heavy" && <Section title="Тяжёлые функции (по умолчанию выключены)">
        <HeavyFeaturesCard />
      </Section>
      }

      {tab === "tokens" && <Section title="Токены доступа">
        <ApiTokens />
      </Section>
      }

      {tab === "diag" && <Section title="Диагностика">
        <DatabasePoolCard />
        <Card className="mt-4">
          {!data ? (
            <div className="text-sm text-muted">Загрузка… (если висит — проверьте, что backend доступен через /api)</div>
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4 text-sm">
              <div>
                <div className="text-xs uppercase tracking-wider text-muted mb-2">Сервис</div>
                <dl className="space-y-1">
                  <DiagRow k="Приложение" v={String(rt["app_name"] ?? "—")} />
                  <DiagRow k="Версия" v={String(rt["version"] ?? "—")} />
                  <DiagRow k="Окружение" v={String(rt["env"] ?? "—")} />
                  <DiagRow k="Медиа-сервер (env)" v={`${String(rt["media_server_type"] ?? "—")} · ${String(rt["navidrome_url"] ?? "—")}`} />
                  <DiagRow k="AI" v={`${String(rt["ai_provider"] ?? "NONE")} ${rt["ai_configured"] ? "(настроен)" : "(не настроен)"}`} />
                  <DiagRow k="Мост" v={String(rt["bridge_enabled"]) === "true" ? String(rt["bridge_url"]) : "выключен"} />
                  <DiagRow k="БД" v={String(rt["database_url"] ?? "—")} />
                </dl>
              </div>
              <div>
                <div className="text-xs uppercase tracking-wider text-muted mb-2">Настройки в базе</div>
                <pre className="text-xs text-muted whitespace-pre-wrap max-h-60 overflow-auto">
                  {JSON.stringify(data.db ?? {}, null, 2)}
                </pre>
              </div>
            </div>
          )}
        </Card>
        <Card>
          <div className="text-sm flex items-center gap-2 flex-wrap mb-2">
            <span className="text-xs uppercase tracking-wider text-muted">Доступ к API</span>
            {security ? (
              security.auth_active ? <Badge tone="ok">требуется токен</Badge> : <Badge tone="err">открыт — авторизация выключена</Badge>
            ) : whoami && !whoami.locked ? (
              <Badge tone="err">открыт — авторизация выключена</Badge>
            ) : (
              <Badge tone="ok">требуется токен</Badge>
            )}
          </div>
          {security && !security.auth_active && !security.lan_admin_enabled && (
            <div className="text-xs text-red-500 mb-2">
              Не задано ни <code className="kuma-pill">BRAIN_API_TOKEN</code>, ни ни одного токена в базе.
              Сейчас административные операции закрыты: никто из сети не может ни создать токен,
              ни выдать себе права админа. Чтобы начать работу — выпусти себе admin-токен
              (вкладка «Токены»), и этого достаточно.
            </div>
          )}
          {security && !security.auth_active && security.lan_admin_enabled && (
            <div className="text-xs text-amber-500 mb-2">
              Включено доверие локальной сети: любой, кто дотянется до порта 8000, считается
              админом и может выпустить себе admin-токен. Выключай, если API доступен не только
              из доверенной сети.
            </div>
          )}
          <label className="flex items-start gap-2 text-xs cursor-pointer">
            <input
              type="checkbox"
              checked={!!security?.lan_admin_enabled}
              disabled={!security}
              onChange={async (e) => {
                const next = e.target.checked;
                try {
                  await api.saveSecurity({ lan_admin_enabled: next });
                  mutateSecurity();
                  toast(
                    next
                      ? "Доверие локальной сети включено — админские операции доступны без токена"
                      : "Доверие выключено — админские операции только по admin-токену",
                    next ? "err" : "ok",
                  );
                } catch (err: unknown) {
                  toast(fmtErr(err), "err");
                }
              }}
              className="w-4 h-4 accent-black dark:accent-white shrink-0 mt-0.5"
            />
            <span>
              <span className="font-medium">Доверять локальной сети</span>
              <span className="text-muted block">
                Небезопасно: снимает проверку токена для админских операций. Включай, только если
                порт 8000 недоступен извне (внутренняя Docker-сеть / localhost).
              </span>
            </span>
          </label>
        </Card>
        <Card>
          <div className="text-sm flex items-center gap-2 flex-wrap mb-2">
            <span className="text-xs uppercase tracking-wider text-muted">Планировщик крона</span>
            {!cronHealth ? (
              <span className="text-xs text-muted">загрузка…</span>
            ) : (
              <Badge tone={cronHealth.scheduler_alive ? "ok" : "err"}>
                {cronHealth.scheduler_alive ? "работает" : "не отвечает"}
              </Badge>
            )}
          </div>
          {cronHealth ? (
            <>
              <dl className="space-y-1 text-sm">
                <DiagRow k="Задач включено" v={`${cronHealth.jobs_enabled} из ${cronHealth.jobs_total}`} />
                <DiagRow
                  k="Последний тик"
                  v={cronHealth.last_tick_age_sec != null
                    ? `${Math.round(cronHealth.last_tick_age_sec / 60)} мин назад${cronHealth.last_tick_at ? ` (${new Date(cronHealth.last_tick_at).toLocaleString("ru-RU")})` : ""}`
                    : "ни разу"}
                />
              </dl>
              {cronHealth.tick_error && (
                <div className="text-xs text-red-500 mt-1">ошибка тика: {cronHealth.tick_error}</div>
              )}
              {!cronHealth.scheduler_alive && (
                <div className="text-xs text-muted mt-1">
                  {cronHealth.hint} Команда: <code className="kuma-pill">docker compose up -d scheduler</code>,
                  логи: <code className="kuma-pill">docker compose logs scheduler --tail=50</code>
                </div>
              )}
              {cronHealth.jobs_never_run.length > 0 && (
                <div className="text-xs text-amber-500 mt-1">
                  Ещё ни разу не запускались: {cronHealth.jobs_never_run.join(", ")} — scheduler догонит их сам
                  (не больше двух задач за тик, чтобы не нагрузить систему разом).
                </div>
              )}
              {cronHealth.jobs_failed.length > 0 && (
                <div className="text-xs text-red-500 mt-1">
                  Упали при запуске:{" "}
                  {cronHealth.jobs_failed.map((f) => `${f.kind} — ${f.error}`).join("; ")}
                </div>
              )}
              {cronHealth.broken_cron_exprs.length > 0 && (
                <div className="text-xs text-red-500 mt-1">
                  Некорректное расписание (задача пропускается):{" "}
                  {cronHealth.broken_cron_exprs.map((b) => `${b.kind} «${b.cron_expr}»`).join(", ")}
                </div>
              )}
              {cronHealth.missing_kinds.length > 0 && (
                <div className="text-xs text-amber-500 mt-1">
                  Не созданы задачи: {cronHealth.missing_kinds.join(", ")} — перезапусти backend и scheduler.
                </div>
              )}
            </>
          ) : (
            <div className="text-xs text-muted">
              Диагностика крона доступна только админу. Проверить вручную:{" "}
              <code className="kuma-pill">curl -H &quot;Authorization: Bearer $TOKEN&quot; http://&lt;host&gt;:8000/api/cron/health</code>
            </div>
          )}
        </Card>
        <Card>
          <div className="text-sm flex items-center gap-2 flex-wrap mb-3">
            <span className="text-xs uppercase tracking-wider text-muted">Метрики рекомендаций (30 дней)</span>
            {recMetrics ? <Badge tone="ok">обновлено</Badge> : <span className="text-xs text-muted">загрузка…</span>}
          </div>
          {recMetrics ? (
            <div className="space-y-4 text-sm">
              <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                <MetricBox label="Лайки" value={recMetrics.likes} />
                <MetricBox label="Дизлайки" value={recMetrics.dislikes} />
                <MetricBox label="Ранние скипы <30с" value={recMetrics.early_skips} />
                <MetricBox label="Доля ранних скипов" value={recMetrics.early_skip_rate == null ? "—" : `${Math.round(recMetrics.early_skip_rate * 100)}%`} />
                <MetricBox label="Дослушивания" value={recMetrics.events?.complete ?? 0} />
                <MetricBox label="Доля дослушиваний" value={recMetrics.completion_rate == null ? "—" : `${Math.round(recMetrics.completion_rate * 100)}%`} />
                <MetricBox label="Скипы" value={recMetrics.events?.skip ?? 0} />
                <MetricBox label="Плей" value={recMetrics.events?.play ?? 0} />
              </div>

              <div>
                <div className="text-xs uppercase tracking-wider text-muted mb-2">По пользователям</div>
                <div className="overflow-auto">
                  <table className="w-full text-xs">
                    <thead><tr className="text-muted"><th className="text-left py-1 pr-2">Пользователь</th><th className="text-right py-1 pr-2">Плей</th><th className="text-right py-1 pr-2">Скипы</th><th className="text-right py-1 pr-2">Ранние</th><th className="text-right py-1 pr-2">Дослуш.</th><th className="text-right py-1 pr-2">Лайки</th><th className="text-right py-1">Дизлайки</th></tr></thead>
                    <tbody>
                      {(recMetrics.by_user ?? []).map((u) => (
                        <tr key={u.user_id} className="border-t border-border/50">
                          <td className="py-1 pr-2">{u.username || u.user_id.slice(0, 8)}</td>
                          <td className="py-1 pr-2 text-right">{u.plays}</td>
                          <td className="py-1 pr-2 text-right">{u.skips}</td>
                          <td className="py-1 pr-2 text-right">{u.early_skips}</td>
                          <td className="py-1 pr-2 text-right">{u.completes}</td>
                          <td className="py-1 pr-2 text-right">{u.likes}</td>
                          <td className="py-1 text-right">{u.dislikes}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div>
                  <div className="text-xs uppercase tracking-wider text-muted mb-2">Топ отвергаемых жанров</div>
                  <div className="space-y-1">
                    {(recMetrics.top_rejected_genres ?? []).length ? recMetrics.top_rejected_genres.map((g) => (
                      <div key={g.genre} className="flex justify-between text-xs"><span>{g.genre}</span><span className="text-muted">{g.skips} скипов / {g.early_skips} ранних</span></div>
                    )) : <div className="text-xs text-muted">Нет данных</div>}
                  </div>
                </div>
                <div>
                  <div className="text-xs uppercase tracking-wider text-muted mb-2">Топ отвергаемых артистов</div>
                  <div className="space-y-1">
                    {(recMetrics.top_rejected_artists ?? []).length ? recMetrics.top_rejected_artists.map((a) => (
                      <div key={a.artist} className="flex justify-between text-xs gap-2"><span className="truncate">{a.artist}</span><span className="text-muted shrink-0">{a.skips} / {a.early_skips}</span></div>
                    )) : <div className="text-xs text-muted">Нет данных</div>}
                  </div>
                </div>
              </div>

              <div>
                <div className="text-xs uppercase tracking-wider text-muted mb-2">По дням (последние)</div>
                <div className="overflow-auto max-h-48">
                  <table className="w-full text-xs">
                    <thead><tr className="text-muted"><th className="text-left py-1 pr-2">Дата</th><th className="text-right py-1 pr-2">Плей</th><th className="text-right py-1 pr-2">Скипы</th><th className="text-right py-1 pr-2">Ранние</th><th className="text-right py-1 pr-2">Дослуш.</th><th className="text-right py-1 pr-2">Лайки</th><th className="text-right py-1">Дизлайки</th></tr></thead>
                    <tbody>
                      {(recMetrics.by_day ?? []).slice(-14).map((d) => (
                        <tr key={d.date} className="border-t border-border/50">
                          <td className="py-1 pr-2">{d.date}</td>
                          <td className="py-1 pr-2 text-right">{d.plays}</td>
                          <td className="py-1 pr-2 text-right">{d.skips}</td>
                          <td className="py-1 pr-2 text-right">{d.early_skips}</td>
                          <td className="py-1 pr-2 text-right">{d.completes}</td>
                          <td className="py-1 pr-2 text-right">{d.likes}</td>
                          <td className="py-1 text-right">{d.dislikes}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          ) : (
            <div className="text-xs text-muted">Нет данных или нет доступа.</div>
          )}
        </Card>
      </Section>}

      {tab === "bridge" && <Section title="Мост метаданных (MusicBrainz / Last.fm)">
        <Card>
          <div className="text-sm text-muted mb-3">
            Статус:{" "}
            <Badge tone={bridge?.enabled && bridge?.url ? "ok" : "warn"}>
              {bridge?.enabled && bridge?.url ? "включён" : "выключен"}
            </Badge>{" "}
            {bridge?.url && <span className="text-xs">· {bridge.url}</span>}
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Field label="URL моста *" value={bridgeUrl} onChange={setBridgeUrl} placeholder="http://bridge:8001" />
            <Field label="Last.fm пользователь (для личного топа)" value={lastfmUser} onChange={setLastfmUser} placeholder="логин Last.fm" />
            <label className="block">
              <div className="text-xs text-muted mb-1">Состояние</div>
              <select
                className="kuma-input"
                value={bridgeEnabled ? "on" : "off"}
                onChange={(e) => setBridgeEnabled(e.target.value === "on")}
              >
                <option value="on">Включён</option>
                <option value="off">Выключен</option>
              </select>
            </label>
          </div>
          <div className="mt-4 flex gap-2 flex-wrap">
            <Button onClick={saveBridge} disabled={bridgeBusy}>
              <Check className="w-4 h-4" /> {bridgeBusy ? "Сохранение…" : "Сохранить"}
            </Button>
            <Button variant="ghost" onClick={testBridge} disabled={bridgeBusy}>
              <Wifi className="w-4 h-4" /> {bridgeBusy ? "Проверяю…" : "Проверить мост"}
            </Button>
          </div>
          <div className="mt-4 pt-3 border-t border-border">
            <div className="text-xs text-muted mb-2">
              Синхронизировано: артистов <b className="text-text">{bridgeStats?.total_meta ?? 0}</b>
              {" · "}треков <b className="text-text">{bridgeStats?.tracks_meta ?? 0}</b>
              {" · "}альбомов <b className="text-text">{bridgeStats?.albums_meta ?? 0}</b>
              {bridgeStats?.ttl_days ? ` · обновление раз в ${bridgeStats.ttl_days} дн. (и кроном)` : ""}
              <span className="block mt-1">
                Теги/похожие подмешиваются в радио и cold-start как добавка; на странице трека они помечены как «синхронизировано с мостом».
              </span>
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              <label className="text-xs text-muted flex items-center gap-1">
                что
                <select
                  className="kuma-input !w-auto !py-1"
                  value={enrichKind}
                  onChange={(e) => setEnrichKind(e.target.value as typeof enrichKind)}
                  disabled={enrichBusy}
                >
                  <option value="all">всё</option>
                  <option value="artist">артисты</option>
                  <option value="track">треки</option>
                  <option value="album">альбомы</option>
                </select>
              </label>
              <label className="text-xs text-muted flex items-center gap-1">
                за раз
                <select
                  className="kuma-input !w-auto !py-1"
                  value={enrichLimit}
                  onChange={(e) => setEnrichLimit(Number(e.target.value))}
                  disabled={enrichBusy}
                >
                  {[10, 25, 50, 100].map((n) => <option key={n} value={n}>{n}</option>)}
                </select>
              </label>
              <Button variant="ghost" onClick={runEnrich} disabled={enrichBusy || !bridge?.enabled}>
                <RefreshCw className="w-4 h-4" /> {enrichBusy ? "Синхронизирую…" : "Синхронизировать метаданные"}
              </Button>
            </div>
          </div>
          {bridgeResult && (
            <div className={`mt-3 text-sm p-3 rounded-lg border ${bridgeResult.startsWith("✓") ? "border-emerald-300 text-emerald-700 bg-emerald-50 dark:bg-emerald-950" : "border-rose-300 text-rose-700 bg-rose-50 dark:bg-rose-950"}`}>
              {bridgeResult}
            </div>
          )}
          <div className="text-xs text-muted mt-3">
            Адрес сохраняется в базе — файлы править не нужно, бэкенд подхватит его сам.
            В Docker Compose мост доступен как <code className="kuma-pill">http://bridge:8001</code>,
            локально — <code className="kuma-pill">http://localhost:8001</code>.
            Ключ Last.fm задаётся на стороне моста (<code className="kuma-pill">LASTFM_API_KEY</code>),
            без него мост работает только через MusicBrainz.
          </div>
        </Card>
      </Section>
      }

      {tab === "sync" && <Section title="Library Sync — внешний сервис-поставщик треков">
        <Card>
          <div className="text-sm text-muted mb-3">
            Статус:{" "}
            <Badge tone={syncCfg?.enabled && syncCfg?.url ? "ok" : "warn"}>
              {syncCfg?.enabled && syncCfg?.url ? "включён" : "выключен"}
            </Badge>{" "}
            {syncCfg?.url && <span className="text-xs">· {syncCfg.url}</span>}
            {syncCfg?.token_configured && <span className="text-xs"> · токен задан</span>}
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Field label="Адрес сервиса *" value={syncUrl} onChange={setSyncUrl} placeholder="http://192.168.1.10:3000" />
            <Field label="Токен доступа" value={syncToken} onChange={setSyncToken} type="password" placeholder="выпущен на стороне сервиса" />
            <label className="block">
              <div className="text-xs text-muted mb-1">Состояние</div>
              <select
                className="kuma-input"
                value={syncEnabled ? "on" : "off"}
                onChange={(e) => setSyncEnabled(e.target.value === "on")}
              >
                <option value="on">Включён</option>
                <option value="off">Выключен</option>
              </select>
            </label>
          </div>
          <div className="mt-4 flex gap-2 flex-wrap">
            <Button onClick={saveSync} disabled={syncBusy}>
              <Check className="w-4 h-4" /> {syncBusy ? "Сохранение…" : "Сохранить"}
            </Button>
            <Button variant="ghost" onClick={testSync} disabled={syncBusy}>
              <Wifi className="w-4 h-4" /> {syncBusy ? "Проверяю…" : "Проверить сервис"}
            </Button>
          </div>
          {syncResult && (
            <div className={`mt-3 text-sm p-3 rounded-lg border ${syncResult.startsWith("✓") ? "border-emerald-300 text-emerald-700 bg-emerald-50 dark:bg-emerald-950" : "border-rose-300 text-rose-700 bg-rose-50 dark:bg-rose-950"}`}>
              {syncResult}
            </div>
          )}
          <div className="text-xs text-muted mt-3">
            Игрок присылает сюда подписки на артистов — KumaFlow Brain ретранслирует их сервису,
            а когда тот сообщает о скачанном, KumaFlow Brain добирает треки в библиотеку
            и уведомляет подписавшихся. Токен вводится один раз и наружу
            не отдаётся (видно только «задан / не задан»).
          </div>
        </Card>
      </Section>
      }
      {tab === "push" && <Section title={t("Push-уведомления")}>
        <PushSettings />
      </Section>
      }
      {tab === "about" && <Section title={t("Сервер")}>
        <About />
      </Section>
      }
      </>
      )}
    </>
  );
}
