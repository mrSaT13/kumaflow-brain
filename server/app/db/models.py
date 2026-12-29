from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Optional, Callable

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Index,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.database import Base
from app.db.dialect_compat import UUIDCol, JSONCol, BlobCol


def _uuid() -> str:
    return str(uuid.uuid4())


class MediaServer(Base):
    __tablename__ = "media_servers"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    url: Mapped[str] = mapped_column(String(512), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class MediaUser(Base):
    __tablename__ = "media_users"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    server_id: Mapped[str] = mapped_column(ForeignKey("media_servers.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    __table_args__ = (UniqueConstraint("server_id", "external_id", name="uq_media_user"),)


class Artist(Base):
    __tablename__ = "artists"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    server_id: Mapped[str] = mapped_column(ForeignKey("media_servers.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    starred_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    __table_args__ = (UniqueConstraint("server_id", "external_id", name="uq_artist"),)


class Album(Base):
    __tablename__ = "albums"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    server_id: Mapped[str] = mapped_column(ForeignKey("media_servers.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    artist_external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    artist_name: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    genre: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    cover_art_id: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)

    __table_args__ = (UniqueConstraint("server_id", "external_id", name="uq_album"),)


class Track(Base):
    __tablename__ = "tracks"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    server_id: Mapped[str] = mapped_column(ForeignKey("media_servers.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(1024), nullable=False)
    artist_external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    artist_name: Mapped[Optional[str]] = mapped_column(String(512), nullable=True, index=True)
    album_external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    album_name: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    genre: Mapped[Optional[str]] = mapped_column(String(256), nullable=True, index=True)
    duration_sec: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    track_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    disc_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    bitrate: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    suffix: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    content_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    path: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    starred: Mapped[bool] = mapped_column(Boolean, default=False)
    play_count: Mapped[int] = mapped_column(Integer, default=0)
    last_played_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cover_art_id: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    # 0.5.20: трек Navidrome, которого нет в актуальном снимке («Сверка ID»/
    # скан библиотеки). NULL = всё в порядке; дата = помечен отсутствующим.
    # Волна/плейлисты такие треки не отдают (services/playable.playable_filter).
    missing_since: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("server_id", "external_id", name="uq_track"),
        Index("ix_track_artist_album", "artist_external_id", "album_external_id"),
    )


class TrackFeatures(Base):
    __tablename__ = "track_features"

    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    tempo_bpm: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    key_name: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    scale: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    energy: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    danceability: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    valence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    arousal: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    loudness_db: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    spectral_centroid: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    spectral_rolloff: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    zero_crossing_rate: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mfcc_summary: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    chroma_summary: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    mood_vector: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    mood_labels: Mapped[Optional[list]] = mapped_column(JSONCol(), nullable=True)
    analyzed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    skip_reason: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class TrackEmbedding(Base):
    __tablename__ = "track_embeddings"

    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    dim: Mapped[int] = mapped_column(Integer, nullable=False)
    vector: Mapped[bytes] = mapped_column(BlobCol(), nullable=False)
    # 0.5.19: эмбеддинг пересчитан multi-window CLAP (2–3 окна -> один вектор).
    windowed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class TrackCluster(Base):
    __tablename__ = "track_clusters"

    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    algorithm: Mapped[str] = mapped_column(String(32), primary_key=True)
    cluster_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    distance_to_center: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Lyrics(Base):
    __tablename__ = "lyrics"

    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    language: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    synced: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class TrackMetadataEnrich(Base):
    __tablename__ = "track_metadata_enrich"

    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    data: Mapped[dict] = mapped_column(JSONCol(), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ArtistMetadata(Base):
    """Метаданные артиста из KumaFlow Bridge (MusicBrainz + Last.fm).

    Аддитивный источник: не заменяет локальные жанры/поведение, а лежит
    рядом и подмешивается только там, где локального сигнала мало.
    Ключ — каноническое имя (library_sync.canonical_key), чтобы «AC/DC»
    и «ac dc» не создавали две строки. Старые/неполные ответы моста
    tolerated: все поля опциональны, источник и время синха обязательны.
    """
    __tablename__ = "artist_metadata"

    name_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="bridge")
    mbid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    country: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    artist_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    tags: Mapped[Optional[list]] = mapped_column(JSONCol(), nullable=True)
    mood_tags: Mapped[Optional[list]] = mapped_column(JSONCol(), nullable=True)
    similar_artists: Mapped[Optional[list]] = mapped_column(JSONCol(), nullable=True)
    bio_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    lastfm_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    cover_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    # Last.fm: число слушателей/прослушиваний, картинка, муд по словам тегов.
    listeners: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    playcount: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    image_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mood_valence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mood_energy: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mood_label: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    fail_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class Playlist(Base):
    __tablename__ = "playlists"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    server_id: Mapped[str] = mapped_column(ForeignKey("media_servers.id", ondelete="CASCADE"))
    external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("media_users.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    # Пояснение к плейлисту («почему такой микс»). Раньше колонки не было
    # вообще: ИИ генерировал comment, он возвращался в ответе API и молча
    # терялся — ни показать, ни выгрузить в Navidrome было нечего.
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False)
    is_auto_generated: Mapped[bool] = mapped_column(Boolean, default=False)
    generated_playlist_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    generated_for_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PlaylistTrack(Base):
    __tablename__ = "playlist_tracks"

    playlist_id: Mapped[str] = mapped_column(
        ForeignKey("playlists.id", ondelete="CASCADE"), primary_key=True
    )
    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PlayHistory(Base):
    __tablename__ = "play_history"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    # Оба FK — в горячих WHERE на каждый опрос виджета/волны (агрегаты вкуса
    # гонят SELECT ... WHERE user_id по play_history целиком). Без индекса —
    # Seq Scan всей таблицы на каждый поллинг, слоты пула стоят занятыми,
    # и всё остальное падает в QueuePool timeout. См. schema_patch.ensure_indexes.
    user_id: Mapped[str] = mapped_column(ForeignKey("media_users.id", ondelete="CASCADE"), index=True)
    track_id: Mapped[str] = mapped_column(ForeignKey("tracks.id", ondelete="CASCADE"), index=True)
    played_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    # 0.5.16: происхождение записи. 'onboarding' — синтетика визарда
    # cold-start (seed-taste), NULL — реальное прослушивание с клиента.
    # Нужна, чтобы не путать «выбрал жанр в мастере» с настоящим лайком.
    source: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)


class Favorite(Base):
    __tablename__ = "favorites"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    starred_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # 0.5.16: 'onboarding' — лайк поставлен визардом cold-start (seed-taste),
    # NULL — реальный лайк пользователя. Синтетика не должна делать
    # холодного слушателя «тёплым» по порогу likes_threshold.
    source: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)


class TrackDislike(Base):
    """Дизлайк трека (порт mobile TrackRating.like=false).

    source: manual (кнопка), rating (оценка <=2 из Navidrome), skip3 (3 скипа).
    """

    __tablename__ = "track_dislikes"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    source: Mapped[str] = mapped_column(String(16), default="manual", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ArtistBan(Base):
    """Бан артиста / временное охлаждение.

    reason: manual (постоянный), auto3/cooldown_auto (авто), mobile/desktop (синк),
    cooldown_manual (ручное "не предлагать N дней").
    expires_at: NULL = постоянно; иначе активно до этого времени.
    """

    __tablename__ = "artist_bans"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    artist_name: Mapped[str] = mapped_column(String(512), primary_key=True)
    artist_external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    reason: Mapped[str] = mapped_column(String(16), default="manual", nullable=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ArtistSubscription(Base):
    """Подписка пользователя на артиста (Library Sync).

    Игрок присылает «следи за артистом» → мозг ретранслирует во внешний
    сервис-поставщик треков; когда тот сообщает о новых релизах — шлём
    уведомление подписавшимся.
    user_id NULL = глобальная подписка (уведомить всех пользователей).
    artist_external_id — artistId в Navidrome (если известен);
    provider_artist_id — id артиста на стороне поставщика (для отписки).
    Матчинг входящих событий — по имени (нормализовано), затем по id.
    Новая таблица — create_all создаёт сам.
    """

    __tablename__ = "artist_subscriptions"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    artist_name: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    artist_external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    provider_artist_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "artist_name", name="uq_artist_sub"),
    )


class TasteTombstone(Base):
    """Надгробие удалённого вкуса: разбан/анлайк/снятие дизлайка.

    Без этого удаления не расходятся по устройствам (мерж только добавлял).
    kind: 'ban' | 'like' | 'dislike'.
    key: artist_name (ban) или external_id трека (like/dislike).
    aux: artist_external_id (ban) или track uuid (like/dislike).
    Порядок конфликтов — по монотонному id (serial), часы сервера могут
    врать: для LWW важна монотонность одного источника, а не точность.
    Строки старше 30 дней подчищает sync_to_mobile.
    """

    __tablename__ = "taste_tombstones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    key: Mapped[str] = mapped_column(String(512), nullable=False)
    aux: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    deleted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PlayEvent(Base):
    """Богатое событие прослушивания (порт mobile PlayEvent + TrackRating счётчики).

    action: play, complete, skip, replay, seek_back, abandon.
    hour/day_of_week денормализованы для паттернов «когда слушает».
    """

    __tablename__ = "play_events"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), index=True
    )
    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), index=True
    )
    action: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    position_sec: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    hour: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    day_of_week: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    # Point 1: additive telemetry. All fields are optional for old players.
    event_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    play_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    radio_session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    batch_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    sequence: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    rendered_position: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    listened_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    end_position_sec: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    track_duration_sec: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    event_timestamp: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    change_reason: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    event_source: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    context: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    context_item: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    event_from: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    id_for_from: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    settings_snapshot: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    event_data: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)

    __table_args__ = (Index("ix_play_event_user_track", "user_id", "track_id"),)


class WaveSession(Base):
    """Рото-подобная сессия волны (A: session contract).

    Одна строка на radio_session_id. В отличие от wave_settings (общие пилюли
    пользователя), здесь живёт состояние конкретной ленты: сиды, снимок
    настроек, очередь, версия/ревизия и id_for_from. Новый radio_session_id —
    новая сессия; смена settings* поднимает wave_version и rebuild_reason.
    """

    __tablename__ = "wave_sessions"

    radio_session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), index=True
    )
    device_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    base_seed: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    seeds: Mapped[Optional[list]] = mapped_column(JSONCol(), nullable=True)
    accepted_seeds: Mapped[Optional[list]] = mapped_column(JSONCol(), nullable=True)
    setting_diversity: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    setting_mood_energy: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    setting_language: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    settings_snapshot: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    queue: Mapped[Optional[list]] = mapped_column(JSONCol(), nullable=True)
    current_track_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    batch_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    sequence: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    id_for_from: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    rebuild_reason: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    wave_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    wave_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class TrackTimeStat(Base):
    """Паттерн «часто в этот час» (порт mobile time_aware_history).

    play/complete/replay — plays, like — likes, skip — skips. Читается суммой
    по часам h-1/h/h+1 с затуханием recency (см. wave.time_bonus_for).
    """

    __tablename__ = "track_time_stats"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    hour: Mapped[int] = mapped_column(Integer, primary_key=True)
    plays: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    likes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skips: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_played: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    __table_args__ = (Index("ix_time_stat_user_hour", "user_id", "hour"),)


class TasteArm(Base):
    """Рука MAB-бандита (порт mobile multi_armed_bandit, epsilon-greedy).

    kind: artist/genre; context: daypart_weekday, daypart_weekend
    (morning/day/evening/night × wd/we). reward/pulls — скользящее среднее
    награды: like+10, replay+15, seek_back+8, complete+5, skip_early-5,
    skip_late-2, abandon-3. Explore — джиттером скоринга, exploit — бустом.
    """

    __tablename__ = "taste_arms"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(512), primary_key=True)
    context: Mapped[str] = mapped_column(String(16), primary_key=True)
    pulls: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reward: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (Index("ix_taste_arm_user_ctx", "user_id", "context"),)


class UserCredential(Base):
    """Шифрованный пароль Navidrome пользователя (opt-in автообновление вкусов).

    Хранится ТОЛЬКО шифротекст Fernet; ключ — в env TASTE_VAULT_KEY (секрет
    compose, не в базе). Без ключа расшифровка невозможна.
    """

    __tablename__ = "user_credentials"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    enc_password: Mapped[bytes] = mapped_column(BlobCol(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class TrackStat(Base):
    """Агрегат прослушиваний (user, track) — одна строка на пару.

    Для bulk-синка с мобилы (TrackRating целиком) и обмена обратно:
    upsert без раздувания PlayHistory тысячами строк.
    """

    __tablename__ = "track_stats"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    plays: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skips: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    early_skips: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    replays: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    seek_backs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    abandons: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    mobile_score: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_played: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class TasteProfile(Base):
    """Слепок вкусов (user_id PK): свой + прилетевший с мобилы.

    mobile: точная копия MLProfile (preferredGenres/Artists, liked/disliked
    external ids, banned, artistDislikeCounts) — для обмена и подмешивания
    в серверный скоринг (точнее волна и плейлисты).
    """

    __tablename__ = "taste_profiles"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    genres: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    artists: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    mobile_genres: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    mobile_artists: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    mobile_liked: Mapped[list] = mapped_column(JSONCol(), default=list, nullable=False)
    mobile_disliked: Mapped[list] = mapped_column(JSONCol(), default=list, nullable=False)
    mobile_banned: Mapped[list] = mapped_column(JSONCol(), default=list, nullable=False)
    mobile_counts: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    mobile_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Кто последним писал слепок вкусов: "mobile" | "desktop" | имя клиента
    # (старые записи = мобила). desktop_synced_at — время последнего синка
    # с десктопа (мобила — mobile_synced_at). sync_sources — {source: iso}
    # для ВСЕХ клиентов (третий плеер уже не схлопывается в «мобилу»).
    # Колонки создаются самопочинкой в taste._ensure_sync_cols (миграций пока нет,
    # схема поднимается через create_all, который колонки не добавляет).
    mobile_sync_source: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    desktop_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    sync_sources: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    # Слепок вкуса ПО ИСТОЧНИКАМ: {source: {genres, artists, liked, disliked,
    # banned, counts, at}}. Один общий слепок на всех клиентов — это баг:
    # последний записавший затирал предыдущего (яндекс-импорт шёл как
    # «mobile» и стирал мобильный профиль). Теперь у каждого источника своя
    # корзина, а поля mobile_* — СЛИЯНИЕ всех корзин (их читает скоринг).
    sync_profiles: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class LocalFileLink(Base):
    """Файл с диска, уже приклеенный к треку Navidrome.

    Зачем. `external_id` локального трека — это хэш пути к файлу, и при
    сканировании код спрашивает базу «есть ли такой файл?». Стройку дублей
    удаляет — а следующее сканирование создаёт её заново, и через неделю всё
    выглядит так, будто чинить бесполезно.

    Здесь лежит сам факт «этот файл уже учтён», и лежит он на строке Navidrome,
    поэтому переживает удаление локальной копии. Сканер спрашивает эту таблицу
    перед созданием `disk:`-строки и не плодит дубликат.

    CASCADE намеренный: если трек Navidrome удалён, ссылка исчезает и при
    следующем сканировании файл вернётся в базу — так пропавший трек
    восстанавливается сам, без ручного вмешательства.
    """

    __tablename__ = "local_file_links"

    # external_id локального трека: "disk:" + sha1[:40].
    path_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class DeviceName(Base):
    """Человекочитаемое имя устройства плеера.

    Слоты волны (`wave:live:{user}:{slot}`) называются стабильными UUID —
    в селекторе волны и в «Продолжить с …» они выглядят как
    EF9D7D06-4AED-… и ни о чём не говорят. Здесь лежит переименование
    «слот → Десктоп ПК», одно на пользователя.

    Изоляция: PK включает owner_user_id — чужие устройства не видны и не
    правятся даже при прямом обращении (эндпоинт /api/me/* вообще не
    принимает user_id, берёт владельца из токена). Новая таблица —
    create_all создаёт сам, как local_file_links.
    """

    __tablename__ = "device_names"

    owner_user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    device_slot: Mapped[str] = mapped_column(String(64), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class WaveSeed(Base):
    """Активный сид радио-волны («волна по Eminem») — один на пользователя.

    Мозг ЗАПИСЫВАЕТ сид при старте радио и ОТДАЁТ его для капсулы на главной:
    зашёл через неделю — видишь «волна по Eminem», жмёшь — докручивает дальше.
    kind: 'artist' (ref = имя артиста) или 'track' (ref = track_id).
    label — человекочитаемое («Eminem», «City on Lockdown») для капсулы.
    Новая таблица — create_all создаёт сам.
    """

    __tablename__ = "wave_seeds"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="artist")
    ref: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    label: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    playlist_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("playlists.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class WaveSettings(Base):
    """Общие настройки «Моей волны» (user_id PK): одна волна на всех устройствах.

    Пилюли (mood/activity/characteristic/language), выбранные на любом плеере,
    лежат здесь — остальные подхватывают при старте. Сброс на одном устройстве
    (PUT {} / DELETE) виден всем: version растёт, очередь перестраивается
    следующей докруткой. Новая таблица — create_all создаёт сам.
    """

    __tablename__ = "wave_settings"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    settings: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class ScanRun(Base):
    __tablename__ = "scan_runs"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    server_id: Mapped[str] = mapped_column(ForeignKey("media_servers.id", ondelete="CASCADE"))
    phase: Mapped[str] = mapped_column(String(64), nullable=False, default="library")
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    total_items: Mapped[int] = mapped_column(Integer, default=0)
    processed_items: Mapped[int] = mapped_column(Integer, default=0)
    # list_runs идёт ORDER BY started_at DESC LIMIT 100: без индекса — сортировка
    # всей таблицы (см. schema_patch.ensure_indexes).
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    metadata_extra: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)


class ScanLog(Base):
    __tablename__ = "scan_logs"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("scan_runs.id", ondelete="CASCADE"), index=True
    )
    level: Mapped[str] = mapped_column(String(16), default="info")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class CronJob(Base):
    __tablename__ = "cron_jobs"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    cron_expr: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    payload: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    # Наблюдаемость. Раньше у задачи было только last_run_at, поэтому по UI нельзя
    # было отличить «запустилась и упала» от «вообще ни разу не запускалась», а по
    # логам — найти причину. Теперь видно, что произошло с последним запуском.
    last_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)  # ok|error|running
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    next_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    run_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    fail_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONCol(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Notification(Base):
    """Колокол: воркеры пишут сюда итоги (ночной импорт, открытия, дрейф).

    user_id NULL = глобальное (видно всем). Прочитано = read_at NOT NULL.
    """

    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), default="info", nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    body: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    link: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    # Структурная нагрузка (плеер её читает, веб игнорирует): для новинок
    # от подписок — {"tracks": [{id, title, artist, album}]} с id медиа-сервера.
    meta: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class TasteSnapshot(Base):
    """Недельный слепок вкуса (понедельник): веса жанров/артистов + счётчики.

    Для дрейфа («ушёл из рока в эмбиент»). Снимает крон по понедельникам.
    """

    __tablename__ = "taste_snapshots"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    week: Mapped[date] = mapped_column(Date, primary_key=True)
    genres: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    artists: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    counts: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class RecommendationFeedback(Base):
    """Что реально вышло из рекомендации — чтобы можно было мерить волну.

    Зачем: без этого улучшать скоринг приходится вслепую. События прослушивания
    (PlayEvent) уже есть, но там нет двух вещей: что трек был предложен
    СИСТЕМОЙ (а не найден юзером сам) и с какой уверенностью/по какой причине.
    Поэтому ставка на 0.9 и на 0.3 неразличимы, и невозможно понять, какой из
    признаков в wave.py реально работает.

    Строка = один показ: served_* заполняется при выдаче, outcome_* — когда
    пришло событие от клиента. outcome=None означает «показали, но сигнала нет».
    """

    __tablename__ = "recommendation_feedback"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), index=True
    )
    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), index=True
    )
    # откуда: wave | daily | smart | weekly | ai | discovery | manual
    source: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    reason: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    score: Mapped[Optional[float]] = mapped_column(nullable=True)
    rank: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    served_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    # None = сигнала нет; played|early_skip|skipped|completed|abandoned|liked|disliked
    outcome: Mapped[Optional[str]] = mapped_column(String(16), nullable=True, index=True)
    position_sec: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    duration_sec: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Point 1: recommendation provenance. Additive / backward-compatible.
    event_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    play_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    radio_session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    batch_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    sequence: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    rendered_position: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    listened_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    end_position_sec: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    track_duration_sec: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    reason_code: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    change_reason: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    score_breakdown: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    settings_snapshot: Mapped[Optional[dict]] = mapped_column(JSONCol(), nullable=True)
    rebuild_reason: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    id_for_from: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        Index("ix_recfb_user_served", "user_id", "served_at"),
        Index("ix_recfb_user_source_outcome", "user_id", "source", "outcome"),
    )


class ApiToken(Base):
    """API-токен для связки плеер <-> мозг (создаётся в веб-UI, без compose).

    Храним только sha256-хэш; plaintext показывается один раз при создании.
    scopes: wave (волна/now-playing), sync (синк вкусов/событий/оценок),
    covers (обложки), playlists (weekly/discovery/export), admin (всё).
    """

    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    owner_user_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False, default="mobile")
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    prefix: Mapped[str] = mapped_column(String(12), nullable=False, default="")
    scopes: Mapped[list] = mapped_column(JSONCol(), default=list, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class QueryAlias(Base):
    """Выученное соответствие «как сказал → как на самом деле».

    Голос/ASR пишет «Эминем» кириллицей, в каталоге «Eminem». Мозг один раз
    сообразил (сам, по фонетике или по твоему поведению) и запомнил — дальше
    такой запрос разбирается мгновенно.

    alias — нормализованный ключ (norm_key), target_name — как в каталоге.
    user_id IS NULL — алиас общий (мозг один на всех).
    source: auto (нашёл сам) | behavior (вывел из твоих действий) | confirmed
    (ты подтвердил голосом/тапом).
    """

    __tablename__ = "query_aliases"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    alias: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="artist")
    target_name: Mapped[str] = mapped_column(String(512), nullable=False)
    target_external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="auto")
    hits: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_query_alias_lookup", "alias", "kind"),
    )


class AiSuggestion(Base):
    """Предложения ИИ по непонятному слову — ждут решения юзера.

    Мозг не умеет догадываться о словах, которых нет в библиотеке, поэтому
    подключает модель: она получает список названий из твоей библиотеки и
    предлагает, что ты имел в виду. Ты подтверждаешь («да, это оно») — и
    мозг запоминает соответствие, или отклоняешь — и больше не спрашивает.

    suggestions — список {name, score, why, kind, source}.
    """

    __tablename__ = "ai_suggestions"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    query: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="artist")
    suggestions: Mapped[list] = mapped_column(JSONCol(), default=list, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="ai")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_ai_suggestion_open", "status", "created_at"),
    )


class QueryMiss(Base):
    """Запрос, который не нашёл ничего — сырьё для самообучения.

    Мозг копит такие промахи и сам (без твоих тыков) пытается догадаться:
    «эминем» → «Eminem». Если догадался уверенно — заводит query_aliases.
    """

    __tablename__ = "query_misses"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    query: Mapped[str] = mapped_column(String(512), nullable=False)
    norm: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="artist")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="voice")
    resolved: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    __table_args__ = (
        Index("ix_query_miss_open", "resolved", "created_at"),
    )


class QueryLog(Base):
    """Журнал всех запросов «спасателя»: и удачных, и промахов.

    Удачные запросы раньше терялись: мозг учился только на промахах и
    подтверждениях, а «скиндред» → Skindred, сработавший с первого раза,
    нигде не оставался. Теперь каждый запрос виден в вебе, а уверенный
    ответ дополнительно закрепляется алиасом (и попадает в обучение
    микромодели). Новая таблица — create_all создаёт сам.
    """

    __tablename__ = "query_logs"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    query: Mapped[str] = mapped_column(String(512), nullable=False)
    norm: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="artist")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="voice")
    # hit_library | hit_alias | learned | miss
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="miss", index=True)
    target_name: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    target_external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    confident: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    __table_args__ = (
        Index("ix_query_log_created", "created_at"),
    )


class YearSummary(Base):
    """Итоги года по пользователю: цифры + (если есть LLM) красивая история.

    Считается фоном (крон 24 декабря и финал 2 января) и по кнопке в вебе.
    `numbers` — сырые агрегаты, их же отдаём клиентам по API: плееры могут
    показать свои итоги сами, без текста модели. `story` — готовый текст на
    языке `story_lang`; если LLM недоступна — пусто, веб показывает цифры.
    """

    __tablename__ = "year_summaries"

    id: Mapped[str] = mapped_column(UUIDCol(), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    year: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    numbers: Mapped[dict] = mapped_column(JSONCol(), default=dict, nullable=False)
    story: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    story_lang: Mapped[str] = mapped_column(String(8), default="ru", nullable=False)
    model: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="ready", nullable=False)
    draft: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    __table_args__ = (
        UniqueConstraint("user_id", "year", name="uq_year_summary"),
    )


class AudioFingerprint(Base):
    """Локальный Shazam: спектральные пиковые хэши трека (Dejavu-принцип).

    Строка = один хэш (f1|f2|dt) с оффсетом. Матчинг — гистограммой дельт
    оффсетов (см. services/sonar.py). Новая таблица — create_all создаёт сам.
    Объём: ~500 хэшей на трек при ENROLL_SECONDS=90 (см. sonar.py).
    """

    __tablename__ = "audio_fingerprints"

    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    h: Mapped[str] = mapped_column(String(16), primary_key=True, index=True)
    t_off: Mapped[float] = mapped_column(Float, primary_key=True)

    __table_args__ = (
        Index("ix_audiofp_hash", "h"),
    )


class SonarFailure(Base):
    """Трек, который не удалось отпечатать Сонаром.

    После `max` попыток воркер перестаёт брать трек в пачки (чтобы битый
    файл/недоступный источник не крутился вечно). Успешный enroll или
    force-пересчёт удаляют запись. Новая таблица — create_all создаёт сам.
    """

    __tablename__ = "sonar_failures"

    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_failed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ClapAudioFailure(Base):
    """Трек, который не удалось закодировать CLAP-аудио.

    Аналог SonarFailure: недоступный в Navidrome трек (code 70) или битый
    файл не должен навсегда крутиться в начале каждой пачки и вечно
    оставлять задачи «частично». После нескольких попыток трек уходит
    в карантин (повтор через сутки), а пачка идёт дальше. Успешный
    эмбеддинг запись удаляет. Новая таблица — create_all создаёт сам.
    """

    __tablename__ = "clap_audio_failures"

    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_failed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class TrackTag(Base):
    """0.5.17: zero-shot CLAP-теги трека (жанр/настроение/инструменты/вокал/
    энергия/эпоха), посчитанные из уже готового аудио-эмбеддинга без
    повторного декодирования аудио.

    tags — компактный список [["genre:rock", "genre", "рок", 0.31], ...],
    отсортированный по убыванию score (top-N); при чтении превращается в
    [{key, cat, label, score}]. Новая таблица: create_all создаёт её сам,
    schema_patch не нужен.
    """

    __tablename__ = "track_tags"

    track_id: Mapped[str] = mapped_column(
        ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True
    )
    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    tags: Mapped[list] = mapped_column(JSONCol(), nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class TasteFeedback(Base):
    """0.5.18: явные ручки вкуса из волны/плеера.

    kind: artist | genre | mood | tag
    weight: >0 «больше такого», <0 «меньше такого» / «не в этом вайбе»
    (копятся по +1/-1, клампятся в сервисе). Применяется в score_candidates
    как небольшой буст/штраф; не заменяет баны и основные каналы.
    """

    __tablename__ = "taste_feedback"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("media_users.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    value: Mapped[str] = mapped_column(String(512), primary_key=True)
    weight: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    __table_args__ = (Index("ix_taste_feedback_user_kind", "user_id", "kind"),)
