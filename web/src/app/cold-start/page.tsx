"use client";

import Link from "next/link";
import useSWR from "swr";
import { useEffect, useMemo, useState } from "react";
import { ArrowLeft, ArrowRight, Check, Heart, Loader2, Play, Sparkles } from "lucide-react";
import { Button, Card, Input, PageHeader, Section } from "@/components/ui";
import { PasswordDialog } from "@/components/dialog";
import { useToast, fmtErr } from "@/components/toasts";
import { api, type ArtistEntry } from "@/lib/api";
import { useCurrentUser } from "@/lib/useCurrentUser";
import { genreIcon } from "@/lib/genreIcon";
import { genreColor } from "@/lib/genreStyle";

function coverUrl(a: ArtistEntry): string | null {
  if (a.cover_track_id) return api.trackCoverUrl(a.cover_track_id, 300);
  if (a.cover_art_id) return api.coverUrl(a.cover_art_id, 300);
  return null;
}

function coverUrlSmall(a: ArtistEntry): string | null {
  if (a.cover_track_id) return api.trackCoverUrl(a.cover_track_id, 100);
  if (a.cover_art_id) return api.coverUrl(a.cover_art_id, 100);
  return null;
}

// Кружок артиста с честным фолбэком: если обложка не загрузилась
// (битый cover id, нет файла) — показываем букву, а не пустой жёлтый круг.
// Раньше onError просто прятал <img> и оставался пустой жёлтый кружок.
function ArtistCircle({ name, img, size = "w-20 h-20" }: { name: string; img: string | null; size?: string }) {
  const [broken, setBroken] = useState(false);
  const showImg = img && !broken;
  return (
    <span
      className={`${size} rounded-full overflow-hidden flex items-center justify-center transition-all`}
      style={{
        background: showImg ? "var(--surface)" : "color-mix(in srgb, var(--accent) 12%, var(--surface))",
      }}
    >
      {showImg ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img
          src={img} alt={name} loading="lazy" className="w-full h-full object-cover"
          onError={() => setBroken(true)}
        />
      ) : (
        <span className="text-xl font-bold">{name.slice(0, 1).toUpperCase()}</span>
      )}
    </span>
  );
}

function StepDots({ page }: { page: number }) {
  return (
    <div className="flex items-center gap-1.5">
      {[0, 1, 2].map((i) => (
        <div
          key={i}
          className="h-2 rounded-full transition-all"
          style={{ width: i === page ? 22 : 8, background: i === page ? "var(--accent)" : "var(--border)" }}
        />
      ))}
    </div>
  );
}

export default function ColdStartPage() {
  const toast = useToast();
  const [pwdOpen, setPwdOpen] = useState(false);
  const [page, setPage] = useState(0);
  const { users: sharedUsers, userId: sharedUserId, setUserId: setSharedUserId } = useCurrentUser();
  const [userId, setUserId] = useState("");
  const [selectedGenres, setSelectedGenres] = useState<string[]>([]);
  const [selectedArtists, setSelectedArtists] = useState<string[]>([]);
  const [genreQ, setGenreQ] = useState("");
  const [artistQ, setArtistQ] = useState("");
  const [artistQDeb, setArtistQDeb] = useState("");
  const [expanded, setExpanded] = useState<string | null>(null);
  const [similarCache, setSimilarCache] = useState<Record<string, ArtistEntry[]>>({});
  const [similarServer, setSimilarServer] = useState<Record<string, boolean>>({});
  const [similarBusy, setSimilarBusy] = useState(false);
  const [saving, setSaving] = useState(false);
  const [importing, setImporting] = useState(false);
  const [seedResult, setSeedResult] = useState<{ favorites_added: number; history_added: number; favorites_total: number } | null>(null);
  const [playlistId, setPlaylistId] = useState<string | null>(null);

  const { data: usersData } = useSWR("/api/users", () => api.listUsers());
  // Общий юзер веба — дефолт; ручной выбор тут тоже становится общим.
  useEffect(() => {
    if (!userId && sharedUserId) setUserId(sharedUserId);
  }, [sharedUserId, userId]);
  const { data: genresData } = useSWR("/api/library/genres", () => api.genres());

  useEffect(() => {
    const t = setTimeout(() => setArtistQDeb(artistQ), 450);
    return () => clearTimeout(t);
  }, [artistQ]);

  const genresKey = useMemo(() => [...selectedGenres].sort().join("|"), [selectedGenres]);
  const { data: artistsData, isLoading: artistsLoading } = useSWR(
    ["coldstart-artists", artistQDeb, genresKey],
    () =>
      api.artists({
        q: artistQDeb || undefined,
        genre: selectedGenres.length ? selectedGenres : undefined,
        limit: 300,
      }),
  );

  const filteredGenres = useMemo(() => {
    const all = genresData?.genres ?? [];
    const q = genreQ.trim().toLowerCase();
    if (!q) return all;
    return all.filter((g) => g.toLowerCase().includes(q));
  }, [genresData, genreQ]);

  function toggleGenre(g: string) {
    setSelectedGenres((prev) => (prev.includes(g) ? prev.filter((x) => x !== g) : [...prev, g]));
  }

  async function toggleArtist(a: ArtistEntry) {
    const was = selectedArtists.includes(a.name);
    setSelectedArtists((prev) => (was ? prev.filter((x) => x !== a.name) : [...prev, a.name]));
    if (!was) {
      setExpanded(a.name);
      if (!similarCache[a.name]) {
        setSimilarBusy(true);
        try {
          const r = await api.similarArtists(a.name, 6);
          setSimilarCache((prev) => ({ ...prev, [a.name]: r.items }));
          setSimilarServer((prev) => ({ ...prev, [a.name]: r.server_used }));
        } catch {
          /* тихо */
        } finally {
          setSimilarBusy(false);
        }
      }
    } else if (expanded === a.name) {
      setExpanded(null);
    }
  }

  async function save() {
    if (!userId) { toast("Выберите пользователя — вкусы сохраняются персонально", "info"); return; }
    setSaving(true);
    try {
      const r = await api.seedTaste(userId, { genres: selectedGenres, artists: selectedArtists });
      if (!r.ok) { toast(`Ошибка: ${r.error ?? "неизвестная"}`, "err"); return; }
      setSeedResult(r);
      setPage(2);
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setSaving(false);
    }
  }

  async function importStarred() {
    if (!userId) return;
    let pwd: string | null = null;
    try {
      pwd = sessionStorage.getItem(`navpwd:${userId}`);
    } catch { pwd = null; }
    if (!pwd) {
      setPwdOpen(true);
      return;
    }
    await doImport(pwd);
  }

  async function doImport(pwd: string) {
    setImporting(true);
    try {
      const r = await api.importTastes(userId, pwd);
      if (!r.ok) { toast(`Ошибка: ${r.error ?? "неизвестная"}`, "err"); return; }
      try {
        sessionStorage.setItem(`navpwd:${userId}`, pwd);
      } catch { /* приватный режим */ }
      setSeedResult((prev) => prev ? { ...prev, favorites_total: r.favorites_total ?? prev.favorites_total } : prev);
      toast(`Готово: лайков всего ${r.favorites_total ?? 0} (+${r.favorites_added ?? 0} новых), плейлистов ${r.playlists ?? 0}.`, "ok");
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setImporting(false);
    }
  }

  async function makePlaylist() {
    if (!userId) return;
    setSaving(true);
    try {
      const r = await api.generateDailyPlaylist(30, userId);
      setPlaylistId(r.playlist_id);
    } catch (e: unknown) {
      toast(fmtErr(e), "err");
    } finally {
      setSaving(false);
    }
  }

  const canNext = page === 0 ? selectedGenres.length > 0 : page === 1 ? selectedArtists.length > 0 : true;
  const titles = ["Шаг 1 из 3 — Жанры", "Шаг 2 из 3 — Артисты", "Шаг 3 из 3 — Готово"];

  return (
    <>
      <PasswordDialog
        open={pwdOpen}
        title="Пароль в Navidrome (заберём ★)"
        onClose={(pwd) => {
          setPwdOpen(false);
          if (pwd) void doImport(pwd);
        }}
      />
      <PageHeader
        title="Настрой свой вкус"
        subtitle={titles[page]}
        actions={
          <div className="flex items-center gap-2">
            <a href="/charts" className="kuma-pill inline-flex items-center gap-1">Чарты Last.fm ↗</a>
            <StepDots page={page} />
          </div>
        }
      />

      <Section title="Пользователь">
        <Card>
          <div className="flex flex-col md:flex-row gap-3 md:items-center">
            <select className="kuma-input kuma-input-inline md:w-72" value={userId} onChange={(e) => { setUserId(e.target.value); setSharedUserId(e.target.value); setSeedResult(null); setPlaylistId(null); }}>
              <option value="">— выберите пользователя —</option>
              {(usersData?.users ?? sharedUsers).map((u) => (
                <option key={u.id} value={u.id}>{u.username}</option>
              ))}
            </select>
            <div className="text-xs text-muted">
              Как в мобильном: вкусы (жанры + артисты) записываются в профиль пользователя, и миксы становятся персональными. Нет пользователя — создайте на странице «Пользователи».
            </div>
          </div>
        </Card>
      </Section>

      {page === 0 && (
        <Section title={`Выбрано: ${selectedGenres.length} · коснитесь кружков с любимыми жанрами`}>
          <div className="mb-3">
            <Input placeholder="Поиск жанра…" value={genreQ} onChange={(e) => setGenreQ(e.target.value)} />
          </div>
          {(filteredGenres ?? []).length === 0 ? (
            <Card><div className="text-sm text-muted text-center py-8">Жанры не найдены — сначала просканируйте библиотеку.</div></Card>
          ) : (
            <div className="grid grid-cols-3 sm:grid-cols-4 md:grid-cols-6 gap-4">
              {filteredGenres.map((g) => {
                const sel = selectedGenres.includes(g);
                const color = genreColor(g);
                const GIcon = genreIcon(g);
                return (
                  <button key={g} onClick={() => toggleGenre(g)} className="flex flex-col items-center gap-2 group">
                    <span
                      className="w-20 h-20 rounded-full flex items-center justify-center text-white text-xl font-bold transition-all"
                      style={{
                        background: color,
                        outline: sel ? "3px solid var(--accent)" : "3px solid transparent",
                        outlineOffset: 2,
                        boxShadow: sel ? `0 0 16px ${color}88` : "0 4px 10px #0002",
                        opacity: sel ? 1 : 0.92,
                      }}
                    >
                      {sel ? <Check className="w-7 h-7" /> : <GIcon className="w-7 h-7" />}
                    </span>
                    <span className="text-xs text-center leading-tight line-clamp-2" style={{ fontWeight: sel ? 700 : 500 }}>
                      {g}
                    </span>
                  </button>
                );
              })}
            </div>
          )}
        </Section>
      )}

      {page === 1 && (
        <Section title={`Выбрано артистов: ${selectedArtists.length} · нажмите на кружок, чтобы лайкнуть ♥`}>
          <div className="mb-3">
            <Input placeholder="Поиск артиста…" value={artistQ} onChange={(e) => setArtistQ(e.target.value)} />
          </div>
          {expanded && (
            <Card className="mb-4">
              <div className="flex items-center gap-3 mb-3 flex-wrap">
                <span className="text-sm font-semibold">Похожие на «{expanded}»</span>
                {similarServer[expanded] ? (
                  <span className="kuma-pill">с сервера</span>
                ) : (
                  <span className="kuma-pill">локально</span>
                )}
                {(() => {
                  const a = artistsData?.items.find((x) => x.name === expanded);
                  if (!a?.bridge_synced_at) return null;
                  return (
                    <span
                      className="kuma-pill inline-flex items-center gap-1"
                      title={`Теги артиста синхронизированы с мостом ${a.bridge_synced_at.slice(0, 10)} · ${a.bridge_tags?.join(", ") || "без тегов"}`}
                    >
                      <Sparkles className="w-3 h-3" /> мост: {(a.bridge_tags ?? []).slice(0, 3).join(", ") || "тегов нет"}
                    </span>
                  );
                })()}
                <a href={`/artists/${encodeURIComponent(expanded)}`} className="kuma-pill hover:text-text">страница артиста ↗</a>
                <button className="kuma-pill hover:text-text ml-auto" onClick={() => setExpanded(null)}>
                  ✕ скрыть
                </button>
              </div>
              {similarBusy && (similarCache[expanded] ?? []).length === 0 ? (
                <div className="text-sm text-muted flex items-center gap-2 py-4">
                  <Loader2 className="w-4 h-4 animate-spin" /> Подбираем похожих…
                </div>
              ) : (similarCache[expanded] ?? []).length === 0 ? (
                <div className="text-sm text-muted py-2">Похожих не нашлось.</div>
              ) : (
                <div className="flex gap-4 overflow-x-auto pb-2 -mx-1 px-1">
                  {(similarCache[expanded] ?? []).map((s) => {
                    const sSel = selectedArtists.includes(s.name);
                    const sImg = coverUrlSmall(s);
                    return (
                      <button
                        key={s.name}
                        title={s.name}
                        onClick={() => toggleArtist(s)}
                        className="flex flex-col items-center gap-1.5 w-20 shrink-0 group"
                      >
                        <span className="relative">
                          <span
                            className="block rounded-full transition-all"
                            style={{
                              outline: sSel ? "3px solid var(--accent)" : "2px solid var(--border)",
                              outlineOffset: 2,
                              borderRadius: 9999,
                            }}
                          >
                            <ArtistCircle name={s.name} img={sImg} size="w-16 h-16" />
                          </span>
                          <span
                            className="absolute -bottom-1 -right-1 w-6 h-6 rounded-full flex items-center justify-center text-sm font-bold border-2"
                            style={{
                              background: sSel ? "var(--accent)" : "var(--surface)",
                              color: sSel ? "var(--bg)" : "var(--text)",
                              borderColor: "var(--bg)",
                            }}
                          >
                            {sSel ? <Check className="w-3.5 h-3.5" /> : "+"}
                          </span>
                        </span>
                        <span className="text-xs leading-tight text-center line-clamp-2 w-full" style={{ fontWeight: sSel ? 700 : 500 }}>
                          {s.name}
                        </span>
                        {s.track_count > 0 && (
                          <span className="text-[10px] text-muted -mt-1">{s.track_count} тр.</span>
                        )}
                      </button>
                    );
                  })}
                </div>
              )}
            </Card>
          )}
          {artistsLoading ? (
            <Card><div className="text-sm text-muted text-center py-8 flex items-center justify-center gap-2"><Loader2 className="w-4 h-4 animate-spin" /> Загружаем артистов…</div></Card>
          ) : (artistsData?.items ?? []).length === 0 ? (
            <Card><div className="text-sm text-muted text-center py-8">Артисты не найдены. Попробуйте другой запрос или уберите фильтр жанров.</div></Card>
          ) : (
            <div className="grid grid-cols-3 sm:grid-cols-4 md:grid-cols-6 gap-x-4 gap-y-6 pb-20">
              {(artistsData?.items ?? []).map((a) => {
                const sel = selectedArtists.includes(a.name);
                const img = coverUrl(a);
                return (
                  <div key={a.name} className="flex flex-col items-center gap-1.5">
                    <button onClick={() => toggleArtist(a)} className="relative transition-transform hover:scale-105 active:scale-95">
                      <span
                        className="block rounded-full transition-all"
                        style={{
                          outline: sel ? "3px solid var(--accent)" : "3px solid transparent",
                          outlineOffset: 2,
                          boxShadow: sel ? "0 0 18px color-mix(in srgb, var(--accent) 45%, transparent)" : "0 4px 10px #0002",
                          borderRadius: 9999,
                        }}
                      >
                        <ArtistCircle name={a.name} img={img} />
                      </span>
                      {sel && (
                        <span className="absolute -top-1 -right-1 w-6 h-6 rounded-full flex items-center justify-center text-white"
                          style={{ background: "var(--accent)" }}>
                          <Check className="w-3.5 h-3.5" />
                        </span>
                      )}
                    </button>
                    <span className="text-xs text-center leading-tight line-clamp-2 min-h-8" style={{ fontWeight: sel ? 700 : 500 }}>
                      {a.name}
                    </span>
                    <span className="text-[10px] text-muted">{a.track_count} тр.</span>
                  </div>
                );
              })}
            </div>
          )}
        </Section>
      )}

      {page === 2 && (
        <Section title="Профиль обучен!">
          <Card>
            <div className="flex flex-col items-center text-center py-6 gap-3">
              <span className="w-20 h-20 rounded-full flex items-center justify-center"
                style={{ background: "color-mix(in srgb, var(--accent) 15%, transparent)", border: "3px solid var(--accent)" }}>
                <Sparkles className="w-9 h-9" />
              </span>
              <div className="text-lg font-semibold">Вкусы сохранены!</div>
              <div className="text-sm text-muted max-w-md">
                Жанров: {selectedGenres.length} · Артистов: {selectedArtists.length}
                {seedResult && <> · Лайков всего: {seedResult.favorites_total} (+{seedResult.favorites_added} новых)</>}
                . Миксы станут персональными с каждым прослушиванием.
              </div>
              <div className="text-xs text-muted max-w-md rounded-lg border border-border px-3 py-2 bg-surface/60">
                Стартовые лайки мастера помечаются как <code>onboarding</code>: они запускают волну по жанрам и артистам (вес ×0.5)
                и дают лишь частичный прогресс (вес 0.25 к реальным лайкам). Дальше волна теплеет плавно: на каждом реальном
                лайке холодные и тёплые веса смешиваются, пока не станут полностью тёплыми на пороге. Никакой ступеньки —
                просто слушайте и лайкайте.
              </div>
              {!playlistId ? (
                <div className="flex gap-2 flex-wrap justify-center">
                  <Button variant="ghost" onClick={importStarred} disabled={importing || !userId}>
                    <Heart className="w-4 h-4" /> {importing ? "Тяну…" : "Подтянуть мои ★ из Navidrome"}
                  </Button>
                  <Button onClick={makePlaylist} disabled={saving || !userId}>
                    <Play className="w-4 h-4" /> {saving ? "Создаю…" : "Начать слушать — создать плейлист"}
                  </Button>
                </div>
              ) : (
                <Link href={`/playlists/${playlistId}`} className="kuma-btn">
                  <Play className="w-4 h-4" /> Открыть мой плейлист
                </Link>
              )}
            </div>
          </Card>
        </Section>
      )}

      {page < 2 && (
        <div className="sticky bottom-0 py-3 flex items-center gap-3"
          style={{ background: "color-mix(in srgb, var(--bg) 92%, transparent)", borderTop: "1px solid var(--border)" }}>
          {page > 0 ? (
            <Button variant="ghost" onClick={() => setPage((p) => p - 1)}>
              <ArrowLeft className="w-4 h-4" /> Назад
            </Button>
          ) : <span />}
          <span className="flex-1" />
          {page === 0 && (
            <Button onClick={() => setPage(1)} disabled={!canNext}>
              Далее <ArrowRight className="w-4 h-4" />
            </Button>
          )}
          {page === 1 && (
            <Button onClick={save} disabled={!canNext || saving || !userId} title={!userId ? "Выберите пользователя выше" : ""}>
              {saving ? <Loader2 className="w-4 h-4 animate-spin" /> : <Sparkles className="w-4 h-4" />}
              {saving ? "Сохраняю…" : "Обучить"}
            </Button>
          )}
        </div>
      )}
    </>
  );
}
