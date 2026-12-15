"use client";

import Link from "next/link";
import { ExternalLink, Play, RefreshCw } from "lucide-react";
import { Badge, Card } from "@/components/ui";
import { api } from "@/lib/api";

/** Карточка каталога волн: админка рисует её, управляет снимками и видит,
 *  кто сейчас слушает эту волну. В клиентах та же карточка просто играет. */
export type CatalogCardData = {
  id: string;
  title: string;
  subtitle: string;
  icon: string;
  palette: { from: string; to: string };
  ready: boolean;
  available?: number;
  play: { method: string; endpoint: string; body: Record<string, unknown> };
  playlist?: { method: string; endpoint: string; body: Record<string, unknown> };
  snapshot?: { id: string; name: string; track_count: number; created_at: string | null };
  name_alternatives?: string[];
};

export type CatalogLiveDevice = {
  device_id: string;
  device: string | null;
  display_name?: string;
  playlist_name?: string | null;
  card_id?: string | null;
};

export type CatalogLive = {
  card_id?: string | null;
  playlist_name?: string | null;
  updated_at?: string | null;
  devices?: CatalogLiveDevice[];
  current?: number;
  queue?: { title: string; artist_name?: string }[];
};

function daysAgo(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return null;
  const d = Math.max(0, Math.floor((Date.now() - t) / 86400000));
  return d === 0 ? "обновлено сегодня" : `обновлено ${d} дн назад`;
}

export default function CatalogCards({
  cards, live, busy, setBusy, toast, mutate,
}: {
  cards: CatalogCardData[];
  live: CatalogLive | null | undefined;
  busy: string | null;
  setBusy: (v: string | null) => void;
  toast: (msg: string, kind?: "ok" | "err" | "info") => void;
  mutate: () => void;
}) {
  const current = live?.queue?.[live?.current ?? 0];

  function listening(card: CatalogCardData): CatalogLiveDevice | null {
    const name = String(card.play.body.playlist_name ?? "");
    return (live?.devices ?? []).find(
      (d) => d.card_id === card.id || (name && d.playlist_name === name),
    ) ?? null;
  }

  async function startWave(card: CatalogCardData) {
    setBusy(card.id);
    try {
      const r = await api.waveContinue(card.play.body as Parameters<typeof api.waveContinue>[0]);
      toast(`Волна «${card.title}»: треков ${r.tracks?.length ?? 0}`, "ok");
    } catch (e: unknown) {
      toast(e instanceof Error ? e.message : String(e), "err");
    } finally {
      setBusy(null);
    }
  }

  async function makeSnapshot(card: CatalogCardData) {
    if (!card.playlist) return;
    setBusy(card.id);
    try {
      const r = await api.generateByKind(card.playlist.body as Parameters<typeof api.generateByKind>[0]);
      toast(r.name ? `Снимок «${r.name}» готов: ${r.tracks ?? 0} треков` : (r.message ?? "Готово"), "ok");
      mutate();
    } catch (e: unknown) {
      toast(e instanceof Error ? e.message : String(e), "err");
    } finally {
      setBusy(null);
    }
  }

  if (cards.length === 0) {
    return <div className="text-sm text-muted">В этом разделе карточек пока нет.</div>;
  }

  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-3">
      {cards.map((card) => {
        const dev = listening(card);
        const updated = daysAgo(card.snapshot?.created_at);
        return (
          <Card key={card.id} className="p-0 overflow-hidden flex flex-col">
            <div
              className="h-24 px-4 py-3 flex flex-col justify-between"
              style={{ background: `linear-gradient(135deg, ${card.palette.from}, ${card.palette.to})` }}
            >
              <div className="flex items-start justify-between gap-2">
                <span className="text-[11px] uppercase tracking-wide text-white/70">{card.id.split(":")[0]}</span>
                {dev && <Badge tone="ok">играет</Badge>}
              </div>
              <div className="text-lg font-semibold text-white leading-tight">{card.title}</div>
            </div>
            <div className="p-4 flex flex-col gap-2 flex-1">
              <div className="text-xs text-muted">{card.subtitle}</div>
              <div className="flex flex-wrap gap-1.5">
                {card.available !== undefined && <Badge>{card.available} треков</Badge>}
                {!card.ready && <Badge tone="warn">нет данных</Badge>}
                {updated && <Badge>{updated}</Badge>}
              </div>
              {dev && (
                <div className="text-xs rounded-md border border-accent/30 bg-accent/5 px-2 py-1.5">
                  Сейчас играет · <span className="text-text font-medium">{dev.display_name || dev.device || "устройство"}</span>
                  {current?.title && <span> · {current.title}</span>}
                </div>
              )}
              {card.snapshot && (
                <div className="text-xs text-muted">
                  снимок: {card.snapshot.name} · {card.snapshot.track_count} треков
                </div>
              )}
              <div className="flex gap-2 flex-wrap mt-auto pt-2">
                {card.ready && (
                  <button className="kuma-pill hover:text-text" onClick={() => startWave(card)} disabled={busy !== null}>
                    {busy === card.id ? <RefreshCw className="w-3 h-3 animate-spin" /> : <Play className="w-3 h-3" />}
                    {" "}Волна
                  </button>
                )}
                {card.playlist && (
                  <button className="kuma-pill hover:text-text" onClick={() => makeSnapshot(card)} disabled={busy !== null}>
                    <RefreshCw className="w-3 h-3" /> Снимок
                  </button>
                )}
                {card.snapshot?.id && (
                  <Link href={`/playlists/${card.snapshot.id}`} className="kuma-pill hover:text-text">
                    <ExternalLink className="w-3 h-3" /> Открыть
                  </Link>
                )}
              </div>
            </div>
          </Card>
        );
      })}
    </div>
  );
}
