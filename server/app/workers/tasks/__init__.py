from __future__ import annotations

import hashlib
import os
import random
import re
import time
import uuid
from datetime import datetime, date, timedelta
from pathlib import Path

from app.core.logging import get_logger
from app.db.database import session_scope
from app.db.models import (
    ScanRun,
    ScanLog,
    Track,
    TrackEmbedding,
    TrackFeatures,
    TrackCluster,
    Lyrics,
)
from app.services import lyrics as lyrics_svc
from app.services import lyrics_ai
from app.services.genre_canon import canon_genre as _canon_genre

logger = get_logger("workers.tasks")


def _remember_resolved_navidrome_id(old_id: str, new_id: str) -> None:
    """Persist a refreshed Navidrome track id without duplicating the track."""
    old_id = str(old_id or "")
    new_id = str(new_id or "")
    if not old_id or not new_id or old_id == new_id:
        return
    with session_scope() as db:
        old_rows = db.query(Track).filter(Track.external_id == old_id).all()
        if not old_rows:
            return
        keep = old_rows[0]
        twin = db.query(Track).filter(
            Track.external_id == new_id, Track.id != keep.id
        ).first()
        keep.external_id = new_id
        db.flush()
        if twin is not None:
            try:
                from app.services.dedup import merge_tracks

                merge_tracks(db, str(keep.id), [str(twin.id)])
            except Exception as merge_exc:
                logger.warning("stale id twin merge failed: {}", merge_exc)
                db.rollback()
                return
        for extra in old_rows[1:]:
            db.delete(extra)
        db.commit()
    logger.info("external id refreshed: old={} new={}", old_id, new_id)


# Ретеншн Daily: сколько последних KumaFlow Daily храним на юзера.
# Остальные (с прошедшими датами) удаляем вместе с треками, иначе +1 в день.
DAILY_KEEP = 7


def _prune_old_dailies(db, server_id: str, owner_id, keep: int = DAILY_KEEP) -> int:
    """Удалить старые KumaFlow Daily сверх keep. Возвращает число удалённых."""
    from app.db.models import Playlist, PlaylistTrack

    rows = db.query(Playlist).filter(
        Playlist.is_auto_generated.is_(True),
        Playlist.server_id == str(server_id),
        Playlist.name.like("KumaFlow Daily%"),
    ).all()
    # owner сравниваем через str(): в БД uuid, в коде то str, то UUID.
    want = None if owner_id is None else str(owner_id)
    rows = [p for p in rows if (None if p.owner_user_id is None else str(p.owner_user_id)) == want]
    # Сначала свежие. Ключи — строки, чтобы None-даты не роняли сортировку.
    def _key(p):
        gd = p.generated_for_date
        ca = getattr(p, "created_at", None)
        return (gd is not None, str(gd or ""), str(ca or ""))
    rows.sort(key=_key, reverse=True)
    doomed = rows[keep:] if len(rows) > keep else []
    for p in doomed:
        try:
            db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
            db.delete(p)
        except Exception:
            pass
    return len(doomed)


def _err_text(exc: BaseException) -> str:
    """Текст ошибки с типом. httpx TimeoutException часто имеет пустой str."""
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _append_log(run_id: str, level: str, message: str) -> None:
    # scan_logs.run_id — NOT NULL, а кроновые джобы (daily/smart/weekly) ставятся
    # в очередь БЕЗ ScanRun. Раньше такой вызов падал NotNullViolation прямо в
    # теле джобы, и — что хуже — в её же except: цикл по пользователям рвался на
    # первом же юзере, а в «Задачи и логах» не появлялось вообще ничего.
    # Теперь лог без run идёт в логгер воркера, а не роняет работу.
    if not run_id:
        log = {"info": logger.info, "warn": logger.warning, "error": logger.error}.get(level, logger.info)
        log("{} (без ScanRun)", message)
        return
    try:
        with session_scope() as db:
            db.add(
                ScanLog(
                    id=str(uuid.uuid4()),
                    run_id=run_id,
                    level=level,
                    message=message,
                )
            )
    except Exception as e:
        # Сторож/перезапуск/purge: run_id уже нет в scan_runs (FK) —
        # лог игнорируем, пишем в stdout, транзакцию/задачу не роняем.
        try:
            from sqlalchemy.exc import IntegrityError as _IE

            if isinstance(e, _IE):
                logger.warning("scan log пропущен (run {} уже нет): {}", str(run_id)[:8], message)
                return
        except Exception:
            pass
        logger.warning("scan log не записан (run {}): {}: {}", str(run_id)[:8], message, e)


def _finish_run(run_id: str, status: str = "success", error: str | None = None) -> None:
    # Кроновые джобы приходят без ScanRun (run_id пуст) — идти в БД с таким
    # ключом нельзя, поэтому просто выходим, как это уже сделано в _append_log.
    if not run_id:
        return
    try:
        with session_scope() as db:
            run = db.get(ScanRun, run_id)
            if not run:
                return
            # Не перезаписываем терминальное состояние, выставленное извне:
            # «Отменено пользователем» (cancel_run), «Прервано перезапуском
            # backend» (lifespan при рестарте контейнера), «Сторож: ...»
            # (watchdog перезапустил остаток). Иначе рестарт показывает ошибку
            # в UI, а фоновый воркер продолжает и молча переворачивает failure
            # обратно в success.
            if run.status in ("success", "failure", "partial"):
                return
            run.status = status
            run.finished_at = datetime.utcnow()
            if error:
                run.error = error
    except Exception as e:
        logger.warning("finish run {} не записан: {}", str(run_id)[:8], e)


def _write_mood_tags(path: Path, feats: dict, backup: bool = False) -> None:
    """Записать mood/genre/key/bpm в теги файла (mp3/flac/ogg/m4a). Тихо, без падения задачи."""
    if not path.is_file():
        return
    # не трогаем если файл read-only
    try:
        if not os.access(str(path), os.W_OK):
            return
    except Exception:
        return
    if backup:
        try:
            import shutil

            shutil.copy2(str(path), str(path) + ".bak")
        except Exception:
            pass
    try:
        from mutagen import File as _MF  # type: ignore
        from mutagen.id3 import ID3, TCON, TXXX, TBPM, TKEY  # type: ignore
    except Exception:
        return
    moods = ", ".join(feats.get("mood_labels") or [])[:200]
    key = f"{feats.get('key_name') or ''} {feats.get('scale') or ''}".strip()
    bpm = str(feats.get("tempo_bpm") or "")
    energy = feats.get("energy")
    try:
        audio = _MF(str(path), easy=False)
        if audio is None:
            return
        # MP3 — ID3
        if path.suffix.lower() == ".mp3":
            try:
                id3 = ID3(str(path))
            except Exception:
                id3 = ID3()
            if moods:
                id3.delall("TXXX")
                # сохраняем существующие TXXX кроме наших
                id3.add(TXXX(encoding=3, desc="MOOD", text=moods))
                if energy is not None:
                    id3.add(TXXX(encoding=3, desc="ENERGY", text=str(energy)))
            if key:
                id3.add(TKEY(encoding=3, text=key))
            if bpm:
                id3.add(TBPM(encoding=3, text=bpm))
            id3.save(str(path))
            return
        # FLAC/Ogg/Opus — VorbisComment; M4A — MP4
        if hasattr(audio, "tags") and audio.tags is not None:
            try:
                # общий путь для easy-совместимых
                audio.tags["mood"] = moods
                if key:
                    audio.tags["key"] = key
                if bpm:
                    audio.tags["bpm"] = bpm
                if energy is not None:
                    audio.tags["energy"] = str(energy)
                audio.save()
            except Exception:
                pass
    except Exception:
        pass


def _is_cancelled(run_id: str | None) -> bool:
    """Кооперативная остановка: статус failure, выставленный извне.

    Раньше проверяли только «Отменено пользователем», поэтому после рестарта
    backend (lifespan ставит «Прервано перезапуском backend») и после
    срабатывания сторожа старый воркер продолжал работать поверх помеченного
    failure run и в конце переворачивал его обратно в success. Теперь любое
    внешнее failure — сигнал встать на ближайшем чекпоинте.
    """
    if not run_id:
        return False
    try:
        with session_scope() as db:
            run = db.get(ScanRun, run_id)
            if not run:
                # run удалён purge-чисткой — работать дальше не над чем
                return True
            return run.status == "failure"
    except Exception:
        return False


def _cancel_reason(run_id: str | None) -> str:
    """Текст причины внешней остановки для логов/ответа RQ (БД не трогаем)."""
    if not run_id:
        return "Отменено пользователем"
    try:
        with session_scope() as db:
            run = db.get(ScanRun, run_id)
            if not run:
                return "Задача удалена (purge), остановка"
            return (run.error or "").strip() or "Отменено пользователем"
    except Exception:
        return "Отменено пользователем"


def noop(*args, **kwargs):
    return {"ok": True}


def _disk_external_id(prefix: str, *parts: str) -> str:
    """Стабильный external_id для сущностей с диска (влезает в String(128))."""
    h = hashlib.sha1("\x00".join(parts).encode("utf-8", "ignore")).hexdigest()
    return f"{prefix}{h[:40]}"


def _split_disc_no(v: str | None) -> int | None:
    if not v:
        return None
    return _to_int(str(v).split("/")[0].strip())


def _year_from_tag(v: str | None) -> int | None:
    if not v:
        return None
    s = str(v).strip()[:4]
    return int(s) if s.isdigit() else None


def _read_disk_tags(path: Path) -> dict:
    """Теги файла через mutagen. Без тегов — пустые поля (дополнит парсинг имени)."""
    meta = {"title": None, "artist": None, "album": None, "genre": None,
            "year": None, "track_no": None, "disc_no": None,
            "duration_sec": None, "bitrate": None}
    try:
        from mutagen import File as _MutagenFile
        audio = _MutagenFile(str(path), easy=True)
    except Exception:
        return meta
    if audio is None:
        return meta

    def first(key: str) -> str | None:
        try:
            vals = audio.get(key)
        except Exception:
            return None
        if not vals:
            return None
        s = str(vals[0]).strip()
        return s or None

    meta["title"] = first("title")
    meta["artist"] = first("artist")
    meta["album"] = first("album")
    meta["genre"] = first("genre")
    meta["year"] = _year_from_tag(first("date"))
    meta["track_no"] = _split_disc_no(first("tracknumber"))
    meta["disc_no"] = _split_disc_no(first("discnumber"))
    try:
        if getattr(audio.info, "length", None):
            meta["duration_sec"] = int(float(audio.info.length))
        br = getattr(audio.info, "bitrate", None)
        if br:
            meta["bitrate"] = int(br // 1000)
    except Exception:
        pass
    return meta


def _fallback_from_filename(path: Path, rel_parts: list[str]) -> tuple[str, str, str]:
    """Artist/Album/Title когда тегов нет: папки + имя файла без номера."""
    stem = path.stem.strip()
    m = re.match(r"^\d{1,3}\s*[-._\s]+\s*(.+)$", stem)
    title = (m.group(1).strip() if m else stem) or stem
    artist = album = None
    if len(rel_parts) >= 2:
        artist, album = rel_parts[0], rel_parts[1]
    elif len(rel_parts) == 1:
        album = rel_parts[0]
    return artist or "Unknown Artist", album or "Unknown Album", title


_CONTENT_BY_SUFFIX = {
    "mp3": "audio/mpeg", "flac": "audio/flac", "ogg": "audio/ogg",
    "oga": "audio/ogg", "opus": "audio/ogg", "m4a": "audio/mp4",
    "wav": "audio/wav", "wma": "audio/x-ms-wma", "aac": "audio/aac",
}


def _scan_disk_music(run_id: str, server_id: str) -> dict:
    """Сканирование примонтированного тома MUSIC_DIR (вариант А из compose).

    Navidrome про эту папку ничего не знает — читаем теги напрямую через
    mutagen и кладём в те же таблицы (external_id с префиксом disk-,
    с данными Navidrome не пересекаются). Если папка не задана/пуста —
    возвращает нули без ошибок.
    """
    from app.core.config import get_settings
    from app.services import audio_analysis as aa

    try:
        music_dir = (get_settings().music_dir or os.getenv("MUSIC_DIR", "")).strip()
    except Exception:
        music_dir = os.getenv("MUSIC_DIR", "").strip()
    empty = {"files": 0, "tracks": 0, "artists": 0, "albums": 0, "music_dir": music_dir}
    if not music_dir:
        return empty
    base = Path(music_dir)
    if not base.is_dir():
        _append_log(run_id, "warn", f"MUSIC_DIR={music_dir} не виден внутри worker-контейнера — проверьте volumes (пример в docker-compose.yml: /путь/к/музыке:/music:ro и MUSIC_DIR=/music)")
        return empty
    suffixes = {s.lower() for s in (getattr(aa, "AUDIO_SUFFIXES", None) or {".mp3", ".flac", ".ogg", ".m4a", ".wav"})}
    files: list[Path] = []
    for p in sorted(base.rglob("*")):
        try:
            if p.is_file() and p.suffix.lower() in suffixes:
                files.append(p)
        except OSError:
            continue
    if not files:
        _append_log(run_id, "info", f"В {music_dir} аудиофайлов не найдено (ищу {sorted(suffixes)})")
        return dict(empty)
    _append_log(run_id, "info", f"На диске ({music_dir}) файлов: {len(files)} — читаю теги…")

    from app.db.models import Artist, Album

    artists_new = albums_new = tracks_cnt = skipped = 0
    files_linked = 0
    # Сессия с autoflush=False: проверки .first() НЕ видят pending-объекты,
    # поэтому дубли внутри батча ловили UniqueViolation и откатывали всё.
    # Держим in-memory множества (заодно убираем 3 SELECT на файл).
    with session_scope() as db:
        seen_artists = {r[0] for r in db.query(Artist.external_id).filter_by(server_id=server_id).all()}
        seen_albums = {r[0] for r in db.query(Album.external_id).filter_by(server_id=server_id).all()}
        seen_tracks = {r[0] for r in db.query(Track.external_id).filter_by(server_id=server_id).all()}
        # Файлы, уже приклеенные к треку Navidrome (services/dedup.py пишет их
        # при слиянии). Без этой проверки слитая локальная копия воскресала бы
        # при каждом сканировании: её external_id — хэш пути, и в tracks её
        # больше нет, так что `t_ext in seen_tracks` был бы False. Читаем всю
        # таблицу раз за запуск — она размером с библиотеку, а не с файлы.
        linked_files: set[str] = set()
        try:
            from app.db.models import LocalFileLink as _LFL

            linked_files = {r[0] for r in db.query(_LFL.path_hash).all()}
        except Exception as e:
            _append_log(run_id, "warn",
                        f"учёт уже слитых файлов недоступен ({e}) — дубль может "
                        f"вернуться при следующем сканировании")
        batch_seen: list[tuple[set, str]] = []  # что добавлено в текущем батче (для отката)
        for idx, path in enumerate(files):
            try:
                rel = path.relative_to(base).as_posix()
            except ValueError:
                rel = path.name
            rel_parts = rel.split("/")[:-1]
            tags = _read_disk_tags(path)
            fb_artist, fb_album, fb_title = _fallback_from_filename(path, rel_parts)
            artist_name = (tags["artist"] or fb_artist).strip() or "Unknown Artist"
            album_name = (tags["album"] or fb_album).strip() or "Unknown Album"
            title = (tags["title"] or fb_title).strip() or path.stem
            a_ext = _disk_external_id("dartist:", artist_name.lower())
            b_ext = _disk_external_id("dalbum:", artist_name.lower(), album_name.lower())
            t_ext = _disk_external_id("disk:", rel)
            if a_ext not in seen_artists:
                db.add(Artist(server_id=server_id, external_id=a_ext, name=artist_name[:512]))
                seen_artists.add(a_ext)
                batch_seen.append((seen_artists, a_ext))
                artists_new += 1
            if b_ext not in seen_albums:
                db.add(Album(server_id=server_id, external_id=b_ext, title=album_name[:512],
                             artist_external_id=a_ext, artist_name=artist_name[:512],
                             year=tags["year"], genre=_canon_genre(tags["genre"])))
                seen_albums.add(b_ext)
                batch_seen.append((seen_albums, b_ext))
                albums_new += 1
            if t_ext in seen_tracks:
                skipped += 1
            elif t_ext in linked_files:
                # Файл уже учтён: его строка слита с треком Navidrome, а
                # аудио-фичи переехали туда же. Создавать копию снова — значит
                # снова получить «плейлист на 30, в плеере 23» и заново считать
                # этот же файл. Считаем его обработанным, но не новым треком.
                files_linked += 1
            else:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = None
                suffix = path.suffix.lower().lstrip(".")[:16] or None
                db.add(Track(id=str(uuid.uuid4()), server_id=server_id, external_id=t_ext,
                             title=title[:1024], artist_external_id=a_ext, artist_name=artist_name[:512],
                             album_external_id=b_ext, album_name=album_name[:512],
                             genre=_canon_genre(tags["genre"]),
                             duration_sec=tags["duration_sec"], year=tags["year"],
                             track_no=tags["track_no"], disc_no=tags["disc_no"],
                             bitrate=tags["bitrate"], suffix=suffix, size_bytes=size,
                             content_type=_CONTENT_BY_SUFFIX.get(suffix or ""),
                             path=str(path), play_count=0))
                seen_tracks.add(t_ext)
                batch_seen.append((seen_tracks, t_ext))
                tracks_cnt += 1
            if (idx + 1) % 500 == 0:
                try:
                    db.commit()
                    batch_seen.clear()
                except Exception as e:
                    db.rollback()
                    for s, v in batch_seen:  # откаченные id снова станут кандидатами
                        s.discard(v)
                    batch_seen.clear()
                    _append_log(run_id, "warn", f"Батч {(idx + 1) // 500} откатился ({e}); продолжаю")
            if (idx + 1) % 2000 == 0:
                _append_log(run_id, "info", f"С диска обработано файлов: {idx + 1}/{len(files)} (новых треков: {tracks_cnt})")
                try:
                    with session_scope() as dbp:
                        rp = dbp.get(ScanRun, run_id)
                        if rp:
                            rp.total_items = len(files)
                            rp.processed_items = idx + 1
                except Exception:
                    pass
    _append_log(run_id, "info", f"С диска загружено: новых треков {tracks_cnt}, уже было {skipped}, новых альбомов {albums_new}, новых артистов {artists_new}")
    if files_linked:
        # Иначе по логу нельзя отличить «файлы уже слиты с Navidrome» от
        # «файлы потерялись»: и то и другое выглядит как «новых треков 0».
        _append_log(run_id, "info",
                    f"Пропущено как уже слитые с Navidrome: {files_linked} "
                    f"(фичи уехали на треки Navidrome, копии не создавались)")
    return {"files": len(files), "tracks": tracks_cnt, "artists": artists_new,
            "albums": albums_new, "music_dir": music_dir,
            "already_linked": files_linked}


def _to_int(v, default=None):
    try:
        if v is None or v == "":
            return default
        return int(float(v))
    except Exception:
        return default


def _to_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    return str(v).lower() in ("true", "1", "yes")


def _parse_dt(v):
    if not v:
        return None
    try:
        # Navidrome: 2024-03-20T12:34:56Z or 2024-03-20T12:34:56.000Z
        s = str(v).replace("Z", "")
        if "." in s:
            s = s.split(".")[0]
        return datetime.fromisoformat(s)
    except Exception:
        return None


def library_scan(run_id: str, *args, **kwargs) -> dict:
    _append_log(run_id, "info", "Сканирование библиотеки запущено")
    try:
        with session_scope() as db:
            run = db.get(ScanRun, run_id)
            if not run:
                return {"status": "no run"}
            from app.db.models import MediaServer

            server_row = db.get(MediaServer, run.server_id)
            if not server_row:
                _append_log(run_id, "error", "Сервер не найден")
                _finish_run(run_id, "failure", "server not found")
                return {"status": "failure", "error": "server not found"}

            # если это демо-сервер — сначала пробуем локальный диск, и только
            # если там пусто — считаем демо-треки
            if server_row.type == "demo" or server_row.url in ("http://localhost", "https://localhost"):
                disk = _scan_disk_music(run_id, run.server_id)
                if disk["tracks"] > 0:
                    with session_scope() as db2:
                        r2 = db2.get(ScanRun, run_id)
                        if r2:
                            r2.total_items = disk["files"]
                            r2.processed_items = disk["files"]
                    _finish_run(run_id, "success")
                    return {"status": "success", "tracks": disk["tracks"],
                            "artists": disk["artists"], "albums": disk["albums"],
                            "mode": "disk"}
                total = db.query(Track).filter_by(server_id=run.server_id).count()
                run.total_items = total
                run.processed_items = 0
                db.flush()
                _append_log(run_id, "info", f"Демо-режим: найдено треков: {total}")
                for i in range(total):
                    run.processed_items = i + 1
                _append_log(run_id, "info", "Сканирование библиотеки завершено (демо)")
                _finish_run(run_id, "success")
                return {"status": "success", "tracks": total, "mode": "demo"}

            # 0) Локальный диск (примонтированный том MUSIC_DIR). 0.5.20: при
            # активном Navidrome локальный импорт по умолчанию ВЫКЛЮЧЕН —
            # раньше каждый «Сканировать библиотеку» создавал десятки тысяч
            # disk:-дублей (они не матчились с Navidrome и засоряли библиотеку).
            # /music остаётся источником файлов для аудио-анализа
            # (resolve_local_file). Включить явно: local_import=True.
            local_import = kwargs.get("local_import", None)
            if local_import is None:
                local_import = bool(
                    server_row.type == "demo"
                    or server_row.url in ("http://localhost", "https://localhost")
                )
            if local_import:
                disk = _scan_disk_music(run_id, server_row.id)
            else:
                disk = {"files": 0, "tracks": 0, "artists": 0, "albums": 0,
                        "music_dir": "", "already_linked": 0}
                _append_log(
                    run_id, "info",
                    "Локальный импорт с диска пропущен: активен Navidrome — файлы "
                    "/music используются только для аудио-анализа (disk:-дубли не создаются)",
                )

            # реальный Navidrome — тянем через Subsonic API
            from app.db.models import Artist, Album

            cfg = None
            try:
                from app.services.media_server import get_media_server_config

                cfg = get_media_server_config(db)
            except Exception as e:
                logger.warning("get_media_server_config failed: {}", e)

            url = (cfg.get("url") if cfg else server_row.url) or server_row.url
            user = (cfg.get("user") if cfg else "") or ""
            password = (cfg.get("password") if cfg else "") or ""
            _append_log(run_id, "info", f"Подключаюсь к {url} как {user}")

            # пробуем ping синхронно через httpx чтобы быстро отловить ошибку
            import asyncio
            from app.services.navidrome.client import SubsonicClient, SubsonicAuth

            auth = SubsonicAuth(user=user, password=password, api_key=(get_media_server_config(db).get('token') or ''))
            seen_navidrome_ids: set[str] = set()

            async def _do_fetch():
                artists_cnt = albums_cnt = tracks_cnt = 0
                # 0.5.20: снимок Navidrome полный? Любой сбойный ответ (страница
                # альбомов/getAlbum/getArtist) → False, и мы НЕ помечаем треки
                # missing_since: иначе недополученные песни пропали бы из волны.
                snapshot_complete = True
                # getArtists на большой библиотеке может отвечать дольше дефолтных
                # 30 секунд httpx — ставим 120 и даём понятную ошибку при таймауте.
                async with SubsonicClient(url, auth, timeout=120.0) as client:
                    ok = await client.ping()
                    if not ok:
                        raise RuntimeError("ping failed — проверьте URL/логин/пароль")
                    _append_log(run_id, "info", "ping ok, проверяю папки и статус Navidrome…")
                    try:
                        folders = await client.get_music_folders()
                        names = [f.get("name") or f.get("id") for f in folders] or ["(папок нет)"]
                        _append_log(run_id, "info", f"Папки музыки в Navidrome: {', '.join(str(n) for n in names)}")
                    except Exception as e:
                        _append_log(run_id, "warn", f"getMusicFolders failed: {e}")
                    try:
                        scan_status = await client.get_scan_status()
                        if scan_status and str(scan_status.get("scanning")).lower() == "true":
                            _append_log(run_id, "warn", "Navidrome сейчас сам сканирует папки — его ответы могут быть медленными. Дождитесь конца его сканирования и повторите.")
                    except Exception:
                        pass  # старые версии Navidrome не знают getScanStatus
                    seen_aids: set[str] = set()

                    async def _ensure_artist(aid, aname):
                        nonlocal artists_cnt
                        if not aid or aid in seen_aids:
                            return aid
                        with session_scope() as db2:
                            from sqlalchemy.exc import IntegrityError
                            try:
                                ex = db2.query(Artist).filter_by(server_id=server_row.id, external_id=aid).first()
                                if not ex:
                                    db2.add(Artist(server_id=server_row.id, external_id=aid, name=(aname or "Unknown")[:512]))
                                    artists_cnt += 1
                                elif aname:
                                    ex.name = aname
                            except IntegrityError:
                                db2.rollback()
                        seen_aids.add(aid)
                        return aid

                    async def _store_album(alid, alb, fb_aid=None, fb_aname=None):
                        nonlocal albums_cnt, tracks_cnt, snapshot_complete
                        alname = alb.get("name") or alb.get("title") or "Unknown Album"
                        if not alid:
                            return
                        base_aid = alb.get("artistId") or fb_aid
                        base_aname = alb.get("artist") or fb_aname or "Unknown"
                        with session_scope() as db2:
                            from sqlalchemy.exc import IntegrityError
                            try:
                                exa = db2.query(Album).filter_by(server_id=server_row.id, external_id=alid).first()
                                if not exa:
                                    exa = Album(
                                        server_id=server_row.id,
                                        external_id=alid,
                                        title=alname,
                                        artist_external_id=base_aid,
                                        artist_name=base_aname,
                                        year=_to_int(alb.get("year")),
                                        genre=_canon_genre(alb.get("genre")),
                                        cover_art_id=alb.get("coverArt"),
                                    )
                                    db2.add(exa)
                                else:
                                    exa.title = alname
                                    exa.artist_name = base_aname
                                    exa.year = _to_int(alb.get("year")) or exa.year
                                    exa.genre = _canon_genre(alb.get("genre")) or exa.genre
                                    exa.cover_art_id = alb.get("coverArt") or exa.cover_art_id
                            except IntegrityError:
                                db2.rollback()
                        albums_cnt += 1
                        try:
                            alb_detail = await client.get_album(alid)
                        except Exception as e:
                            snapshot_complete = False
                            _append_log(run_id, "warn", f"getAlbum {alid} failed: {e}")
                            return
                        songs = alb_detail.get("song") or []
                        for s in songs:
                            sid = s.get("id")
                            if not sid:
                                continue
                            seen_navidrome_ids.add(str(sid))
                            aid = s.get("artistId") or base_aid
                            aname = s.get("artist") or base_aname
                            await _ensure_artist(aid, aname)
                            with session_scope() as db2:
                                from sqlalchemy.exc import IntegrityError
                                try:
                                    ex_t = db2.query(Track).filter_by(server_id=server_row.id, external_id=sid).first()
                                    vals = dict(
                                        title=s.get("title") or "Unknown",
                                        artist_external_id=aid,
                                        artist_name=aname,
                                        album_external_id=s.get("albumId") or alid,
                                        album_name=s.get("album") or alname,
                                        genre=_canon_genre(s.get("genre")),
                                        duration_sec=_to_int(s.get("duration")),
                                        year=_to_int(s.get("year")),
                                        track_no=_to_int(s.get("track")),
                                        disc_no=_to_int(s.get("discNumber")),
                                        bitrate=_to_int(s.get("bitRate")),
                                        suffix=s.get("suffix"),
                                        size_bytes=_to_int(s.get("size")),
                                        content_type=s.get("contentType"),
                                        path=s.get("path"),
                                        cover_art_id=s.get("coverArt"),
                                        starred=_to_bool(s.get("starred")),
                                        play_count=_to_int(s.get("playCount"), 0),
                                        rating=_to_int(s.get("userRating") or s.get("rating")),
                                        last_played_at=_parse_dt(s.get("played") or s.get("lastPlayed")),
                                    )
                                    if not ex_t:
                                        ex_t = Track(
                                            id=str(uuid.uuid4()),
                                            server_id=server_row.id,
                                            external_id=sid,
                                            **vals,
                                        )
                                        db2.add(ex_t)
                                    else:
                                        for k, v in vals.items():
                                            if v is not None:
                                                setattr(ex_t, k, v)
                                except IntegrityError:
                                    db2.rollback()
                                tracks_cnt += 1

                    # --- основной путь: альбомы постранично ---
                    # Каждый ответ маленький (500 шт), гигантского getArtists нет —
                    # таймаутов на больших библиотеках больше не будет.
                    _append_log(run_id, "info", "получаю список альбомов постранично (по 500)…")
                    _page_size = 500
                    _page_offset = 0
                    _seen_album_ids: set[str] = set()
                    queued_albums: list = []
                    while True:
                        try:
                            _page = await client.get_album_list2(type_="alphabeticalByName", size=_page_size, offset=_page_offset)
                        except Exception as e:
                            snapshot_complete = False
                            _append_log(run_id, "warn", f"getAlbumList2 offset={_page_offset} failed: {e}")
                            break
                        if not _page:
                            break
                        _incoming_ids = {
                            str(alb.get("id"))
                            for alb in _page
                            if isinstance(alb, dict) and alb.get("id")
                        }
                        if not _incoming_ids or _incoming_ids.issubset(_seen_album_ids):
                            break
                        # A short page is not proof that the library ended:
                        # servers may cap the requested page size. Only an
                        # empty page (or one with no new album ids) stops.
                        _seen_album_ids.update(_incoming_ids)
                        queued_albums.extend(_page)
                        _page_offset += len(_page)
                        if (_page_offset // _page_size) % 4 == 0:
                            _append_log(run_id, "info", f"Загружено альбомов: {len(queued_albums)}…")
                    total_albums = len(queued_albums)
                    artists: list = []
                    total_artists = 0
                    if total_albums == 0:
                        # fallback: старый путь через getArtists
                        _append_log(run_id, "info", "альбомный список пуст — пробую через артистов…")
                        try:
                            artists = await client.get_artists()
                        except Exception as e:
                            if "timeout" in type(e).__name__.lower() or "timeout" in str(e).lower():
                                raise RuntimeError(
                                    "Navidrome не отвечает дольше 120 секунд — дождитесь "
                                    "конца его собственного сканирования и запустите ещё раз."
                                ) from e
                            raise
                        total_artists = len(artists)
                        _append_log(run_id, "info", f"Артистов в библиотеке: {total_artists} — обрабатываю всех за один проход")
                    else:
                        _append_log(run_id, "info", f"Альбомов в библиотеке: {total_albums} — обрабатываю все за один проход")
                    # обновим total
                    with session_scope() as db2:
                        r2 = db2.get(ScanRun, run_id)
                        if r2:
                            r2.total_items = total_artists + total_albums
                            r2.processed_items = 0
                    for idx, a in enumerate(artists):
                        if idx % 10 == 0 and _is_cancelled(run_id):
                            raise RuntimeError("Отменено пользователем")
                        aid = a.get("id")
                        aname = a.get("name") or "Unknown"
                        if not aid:
                            continue
                        # upsert artist
                        with session_scope() as db2:
                            from sqlalchemy.exc import IntegrityError
                            try:
                                ex = db2.query(Artist).filter_by(server_id=server_row.id, external_id=aid).first()
                                if not ex:
                                    ex = Artist(server_id=server_row.id, external_id=aid, name=aname)
                                    db2.add(ex)
                                else:
                                    ex.name = aname
                                # прогресс
                                r2 = db2.get(ScanRun, run_id)
                                if r2:
                                    r2.processed_items = idx + 1
                            except IntegrityError:
                                db2.rollback()
                        # тянем альбомы артиста
                        try:
                            detail = await client.get_artist(aid)
                        except Exception as e:
                            snapshot_complete = False
                            _append_log(run_id, "warn", f"getArtist {aid} failed: {e}")
                            continue
                        albums = detail.get("album") or []
                        for alb in albums:
                            alid = alb.get("id")
                            alname = alb.get("name") or alb.get("title") or "Unknown Album"
                            if not alid:
                                continue
                            with session_scope() as db2:
                                from sqlalchemy.exc import IntegrityError
                                try:
                                    exa = db2.query(Album).filter_by(server_id=server_row.id, external_id=alid).first()
                                    if not exa:
                                        exa = Album(
                                            server_id=server_row.id,
                                            external_id=alid,
                                            title=alname,
                                            artist_external_id=aid,
                                            artist_name=aname,
                                            year=_to_int(alb.get("year")),
                                            genre=_canon_genre(alb.get("genre")),
                                            cover_art_id=alb.get("coverArt"),
                                        )
                                        db2.add(exa)
                                    else:
                                        exa.title = alname
                                        exa.artist_name = aname
                                        exa.year = _to_int(alb.get("year")) or exa.year
                                        exa.genre = _canon_genre(alb.get("genre")) or exa.genre
                                        exa.cover_art_id = alb.get("coverArt") or exa.cover_art_id
                                except IntegrityError:
                                    db2.rollback()
                            albums_cnt += 1
                            # тянем треки альбома
                            try:
                                alb_detail = await client.get_album(alid)
                            except Exception as e:
                                snapshot_complete = False
                                _append_log(run_id, "warn", f"getAlbum {alid} failed: {e}")
                                continue
                            songs = alb_detail.get("song") or []
                            for s in songs:
                                sid = s.get("id")
                                if not sid:
                                    continue
                                seen_navidrome_ids.add(str(sid))
                                with session_scope() as db2:
                                    from sqlalchemy.exc import IntegrityError
                                    try:
                                        ex_t = db2.query(Track).filter_by(server_id=server_row.id, external_id=sid).first()
                                        vals = dict(
                                            title=s.get("title") or "Unknown",
                                            artist_external_id=s.get("artistId") or aid,
                                            artist_name=s.get("artist") or aname,
                                            album_external_id=s.get("albumId") or alid,
                                            album_name=s.get("album") or alname,
                                            genre=_canon_genre(s.get("genre")),
                                            duration_sec=_to_int(s.get("duration")),
                                            year=_to_int(s.get("year")),
                                            track_no=_to_int(s.get("track")),
                                            disc_no=_to_int(s.get("discNumber")),
                                            bitrate=_to_int(s.get("bitRate")),
                                            suffix=s.get("suffix"),
                                            size_bytes=_to_int(s.get("size")),
                                            content_type=s.get("contentType"),
                                            path=s.get("path"),
                                            cover_art_id=s.get("coverArt"),
                                            starred=_to_bool(s.get("starred")),
                                            play_count=_to_int(s.get("playCount"), 0),
                                            rating=_to_int(s.get("userRating") or s.get("rating")),
                                            last_played_at=_parse_dt(s.get("played") or s.get("lastPlayed")),
                                        )
                                        if not ex_t:
                                            ex_t = Track(
                                                id=str(uuid.uuid4()),
                                                server_id=server_row.id,
                                                external_id=sid,
                                                **vals,
                                            )
                                            db2.add(ex_t)
                                        else:
                                            for k, v in vals.items():
                                                if v is not None:
                                                    setattr(ex_t, k, v)
                                    except IntegrityError:
                                        db2.rollback()
                                        ex_t = db2.query(Track).filter_by(server_id=server_row.id, external_id=sid).first()
                                        if ex_t:
                                            for k, v in vals.items():
                                                if v is not None:
                                                    setattr(ex_t, k, v)
                                    tracks_cnt += 1
                        if (idx + 1) % 25 == 0:
                            _append_log(run_id, "info", f"Обработано артистов: {idx+1}/{total_artists}, альбомов: {albums_cnt}, треков: {tracks_cnt}")
                    for jdx, alb in enumerate(queued_albums):
                        if jdx % 10 == 0 and _is_cancelled(run_id):
                            raise RuntimeError("Отменено пользователем")
                        await _store_album(alb.get("id"), alb)
                        if (jdx + 1) % 25 == 0:
                            with session_scope() as db2:
                                r2 = db2.get(ScanRun, run_id)
                                if r2:
                                    r2.processed_items = total_artists + jdx + 1
                            _append_log(run_id, "info", f"Обработано альбомов: {jdx+1}/{total_albums}, артистов: {artists_cnt}, треков: {tracks_cnt}")
                if not snapshot_complete:
                    _append_log(run_id, "warn",
                                "Снимок Navidrome неполный (часть ответов не получена) — "
                                "пометка отсутствующих треков будет пропущена")
                _append_log(run_id, "info", f"Готово — артистов: {artists_cnt}, альбомов: {albums_cnt}, треков: {tracks_cnt}")
                with session_scope() as db2:
                    r2 = db2.get(ScanRun, run_id)
                    if r2:
                        r2.total_items = total_artists + total_albums
                        r2.processed_items = total_artists + total_albums
                return {"artists": artists_cnt, "albums": albums_cnt, "tracks": tracks_cnt,
                        "snapshot_complete": snapshot_complete}

            try:
                result = asyncio.run(_do_fetch())
            except Exception as e_navi:
                # Navidrome лёг (таймаут getArtists и т.п.), но с диска уже
                # что-то загружено — не валим весь прогон, отдаём диск.
                logger.warning("navidrome fetch failed (disk tracks: {})", disk["tracks"])
                if disk["tracks"] > 0:
                    _append_log(run_id, "warn", f"Navidrome недоступен ({e_navi}), но с диска загружено треков: {disk['tracks']}")
                    with session_scope() as db2:
                        r2 = db2.get(ScanRun, run_id)
                        if r2:
                            r2.total_items = (r2.total_items or 0) + disk["files"]
                            r2.processed_items = (r2.processed_items or 0) + disk["files"]
                    _finish_run(run_id, "success")
                    return {"status": "success", "tracks": disk["tracks"],
                            "artists": disk["artists"], "albums": disk["albums"],
                            "mode": "disk", "navidrome_error": str(e_navi)}
                raise

            # 0.5.20: импорт из Navidrome завершён («Готово — …» уже в логе).
            # Фиксируем успех СРАЗУ, до необязательных сверки/автослияния: RQ
            # может убить job по job_timeout посреди пост-шагов, и раньше run
            # оставался running, а сторож потом писал «Провалено» уже после
            # того, как все треки импортированы.
            if _is_cancelled(run_id):
                logger.info("library_scan cancelled after import: {}", run_id)
                return {"status": "failure", "error": "Отменено пользователем"}
            _finish_run(run_id, "success")

            # Сверка старых ID с текущим снимком Navidrome. Старые записи не
            # удаляются: они сшиваются с актуальной записью, чтобы сохранить
            # features, историю, лайки, плейлисты и статистику. Неполный снимок
            # (были сбойные ответы) не используем для пометки missing_since.
            if seen_navidrome_ids:
                try:
                    from app.services import dedup as _dd

                    _snap_complete = bool(result.get("snapshot_complete", False))
                    with session_scope() as db3:
                        _rec = _dd.reconcile_navidrome_snapshot(
                            db3,
                            str(server_row.id),
                            seen_navidrome_ids,
                            dry_run=False,
                            mark_missing=_snap_complete,
                        )
                    if _rec.get("merged") or _rec.get("marked_missing") or _rec.get("restored_present"):
                        _append_log(
                            run_id, "info",
                            f"Сверка ID Navidrome: текущих {_rec.get('current', 0)}, "
                            f"старых {_rec.get('stale', 0)}, сшито {_rec.get('merged', 0)}, "
                            f"групп {_rec.get('groups', 0)}, осталось без пары {_rec.get('remaining_stale', 0)}, "
                            f"помечено отсутствующими {_rec.get('marked_missing', 0)}, "
                            f"возвращено в выдачу {_rec.get('restored_present', 0)}",
                        )
                except Exception as e_rc:  # noqa: BLE001 — сверка не роняет сканирование
                    _append_log(run_id, "warn", f"Сверка ID Navidrome пропущена: {e_rc}")

            if disk["tracks"] > 0:
                _append_log(run_id, "info", f"Дополнительно с диска: треков {disk['tracks']}, альбомов {disk['albums']}")
            # автослияние точных дублей (если включено в Библиотеке → чекбокс)
            try:
                from app.db.models import AppSetting as _AS

                with session_scope() as db3:
                    _row = db3.get(_AS, "dedup")
                    _auto = bool(dict(_row.value).get("auto_merge")) if _row and isinstance(_row.value, dict) else False
                if _auto:
                    from app.services import dedup as _dd

                    with session_scope() as db3:
                        _res = _dd.auto_merge_exact(db3)
                    _append_log(run_id, "info",
                                f"Автослияние дублей: групп {_res['groups']}, сшито треков {_res['merged']}, "
                                f"фич переехало {_res.get('features_moved', 0)}, "
                                f"на проверку {_res.get('needs_review', 0)}, "
                                f"битых тегов {_res.get('unmatchable', 0)}")
            except Exception as e_dd:  # noqa: BLE001 — не валим сканирование
                _append_log(run_id, "warn", f"Автослияние дублей пропущено: {e_dd}")
            _finish_run(run_id, "success")
            combined = dict(result)
            combined["disk_tracks"] = disk["tracks"]
            if disk["tracks"] > 0:
                combined["mode"] = "navidrome+disk"
            return {"status": "success", **combined}
    except Exception as e:  # noqa: BLE001
        if "Отменено пользователем" in str(e) or _is_cancelled(run_id):
            logger.info("library_scan cancelled by user: {}", run_id)
            # Статус failure+«Отменено пользователем» уже выставил cancel_run —
            # не перезаписываем его.
            return {"status": "failure", "error": "Отменено пользователем"}
        logger.exception("library_scan failed: {}", e)
        _append_log(run_id, "error", str(e))
        _finish_run(run_id, "failure", str(e))
        try:
            from app.services import notify as _notify

            with session_scope() as db:
                _notify.notify(db, "error", "Сканирование библиотеки упало",
                               str(e)[:300], link="/scans")
        except Exception:
            pass
        return {"status": "failure", "error": str(e)}


def navidrome_reconcile(run_id: str, *args, **kwargs) -> dict:
    """Сверка базы KumaFlow с текущим снимком Navidrome.

    Получает актуальные ID Navidrome, затем сшивает старые записи с новыми
    через ``reconcile_navidrome_snapshot``. Прогресс и логи идут в ScanRun,
    поэтому задача видна в «Задачи и логи» так же, как sonic-анализ.
    """
    _append_log(run_id, "info", "Сверка ID Navidrome запущена")
    try:
        import asyncio
        from app.services.media_server import get_media_server_config, is_real_config
        from app.services.navidrome.client import SubsonicAuth, SubsonicClient

        with session_scope() as db:
            run = db.get(ScanRun, run_id)
            if not run:
                return {"status": "no run"}
            cfg = get_media_server_config(db)
            if not is_real_config(cfg):
                raise RuntimeError("Navidrome не настроен в Настройки → Медиа-сервер")
            from app.services.media_server import ensure_media_server_row

            server = ensure_media_server_row(db, cfg)
            server_id = str(server.id)
            url = str(cfg.get("url") or "").rstrip("/")
            user = str(cfg.get("user") or "").strip()
            password = str(cfg.get("password") or "")
            token = str(cfg.get("token") or cfg.get("api_key") or "").strip()

        auth = SubsonicAuth(user=user, password=password, api_key=token)
        current_ids: set[str] = set()
        current_album_ids: set[str] = set()
        current_artist_ids: set[str] = set()
        # normalized path -> текущая песня Navidrome (id/метаданные). Нужно,
        # чтобы обновлять external_id на месте по пути, а не плодить дубли.
        current_song_by_path: dict[str, dict] = {}

        def _progress(done: int, total: int) -> None:
            try:
                with session_scope() as db2:
                    r2 = db2.get(ScanRun, run_id)
                    if r2:
                        r2.total_items = total
                        r2.processed_items = done
            except Exception:
                pass

        async def _collect_snapshot():
            from app.services.dedup import _norm_file_path

            async with SubsonicClient(url, auth, timeout=120.0) as client:
                if not await client.ping():
                    raise RuntimeError("ping failed — проверьте URL/логин/пароль/токен Navidrome")
                try:
                    _scan = await client.get_scan_status()
                    if _scan and str(_scan.get("scanning")).lower() == "true":
                        _append_log(
                            run_id, "warn",
                            "Navidrome сейчас сам сканирует папки — сверка может "
                            "идти медленно. Лучше дождаться конца его сканирования.",
                        )
                except Exception:
                    pass  # старые версии Navidrome не знают getScanStatus
                albums: list = []
                page_size = 500
                offset = 0
                seen_album_ids: set[str] = set()
                while True:
                    if _is_cancelled(run_id):
                        raise RuntimeError("Отменено пользователем")
                    page = None
                    for attempt in range(3):
                        try:
                            page = await client.get_album_list2(
                                type_="alphabeticalByName", size=page_size, offset=offset
                            )
                            break
                        except Exception as e:  # noqa: BLE001 — таймаут/сеть
                            _append_log(
                                run_id, "warn",
                                f"getAlbumList2 offset={offset}, попытка "
                                f"{attempt + 1}/3: {_err_text(e)}",
                            )
                            if attempt >= 2:
                                raise RuntimeError(
                                    f"getAlbumList2 offset={offset} не отвечает: "
                                    f"{_err_text(e)}"
                                ) from e
                            await asyncio.sleep(2.0 * (attempt + 1))
                    if page is None:
                        break
                    if not page:
                        break
                    incoming = {
                        str(alb.get("id"))
                        for alb in page
                        if isinstance(alb, dict) and alb.get("id")
                    }
                    if not incoming or incoming.issubset(seen_album_ids):
                        break
                    seen_album_ids.update(incoming)
                    albums.extend(page)
                    offset += len(page)
                    if (offset // page_size) % 4 == 0:
                        _append_log(run_id, "info", f"Получено альбомов: {len(albums)}…")

                artists: list = []
                if not albums:
                    artists = await client.get_artists()
                    if artists:
                        albums = []
                        for art in artists:
                            aid = art.get("id")
                            if not aid:
                                continue
                            current_artist_ids.add(str(aid))
                            detail = await client.get_artist(str(aid))
                            albums.extend(detail.get("album") or [])

                total = max(1, len(albums))
                _progress(0, total)
                # 24k альбомов по одному getAlbum — это часы. Тянем детали
                # ограниченным пулом (6 одновременных запросов) и пишем
                # прогресс в ScanLog, чтобы watchdog не считал run мёртвым.
                sem = asyncio.Semaphore(6)
                done = 0
                failed_albums = 0

                async def _one_album(idx: int, alb) -> None:
                    nonlocal done, failed_albums
                    async with sem:
                        if idx % 25 == 0 and _is_cancelled(run_id):
                            raise RuntimeError("Отменено пользователем")
                        alid = alb.get("id") if isinstance(alb, dict) else None
                        if alid:
                            current_album_ids.add(str(alid))
                            for key in ("artistId", "albumArtistId"):
                                value = alb.get(key)
                                if value:
                                    current_artist_ids.add(str(value))
                            try:
                                detail = await client.get_album(str(alid))
                            except Exception as e:  # noqa: BLE001 — один альбом не валит сверку
                                failed_albums += 1
                                _append_log(run_id, "warn", f"getAlbum {alid} не получен: {e}")
                            else:
                                for song in detail.get("song") or []:
                                    sid = song.get("id") if isinstance(song, dict) else None
                                    if sid:
                                        current_ids.add(str(sid))
                                    if isinstance(song, dict):
                                        _sp = song.get("path")
                                        if sid and _sp:
                                            current_song_by_path[_norm_file_path(str(_sp))] = {
                                                "id": str(sid),
                                                "path": str(_sp),
                                                "title": song.get("title"),
                                                "artist": song.get("artist"),
                                                "album": song.get("album"),
                                            }
                                        for key in ("artistId", "albumArtistId"):
                                            value = song.get(key)
                                            if value:
                                                current_artist_ids.add(str(value))
                        done += 1
                        if done % 250 == 0 or done >= total:
                            _progress(done, total)
                            _append_log(run_id, "info", f"Детали альбомов: {done}/{total}…")

                await asyncio.gather(*[_one_album(i, alb) for i, alb in enumerate(albums)])
                if failed_albums:
                    _append_log(
                        run_id, "warn",
                        f"Детали не получены у {failed_albums}/{total} альбомов — "
                        "их треки не попали в снимок.",
                    )
                    if failed_albums > max(10, total // 500):
                        raise RuntimeError(
                            f"Снимок неполный: {failed_albums}/{total} альбомов "
                            "не получены — сверка отменена, повторите позже"
                        )
                _append_log(
                    run_id, "info",
                    f"Текущих ID Navidrome: {len(current_ids)}, "
                    f"альбомов: {len(current_album_ids)}, артистов: {len(current_artist_ids)}",
                )
                return {"albums": total, "failed_albums": failed_albums}

        snap_info = asyncio.run(_collect_snapshot()) or {}
        failed_albums = int(snap_info.get("failed_albums") or 0)
        total = int(snap_info.get("albums") or 0)

        if not current_ids:
            raise RuntimeError("Navidrome вернул пустой снимок — сверка пропущена")

        # 1) Сначала обновляем external_id по совпадению пути — без вставки
        # новых строк. После рескана Navidrome ID меняется, а путь к файлу
        # остаётся тем же. Это сохраняет фичи, историю и лайки на той же
        # записи и не плодит дубли. Library_scan для таких треков не нужен.
        fixed_paths = 0
        try:
            from app.services.dedup import _norm_file_path
            from app.services.playable import is_local_source

            with session_scope() as db_fix:
                rows = db_fix.query(Track).filter(Track.server_id == server_id).all()
                known = {str(r.external_id or "") for r in rows}
                by_path: dict[str, list] = {}
                for row in rows:
                    ext = str(row.external_id or "")
                    if not ext or ext in current_ids or is_local_source(ext):
                        continue
                    if not row.path:
                        continue
                    key = _norm_file_path(row.path)
                    if key and key in current_song_by_path:
                        by_path.setdefault(key, []).append(row)
                for key, candidates in by_path.items():
                    new_id = str(current_song_by_path[key]["id"])
                    if new_id in known:
                        # Уже импортирован сканом — штатный reconcile сольёт
                        # строки по одинаковому пути.
                        continue

                    def _keep_rank(r):
                        # Сохраняем строку с уже посчитанными фичами, затем
                        # самую старую (у неё обычно история/лайки).
                        try:
                            has_feat = db_fix.get(TrackFeatures, str(r.id)) is not None
                        except Exception:
                            has_feat = False
                        return (not has_feat, r.created_at is None, r.created_at or datetime.max)

                    candidates.sort(key=_keep_rank)
                    keep = candidates[0]
                    keep.external_id = new_id[:128]
                    known.add(new_id)
                    fixed_paths += 1
                db_fix.commit()
        except Exception as e:  # noqa: BLE001 — не валим сверку из-за одного пути
            _append_log(run_id, "warn", f"Обновление ID по путям пропущено: {_err_text(e)}")
        if fixed_paths:
            _append_log(run_id, "info", f"ID обновлены по путям без дублей: {fixed_paths}")

        # 2) Остальные старые строки сшиваем с уже импортированными.
        # Если после рескана Navidrome в базе ещё нет новых ID, сначала нужен
        # library_scan: иначе старые строки останутся без пары.
        try:
            with session_scope() as db_known:
                known = {
                    str(x) for (x,) in db_known.query(Track.external_id)
                    .filter(Track.server_id == server_id).all()
                }
            missing_current = len(current_ids - known)
            if missing_current:
                _append_log(
                    run_id, "warn",
                    f"В базе нет {missing_current} текущих ID Navidrome — "
                    "сначала запустите «Сканировать библиотеку», иначе новые "
                    "треки не с чем сшить и часть старых ID останется.",
                )
        except Exception as e:  # noqa: BLE001 — диагностика не должна валить сверку
            logger.warning("reconcile missing-id check failed: {}", e)

        from app.services import dedup as _dd

        last_progress_log: dict[str, int] = {}

        def _reconcile_progress(stage: str, done: int, total: int) -> None:
            _progress(done, total)
            previous = last_progress_log.get(stage, 0)
            if done - previous >= 500 or done >= total:
                _append_log(run_id, "info", f"Сверка · {stage}: {done}/{total}")
                last_progress_log[stage] = done

        with session_scope() as db2:
            result = _dd.reconcile_navidrome_snapshot(
                db2,
                server_id,
                current_ids,
                current_album_ids=current_album_ids,
                current_artist_ids=current_artist_ids,
                dry_run=False,
                progress=_reconcile_progress,
                # Часть getAlbum могли не отдать (failed_albums): треки таких
                # альбомов не помечаем missing_since, чтобы не спрятать живые.
                mark_guard_albums=bool(failed_albums),
            )

        _progress(total, total)
        _append_log(
            run_id, "info",
            f"Сверка завершена: текущих {result.get('current', 0)}, "
            f"старых {result.get('stale', 0)}, групп {result.get('groups', 0)}, "
            f"сшито {result.get('merged', 0)}, без пары {result.get('remaining_stale', 0)}, "
            f"помечено отсутствующими {result.get('marked_missing', 0)}, "
            f"возвращено в выдачу {result.get('restored_present', 0)}, "
            f"удалено альбомов {result.get('deleted_albums', 0)}, "
            f"артистов {result.get('deleted_artists', 0)}",
        )
        _finish_run(run_id, "success")
        return {"status": "success", **result}
    except Exception as e:  # noqa: BLE001
        if "Отменено пользователем" in str(e) or _is_cancelled(run_id):
            reason = _cancel_reason(run_id)
            _append_log(run_id, "warn", f"Сверка остановлена: {reason}")
            return {"status": "failure", "error": reason}
        logger.exception("navidrome_reconcile failed: {}", e)
        _detail = _err_text(e)
        _append_log(run_id, "error", _detail)
        _finish_run(run_id, "failure", _detail)
        return {"status": "failure", "error": _detail}


def recannonicalize_job(run_id: str, *args, **kwargs) -> dict:
    """Фоновый перелив локальных дублей в Navidrome-треки.

    Каждая группа сливается отдельным commit'ом внутри
    ``dedup.recannonicalize``: задачу можно отменить или прервать, уже
    слитые пары остаются в БД, а повторный запуск доберёт остаток (они
    больше не попадут в план). Прогресс и логи идут в ScanRun.

    0.5.20: ``dry_run=True`` — фоновый «Показать план» (фаза
    ``recanonicalize_plan``): read-only проход по всей библиотеке с этапами
    candidates → plan → paths → done; готовый план кладётся в
    ``ScanRun.metadata_extra['result']`` (его читает веб через
    ``GET /api/scan/runs/{id}``), ничего в БД не меняется.
    """
    from app.services import dedup as _dedup

    dry_run = bool(kwargs.get("dry_run", False))
    _append_log(
        run_id, "info",
        ("Построение плана перелива (только чтение) запущено" if dry_run
         else "Перелив дублей в Navidrome запущен"),
    )
    last_log = {"done": 0, "at": time.monotonic()}
    last_stage = {"name": ""}
    plan_steps = {
        "candidates": (1, "Поиск кандидатов по библиотеке…"),
        "plan": (2, "Считаю пары для перелива…"),
        "paths": (3, "Ищу дубли по одинаковому пути…"),
        "done": (4, "План готов"),
    }

    def _progress(stage: str, done: int, total: int) -> None:
        if dry_run:
            step, title = plan_steps.get(stage, (None, ""))
            if step is None:
                return
            try:
                with session_scope() as db:
                    r = db.get(ScanRun, run_id)
                    if r is not None:
                        r.total_items = len(plan_steps)
                        r.processed_items = step
            except Exception:
                pass
            if last_stage["name"] != stage:
                last_stage["name"] = stage
                _append_log(run_id, "info", title)
            return
        try:
            with session_scope() as db:
                r = db.get(ScanRun, run_id)
                if r is not None:
                    r.total_items = int(total or 0)
                    r.processed_items = int(done or 0)
        except Exception:
            pass
        if stage == "plan":
            last_log["at"] = time.monotonic()
            _append_log(run_id, "info", f"План готов: к переливу {int(total or 0)} треков")
        elif stage == "merge":
            now = time.monotonic()
            if (
                done >= total
                or done - last_log["done"] >= 500
                or now - last_log["at"] >= 60.0
            ):
                if done != last_log["done"] or done >= total:
                    last_log["done"] = done
                    last_log["at"] = now
                    _append_log(run_id, "info", f"Перелив: {done} / {total} треков")

    try:
        with session_scope() as db:
            try:
                from app.db.database import allow_long_statements

                allow_long_statements(db, 600000)
            except Exception:
                pass
            res = _dedup.recannonicalize(
                db,
                dry_run=dry_run,
                progress=_progress,
                should_stop=lambda: _is_cancelled(run_id),
            )
        if dry_run:
            stopped = bool(res.get("stopped"))
            if stopped:
                _append_log(run_id, "warn", "Построение плана остановлено")
                _finish_run(run_id, "partial", "Остановлено до завершения")
                return {"status": "partial", **res}
            try:
                with session_scope() as db:
                    r = db.get(ScanRun, run_id)
                    if r is not None:
                        r.metadata_extra = dict(r.metadata_extra or {}) | {
                            "result": res, "dry_run": True,
                        }
            except Exception:
                pass
            _append_log(
                run_id, "info",
                f"План готов: групп {int(res.get('groups', 0) or 0)}, "
                f"слить треков {int(res.get('tracks_to_merge', 0) or 0)}, "
                f"перенести фич {int(res.get('features_to_move', 0) or 0)}, "
                f"требует решения {int(res.get('needs_review', 0) or 0)}, "
                f"сирот {int(res.get('local_orphans', 0) or 0)}",
            )
            _finish_run(run_id, "success")
            return {"status": "success", **res}
        try:
            from app.api.library import invalidate_moods_cache

            invalidate_moods_cache()
        except Exception:
            pass
        # Перелив меняет число локальных строк/каталог — сбрасываем кэш
        # тяжёлых read-only отчётов (overview/source-report/health).
        try:
            from app.api.library import invalidate_read_caches

            invalidate_read_caches()
        except Exception:
            pass
        failed = int(res.get("failed", 0) or 0)
        stopped = bool(res.get("stopped"))
        summary = {
            "groups": int(res.get("groups", 0) or 0),
            "groups_done": int(res.get("groups_done", 0) or 0),
            "tracks_to_merge": int(res.get("tracks_to_merge", 0) or 0),
            "tracks_merged": int(res.get("tracks_merged", 0) or 0),
            "features_moved": int(res.get("features_moved", 0) or 0),
            "failed": failed,
            "stopped": stopped,
        }
        try:
            with session_scope() as db:
                r = db.get(ScanRun, run_id)
                if r is not None:
                    r.metadata_extra = dict(r.metadata_extra or {}) | {"result": summary}
        except Exception:
            pass
        _append_log(
            run_id, "info",
            f"Перелив завершён: сшито {summary['tracks_merged']} треков, "
            f"перенесено фич {summary['features_moved']}, ошибок {failed}"
            + (", остановлен до завершения" if stopped else ""),
        )
        if stopped:
            status, error = "partial", "Остановлено до завершения"
        elif failed:
            status, error = "partial", f"Не удалось слить групп: {failed}"
        else:
            status, error = "success", None
        _finish_run(run_id, status, error)
        return {"status": status, **res}
    except Exception as e:  # noqa: BLE001
        if _is_cancelled(run_id):
            reason = _cancel_reason(run_id)
            _append_log(run_id, "warn", f"Перелив остановлен: {reason}")
            return {"status": "failure", "error": reason}
        logger.exception("recannonicalize_job failed: {}", e)
        detail = _err_text(e)
        _append_log(run_id, "error", f"Перелив упал: {detail}")
        _finish_run(run_id, "failure", detail)
        return {"status": "failure", "error": detail}


def sonic_analysis(run_id: str, *args, **kwargs) -> dict:
    """Настоящий sonic-анализ: читает реальные аудиофайлы и считает признаки.

    Источник: локальный файл (``track.path`` / ``MUSIC_DIR``) либо стрим
    из Navidrome через Subsonic ``download``. Движок — librosa; если её нет,
    задача честно падает с объяснением, а не пишет случайные числа.
    По умолчанию обрабатывает до ``analysis_max_tracks_per_run``
    непроанализированных треков (повторные запуски продолжают).
    Kwargs: ``force=True`` — пересчитать всё, ``limit=N`` — взять N треков.
    """
    from app.core.config import get_settings
    from app.services import audio_analysis as aa
    from app.services.content_guard import music_only_filter as _music_only

    force = bool(kwargs.get("force", False))
    try:
        settings = get_settings()
        sample_seconds = int(settings.analysis_sample_seconds or 90)
        default_limit = int(settings.analysis_max_tracks_per_run or 0)
        music_dir = settings.music_dir or os.getenv("MUSIC_DIR", "")
        per_track_timeout = int(getattr(settings, "analysis_per_track_timeout_sec", 300) or 300)
        max_duration = int(getattr(settings, "analysis_max_duration_sec", 600) or 600)
        job_timeout = max(1200, int(getattr(settings, "analysis_job_timeout_sec", 1800) or 1800))
        auto_continue = bool(getattr(settings, "analysis_auto_continue", True))
    except Exception:
        sample_seconds, default_limit, music_dir = 90, 0, os.getenv("MUSIC_DIR", "")
        per_track_timeout, auto_continue = 180, True
        max_duration, job_timeout = 600, 1800
    try:
        from app.services import automation as _auto_flags_svc

        _auto_flags = _auto_flags_svc.get_flags()
    except Exception:
        _auto_flags = {"analysis_fetch_lyrics": True, "analysis_ai_mood": True}
    _auto_fetch = bool(_auto_flags.get("analysis_fetch_lyrics", True))
    _auto_ai = bool(_auto_flags.get("analysis_ai_mood", True))
    # limit из API: 0 = «пачками, но всю библиотеку». chunk — размер одной пачки.
    requested = kwargs.get("limit", None)
    if requested is not None and int(requested or 0) > 0:
        chunk_size = int(requested)
        do_all = False  # явный limit — только N штук
    else:
        # 0/None: берём из настроек; 0 там значит «вся библиотека», пачками по 100.
        # Пачка 100: job ограничен analysis_job_timeout_sec=600 — зависшие треки
        # режутся per-track таймаутом и skip_long_track, остаток добирают
        # автопродолжение/сторож.
        if default_limit and int(default_limit) > 0:
            chunk_size = int(default_limit)
        else:
            chunk_size = 100
        do_all = True

    # RQ жёстко убивает job по job_timeout. Не берём чанк, который заведомо
    # не успеет: ориентир ~20с на трек (с запасом к реальным ~10-15с).
    chunk_size = max(5, min(int(chunk_size), max(5, int(job_timeout) // 20)))

    try:
        import librosa  # noqa: F401
    except Exception:
        msg = (
            "librosa не установлена — sonic-анализ невозможен. "
            "Docker-образ backend уже включает ML-зависимости; "
            "для локального запуска: pip install -r requirements.txt"
        )
        _append_log(run_id, "error", msg)
        _finish_run(run_id, "failure", msg)
        return {"status": "failure", "error": msg}

    _append_log(
        run_id, "info",
        f"Sonic-анализ запущен (движок {aa.ANALYZER_VERSION}, "
        f"3 куска по {sample_seconds // 3}с{', force' if force else ''})",
    )
    try:
        # общий счётчик для всего прогона
        with session_scope() as db:
            run = db.get(ScanRun, run_id)
            if not run:
                return {"status": "no run"}
            q0 = db.query(Track).outerjoin(TrackFeatures, TrackFeatures.track_id == Track.id)
            q0 = q0.filter(_music_only(Track))
            if not force:
                q0 = q0.filter(TrackFeatures.track_id.is_(None))
            total_pending_initial = q0.count()
            run.total_items = total_pending_initial if do_all else min(total_pending_initial, chunk_size)
            run.processed_items = 0

        with session_scope() as db:
            try:
                from app.services.media_server import get_media_server_config

                cfg: dict = dict(get_media_server_config(db))
            except Exception as e:
                logger.warning("get_media_server_config failed: {}", e)
                cfg = {}

        ok = fail = n_local = n_stream = total_processed = 0
        n_lyr = n_lyr_ai = 0
        while True:
            # берём следующую пачку непроанализированных
            with session_scope() as db:
                q = db.query(Track).outerjoin(TrackFeatures, TrackFeatures.track_id == Track.id)
                q = q.filter(_music_only(Track))
                if not force:
                    q = q.filter(TrackFeatures.track_id.is_(None))
                q = q.order_by(Track.created_at.asc())
                batch = q.limit(chunk_size).all()
                todo_data = [
                    (t.id, t.external_id, t.path, t.suffix, t.duration_sec, t.title, t.artist_name,
                     t.size_bytes, t.bitrate)
                    for t in batch
                ]
                if not todo_data:
                    break
                # если делаем всю библиотеку — total остаётся исходным, иначе это один chunk
                if do_all:
                    run2 = db.get(ScanRun, run_id)
                    if run2 and run2.total_items < total_pending_initial:
                        run2.total_items = total_pending_initial

            for tid, ext_id, tpath, suffix, dur, title, artist, size_b, bitrate in todo_data:
                if _is_cancelled(run_id):
                    _reason = _cancel_reason(run_id)
                    _append_log(run_id, "warn", f"Остановлено ({_reason}) на {total_processed}/{total_pending_initial}")
                    return {"status": "failure", "error": _reason, "ok": ok, "failed": fail}
                tmp_to_clean: Path | None = None
                try:
                    # Видно в docker logs даже если трек зависнет (в БД пишем только итог/ошибки, чтобы не спамить 150k строк)
                    logger.info("Анализ: {} — {} ({})", artist, title, tid)
                    t0 = time.monotonic()

                    def _do_one():
                        _tmp: Path | None = None
                        # Прескип по известному размеру — не качаем гигантов
                        # (сборники/миксы), лимит тот же, что у стрима.
                        try:
                            _lim = int(aa.MAX_DOWNLOAD_MB) * 1024 * 1024
                            if size_b and int(size_b) > _lim:
                                raise RuntimeError(
                                    f"Файл больше лимита {aa.MAX_DOWNLOAD_MB} МБ "
                                    f"({int(size_b) // 1048576} МБ по базе — пропуск без скачивания)")
                            if not size_b and bitrate and dur:
                                _est = int(bitrate) * 1000 // 8 * int(dur)
                                if _est > _lim * 2:
                                    raise RuntimeError(
                                        f"Оценка размера ~{_est // 1048576} МБ > лимита — пропуск без скачивания")
                            # Жёсткий фильтр длинных треков — до скачивания/декодирования:
                            # миксы/сборники >10 мин жгут CPU (висели до 7200с).
                            if dur and max_duration > 0 and int(dur) > max_duration:
                                raise RuntimeError(
                                    f"skip_long_track: длительность {int(dur)}с "
                                    f"> лимита {max_duration}с — пропуск без анализа")
                        except RuntimeError:
                            raise
                        except Exception:
                            pass
                        _local = aa.resolve_local_file(tpath, music_dir)
                        if _local is not None:
                            return ("local", _local, None, aa.analyze_file(_local, sample_seconds=sample_seconds, track_duration_sec=dur))
                        if not ext_id:
                            raise RuntimeError("нет external_id и нет локального файла")
                        if str(ext_id).startswith("disk:"):
                            raise RuntimeError(f"локальный файл не найден: {tpath} (проверьте MUSIC_DIR/volumes)")
                        _src = aa.download_from_navidrome(
                            ext_id, cfg,
                            title=title,
                            artist=artist,
                            duration_sec=dur,
                            on_id_resolved=_remember_resolved_navidrome_id,
                        )
                        _tmp = Path(_src)
                        try:
                            _feats = aa.analyze_file(_src, sample_seconds=sample_seconds, track_duration_sec=dur)
                        except Exception:
                            try:
                                _tmp.unlink(missing_ok=True)
                            except OSError:
                                pass
                            raise
                        return ("stream", _src, _tmp, _feats)

                    import concurrent.futures as _fut

                    _ex = _fut.ThreadPoolExecutor(max_workers=1)
                    try:
                        _fut_obj = _ex.submit(_do_one)
                        try:
                            kind, src, _tmp_got, feats = _fut_obj.result(timeout=per_track_timeout)
                        except _fut.TimeoutError:
                            fail += 1
                            total_processed += 1
                            _append_log(run_id, "warn", f"Пропущен зависший (>{per_track_timeout}с): {artist} — {title}")
                            logger.warning("Skip slow track >{}s: {} — {}", per_track_timeout, artist, title)
                            try:
                                with session_scope() as db:
                                    f = db.get(TrackFeatures, tid)
                                    if f is None:
                                        f = TrackFeatures(track_id=tid)
                                        db.add(f)
                                    f.skip_reason = "timeout"
                                    f.analyzed_at = datetime.utcnow()
                                    run = db.get(ScanRun, run_id)
                                    if run:
                                        run.processed_items = total_processed
                            except Exception:
                                pass
                            try:
                                _ex.shutdown(wait=False, cancel_futures=True)
                            except Exception:
                                pass
                            if total_processed % 25 == 0:
                                _append_log(run_id, "info", f"Обработано {total_processed}/{total_pending_initial} (ок: {ok}, ошибок: {fail}, пачка {chunk_size})")
                            continue
                    finally:
                        # зависший поток librosa может ещё жить в фоне — следующий трек всё равно пойдёт;
                        # shutdown(wait=False) чтобы не ждать его здесь
                        try:
                            _ex.shutdown(wait=False, cancel_futures=True)
                        except Exception:
                            pass
                    if _tmp_got is not None:
                        tmp_to_clean = _tmp_got
                    if kind == "local":
                        n_local += 1
                    else:
                        n_stream += 1
                        tmp_to_clean = _tmp_got
                    with session_scope() as db:
                        f = db.get(TrackFeatures, tid)
                        if f is None:
                            f = TrackFeatures(track_id=tid)
                            db.add(f)
                        f.tempo_bpm = feats["tempo_bpm"]
                        f.key_name = feats["key_name"]
                        f.scale = feats["scale"]
                        f.energy = feats["energy"]
                        f.danceability = feats["danceability"]
                        f.valence = feats["valence"]
                        f.arousal = feats["arousal"]
                        f.loudness_db = feats["loudness_db"]
                        f.spectral_centroid = feats["spectral_centroid"]
                        f.spectral_rolloff = feats["spectral_rolloff"]
                        f.zero_crossing_rate = feats["zero_crossing_rate"]
                        f.mfcc_summary = feats["mfcc_summary"]
                        f.chroma_summary = feats["chroma_summary"]
                        f.mood_vector = feats["mood_vector"]
                        f.mood_labels = feats["mood_labels"]
                        f.skip_reason = None
                        f.analyzed_at = datetime.utcnow()
                        if feats.get("duration_sec") and not dur:
                            t = db.get(Track, tid)
                            if t is not None:
                                t.duration_sec = feats["duration_sec"]
                        run = db.get(ScanRun, run_id)
                        if run:
                            run.processed_items = total_processed + 1
                    # --- MUTAGEN_WRITEBACK: тихо пишем mood/genre/key/bpm в файл, если включен ---
                    try:
                        from app.core.config import get_settings as _gs

                        s = _gs()
                        _local_for_tags = src if kind == "local" else None
                        if s.mutagen_writeback and _local_for_tags is not None:
                            # только локальные файлы, только если rw
                            _write_mood_tags(Path(_local_for_tags), feats, backup=s.mutagen_writeback_backup)
                    except Exception as _e:
                        logger.warning("mutagen writeback failed for {}: {}", src, _e)
                    # --- AUTO-LYRICS: текст (+AI-настроение) сразу (тумблеры automation) ---
                    try:
                        if _auto_fetch:
                            _lr = _auto_lyrics_for_track(str(tid), with_ai=_auto_ai)
                            if _lr == "lyrics+ai":
                                n_lyr_ai += 1
                            elif _lr == "lyrics":
                                n_lyr += 1
                    except Exception:
                        pass
                    # --- AUDIO-EMB (opt-in, динозавр-friendly): best-effort, не роняет анализ ---
                    try:
                        from app.services.clap import get_audio_embedding as _gae
                        from app.services.clap import is_audio_available as _iaa

                        if _iaa():
                            _vec = _gae(src)
                            if _vec:
                                with session_scope() as _db2:
                                    _have = _db2.get(TrackEmbedding, (str(tid), "clap_audio"))
                                    if _have is None:
                                        import numpy as _np2

                                        _db2.add(TrackEmbedding(
                                            track_id=str(tid), model="clap_audio",
                                            dim=len(_vec),
                                            vector=_np2.array(_vec, dtype=_np2.float32).tobytes(),
                                        ))
                    except Exception as _e:
                        logger.warning("audio-emb skip for {}: {}", tid, _e)
                    ok += 1
                    try:
                        _dt = time.monotonic() - t0
                        if _dt > 30:
                            logger.info("Долго: {} — {} за {:.0f}с", artist, title, _dt)
                    except Exception:
                        pass
                except Exception as e:  # noqa: BLE001
                    fail += 1
                    err = str(e)
                    _append_log(run_id, "warn", f"Не проанализирован: {artist} — {title}: {e}")
                    # Постоянные пропуски помечаем в TrackFeatures, иначе трек
                    # вечно остаётся без features и воркер крутит его по кругу.
                    _permanent = (
                        "skip_long_track" in err
                        or "Файл больше лимита" in err
                        or "Оценка размера" in err
                        or "нет external_id и нет локального файла" in err
                        or "локальный файл не найден" in err
                    )
                    if _permanent:
                        _reason = "long_track" if "skip_long_track" in err else "unavailable"
                        if "Файл больше лимита" in err or "Оценка размера" in err:
                            _reason = "too_large"
                        try:
                            with session_scope() as db:
                                f = db.get(TrackFeatures, tid)
                                if f is None:
                                    f = TrackFeatures(track_id=tid)
                                    db.add(f)
                                f.skip_reason = _reason
                                f.analyzed_at = datetime.utcnow()
                        except Exception as _se:
                            logger.warning("Не удалось пометить skip для {}: {}", tid, _se)
                finally:
                    if tmp_to_clean is not None:
                        try:
                            tmp_to_clean.unlink(missing_ok=True)
                        except OSError:
                            pass
                total_processed += 1
                try:
                    with session_scope() as db:
                        run = db.get(ScanRun, run_id)
                        if run:
                            run.processed_items = total_processed
                except Exception:
                    pass
                if total_processed % 25 == 0:
                    _append_log(run_id, "info", f"Обработано {total_processed}/{total_pending_initial} (ок: {ok}, ошибок: {fail}, пачка {chunk_size})")
            # Один job = один чанк. RQ жёстко убивает job по job_timeout,
            # поэтому «while True по всей библиотеке» не доживает до
            # автопродолжения. Остаток ставит chain ниже.
            break

        with session_scope() as db:
            q = db.query(Track).outerjoin(TrackFeatures, TrackFeatures.track_id == Track.id)
            if not force:
                q = q.filter(TrackFeatures.track_id.is_(None))
            remaining = q.count()
        summary = f"Готово — ок: {ok}, ошибок: {fail} (локальные файлы: {n_local}, стрим из Navidrome: {n_stream})."
        if n_lyr or n_lyr_ai:
            summary += f" Тексты следом: {n_lyr_ai} с AI-настроением, {n_lyr} только текст."
        if remaining > 0:
            if do_all and auto_continue:
                summary += f" Осталось {remaining} — ставлю следующую пачку."
            else:
                summary += f" Осталось без анализа: {remaining}."
        else:
            summary += " Вся библиотека проанализирована."
        _append_log(run_id, "info", summary)
        _finish_run(run_id, "success")
        # Автопродолжение: один job = один чанк, дальше ставим следующий сам (ночь переживает таймауты)
        if remaining > 0 and do_all and auto_continue:
            try:
                from app.services.queue import enqueue as _enq

                with session_scope() as db:
                    _run = db.get(ScanRun, run_id)
                    _srv_id = str(_run.server_id) if _run and _run.server_id else None
                    _new_id = str(uuid.uuid4())
                    if _srv_id:
                        db.add(ScanRun(id=_new_id, server_id=_srv_id, phase="analysis",
                                       status="running", total_items=remaining, processed_items=0,
                                       started_at=datetime.utcnow(),
                                       # 0.5.20: цепочка — иначе каждый чанк по 10 треков
                                       # висел в истории отдельной строкой «Sonic-анализ 10/10».
                                       metadata_extra={"chained_from": str(run_id),
                                                       "job_kwargs": {"force": force, "limit": 0}}))
                _job = _enq(sonic_analysis, _new_id, job_timeout=job_timeout, force=force, limit=0)
                with session_scope() as db:
                    _nr = db.get(ScanRun, _new_id)
                    if _nr is not None:
                        try:
                            _nr.metadata_extra = dict(_nr.metadata_extra or {}) | {"job_id": _job}
                        except Exception:
                            _nr.metadata_extra = {"job_id": _job, "chained_from": str(run_id)}
                        db.add(ScanLog(id=str(uuid.uuid4()), run_id=_new_id, level="info",
                                       message=f"Автопродолжение анализа: осталось {remaining} (job {_job})"))
                _append_log(run_id, "info", f"Поставлен следующий чанк: осталось {remaining} (run {_new_id[:8]})")
            except Exception as _ce:  # noqa: BLE001
                logger.warning("analysis auto-continue failed: {}", _ce)
                _append_log(run_id, "warn", f"Автопродолжение не встало: {_ce}")
        return {"status": "success", "ok": ok, "failed": fail, "remaining": remaining, "total": total_pending_initial,
                "lyrics": n_lyr, "lyrics_ai": n_lyr_ai}
    except Exception as e:  # noqa: BLE001
        logger.exception("sonic_analysis failed: {}", e)
        _append_log(run_id, "error", str(e))
        _finish_run(run_id, "failure", str(e))
        # Даже если RQ убил job по timeout — пробуем продолжить остаток новым job'ом
        try:
            _msg = str(e)
            if do_all and auto_continue and ("timeout" in _msg.lower() or "exceeded" in _msg.lower()):
                from app.services.queue import enqueue as _enq2

                with session_scope() as db:
                    _run = db.get(ScanRun, run_id)
                    _srv_id = str(_run.server_id) if _run and _run.server_id else None
                    _new_id = str(uuid.uuid4())
                    if _srv_id:
                        db.add(ScanRun(id=_new_id, server_id=_srv_id, phase="analysis",
                                       status="running", total_items=0, processed_items=0,
                                       started_at=datetime.utcnow(),
                                       metadata_extra={"chained_from": str(run_id),
                                                       "job_kwargs": {"force": force, "limit": 0}}))
                _job = _enq2(sonic_analysis, _new_id, job_timeout=job_timeout, force=force, limit=0)
                _append_log(_new_id, "info", f"Перезапуск после таймаута (прошлый run {run_id[:8]}, job {_job})")
        except Exception as _ce2:  # noqa: BLE001
            logger.warning("analysis resume-after-timeout failed: {}", _ce2)
        return {"status": "failure", "error": str(e)}


def lyrics_fetch(run_id: str, *args, **kwargs) -> dict:
    """Тянет тексты с LRCLIB и анализирует настроение через AI.

    Берёт треки БЕЗ текстов (до 2000 за прогон), сеть — вне транзакций.
    Остаток показывается в итоге — повторные запуски продолжают.
    """
    _append_log(run_id, "info", "Загрузка текстов (LRCLIB) — беру треки без текстов")
    try:
        with session_scope() as db:
            run = db.get(ScanRun, run_id)
            # только треки без lrclib-текста
            have = db.query(Lyrics.track_id).filter(Lyrics.provider == "lrclib").subquery()
            # Охват — вся база (раньше только run.server_id, диск выпадал).
            todo_q = (
                db.query(Track)
                .filter(
                    Track.artist_name.isnot(None),
                    Track.title.isnot(None),
                    ~Track.id.in_(db.query(have.c.track_id)),
                )
                .order_by(Track.created_at.asc())
                .limit(2000)
            )
            todo_data = [
                (t.id, t.artist_name, t.title, t.album_name, t.duration_sec) for t in todo_q.all()
            ]
            run.total_items = len(todo_data)
            run.processed_items = 0
        if not todo_data:
            _append_log(run_id, "info", "Все треки уже с текстами — делать нечего")
            _finish_run(run_id, "success")
            return {"status": "success", "fetched": 0, "analyzed": 0, "skipped": 0, "remaining": 0}

        fetched = analyzed = skipped = 0
        for i, (tid, artist, title, album, dur) in enumerate(todo_data):
            if _is_cancelled(run_id):
                _append_log(run_id, "warn", f"Остановлено пользователем на {i}/{len(todo_data)}")
                return {"status": "failure", "error": "Отменено пользователем",
                        "fetched": fetched, "analyzed": analyzed, "skipped": skipped}
            # сеть вне транзакции
            result = lyrics_svc.fetch(artist=artist or "", title=title or "", album=album, duration_sec=dur)
            with session_scope() as db:
                run = db.get(ScanRun, run_id)
                if run:
                    run.processed_items = i + 1
                if not result or not result.get("text"):
                    _append_log(run_id, "warn", f"Текст не найден: {artist} — {title}")
                    skipped += 1
                    continue
                # защита от дубля (уникальный ключ track_id+provider)
                exists2 = db.query(Lyrics).filter(Lyrics.track_id == tid, Lyrics.provider == "lrclib").first()
                if exists2:
                    skipped += 1
                    continue
                try:
                    db.add(
                        Lyrics(
                            track_id=tid,
                            provider="lrclib",
                            text=result["text"],
                            synced=result.get("synced"),
                            language=result.get("language"),
                            source_url=result.get("source_url"),
                        )
                    )
                    db.flush()
                except Exception as e:
                    db.rollback()
                    _append_log(run_id, "warn", f"Дубль текста пропущен: {artist} — {title}: {e}")
                    skipped += 1
                    continue
                fetched += 1
                # AI анализ тоже вне долгой транзакции, но запись — внутри
                try:
                    ai_result = lyrics_ai.analyze(result["text"])
                except Exception:
                    ai_result = None
                if ai_result:
                    f = db.get(TrackFeatures, tid)
                    if f is None:
                        f = TrackFeatures(track_id=tid)
                        db.add(f)
                    if "valence" in ai_result:
                        try:
                            f.valence = float(ai_result["valence"])
                        except Exception:
                            pass
                    if "arousal" in ai_result:
                        try:
                            f.arousal = float(ai_result["arousal"])
                        except Exception:
                            pass
                    if "energy" in ai_result:
                        try:
                            f.energy = float(ai_result["energy"])
                        except Exception:
                            pass
                    moods = (f.mood_labels or []) + ai_result.get("moods", [])
                    f.mood_labels = list(dict.fromkeys([s for s in (str(m).strip().lower() for m in moods) if s]))[:8]
                    mv = dict(f.mood_vector or {})
                    mv["ai_sentiment"] = ai_result.get("sentiment", "neutral")
                    mv["ai_language"] = ai_result.get("language", "")
                    mv["ai_themes"] = ai_result.get("themes", [])
                    f.mood_vector = mv
                    analyzed += 1
            time.sleep(0.02)

        _append_log(
            run_id,
            "info",
            f"Загружено: {fetched}, проанализировано AI: {analyzed}, пропущено: {skipped}",
        )
        with session_scope() as db:
            have2 = db.query(Lyrics.track_id).filter(Lyrics.provider == "lrclib").subquery()
            remaining = (
                db.query(Track)
                .filter(
                    ~Track.id.in_(db.query(have2.c.track_id)),
                )
                .count()
            )
        if remaining > 0:
            _append_log(run_id, "info", f"Осталось без текстов: {remaining} — запустите загрузку текстов ещё раз")
        _finish_run(run_id, "success")
        return {"status": "success", "fetched": fetched, "analyzed": analyzed, "skipped": skipped, "remaining": remaining}
    except Exception as e:  # noqa: BLE001
        logger.exception("lyrics_fetch failed: {}", e)
        _append_log(run_id, "error", str(e))
        _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def lyrics_fetch_one(track_id: str) -> dict:
    """Загрузка текста для одного трека (кнопка на странице трека)."""
    with session_scope() as db:
        t = db.get(Track, track_id)
        if not t:
            return {"status": "failure", "error": "track not found"}
        artist, title, album, dur = t.artist_name, t.title, t.album_name, t.duration_sec
    result = lyrics_svc.fetch(artist=artist or "", title=title or "", album=album, duration_sec=dur)
    if not result or not result.get("text"):
        return {"status": "failure", "error": "Текст не найден в LRCLIB"}
    with session_scope() as db:
        exists = db.query(Lyrics).filter(Lyrics.track_id == track_id, Lyrics.provider == "lrclib").first()
        if not exists:
            db.add(Lyrics(track_id=track_id, provider="lrclib", text=result["text"],
                          synced=result.get("synced"), language=result.get("language"),
                          source_url=result.get("source_url")))
        try:
            ai_result = lyrics_ai.analyze(result["text"])
        except Exception:
            ai_result = None
        if ai_result:
            f = db.get(TrackFeatures, track_id)
            if f is None:
                f = TrackFeatures(track_id=track_id)
                db.add(f)
            # Акустические оси уже посчитаны librosa — AI их не затирает.
            for k in ("valence", "arousal", "energy"):
                if k in ai_result and getattr(f, k, None) is None:
                    try:
                        setattr(f, k, float(ai_result[k]))
                    except Exception:
                        pass
            moods = (f.mood_labels or []) + ai_result.get("moods", [])
            f.mood_labels = list(dict.fromkeys([s for s in (str(m).strip().lower() for m in moods) if s]))[:8]
    return {"status": "success", "track_id": track_id, "ai_analyzed": bool(ai_result)}


def _auto_lyrics_for_track(tid: str, with_ai: bool = True) -> str:
    """Автоподтяжка текста (+ опционально AI-настроения) после sonic-анализа.

    Best-effort: никогда не валит анализ. Акустические valence/arousal/energy
    AI-сентиментом НЕ перезаписываем — только добираем текст, moods и ai_* ключи.
    Тумблеры проверяет вызывающий (флаги читаются раз за прогон).
    Возвращает: 'lyrics+ai' | 'lyrics' | 'none' | 'skip'.
    """
    try:
        with session_scope() as db:
            if db.query(Lyrics).filter(Lyrics.track_id == tid, Lyrics.provider == "lrclib").first():
                return "skip"
            t = db.get(Track, tid)
            if not t:
                return "none"
            artist, title, album, dur = t.artist_name, t.title, t.album_name, t.duration_sec
        res = lyrics_svc.fetch(artist=artist or "", title=title or "", album=album, duration_sec=dur)
        if not res or not res.get("text"):
            return "none"
        ai_res = None
        if with_ai:
            try:
                ai_res = lyrics_ai.analyze(res["text"])
            except Exception:
                ai_res = None
        with session_scope() as db:
            if not db.query(Lyrics).filter(Lyrics.track_id == tid, Lyrics.provider == "lrclib").first():
                db.add(Lyrics(track_id=tid, provider="lrclib", text=res["text"],
                              synced=res.get("synced"), language=res.get("language"),
                              source_url=res.get("source_url")))
            if ai_res:
                f = db.get(TrackFeatures, tid)
                if f is None:
                    f = TrackFeatures(track_id=tid)
                    db.add(f)
                moods = (f.mood_labels or []) + ai_res.get("moods", [])
                f.mood_labels = list(dict.fromkeys([s for s in (str(m).strip().lower() for m in moods) if s]))[:8]
                mv = dict(f.mood_vector or {})
                if ai_res.get("sentiment"):
                    mv["ai_sentiment"] = ai_res["sentiment"]
                if ai_res.get("language"):
                    mv["ai_language"] = ai_res["language"]
                if ai_res.get("themes"):
                    mv["ai_themes"] = ai_res["themes"]
                f.mood_vector = mv
            db.commit()
        return "lyrics+ai" if ai_res else "lyrics"
    except Exception as e:  # noqa: BLE001
        logger.warning("auto lyrics failed for {}: {}", tid, e)
        return "none"


def analyze_single(run_id: str, track_id: str) -> dict:
    """Sonic-анализ одного трека (кнопка на странице трека)."""
    from app.core.config import get_settings
    from app.services import audio_analysis as aa

    try:
        import librosa  # noqa: F401
    except Exception:
        msg = "librosa не установлена — пересоберите backend-образ"
        _append_log(run_id, "error", msg)
        _finish_run(run_id, "failure", msg)
        return {"status": "failure", "error": msg}
    try:
        settings = get_settings()
        sample_seconds = int(settings.analysis_sample_seconds or 90)
        music_dir = settings.music_dir or os.getenv("MUSIC_DIR", "")
    except Exception:
        sample_seconds, music_dir = 90, os.getenv("MUSIC_DIR", "")
    with session_scope() as db:
        run = db.get(ScanRun, run_id)
        if run:
            run.total_items = 1
            run.processed_items = 0
        t = db.get(Track, track_id)
        if not t:
            _finish_run(run_id, "failure", "track not found")
            return {"status": "failure", "error": "track not found"}
        ext_id, tpath, dur = t.external_id, t.path, t.duration_sec
        label = f"{t.artist_name} — {t.title}"
        try:
            from app.services.media_server import get_media_server_config

            cfg = dict(get_media_server_config(db))
        except Exception:
            cfg = {}
    _append_log(run_id, "info", f"Анализирую: {label}")
    tmp_to_clean: Path | None = None
    try:
        local_path = aa.resolve_local_file(tpath, music_dir)
        if local_path is not None:
            src = local_path
        else:
            if not ext_id or ext_id.startswith("disk:"):
                raise RuntimeError("Локальный файл не найден (проверьте MUSIC_DIR/volumes)")
            src = aa.download_from_navidrome(
                ext_id, cfg,
                title=t.title or "",
                artist=t.artist_name or "",
                album=t.album_name or "",
                duration_sec=dur,
                on_id_resolved=_remember_resolved_navidrome_id,
            )
            tmp_to_clean = Path(src)
        feats = aa.analyze_file(src, sample_seconds=sample_seconds, track_duration_sec=dur)
        with session_scope() as db:
            f = db.get(TrackFeatures, track_id)
            if f is None:
                f = TrackFeatures(track_id=track_id)
                db.add(f)
            for k in ("tempo_bpm", "key_name", "scale", "energy", "danceability",
                      "valence", "arousal", "loudness_db", "spectral_centroid",
                      "spectral_rolloff", "zero_crossing_rate", "mfcc_summary",
                      "chroma_summary", "mood_vector", "mood_labels"):
                setattr(f, k, feats.get(k))
            f.skip_reason = None
            f.analyzed_at = datetime.utcnow()
            run = db.get(ScanRun, run_id)
            if run:
                run.processed_items = 1
        _append_log(run_id, "info", f"Готово: {label} — tempo {feats.get('tempo_bpm')}, key {feats.get('key_name')}")
        _lr = "skip"
        try:
            from app.services import automation as _auto3

            _flags3 = _auto3.get_flags()
            if _flags3.get("analysis_fetch_lyrics", True):
                _lr = _auto_lyrics_for_track(
                    str(track_id), with_ai=bool(_flags3.get("analysis_ai_mood", True)))
                if _lr in ("lyrics", "lyrics+ai"):
                    _append_log(run_id, "info", f"Текст подтянут следом ({_lr})")
        except Exception:
            pass
        _finish_run(run_id, "success")
        return {"status": "success", "track_id": track_id, "lyrics": _lr}
    except Exception as e:  # noqa: BLE001
        _append_log(run_id, "error", str(e))
        _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}
    finally:
        if tmp_to_clean is not None:
            try:
                tmp_to_clean.unlink(missing_ok=True)
            except OSError:
                pass


def daily_playlist(playlist_id: str, *args, **kwargs) -> dict:
    """Сгенерировать/пересоздать ежедневный плейлист.
    Если на сегодня уже есть — удалить и сделать заново.
    Источник кандидатов: избранные + recently played + кластеры + genre match.
    """
    from app.core.time import local_today as _local_today
    from app.db.models import Playlist, PlaylistTrack, Favorite, PlayHistory, MediaUser

    today = _local_today()
    log_prefix = f"[daily {today.isoformat()}]"
    logger.info("{} start playlist_id={}", log_prefix, playlist_id)

    with session_scope() as db:
        # удалить прошлые авто-плейлисты за сегодня (если есть)
        old = (
            db.query(Playlist)
            .filter(
                Playlist.is_auto_generated.is_(True),
                Playlist.generated_for_date >= datetime(today.year, today.month, today.day),
            )
            .all()
        )
        for p in old:
            if str(p.id) != str(playlist_id):
                db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
                db.delete(p)

        playlist = db.get(Playlist, playlist_id)
        if not playlist:
            return {"status": "no playlist"}
        # очистим старые треки в этом плейлисте
        db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == playlist.id).delete()

        # кандидаты: все треки
        candidates = db.query(Track).all()
        if not candidates:
            logger.warning("{} no tracks in library", log_prefix)
            return {"status": "empty library"}

        # веса: favorite → boost; недавние plays → boost; хорошие признаки → boost
        scores: dict[str, float] = {}
        for t in candidates:
            s = 1.0
            if t.starred:
                s += 3.0
            s += min(t.play_count or 0, 50) * 0.05
            if t.rating:
                s += float(t.rating)
            f = db.get(TrackFeatures, t.id)
            if f:
                if f.valence is not None:
                    s += float(f.valence) * 0.5
                if f.energy is not None:
                    s += float(f.energy) * 0.3
            scores[str(t.id)] = s

        # добавим треки из плейлистов юзеров (коллаборативный сигнал)
        server_id = playlist.server_id
        for pl in (
            db.query(Playlist)
            .filter(Playlist.server_id == server_id, Playlist.is_auto_generated.is_(False))
            .all()
        ):
            for pt in db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == pl.id).all():
                key = str(pt.track_id)
                scores[key] = scores.get(key, 1.0) + 0.4

        # cold-start: если совсем пусто, подмешаем recently played
        if not scores:
            for t in candidates[:30]:
                scores[str(t.id)] = 1.0

        # итог: top-30 по score, перемешаем чтобы не было скучно
        ordered = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        top = [tid for tid, _ in ordered[:30]]
        random.shuffle(top)

        # запишем
        for pos, tid in enumerate(top):
            db.add(
                PlaylistTrack(
                    playlist_id=playlist.id,
                    track_id=tid,
                    position=pos,
                )
            )
        # пометим playlist дату
        playlist.generated_for_date = datetime.utcnow()
        playlist.is_auto_generated = True

    logger.info("{} playlist {} tracks={}", log_prefix, playlist_id, len(top))
    return {"status": "success", "playlist_id": playlist_id, "tracks": len(top)}


def cluster_build(*args, **kwargs):
    """KMeans-кластеризация по sonic-фичам (пересборка с нуля).

    k подбирается под размер библиотеки: min(50, max(4, tracks//250)).
    Без проанализированных треков — честная ошибка с подсказкой.
    """
    run_id = args[0] if args else None
    try:
        from app.services.ml import build_clusters

        with session_scope() as db:
            run = db.get(ScanRun, run_id) if run_id else None
            server_id = run.server_id if run else None
            # Кластеризуем ВСЮ базу (Navidrome + диск). server_id оставляем
            # только для совместимости сигнатуры build_clusters.
            n_tracks = db.query(Track).count()
            n_feats = (
                db.query(TrackFeatures)
                .join(Track, TrackFeatures.track_id == Track.id)
                .count()
            )
        if n_tracks == 0:
            msg = "Библиотека пуста — сначала запустите сканирование библиотеки"
            raise RuntimeError(msg)
        if n_feats < 4:
            msg = (
                f"Проанализировано треков: {n_feats} — мало для кластеризации. "
                "Запустите Sonic-анализ, затем пересоберите кластеры."
            )
            raise RuntimeError(msg)
        # адаптивное k: ~1 кластер на 250 треков, в пределах 4..50
        k = max(4, min(50, n_tracks // 250))
        _append_log(run_id, "info", f"Треков: {n_tracks}, с фичами: {n_feats} — строю {k} кластеров (KMeans)…") if run_id else None
        res = build_clusters(server_id, k=k)
        if res.get("status") != "ok":
            raise RuntimeError(str(res.get("status")))
        summary = f"Готово — кластеров: {res['clusters']}, треков в кластерах: {res['tracks_clustered']}"
        if run_id:
            _append_log(run_id, "info", summary)
            with session_scope() as db:
                run = db.get(ScanRun, run_id)
                if run:
                    run.total_items = res["tracks_clustered"]
                    run.processed_items = res["tracks_clustered"]
            _finish_run(run_id, "success")
        return {"status": "success", **res}
    except Exception as e:  # noqa: BLE001
        logger.exception("cluster_build failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def _as_pl_songs(p: dict) -> list[dict]:
    """Песни плейлиста из ответа Subsonic getPlaylists.

    Формат ответа различается между версиями: это либо список song, либо
    плейлист с вложенным entry. Принимаем оба, иначе на части Navidrome
    плейлисты импортируются пустыми — и коллаборативный сигнал не появляется.
    """
    from app.services.taste_import import _as_list

    out = _as_list(p.get("song"))
    if out:
        return out
    entry = p.get("entry")
    if isinstance(entry, list):
        return [x for x in entry if isinstance(x, dict)]
    return []


def sync_navidrome_users(server_id: str) -> dict:
    """Синхронизация пользователей из Navidrome (getUsers) в media_users."""
    import asyncio

    from app.services.navidrome.client import SubsonicClient, SubsonicAuth

    with session_scope() as db:
        from app.db.models import MediaServer
        from app.services.media_server import get_media_server_config

        cfg = get_media_server_config(db)
        server_row = db.get(MediaServer, server_id)
        url = (cfg.get("url") if cfg else "") or (server_row.url if server_row else "")
        user = (cfg.get("user") if cfg else "") or ""
        password = (cfg.get("password") if cfg else "") or ""
        api_key = ((cfg.get("token") if cfg else "") or "").strip()
        if not url or (not user and not api_key):
            return {"status": "failure", "error": "Navidrome не настроен (url/user или API key) — укажите его в Настройках → Медиа-сервер"}

        async def _fetch():
            async with SubsonicClient(url, SubsonicAuth(user=user, password=password, api_key=api_key), timeout=60.0) as client:
                return await client.get_users()

        try:
            users = asyncio.run(_fetch())
        except Exception as e:
            err = str(e)
            # getUsers требует прав администратора в Navidrome
            if "50" in err or "admin" in err.lower() or "forbidden" in err.lower() or "401" in err or "403" in err:
                return {"status": "failure",
                        "error": "Navidrome отклонил getUsers — для синхронизации нужен пользователь с правами администратора (либо добавьте пользователей вручную на странице «Пользователи»)"}
            return {"status": "failure", "error": f"getUsers failed: {e}"}

        from app.db.models import MediaUser

        added = updated = 0
        for u in users:
            ext = str(u.get("id") or u.get("username") or "")
            name = u.get("username") or ext
            if not ext:
                continue
            ex = db.query(MediaUser).filter_by(server_id=server_id, external_id=ext).first()
            if ex is None:
                db.add(MediaUser(id=str(uuid.uuid4()), server_id=server_id,
                                 external_id=ext[:128], username=str(name)[:128],
                                 is_admin=bool(u.get("adminRole"))))
                added += 1
            else:
                ex.username = str(name)[:128]
                ex.is_admin = bool(u.get("adminRole"))
                updated += 1
        db.flush()
        # Плейлисты пользователей. Раньше синк создавал только строки MediaUser,
        # поэтому коллаборативной фильтрации не на что было опираться: чужих
        # лайков Subsonic не отдаёт (getStarred2 только свои), но getPlaylists
        # принимает username и для админа возвращает чужие плейлисты.
        # Плейлистный сигнал сильнее лайка («оба сохранили трек» против
        # «оба нажали сердечко»), поэтому он и делает коллаборацию рабочей.
        pl_users = pl_stored = pl_tracks = 0
        try:
            import asyncio as _aio

            url2 = url
            auth2 = SubsonicAuth(user=user, password=password, api_key=api_key)

            async def _pl_all() -> list[dict]:
                out: list[dict] = []
                async with SubsonicClient(url2, auth2, timeout=60.0) as cl:
                    for u in users:
                        uname = str(u.get("username") or u.get("id") or "")
                        if not uname:
                            continue
                        try:
                            pls = await cl.get_playlists(uname)
                        except Exception:
                            continue
                        for p in pls:
                            out.append({"username": uname, "playlist": p})
                return out

            if users:
                all_pl = _aio.run(_pl_all())
            else:
                all_pl = []
            for rec in all_pl:
                uname = rec["username"]
                p = rec["playlist"]
                owner = db.query(MediaUser).filter_by(
                    server_id=server_id, external_id=uname).first()
                if owner is None:
                    continue
                pl_users += 1
                ext_pl_id = str(p.get("id") or "")
                if not ext_pl_id:
                    continue
                # Не плодим дубли при повторном синке: ищем по external_id
                # (так же, как в services/taste_import.py:94).
                exists = db.query(Playlist).filter_by(
                    server_id=server_id, external_id=ext_pl_id).first()
                if exists is not None:
                    db.query(PlaylistTrack).filter_by(playlist_id=str(exists.id)).delete()
                    db.delete(exists)
                    db.flush()
                local = Playlist(
                    id=str(uuid.uuid4()), server_id=server_id,
                    owner_user_id=str(owner.id),
                    external_id=ext_pl_id[:128],
                    name=str(p.get("name") or "playlist")[:512],
                    is_public=bool(p.get("public", False)),
                    is_auto_generated=False,
                )
                db.add(local)
                db.flush()
                pl_stored += 1
                song_ids: list[str] = []
                for s in _as_pl_songs(p):
                    sid = str(s.get("id") or "")
                    if sid:
                        song_ids.append(sid)
                if not song_ids:
                    continue
                trs = db.query(Track).filter(
                    Track.server_id == server_id,
                    Track.external_id.in_(song_ids),
                ).all()
                by_ext = {str(t.external_id): t for t in trs}
                pos = 0
                for sid in song_ids:
                    t = by_ext.get(sid)
                    if t is None:
                        continue
                    db.add(PlaylistTrack(playlist_id=local.id, track_id=str(t.id), position=pos))
                    pos += 1
                pl_tracks += pos
        except Exception as e:  # noqa: BLE001 — плейлисты дополняют, а не ломают синк
            logger.warning("sync users: не удалось импортировать плейлисты: {}", e)
        try:
            from app.services import collab as _cb

            _cb.invalidate_cache()
        except Exception:
            pass
        return {"status": "success", "added": added, "updated": updated, "total": len(users),
                "playlist_users": pl_users, "playlists": pl_stored, "playlist_tracks": pl_tracks}


def yandex_enrich(*args, **kwargs):
    """Обогащение метаданных через Yandex Music (stealth, кэш, throttle).

    Берёт треки без yandex-enrich (пачками по 20), ищет через api.music.yandex.net
    и пишет в TrackMetadataEnrich source='yandex'. Пауза 1.2s между запросами,
    чтобы не палить токен (429 → backoff).
    """
    run_id = args[0] if args else None
    try:
        from app.db.models import TrackMetadataEnrich

        with session_scope() as db:
            run = db.get(ScanRun, run_id) if run_id else None
            total = run.total_items if run else 0
        _append_log(run_id, "info", f"Yandex enrich: до {total} треков (throttle 1.2s)")
        ok = fail = corrected = 0
        with session_scope() as db:
            have = db.query(TrackMetadataEnrich.track_id).filter(TrackMetadataEnrich.source == "yandex").subquery()
            todos = db.query(Track).filter(~Track.id.in_(db.query(have.c.track_id))).limit(total or 20).all()
            todo_data = [(t.id, t.artist_name or "", t.title or "", t.album_name or "") for t in todos]
        import asyncio as _aio

        from app.services.yandex_music.client import fetch_metadata_sync
        from app.services.yandex_music.library import apply_metadata_corrections as _ym_fix
        from app.services.yandex_music.library import corrections_enabled as _ym_fix_on

        with session_scope() as _db0:
            _fix_on = _ym_fix_on(_db0)

        for idx, (tid, artist, title, album) in enumerate(todo_data):
            if _is_cancelled(run_id):
                _append_log(run_id, "warn", f"Остановлено на {idx}/{len(todo_data)}")
                break
            if not artist or not title:
                fail += 1
                continue
            try:
                with session_scope() as db:
                    res = fetch_metadata_sync(db, artist, title, album)
                    if res:
                        corr = _ym_fix(db, tid, res) if _fix_on else {}
                        if corr:
                            corrected += 1
                            res = {**res, "corrected": corr}
                        # защита от дубля
                        ex = db.query(TrackMetadataEnrich).filter_by(track_id=tid, source="yandex").first()
                        if ex is None:
                            db.add(TrackMetadataEnrich(track_id=tid, source="yandex", data=res))
                        else:
                            ex.data = res
                        ok += 1
                    else:
                        fail += 1
                        _append_log(run_id, "warn", f"Yandex не нашёл: {artist} — {title}")
                    run = db.get(ScanRun, run_id) if run_id else None
                    if run:
                        run.processed_items = idx + 1
                time.sleep(0.1)  # доп. пауза внутри пачки, основная — в client _throttle
            except Exception as e:  # noqa: BLE001
                fail += 1
                _append_log(run_id, "warn", f"Yandex err {artist} — {title}: {e}")
            if (idx + 1) % 10 == 0:
                _append_log(run_id, "info", f"Yandex {idx+1}/{len(todo_data)} ok:{ok} fail:{fail} corrected:{corrected}")
        _append_log(run_id, "info", f"Yandex готово ok:{ok} fail:{fail} corrected:{corrected}")
        _finish_run(run_id, "success")
        return {"status": "success", "ok": ok, "fail": fail, "corrected": corrected}
    except Exception as e:  # noqa: BLE001
        logger.exception("yandex_enrich failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


CLAP_TEXT_CHUNK = 10000
CLAP_AUDIO_CHUNK = 200
# Аудио-эмбеддинг: трек, который не скачался/не закодировался, после
# нескольких попыток уходит в карантин на сутки — иначе недоступный в
# Navidrome id (code 70) вечно стоит в начале каждой пачки и каждая задача
# навсегда остаётся «частично».
CLAP_AUDIO_MAX_FAIL_ATTEMPTS = 3
CLAP_AUDIO_FAIL_RETRY_HOURS = 24
SONAR_CHUNK = 500
# После стольких неудачных попыток трек больше не берём в пачки Сонара
# (битый файл/недоступный источник не должен крутиться вечно).
SONAR_MAX_FAIL_ATTEMPTS = 3
# Но блокировка не вечная: временный сбой (упал Навидром, переехал файл)
# не должен отрезать трек навсегда — через столько часов пробуем снова.
SONAR_FAIL_RETRY_HOURS = 24


def _chunk_limit(kwargs: dict, default: int) -> int:
    """Размер пачки из kwargs (0/None/мусор -> default)."""
    try:
        v = int(kwargs.get("limit") or 0)
    except (TypeError, ValueError):
        v = 0
    return v if v > 0 else default


def clap_embed(*args, **kwargs):
    """Backfill CLAP эмбеддингов: текст -> TrackEmbedding (для search-by-text).

    Если модели нет — тихо skip (keyword fallback остаётся). Пишет 512-дим vec в TrackEmbedding.

    Один RQ-job = одна пачка (``limit``, по умолчанию CLAP_TEXT_CHUNK): RQ
    убивает джоб по job_timeout жёстко, без except, поэтому «вся библиотека
    в одном job» на 86k треках умирала и навсегда оставляла running-run.
    В конце пачки следующая ставится сама (scan_runs.chain_run).
    """
    run_id = args[0] if args else None
    try:
        from app.db.models import TrackEmbedding
        from app.services.clap import get_text_embedding, is_available

        if not is_available():
            msg = "CLAP модель не найдена (server/ml/models/*.onnx) — пропуск, keyword поиск работает. Запустите python ml/download_clap.py"
            _append_log(run_id, "warn", msg)
            _finish_run(run_id, "success")
            return {"status": "success", "skipped": True, "reason": msg}
        from app.services.content_guard import music_only_filter as _music_only

        limit = _chunk_limit(kwargs, CLAP_TEXT_CHUNK)
        with session_scope() as db:
            run = db.get(ScanRun, run_id) if run_id else None
            total = db.query(Track).filter(_music_only(Track)).count()
            have = db.query(TrackEmbedding.track_id).filter(TrackEmbedding.model == "clap_text").subquery()
            missing_q = db.query(Track).filter(~Track.id.in_(db.query(have.c.track_id))).filter(_music_only(Track))
            missing_before = missing_q.count()
            # Прогресс — покрытие ВСЕЙ библиотеки, а не позиция в текущей пачке:
            # иначе счётчик не доходил до total_items никогда.
            done_base = max(0, total - missing_before)
            ordered = missing_q.order_by(Track.id)
            chunk = ordered.limit(limit).all() if limit > 0 else ordered.all()
            if run:
                run.total_items = total
                run.processed_items = done_base
            _append_log(run_id, "info",
                        f"CLAP embed: без эмбеддингов {missing_before}/{total}, "
                        f"пачка {len(chunk)} (готово {done_base}, 512-dim)")
            ok = 0
            stopped = False
            for idx, t in enumerate(chunk):
                if _is_cancelled(run_id):
                    stopped = True
                    break
                text = f"{t.artist_name or ''} {t.title or ''} {t.genre or ''}".strip()
                vec = get_text_embedding(text)
                if idx < 3:
                    logger.info("clap probe {}: text={!r} vec={}", idx,
                                text[:80], bool(vec))
                if vec:
                    import numpy as np  # локально: файл без глобального np

                    blob = np.array(vec, dtype=np.float32).tobytes()  # type: ignore
                    db.add(TrackEmbedding(track_id=t.id, model="clap_text", dim=len(vec), vector=blob))
                    ok += 1
                if run:
                    run.processed_items = done_base + idx + 1
                if (idx + 1) % 100 == 0:
                    _append_log(run_id, "info", f"CLAP {done_base + idx + 1}/{total} ok:{ok}")
                    db.commit()
            db.commit()
            have2 = db.query(TrackEmbedding.track_id).filter(TrackEmbedding.model == "clap_text").subquery()
            remaining = db.query(Track).filter(~Track.id.in_(db.query(have2.c.track_id))).filter(_music_only(Track)).count()
        _append_log(run_id, "info",
                    f"CLAP пачка готова ok:{ok}, осталось без эмбеддингов: {remaining}/{total}")
        _finish_run(run_id, "success")
        if not stopped and remaining > 0 and remaining < missing_before:
            from app.services import scan_runs as _sruns

            _sruns.chain_run(run_id, "clap", clap_embed, job_timeout=3600,
                             kwargs={"limit": limit}, remaining=remaining)
        return {"status": "success", "ok": ok, "remaining": remaining}
    except Exception as e:  # noqa: BLE001
        logger.exception("clap_embed failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def clap_embed_audio(*args, **kwargs):
    """Backfill аудио-эмбеддингов (opt-in CLAP_AUDIO_ENABLED).

    Динозавр-friendly: пачками по ``limit`` (CLAP_AUDIO_CHUNK), отмена
    пользователем, тихо skip без модели. Без флага/модели — success+skipped,
    скоринг остаётся на старых 9 фичах. Пачка очень медленная (CPU + скачивание),
    поэтому job_timeout 7200, а следующая ставится сама в конце.
    """
    run_id = args[0] if args else None
    try:
        from app.services import audio_analysis as aa
        from app.services.clap import get_audio_embedding, get_last_audio_error, is_audio_available
        from app.services.media_server import get_media_server_config

        if not is_audio_available():
            msg = "CLAP audio выключен (CLAP_AUDIO_ENABLED=false) или нет модели — скоринг по librosa, как раньше"
            _append_log(run_id, "warn", msg)
            _finish_run(run_id, "success")
            return {"status": "success", "skipped": True, "reason": msg}
        from app.services.content_guard import music_only_filter as _music_only

        limit = _chunk_limit(kwargs, CLAP_AUDIO_CHUNK)
        with session_scope() as db:
            run = db.get(ScanRun, run_id) if run_id else None
            try:
                from app.db.models import ClapAudioFailure as _CAF
                _CAF.__table__.create(bind=db.get_bind(), checkfirst=True)
            except Exception:
                _CAF = None
            fail_cutoff = datetime.utcnow() - timedelta(hours=CLAP_AUDIO_FAIL_RETRY_HOURS)
            blocked_q = None
            if _CAF is not None:
                blocked_q = db.query(_CAF.track_id).filter(
                    _CAF.attempts >= CLAP_AUDIO_MAX_FAIL_ATTEMPTS,
                    _CAF.last_failed_at >= fail_cutoff,
                ).subquery()
            total = db.query(Track).filter(_music_only(Track)).count()
            have = db.query(TrackEmbedding.track_id).filter(
                TrackEmbedding.model == "clap_audio").subquery()
            missing_q = db.query(Track).filter(~Track.id.in_(db.query(have.c.track_id))).filter(_music_only(Track))
            if blocked_q is not None:
                missing_q = missing_q.filter(~Track.id.in_(db.query(blocked_q.c.track_id)))
            missing_before = missing_q.count()
            blocked_before = 0
            if blocked_q is not None:
                blocked_before = (db.query(Track)
                                  .filter(_music_only(Track),
                                          Track.id.in_(db.query(blocked_q.c.track_id)))
                                  .count())
            done_base = max(0, total - missing_before - blocked_before)
            ordered = missing_q.order_by(Track.id)
            chunk = ordered.limit(limit).all() if limit > 0 else ordered.all()
            if run:
                run.total_items = total
                run.processed_items = done_base
            _append_log(run_id, "info",
                        f"Audio-emb: без эмбеддингов {missing_before}/{total}"
                        + (f" (в карантине {blocked_before})" if blocked_before else "")
                        + f", пачка {len(chunk)} (готово {done_base}, CPU, 1 поток)")
            try:
                cfg = get_media_server_config(db)
            except Exception:
                cfg = {}
            try:
                from app.core.config import get_settings as _gs

                music_dir = _gs().music_dir or ""
            except Exception:
                music_dir = ""
        ok, fail, skipped = 0, 0, 0
        stopped = False
        abort_reason = ""
        streak = 0
        last_err = ""
        for idx, t in enumerate(chunk):
            if _is_cancelled(run_id):
                stopped = True
                break
            err = ""
            try:
                _local = aa.resolve_local_file(t.path, music_dir)
                if _local is not None:
                    _src = _local
                    _tmp = None
                elif t.external_id and not str(t.external_id).startswith("disk:"):
                    _src = aa.download_from_navidrome(
                        t.external_id, cfg,
                        title=t.title or "",
                        artist=t.artist_name or "",
                        album=t.album_name or "",
                        duration_sec=t.duration_sec,
                        on_id_resolved=_remember_resolved_navidrome_id,
                    )
                    _tmp = Path(_src)
                else:
                    skipped += 1
                    continue
                try:
                    vec = get_audio_embedding(_src)
                finally:
                    if _tmp is not None:
                        try:
                            _tmp.unlink(missing_ok=True)
                        except OSError:
                            pass
                if vec:
                    import numpy as _np

                    with session_scope() as db:
                        if db.get(TrackEmbedding, (str(t.id), "clap_audio")) is None:
                            db.add(TrackEmbedding(track_id=str(t.id), model="clap_audio",
                                                  dim=len(vec),
                                                  vector=_np.array(vec, dtype=_np.float32).tobytes()))
                            ok += 1
                        try:
                            from app.db.models import ClapAudioFailure as _CAF
                            fr = db.get(_CAF, str(t.id))
                            if fr is not None:
                                db.delete(fr)
                        except Exception:
                            pass
                    streak = 0
                else:
                    fail += 1
                    err = get_last_audio_error() or "get_audio_embedding вернул None"
            except Exception as e:  # noqa: BLE001 — один трек не валит пачку
                fail += 1
                err = f"{type(e).__name__}: {e}"
                logger.warning("audio-emb skip {}: {}", t.id, e)
            if err:
                # Учитываем попытку: после N трек уходит в карантин, чтобы
                # битый/отсутствующий в Navidrome id не крутился вечно.
                try:
                    from app.db.models import ClapAudioFailure as _CAF
                    with session_scope() as db:
                        fr = db.get(_CAF, str(t.id))
                        if fr is None:
                            db.add(_CAF(track_id=str(t.id), attempts=1,
                                        last_error=err[:1000],
                                        last_failed_at=datetime.utcnow()))
                        else:
                            fr.attempts = int(fr.attempts or 0) + 1
                            fr.last_error = err[:1000]
                            fr.last_failed_at = datetime.utcnow()
                except Exception as fe:
                    logger.warning("clap_audio failure record failed: {}", fe)
                # streak считает только ПОДРЯД идентичные ошибки: сломанная
                # модель/декодер повторяет текст5 раз подряд (abort), а 5
                # разных битых файлов подряд — не повод ронять весь бэкфилл.
                streak = streak + 1 if err == last_err else 1
                last_err = err
                if fail <= 3:
                    _append_log(run_id, "warn",
                                f"Audio-emb ошибка ({t.title or t.id}): {err[:300]}")
            # Модель/декодер сломан целиком: не жжём 200 треков впустую.
            if ok == 0 and streak >= 5:
                abort_reason = f"5 треков подряд с одной и той же ошибкой: {last_err[:400]}"
                _append_log(run_id, "error", f"Audio-emb остановлено: {abort_reason}")
                break
            if (idx + 1) % 10 == 0:
                with session_scope() as db:
                    run = db.get(ScanRun, run_id) if run_id else None
                    if run:
                        run.processed_items = done_base + idx + 1
                _append_log(run_id, "info",
                            f"Audio-emb {done_base + idx + 1}/{total} ok:{ok} fail:{fail}")
        with session_scope() as db:
            run = db.get(ScanRun, run_id) if run_id else None
            have2 = db.query(TrackEmbedding.track_id).filter(
                TrackEmbedding.model == "clap_audio").subquery()
            missing_all = (db.query(Track)
                           .filter(~Track.id.in_(db.query(have2.c.track_id)))
                           .filter(_music_only(Track)))
            blocked_now = 0
            try:
                from app.db.models import ClapAudioFailure as _CAF2
                fail_cutoff2 = datetime.utcnow() - timedelta(hours=CLAP_AUDIO_FAIL_RETRY_HOURS)
                blocked2 = db.query(_CAF2.track_id).filter(
                    _CAF2.attempts >= CLAP_AUDIO_MAX_FAIL_ATTEMPTS,
                    _CAF2.last_failed_at >= fail_cutoff2,
                ).subquery()
                remaining = missing_all.filter(~Track.id.in_(db.query(blocked2.c.track_id))).count()
                blocked_now = missing_all.filter(Track.id.in_(db.query(blocked2.c.track_id))).count()
            except Exception:
                remaining = missing_all.count()
            if run:
                run.processed_items = max(0, total - remaining)
        if abort_reason:
            status, err_msg = "failure", abort_reason
        elif stopped:
            status, err_msg = ("partial" if ok > 0 else "failure"), "остановлено до завершения пачки"
        elif ok == 0 and fail == 0:
            # Вся пачка без источника (нет файла, disk:-внешники): не ошибка
            # и не повод писать failure с пустым текстом (resume тогда крутил
            # бы тот же первый чанк вечно). Прогресса нет — цепочка не ставится.
            status, err_msg = "success", None
            _append_log(run_id, "warn",
                        f"Audio-emb: все {len(chunk)} треков пачки без источника аудио — пропущены")
        elif fail == 0 and skipped == 0:
            status, err_msg = "success", None
        elif ok == 0:
            status, err_msg = "failure", (f"ни один трек не обработан (fail={fail}, skip={skipped}): {last_err[:300]}")
        else:
            status, err_msg = "partial", f"частично: ok={ok}, fail={fail}, skip={skipped}"
        _append_log(run_id, "info",
                    f"Audio-emb пачка готова ok:{ok}/{len(chunk)} fail:{fail} skip:{skipped}, "
                    f"осталось без эмбеддингов: {remaining}/{total}"
                    + (f" · в карантине: {blocked_now}" if blocked_now else "")
                    + (f" · ошибка: {last_err[:200]}" if last_err and status != "success" else ""))
        _finish_run(run_id, status, err_msg)
        if status in ("success", "partial") and not stopped and remaining > 0 and remaining < missing_before and ok > 0:
            from app.services import scan_runs as _sruns

            _sruns.chain_run(run_id, "clap_audio", clap_embed_audio,
                             job_timeout=7200, kwargs={"limit": limit},
                             remaining=remaining, total=total)
        return {"status": status, "ok": ok, "failed": fail,
                "skipped": skipped, "total": len(chunk),
                "remaining": remaining, "blocked": blocked_now,
                "error": err_msg}
    except Exception as e:  # noqa: BLE001
        logger.exception("clap_embed_audio failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def sonar_enroll(*args, **kwargs) -> dict:
    """Backfill аудио-фингерпринтов («Сонар», opt-in тумблером).

    Аудио — как в sonic-анализе: локальный файл, иначе Subsonic download.
    Чанками с resume (пропускаем уже с печатями), отмена пользователем.
    limit=N — взять N треков (прогонять постепенно на 55к библиотеке).
    """
    run_id = args[0] if args else None
    limit = int(kwargs.get("limit") or 0)
    force = bool(kwargs.get("force"))
    try:
        from pathlib import Path as _Path

        from app.services import audio_analysis as aa
        from app.services import sonar as _sonar
        from app.services.content_guard import music_only_filter as _music_only
        from app.services.media_server import get_media_server_config

        from app.db.database import allow_long_statements

        with session_scope() as db:
            # 0.5.20: подсчёты с music_only_filter (42 LIKE) + EXISTS по
            # audio_fingerprints (3.6M+ строк) на i3 шли дольше глобальных
            # statement_timeout=30s и валили пачку после обработки
            # («QueryCanceled ... statement timeout»). Даём запас времени.
            allow_long_statements(db, 600000)
            run = db.get(ScanRun, run_id) if run_id else None
            cfg = get_media_server_config(db)
            db.commit()
            from app.db.models import AudioFingerprint as _AF, SonarFailure as _SF

            # Таблицу ошибок создаёт только init_db (lifespan API), а воркер
            # его не вызывает: при деплое «перезапустили только воркер»
            # sonar_failures может не быть — ensure, иначе весь ран падает.
            try:
                _SF.__table__.create(bind=db.get_bind(), checkfirst=True)
            except Exception:
                pass

            music = _music_only(Track)
            fp_exists = db.query(_AF.track_id).filter(
                _AF.track_id == Track.id).exists()
            total = db.query(Track).filter(music).count()
            have_count = db.query(Track).filter(music, fp_exists).count()
            if run:
                run.total_items = total
                run.processed_items = 0
                # Фиксируем знаменатель сразу: расчёт отпечатков и выборка
                # пачки на большой библиотеке заметно не мгновенны, а UI не
                # должен показывать «70497 / 0».
                db.commit()
            # Anti-join вместо IN по списку id: без обрезки на 50k и без
            # гигантского списка параметров в SQL на больших библиотеках.
            # Считаем только музыкальные треки — как и total.
            # Битые/недоступные треки после N попыток не берём, чтобы
            # цепочка пачек не крутила их вечно; но сбой старше суток
            # считаем временным и даём треку ещё шанс (SONAR_FAIL_RETRY_HOURS).
            _fail_cutoff = datetime.utcnow() - timedelta(
                hours=SONAR_FAIL_RETRY_HOURS)
            blocked = db.query(_SF.track_id).filter(
                _SF.track_id == Track.id,
                _SF.attempts >= SONAR_MAX_FAIL_ATTEMPTS,
                _SF.last_failed_at >= _fail_cutoff).exists()
            eligible = [music, ~fp_exists] + ([] if force else [~blocked])

            def _eligible_q():
                return db.query(Track).filter(*eligible)

            done_base = max(0, total - have_count) if not force else 0
            chunk_limit = limit if limit > 0 else SONAR_CHUNK
            missing_before = _eligible_q().count()
            todos = _eligible_q().limit(chunk_limit).all()
            try:
                music_dir = (cfg.get("music_dir") or "").strip()
            except Exception:
                music_dir = ""
            if run:
                run.total_items = total
                run.processed_items = done_base
            _append_log(run_id, "info",
                        f"Sonar enroll: без печатей {max(0, missing_before)}, "
                        f"пачка {len(todos)} (готово {done_base}/{total})"
                        f"{' (force)' if force else ''}")
            ok, fail, skipped = 0, 0, 0
            stopped = False
            for idx, t in enumerate(todos):
                if _is_cancelled(run_id):
                    stopped = True
                    break
                tid, ext_id = str(t.id), (t.external_id or "")
                tpath = getattr(t, "path", None)
                try:
                    _local = aa.resolve_local_file(tpath, music_dir)
                    _tmp: _Path | None = None
                    if _local is not None:
                        src = _local
                    elif ext_id and not str(ext_id).startswith("disk:"):
                        src = aa.download_from_navidrome(
                            ext_id, cfg,
                            title=getattr(t, "title", "") or "",
                            artist=getattr(t, "artist_name", "") or "",
                            album=getattr(t, "album_name", "") or "",
                            duration_sec=getattr(t, "duration_sec", None),
                            on_id_resolved=_remember_resolved_navidrome_id,
                        )
                        _tmp = _Path(src)
                    else:
                        skipped += 1
                        try:
                            with session_scope() as _db:
                                _sonar.record_failure(_db, tid, "нет доступного источника аудио")
                        except Exception:  # noqa: BLE001 — учёт не должен валить пачку
                            pass
                        continue
                    try:
                        hashes = _sonar.fingerprint_file(src)
                    finally:
                        if _tmp is not None:
                            try:
                                _tmp.unlink(missing_ok=True)
                            except OSError:
                                pass
                    if not hashes:
                        fail += 1
                        try:
                            with session_scope() as _db:
                                _sonar.record_failure(_db, tid, "пустой отпечаток (тишина/ошибка декода)")
                        except Exception:  # noqa: BLE001 — учёт не должен валить пачку
                            pass
                        continue
                    stored = 0
                    with session_scope() as _db:
                        stored = _sonar.store(_db, tid, hashes)
                        if stored:
                            _sonar.clear_failure(_db, tid)
                    if stored:
                        ok += 1
                    else:
                        # store() глотает ошибку БД и возвращает 0 — не считаем
                        # трек готовым и не затираем запись об ошибке.
                        fail += 1
                        try:
                            with session_scope() as _db:
                                _sonar.record_failure(_db, tid, "не удалось записать отпечаток в БД")
                        except Exception:  # noqa: BLE001
                            pass
                except Exception as e:  # noqa: BLE001 — один трек не валит пачку
                    fail += 1
                    try:
                        with session_scope() as _db:
                            _sonar.record_failure(_db, tid, str(e))
                    except Exception:
                        pass
                    logger.warning("sonar enroll skip {}: {}", tid, e)
                if (idx + 1) % 10 == 0:
                    with session_scope() as _db:
                        r = _db.get(ScanRun, run_id) if run_id else None
                        if r:
                            r.processed_items = done_base + idx + 1
                    _append_log(run_id, "info",
                                f"Sonar {done_base + idx + 1}/{total} ok:{ok} fail:{fail}")
            with session_scope() as _db:
                allow_long_statements(_db, 600000)
                r = _db.get(ScanRun, run_id) if run_id else None
                if r:
                    r.processed_items = done_base + len(todos)
                    if not r.total_items:
                        # Страховка: знаменатель не должен остаться нулевым,
                        # иначе история рисует «70497 / 0».
                        r.total_items = total
                from app.db.models import AudioFingerprint as _AF2, SonarFailure as _SF2

                # 0.5.20: раньше здесь гонялись ещё 3 тяжёлых COUNT'а с
                # music_only_filter + EXISTS (именно они ловили timeout и
                # роняли уже обработанную пачку). Считаем без них:
                #   после пачки с печатями = было + ok;
                #   осталось в очереди = было до пачки - ok;
                #   заблокированные = по маленькой таблице sonar_failures.
                _done_now = have_count + ok
                remaining = max(0, total - _done_now)
                pending_now = max(0, missing_before - ok)
                try:
                    blocked_now = int(_db.query(_SF2.track_id).filter(
                        _SF2.attempts >= SONAR_MAX_FAIL_ATTEMPTS,
                        _SF2.last_failed_at >= (datetime.utcnow() - timedelta(
                            hours=SONAR_FAIL_RETRY_HOURS))).count() or 0)
                except Exception:
                    blocked_now = 0
        _append_log(run_id, "info",
                    f"Sonar пачка готова ok:{ok} fail:{fail} skip:{skipped}, "
                    f"осталось без печатей: {remaining}/{total} "
                    f"(в очереди {pending_now}, пропущено после ошибок {blocked_now})")
        attempted = len(todos)
        if stopped:
            status = "partial" if ok > 0 else "failure"
            err = "остановлено до завершения пачки"
        elif attempted == 0:
            if remaining > 0:
                # Берать нечего: весь остаток заблокирован после N ошибок.
                # Это не сбой — partial терминальный, «Продолжить» его не
                # перезапустит (иначе петля: resume -> снова пусто -> failure).
                status = "partial"
                err = (f"все оставшиеся без отпечатков треки пропущены после "
                       f"{SONAR_MAX_FAIL_ATTEMPTS} ошибок — {blocked_now} "
                       f"(повтор через {SONAR_FAIL_RETRY_HOURS} ч), "
                       f"без отпечатков {remaining}")
            else:
                status, err = "success", None
        elif fail == 0 and skipped == 0:
            status, err = "success", None
        elif ok == 0:
            status = "failure"
            err = f"не удалось обработать ни один трек (fail={fail}, skip={skipped})"
        else:
            status = "partial"
            err = f"частично: ok={ok}, fail={fail}, skip={skipped}"
        _finish_run(run_id, status, err)
        if not stopped and pending_now > 0 and pending_now < missing_before and ok > 0:
            from app.services import scan_runs as _sruns

            _sruns.chain_run(run_id, "sonar", sonar_enroll, job_timeout=7200,
                             kwargs={"limit": chunk_limit, "force": False},
                             remaining=pending_now, total=total)
        return {"status": status, "ok": ok, "failed": fail,
                "skipped": skipped, "remaining": remaining,
                "pending": pending_now, "blocked": blocked_now}
    except Exception as e:  # noqa: BLE001
        logger.exception("sonar_enroll failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def daily_per_user(*args, **kwargs):
    """Крон 03:00 per-user: генерирует KumaFlow Daily для каждого MediaUser (копия mobile daily)."""
    run_id = args[0] if args else None
    try:
        from app.db.models import MediaUser, Playlist, PlaylistTrack
        from app.services.ml import cold_start_playlist
        from app.services.orchestrator import create_energy_wave
        from app.services.media_server import resolve_active_server

        with session_scope() as db:
            server = resolve_active_server(db)
            users = db.query(MediaUser).filter_by(server_id=server.id).all()
            db.commit()
        total = max(1, len(users))
        with session_scope() as db:
            run = db.get(ScanRun, run_id) if run_id else None
            if run:
                run.total_items = total
                run.processed_items = 0
        ok = 0
        for idx, u in enumerate(users):
            if _is_cancelled(run_id):
                break
            try:
                # используем API логику generate-daily per-user
                from datetime import date, datetime
                import uuid as _uuid

                from app.core.time import local_today

                # local_today(), а не date.today(): в контейнере TZ по умолчанию
                # UTC, из-за чего «сегодня» крона иногда не совпадало с датой,
                # по которой API считает плейлист устаревшим.
                today = local_today()
                with session_scope() as db:
                    # удалить старый daily этого юзера
                    old = db.query(Playlist).filter(Playlist.is_auto_generated.is_(True), Playlist.server_id == u.server_id, Playlist.owner_user_id == u.id).all()
                    for p in old:
                        if p.generated_for_date and p.generated_for_date.date() >= today:
                            db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
                            db.delete(p)
                    db.flush()
                    p = Playlist(id=str(_uuid.uuid4()), server_id=u.server_id, owner_user_id=u.id, name=f"KumaFlow Daily · {today.isoformat()}", is_auto_generated=True, generated_for_date=datetime.combine(today, datetime.min.time()))
                    db.add(p)
                    db.flush()
                    res = cold_start_playlist(str(u.server_id), n=60, user_id=str(u.id))
                    tids = res.get("tracks") or []
                    # Единый скоринг: recall — cold-start, ранжирование — ядро
                    # волны (вкус, CLAP, руки, скип-риск, новизна). Без истории
                    # ядро вырождается в novelty+джиттер — cold-start порядок
                    # всё равно сохраняется как база пула.
                    try:
                        from app.services.wave import rerank_pool as _rerank

                        _ranked = _rerank(db, str(u.id), tids[:120],
                                          kind="daily", n=30, source="daily")
                        if _ranked:
                            tids = _ranked
                        else:
                            tids = tids[:30]
                    except Exception:
                        tids = tids[:30]
                    # волна
                    try:
                        tracks = [db.get(Track, tid) for tid in tids]
                        tracks = [t for t in tracks if t]
                        waved = create_energy_wave(tracks)
                        order = {str(t.id): i for i, t in enumerate(waved)}
                        tids = sorted(tids, key=lambda tid: order.get(tid, 999))
                    except Exception:
                        pass
                    for pos, tid in enumerate(tids):
                        db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
                    # ретеншн: оставляем последние DAILY_KEEP, старые сносим
                    try:
                        _pruned = _prune_old_dailies(db, u.server_id, u.id)
                        if _pruned:
                            _append_log(run_id, "info", f"Daily {u.username}: удалено старых: {_pruned}")
                    except Exception:
                        pass
                    ok += 1
                    _new_pid = str(p.id)
                # авто-пуш в Navidrome за тумблером (тихо, best-effort)
                try:
                    with session_scope() as _pdb:
                        from app.services.playlist_push import maybe_auto_push as _push

                        _pr = _push(_pdb, _new_pid)
                        if _pr and _pr.get("ok"):
                            _append_log(run_id, "info", f"Daily {u.username}: выгружен в Navidrome ({_pr.get('exported')} тр.)")
                except Exception:
                    pass
                _append_log(run_id, "info", f"Daily {u.username}: {len(tids)} треков")
            except Exception as e:
                _append_log(run_id, "warn", f"Daily {u.username} fail: {e}")
            with session_scope() as db:
                run = db.get(ScanRun, run_id) if run_id else None
                if run:
                    run.processed_items = idx + 1
        # fallback если юзеров нет — один глобальный daily
        if not users:
            with session_scope() as db:
                server = resolve_active_server(db)
                from datetime import datetime
                import uuid as _uuid

                from app.core.time import local_today as _local_today

                today = _local_today()
                p = Playlist(id=str(_uuid.uuid4()), server_id=server.id, name=f"KumaFlow Daily · {today.isoformat()}", is_auto_generated=True, generated_for_date=datetime.combine(today, datetime.min.time()))
                db.add(p)
                db.flush()
                res = cold_start_playlist(str(server.id), n=30)
                for pos, tid in enumerate(res.get("tracks") or []):
                    db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
                # ретеншн и для глобального daily (без юзеров)
                try:
                    _prune_old_dailies(db, server.id, None)
                except Exception:
                    pass
                ok = 1
                _glob_pid = str(p.id)
            # Пушили per-user ветку, а глобальный daily — нет: при пустом списке
            # пользователей (свежая установка) авто-выгрузка в Navidrome
            # не срабатывала вообще.
            try:
                with session_scope() as _pdb:
                    from app.services.playlist_push import maybe_auto_push as _gpush

                    _gpush(_pdb, _glob_pid)
            except Exception:
                pass
        _append_log(run_id, "info", f"Daily per-user готово: {ok}/{total}")
        _finish_run(run_id, "success")
        return {"status": "success", "users": total, "ok": ok}
    except Exception as e:  # noqa: BLE001
        logger.exception("daily_per_user failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def smart_playlists(*args, **kwargs):
    """Умные автоплейлисты для КАЖДОГО пользователя (открытия/забытые/ночь/спорт).

    Старый плейлист того же вида у пользователя заменяется (не копим).
    Каждому пользователю — уведомление в колокол со ссылкой на плейлисты.
    """
    run_id = args[0] if args else None
    try:
        from datetime import date, datetime
        import uuid as _uuid

        from app.db.models import MediaUser, Playlist, PlaylistTrack, Track
        from app.services import smart as _smart
        from app.services.media_server import resolve_active_server
        from app.services.orchestrator import create_energy_wave

        with session_scope() as db:
            server = resolve_active_server(db)
            users = db.query(MediaUser).filter_by(server_id=server.id).all()
            db.commit()
        total = max(1, len(users))
        with session_scope() as db:
            run = db.get(ScanRun, run_id) if run_id else None
            if run:
                run.total_items = total * len(_smart.KINDS)
                run.processed_items = 0
        done = 0
        from app.core.time import local_today as _local_today

        today = _local_today()
        for idx, u in enumerate(users):
            if _is_cancelled(run_id):
                break
            made: list[str] = []
            made_ids: list[str] = []
            for kind, label in _smart.KINDS.items():
                try:
                    with session_scope() as db:
                        old = db.query(Playlist).filter(
                            Playlist.is_auto_generated.is_(True),
                            Playlist.server_id == u.server_id,
                            Playlist.owner_user_id == u.id,
                            Playlist.name.like(f"{label} %")).all()
                        for p in old:
                            db.query(PlaylistTrack).filter(
                                PlaylistTrack.playlist_id == p.id).delete()
                            db.delete(p)
                        db.flush()
                        tids = _smart.GENERATORS[kind](db, str(u.id), n=30)
                        if not tids:
                            continue
                        try:
                            tracks = [t for t in
                                      (db.get(Track, tid) for tid in tids) if t]
                            waved = create_energy_wave(tracks)
                            order = {str(t.id): i for i, t in enumerate(waved)}
                            tids = sorted(tids, key=lambda tid: order.get(tid, 999))
                        except Exception:
                            pass
                        p = Playlist(
                            id=str(_uuid.uuid4()), server_id=u.server_id,
                            owner_user_id=u.id,
                            name=f"{label} · {today.isoformat()}",
                            comment=f"для {u.username}",
                            is_auto_generated=True,
                            generated_for_date=datetime.combine(
                                today, datetime.min.time()))
                        db.add(p)
                        db.flush()
                        for pos, tid in enumerate(tids):
                            db.add(PlaylistTrack(playlist_id=p.id, track_id=tid,
                                                 position=pos))
                        made.append(f"{label} ({len(tids)})")
                        made_ids.append(str(p.id))
                except Exception as e:  # noqa: BLE001 — один вид не валит остальных
                    if run_id:
                        _append_log(run_id, "warn", f"Smart {u.username}/{kind} fail: {e}")
                with session_scope() as db:
                    run = db.get(ScanRun, run_id) if run_id else None
                    if run:
                        run.processed_items = (run.processed_items or 0) + 1
            if made:
                done += 1
                if run_id:
                    _append_log(run_id, "info", f"Smart {u.username}: {', '.join(made)}")
                # авто-пуш в Navidrome за тумблером (тихо, best-effort)
                try:
                    with session_scope() as _pdb:
                        from app.services.playlist_push import maybe_auto_push as _push2

                        _n = 0
                        for _pid in made_ids:
                            _pr = _push2(_pdb, _pid)
                            if _pr and _pr.get("ok"):
                                _n += 1
                        if _n and run_id:
                            _append_log(run_id, "info", f"Smart {u.username}: выгружено в Navidrome ({_n})")
                except Exception:
                    pass
                try:
                    from app.services import notify as _notify

                    with session_scope() as db:
                        _notify.notify(db, "success", "Умные плейлисты готовы",
                                       f"{u.username}: {', '.join(made)}",
                                       user_id=str(u.id), link="/playlists")
                except Exception:
                    pass
        summary = f"Smart-плейлисты: пользователей {done}/{total}"
        if run_id:
            _append_log(run_id, "info", summary)
            _finish_run(run_id, "success")
        try:
            from app.services import notify as _notify

            with session_scope() as db:
                _notify.notify(db, "success", "Умные плейлисты обновлены",
                               summary, link="/playlists")
                _notify.prune(db)
        except Exception:
            pass
        return {"status": "success", "users": total, "ok": done}
    except Exception as e:  # noqa: BLE001
        logger.exception("smart_playlists failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def taste_snapshots(*args, **kwargs):
    """Недельные слепки вкуса (крон по понедельникам): тихо, без уведомлений."""
    run_id = args[0] if args else None
    try:
        from app.db.models import MediaUser
        from app.services import drift as _drift
        from app.services.media_server import resolve_active_server

        with session_scope() as db:
            server = resolve_active_server(db)
            users = db.query(MediaUser).filter_by(server_id=server.id).all()
            db.commit()
        ok = 0
        drift_sent = 0
        for u in users:
            try:
                with session_scope() as db:
                    res = _drift.take_snapshot(db, str(u.id))
                    if res.get("ok"):
                        ok += 1
                    # Drift radar: сравнить с 4-недельным снапшотом и пушнуть в колокол при сильном сдвиге
                    try:
                        cmp = _drift.compare(db, str(u.id), weeks_ago=4)
                        if cmp.get("ok") and cmp.get("summary"):
                            up = (cmp.get("genres_up") or [{}])[0] or {}
                            dn = (cmp.get("genres_down") or [{}])[0] or {}
                            try:
                                du = abs(float(up.get("delta") or 0))
                            except Exception:
                                du = 0
                            try:
                                dd = abs(float(dn.get("delta") or 0))
                            except Exception:
                                dd = 0
                            if du >= 1.0 or dd >= 1.0:
                                from app.db.models import Notification as _N
                                from app.services import notify as _notify

                                exists = db.query(_N).filter(
                                    _N.user_id == str(u.id), _N.kind == "drift",
                                    _N.read_at.is_(None)).first()
                                if not exists:
                                    _notify.notify(
                                        db, "drift", f"Дрейф вкуса: {cmp['summary']}",
                                        f"{up.get('name','')} {up.get('old','')}→{up.get('new','')}; "
                                        f"{dn.get('name','')} {dn.get('old','')}→{dn.get('new','')} "
                                        f"(с {cmp.get('snapshot_week','')})",
                                        user_id=str(u.id), link=f"/users/{u.id}")
                                    drift_sent += 1
                    except Exception:
                        pass
            except Exception as e:  # noqa: BLE001
                if run_id:
                    _append_log(run_id, "warn", f"Snapshot {u.username} fail: {e}")
        if run_id:
            _append_log(run_id, "info", f"Слепки вкуса: {ok}/{len(users)}, дрейф-уведомлений: {drift_sent}")
            _finish_run(run_id, "success")
        return {"status": "success", "users": len(users), "ok": ok, "drift": drift_sent}
    except Exception as e:  # noqa: BLE001
        logger.exception("taste_snapshots failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def collab_build(*args, **kwargs):
    """Коллаборативный проход: синхронизация пользователей Navidrome.

    Пользователи — источник коллаборативных сигналов (избранное, плейлисты).
    После синка логирует, сколько пользователей доступно для рекомендаций.
    """
    run_id = args[0] if args else None
    try:
        with session_scope() as db:
            run = db.get(ScanRun, run_id) if run_id else None
            server_id = run.server_id if run else None
            if not server_id:
                from app.services.media_server import resolve_active_server

                server_id = resolve_active_server(db).id
                db.commit()
            from app.db.models import MediaUser

            before = db.query(MediaUser).filter_by(server_id=server_id).count()
        if run_id:
            _append_log(run_id, "info", "Синхронизирую пользователей из Navidrome…")
        res = sync_navidrome_users(server_id)
        if res.get("status") != "success":
            raise RuntimeError(res.get("error", "sync failed"))
        with session_scope() as db:
            from app.db.models import MediaUser, Playlist

            total_users = db.query(MediaUser).filter_by(server_id=server_id).count()
            user_playlists = db.query(Playlist).filter_by(server_id=server_id, is_auto_generated=False).count()
        summary = (f"Пользователей: {total_users} (было {before}, +{res['added']}, обновлено {res['updated']}), "
                   f"пользовательских плейлистов: {user_playlists} — коллаборативные сигналы готовы")
        if run_id:
            _append_log(run_id, "info", summary)
            with session_scope() as db:
                run = db.get(ScanRun, run_id)
                if run:
                    run.total_items = total_users
                    run.processed_items = total_users
            _finish_run(run_id, "success")
        return {"status": "success", **res, "user_playlists": user_playlists}
    except Exception as e:  # noqa: BLE001
        logger.exception("collab_build failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def refresh_tastes(*args, **kwargs):
    """Ночное автообновление вкусов по запомненным паролям (opt-in vault).

    Для каждого UserCredential: расшифровать (ключ TASTE_VAULT_KEY) и прогнать
    import_user_tastes. Без ключа — мягкий успех с пометкой (фича выключена).
    """
    run_id = args[0] if args else None
    only_user = kwargs.get("user_id") or (args[1] if len(args) > 1 else None)
    try:
        from app.db.models import MediaUser, UserCredential
        from app.services import vault as _vault
        from app.services.taste_import import import_user_tastes

        with session_scope() as db:
            q = db.query(UserCredential)
            if only_user:
                q = q.filter_by(user_id=str(only_user))
            pairs = [(str(r.user_id), bytes(r.enc_password))
                     for r in q.all()]
        if run_id:
            with session_scope() as db:
                run = db.get(ScanRun, run_id)
                if run:
                    run.total_items = max(1, len(pairs))
                    run.processed_items = 0
        if not pairs:
            msg = "Нет запомненных паролей — автообновление нечего делать (opt-in в карточке пользователя)"
            if run_id:
                _append_log(run_id, "info", msg)
                _finish_run(run_id, "success")
            return {"status": "success", "users": 0, "ok": 0, "note": msg}
        if not _vault.vault_available():
            msg = "TASTE_VAULT_KEY не задан — автообновление пропущено (пароли не расшифровать)"
            if run_id:
                _append_log(run_id, "warn", msg)
                _finish_run(run_id, "success")
            return {"status": "success", "users": len(pairs), "ok": 0, "note": msg}
        ok = fail = 0
        failed_users: list[tuple[str, str]] = []
        for idx, (uid, blob) in enumerate(pairs):
            if _is_cancelled(run_id):
                break
            try:
                password = _vault.decrypt_password(blob)
            except Exception as e:
                uname_hint = ""
                try:
                    with session_scope() as _db:
                        _u = _db.get(MediaUser, uid)
                        if _u is not None:
                            uname_hint = str(_u.external_id or _u.username or "")
                except Exception:
                    uname_hint = ""
                label = uname_hint or f"uid {uid[:8]}"
                if run_id:
                    _append_log(run_id, "warn", f"Сейф {label} не открылся ({e}) — перезапомните пароль в карточке пользователя")
                if uname_hint:
                    failed_users.append((uid, uname_hint))
                fail += 1
                continue
            with session_scope() as db:
                u = db.get(MediaUser, uid)
                if not u:
                    fail += 1
                    continue
                uname, sid = u.external_id, str(u.server_id)
            try:
                res = import_user_tastes(sid, uname, password)
            except Exception as e:  # noqa: BLE001
                res = {"status": "failure", "error": str(e)}
            if res.get("status") == "success":
                ok += 1
                if run_id:
                    _append_log(run_id, "info",
                                f"{uname}: ★ всего {res.get('favorites_total')}, плейлистов {res.get('playlists')}")
            else:
                fail += 1
                failed_users.append((uid, uname))
                if run_id:
                    _append_log(run_id, "warn", f"{uname}: {res.get('error')}")
            if run_id:
                with session_scope() as db:
                    run = db.get(ScanRun, run_id)
                    if run:
                        run.processed_items = idx + 1
        summary = f"Автообновление вкусов: ок {ok}, ошибок {fail} (пользователей {len(pairs)})"
        if run_id:
            _append_log(run_id, "info", summary)
            _finish_run(run_id, "success")
        try:
            from app.services import notify as _notify

            with session_scope() as db:
                body = summary
                if failed_users:
                    names = ", ".join(u for _, u in failed_users[:5])
                    body = f"{summary}. Проверьте: {names}"
                if len(failed_users) == 1:
                    link = f"/users/{failed_users[0][0]}"
                elif failed_users:
                    link = "/users"
                else:
                    link = "/scans"
                _notify.notify(db, "success" if fail == 0 else "warn",
                               "Ночное обновление вкусов",
                               body, link=link)
                _notify.prune(db)
        except Exception:
            pass
        return {"status": "success", "users": len(pairs), "ok": ok, "failed": fail}
    except Exception as e:  # noqa: BLE001
        logger.exception("refresh_tastes failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        try:
            from app.services import notify as _notify

            with session_scope() as db:
                _notify.notify(db, "error", "Ночное обновление вкусов упало",
                               str(e)[:300], link="/scans")
        except Exception:
            pass
        return {"status": "failure", "error": str(e)}


def auto_tune(*args, **kwargs):
    """Ночной авто-мозг R3: каждому юзеру отдельно — его сигналы -> его оверлей.

    Глобал не трогаем. Группы с выключенным auto пропускаем молча.
    """
    run_id = args[0] if args else None
    only_user = kwargs.get("user_id") or (args[1] if len(args) > 1 else None)
    try:
        from app.services import auto_tune as _at

        with session_scope() as db:
            if only_user:
                from app.db.models import MediaUser as _MU

                u = db.get(_MU, str(only_user))
                if u is None:
                    msg = f"Юзер {str(only_user)[:8]} не найден"
                    if run_id:
                        _append_log(run_id, "warn", msg)
                        _finish_run(run_id, "success")
                    return {"status": "success", "users": 0, "tuned": 0,
                            "note": msg}
                res = _at.tune_user(db, str(u.id))
                summary = (f"Авто-настройка KumaFlow Brain ({u.username}): "
                           f"{'настроено' if res.get('tuned') else 'без изменений'}"
                           f"{' — ' + res['skip'] if res.get('skip') else ''}"
                           f"{' — ' + '; '.join(res.get('reasons') or []) if res.get('reasons') else ''}")
                out = {"status": "success", "users": 1,
                       "tuned": 1 if res.get("tuned") else 0,
                       "results": [res]}
            else:
                out = {"status": "success", **_at.tune_all(db)}
                summary = (f"Авто-настройка KumaFlow Brain: настроено {out.get('tuned')} "
                           f"из {out.get('users')} (пользователей)")
        if run_id:
            with session_scope() as db:
                run = db.get(ScanRun, run_id)
                if run:
                    run.total_items = max(1, out.get("users", 0))
                    run.processed_items = out.get("users", 0)
            _append_log(run_id, "info", summary)
            for r in (out.get("results") or [])[:20]:
                if r.get("tuned"):
                    _append_log(
                        run_id, "info",
                        f"{r.get('user_id', '')[:8]}: "
                        f"{'; '.join(r.get('reasons') or [])}"[:300])
            _finish_run(run_id, "success")
        try:
            from app.services import notify as _notify

            with session_scope() as db:
                _notify.notify(db, "success", "Авто-настройка волны (KumaFlow Brain)",
                               summary, link="/settings")
                _notify.prune(db)
        except Exception:
            pass
        return out
    except Exception as e:  # noqa: BLE001
        logger.exception("auto_tune failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def skip_model_train(*args, **kwargs):
    """Крон: переобучить скип-предиктор (P(скип<30с)).

    Модель обучается на PlayEvent всех пользователей. Пока размеченных
    событий мало (< 5000 или < 200 ранних скипов) — модели нет, и волна
    работает на эвристике `skip_risk`. Это НЕ «модель сломалась»: она
    появится сама, как только наберётся история (и раньше — по этому крону,
    а не по факту запроса волны).
    """
    run_id = args[0] if args else None
    try:
        from app.services import skip_model as _sm

        with session_scope() as db:
            st = _sm.retrain(db)
        active = bool(st.get("active"))
        summary = ("Скип-модель обучена: n=%s, позитивов=%s, AUC=%s"
                   % (st.get("n"), st.get("pos"), st.get("auc_train"))
                   if active else
                   "Скип-модель пока не обучена: %s размеченных событий, "
                   "нужно %d (и %d ранних скипов)" % (
                       st.get("labeled"), _sm.MIN_LABELED, _sm.MIN_POSITIVE))
        logger.info(summary)
        if run_id:
            _append_log(run_id, "info", summary)
            _finish_run(run_id, "success")
        return {"status": "success", "active": active, "status_detail": st,
                "summary": summary}
    except Exception as e:  # noqa: BLE001
        logger.exception("skip_model_train failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def weekly_discovery_all(*args, **kwargs):
    """Крон по понедельникам: Открытия недели (CLAP) для каждого пользователя."""
    run_id = args[0] if args else None
    try:
        from datetime import date, datetime

        from app.db.models import MediaUser, Playlist, PlaylistTrack, Track
        from app.services.discovery import weekly_discovery as _wd
        from app.services.media_server import resolve_active_server
        from app.services.orchestrator import create_energy_wave

        with session_scope() as db:
            server = resolve_active_server(db)
            users = db.query(MediaUser).filter_by(server_id=server.id).all()
            db.commit()
        ok = 0
        for idx, u in enumerate(users):
            if _is_cancelled(run_id):
                break
            try:
                with session_scope() as db:
                    res = _wd(db, str(u.id), n=30)
                    tids = res.get("tracks") or []
                    try:
                        tracks = [db.get(Track, tid) for tid in tids]
                        tracks = [t for t in tracks if t]
                        waved = create_energy_wave(tracks)
                        order = {str(t.id): i for i, t in enumerate(waved)}
                        tids = sorted(tids, key=lambda tid: order.get(tid, 999))
                    except Exception:
                        pass
                    for p in db.query(Playlist).filter(
                            Playlist.server_id == u.server_id, Playlist.owner_user_id == u.id,
                            Playlist.is_auto_generated.is_(True),
                            Playlist.name.like("Открытия недели%")).all():
                        db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
                        db.delete(p)
                    db.flush()
                    from app.core.time import local_today as _local_today

                    today = _local_today()
                    import uuid as _uuid

                    p = Playlist(id=str(_uuid.uuid4()), server_id=u.server_id, owner_user_id=u.id,
                                 name=f"Открытия недели · {today.isoformat()}", is_auto_generated=True,
                                 generated_for_date=datetime.combine(today, datetime.min.time()))
                    db.add(p)
                    db.flush()
                    for pos, tid in enumerate(tids):
                        db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
                    _wpid = str(p.id)
                    try:
                        from app.services import notify as _notify

                        _notify.notify(db, "discovery", "Открытия недели готовы",
                                       f"{u.username}: {len(tids)} треков ({res.get('mode')})",
                                       user_id=str(u.id), link=f"/playlists/{p.id}")
                    except Exception:
                        pass
                    ok += 1
                # авто-пуш в Navidrome за тумблером (тихо, best-effort)
                try:
                    with session_scope() as _pdb:
                        from app.services.playlist_push import maybe_auto_push as _push3

                        _pr = _push3(_pdb, _wpid)
                        if _pr and _pr.get("ok") and run_id:
                            _append_log(run_id, "info", f"Weekly {u.username}: выгружен в Navidrome")
                except Exception:
                    pass
                if run_id:
                    _append_log(run_id, "info", f"Weekly {u.username}: {len(tids)} ({res.get('mode')})")
            except Exception as e:  # noqa: BLE001
                if run_id:
                    _append_log(run_id, "warn", f"Weekly {u.username} fail: {e}")
            if run_id:
                with session_scope() as db:
                    run = db.get(ScanRun, run_id) if run_id else None
                    if run:
                        run.processed_items = idx + 1
        if run_id:
            _append_log(run_id, "info", f"Открытия недели: {ok}/{len(users)}")
            _finish_run(run_id, "success")
        return {"status": "success", "users": len(users), "ok": ok}
    except Exception as e:  # noqa: BLE001
        logger.exception("weekly_discovery_all failed: {}", e)
        if run_id:
            _append_log(run_id, "error", str(e))
            _finish_run(run_id, "failure", str(e))
        return {"status": "failure", "error": str(e)}


def library_sync_event(payload: dict | None = None) -> dict:
    """Обработка события от сервиса-поставщика треков (Library Sync).

    download.completed → быстрый скан Navidrome → точечный апсерт треков
    в БД мозга → уведомления подписавшимся пользователям.
    Тяжёлая часть (startScan + ожидание + search3) — здесь, в воркере light.
    """
    from app.services import library_sync as _ls

    payload = dict(payload or {})
    event = str(payload.get("event") or "")
    if event == "test":
        return {"status": "ok", "echo": "test"}
    if event != "download.completed":
        logger.warning("library_sync: неизвестное событие {}", event)
        return {"status": "ignored", "event": event}

    job_id = str(payload.get("jobId") or "")
    incoming = payload.get("tracks") or []
    if not isinstance(incoming, list):
        incoming = []

    with session_scope() as db:
        cfg = _ls.get_config(db)
        if not cfg["enabled"] or not cfg["url"]:
            return {"status": "disabled"}
        if job_id and not _ls.record_event(db, job_id):
            return {"status": "duplicate", "job_id": job_id}

    from app.db.models import Artist, Album
    from app.services.media_server import get_media_server_config, resolve_active_server

    with session_scope() as db:
        mcfg = get_media_server_config(db)
        server_row = resolve_active_server(db)
        server_id = str(server_row.id)
    url = (mcfg.get("url") or "").strip()
    user = (mcfg.get("user") or "").strip()
    password = (mcfg.get("password") or "")
    if not url or url in ("http://localhost", "https://localhost"):
        return {"status": "no_media_server"}

    matched: list[dict] = []

    async def _do():
        from app.services.navidrome.client import SubsonicClient, SubsonicAuth

        auth = SubsonicAuth(user=user, password=password, api_key=(get_media_server_config(db).get('token') or ''))
        async with SubsonicClient(url, auth, timeout=30.0) as client:
            ok = await client.ping()
            if not ok:
                raise RuntimeError("ping failed — проверьте URL/логин/пароль")
            # быстрый (инкрементальный) скан Navidrome: только изменённые папки
            try:
                await client.start_scan(full=False)
            except Exception as e:
                logger.warning("library_sync: startScan failed: {}", e)
            # ждём конца его сканирования (SMB-монт: watcher мог не сработать)
            import time as _t

            deadline = _t.monotonic() + 180
            while _t.monotonic() < deadline:
                try:
                    st = await client.get_scan_status()
                except Exception:
                    break  # старый Navidrome без getScanStatus — идём дальше
                if not st or str(st.get("scanning")).lower() != "true":
                    break
                await _sleep(5)
            for t in incoming:
                artist = str(t.get("artist") or "").strip()
                # страховка от склеенного "Артист - Трек" (старый отправитель):
                # чистый title нужен и для search3, и для _pick_song
                title = _ls.clean_incoming_title(artist, t.get("title"))
                if not title:
                    continue
                try:
                    res = await client.search3(f"{artist} {title}".strip(), song_count=10)
                except Exception as e:
                    logger.warning("library_sync: search3 failed: {}", e)
                    continue
                songs = res.get("song") or []
                if isinstance(songs, dict):
                    songs = [songs]
                song = _pick_song(songs, artist, title)
                if not song:
                    logger.warning("library_sync: не найден в библиотеке: {} — {}", artist, title)
                    continue
                _upsert_song(server_id, song)
                matched.append({
                    "artist": song.get("artist") or artist,
                    "album": song.get("album") or t.get("album") or "",
                    "title": song.get("title") or title,
                    "external_id": str(song.get("id") or ""),
                })
        return matched

    async def _sleep(sec: int):
        import asyncio as _aio

        await _aio.sleep(sec)

    def _pick_song(songs: list, artist: str, title: str) -> dict | None:
        want_t = _ls.norm_name(title).replace(" - ", " ")
        want_a = _ls.norm_name(artist)
        fallback = None
        for s in songs:
            if not isinstance(s, dict) or not s.get("id"):
                continue
            if fallback is None:
                fallback = s
            st = _ls.norm_name(str(s.get("title") or "")).replace(" - ", " ")
            sa = _ls.norm_name(str(s.get("artist") or ""))
            if st == want_t and (not want_a or want_a in sa or sa in want_a):
                return s
        return fallback

    def _upsert_song(server_id: str, s: dict) -> None:
        sid = str(s.get("id"))
        aid = str(s.get("artistId") or "")
        aname = str(s.get("artist") or "Unknown")
        alid = str(s.get("albumId") or "")
        alname = str(s.get("album") or "Unknown Album")
        with session_scope() as db2:
            from sqlalchemy.exc import IntegrityError

            try:
                if aid:
                    ex = db2.query(Artist).filter_by(server_id=server_id, external_id=aid).first()
                    if not ex:
                        db2.add(Artist(server_id=server_id, external_id=aid, name=aname[:512]))
                    elif aname:
                        ex.name = aname[:512]
                if alid:
                    exa = db2.query(Album).filter_by(server_id=server_id, external_id=alid).first()
                    if not exa:
                        db2.add(Album(
                            server_id=server_id, external_id=alid, title=alname,
                            artist_external_id=aid or None, artist_name=aname,
                            year=_to_int(s.get("year")),
                            genre=_canon_genre(s.get("genre")),
                            cover_art_id=s.get("coverArt"),
                        ))
                    else:
                        exa.title = alname
                        exa.artist_name = aname
                        exa.year = _to_int(s.get("year")) or exa.year
                        exa.genre = _canon_genre(s.get("genre")) or exa.genre
                        exa.cover_art_id = s.get("coverArt") or exa.cover_art_id
                vals = dict(
                    title=str(s.get("title") or "Unknown"),
                    artist_external_id=aid or None,
                    artist_name=aname,
                    album_external_id=alid or None,
                    album_name=alname,
                    genre=_canon_genre(s.get("genre")),
                    duration_sec=_to_int(s.get("duration")),
                    year=_to_int(s.get("year")),
                    track_no=_to_int(s.get("track")),
                    disc_no=_to_int(s.get("discNumber")),
                    bitrate=_to_int(s.get("bitRate")),
                    suffix=s.get("suffix"),
                    size_bytes=_to_int(s.get("size")),
                    content_type=s.get("contentType"),
                    path=s.get("path"),
                    cover_art_id=s.get("coverArt"),
                    starred=_to_bool(s.get("starred")),
                    play_count=_to_int(s.get("playCount"), 0),
                    rating=_to_int(s.get("userRating") or s.get("rating")),
                    last_played_at=_parse_dt(s.get("played") or s.get("lastPlayed")),
                )
                ex_t = db2.query(Track).filter_by(server_id=server_id, external_id=sid).first()
                if not ex_t:
                    ex_t = Track(id=str(uuid.uuid4()), server_id=server_id, external_id=sid, **vals)
                    db2.add(ex_t)
                else:
                    for k, v in vals.items():
                        if v is not None:
                            setattr(ex_t, k, v)
            except IntegrityError:
                db2.rollback()

    try:
        import asyncio

        asyncio.run(_do())
    except RuntimeError as e:
        return {"status": "failure", "error": str(e)}
    except Exception as e:  # noqa: BLE001
        logger.exception("library_sync_event failed: {}", e)
        return {"status": "failure", "error": str(e)[:300]}

    # уведомления подписавшимся — группируем по артисту и альбому:
    # ≥3 треков с одним альбомом = «новый альбом», остальное = «новые треки»
    notified = 0
    try:
        with session_scope() as db:
            from app.services.notify import notify as _notify

            by_artist: dict[str, list[dict]] = {}
            by_provider: dict[str, str] = {}  # каноническое имя -> id поставщика (если прислан)
            for m in matched:
                by_artist.setdefault(m["artist"], []).append(m)
            for t in incoming:
                if isinstance(t, dict):
                    pid = str(t.get("providerArtistId") or t.get("artistId") or "").strip()
                    aname = str(t.get("artist") or "").strip()
                    if pid and aname:
                        by_provider.setdefault(aname, pid)
            for artist, items in by_artist.items():
                subs = _ls.find_subscribers(db, artist, by_provider.get(artist))
                if not subs:
                    continue
                album_groups: dict[str, list[dict]] = {}
                for it in items:
                    album_groups.setdefault((it.get("album") or "").strip(), []).append(it)
                # Заметка: (заголовок, текст, треки{id,title,artist} для докачки).
                notes: list[tuple[str, str, list[dict]]] = []
                singles: list[dict] = []
                for album, group in album_groups.items():
                    if album and len(group) >= 3:
                        titles = [g["title"] for g in group]
                        body = "\n".join(f"• {t}" for t in titles[:10])
                        if len(titles) > 10:
                            body += f"\n…и ещё {len(titles) - 10}"
                        body += f"\nТреков: {len(titles)}. Уже в библиотеке."
                        notes.append((f"«{artist}» — новый альбом «{album}\"", body, group))
                    else:
                        singles.extend(group)
                if singles:
                    titles = [g["title"] for g in singles]
                    body = "\n".join(f"• {t}" for t in titles[:10])
                    if len(titles) > 10:
                        body += f"\n…и ещё {len(titles) - 10}"
                    body += "\nУже в библиотеке."
                    notes.append((f"«{artist}» — новые треки", body, singles))
                per_user = {str(r.user_id) for r in subs if r.user_id}
                has_global = any(r.user_id is None for r in subs)
                for title, body, group in notes[:4]:
                    tracks_meta = [
                        {"id": g.get("external_id") or "",
                         "title": g.get("title") or "",
                         "artist": artist}
                        for g in group if g.get("external_id")
                    ][:50]
                    meta = {"tracks": tracks_meta} if tracks_meta else None
                    for uid in per_user:
                        if _notify(db, "discovery", title,
                                   body, user_id=uid, link="/library",
                                   meta=meta):
                            notified += 1
                    if has_global:
                        if _notify(db, "discovery", title,
                                   body, user_id=None, link="/library",
                                   meta=meta):
                            notified += 1
            db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("library_sync: notify failed: {}", e)
    return {"status": "success", "job_id": job_id,
            "matched": len(matched), "notified": notified}


def query_clap_job(limit: int = 12, train: bool = True) -> dict:
    """Крон: CLAP+LLM разбор промахов в фоне, без влияния на онлайн-поиск."""
    from app.services import query_clap

    with session_scope() as db:
        return query_clap.run(db, limit=int(limit or 12), do_train=bool(train))


def year_summary_job(year: int, draft: bool = False) -> dict:
    """Крон итогов года: сунуть расчёт в воркер, а не в тик планировщика."""
    from app.services import year_wrap

    with session_scope() as db:
        return year_wrap.run_cron(db, int(year), draft=bool(draft))