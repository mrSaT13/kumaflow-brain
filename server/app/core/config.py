from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


MediaServerType = Literal["navidrome", "jellyfin", "emby", "lyrion", "none"]
AiProvider = Literal["NONE", "OLLAMA", "OLLAMA_CLOUD", "OPENAI", "GEMINI", "MISTRAL", "OPENCODE", "LMSTUDIO"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "KumaFlow Brain"
    app_version: str = "0.5.18.1"
    env: Literal["dev", "prod"] = "dev"
    log_level: str = "INFO"
    # Часовой пояс «домашнего» времени: границы суток для daily-плейлистов,
    # срабатывание крона, контекст утро/вечер в волне, подписи времени в API.
    # IANA-имя (Europe/Samara) или фиксированный сдвиг (+4). Дефолт UTC.
    app_timezone: str = "UTC"

    api_host: str = "0.0.0.0"
    api_port: int = 8000
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])
    # Разрешать CORS-запросы с любого RFC1918-адреса. В prod по умолчанию
    # выключено: должен быть явный whitelist в CORS_ORIGINS.
    cors_allow_lan_regex: bool = False

    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_user: str = "kumaflow"
    postgres_password: str = "kumaflow"
    postgres_db: str = "kumaflow"
    db_url_override: str = ""  # e.g. sqlite:///./kumaflow.db for local dev without docker

    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0

    media_server_type: MediaServerType = "navidrome"
    navidrome_url: str = ""
    navidrome_user: str = ""
    navidrome_password: str = ""

    jellyfin_url: str = ""
    jellyfin_user_id: str = ""
    jellyfin_token: str = ""

    emby_url: str = ""
    emby_user_id: str = ""
    emby_token: str = ""

    lyrion_url: str = ""

    ai_provider: AiProvider = "NONE"
    openai_api_key: str = ""
    openai_server_url: str = "https://api.openai.com/v1/chat/completions"
    openai_model_name: str = "gpt-4o-mini"
    ollama_server_url: str = "http://localhost:11434"
    ollama_model_name: str = "llama3.1"
    # Ollama Cloud (https://ollama.com) — ключ из https://ollama.com/settings
    ollama_cloud_api_key: str = ""
    ollama_cloud_model: str = "llama3.1"
    gemini_api_key: str = ""
    mistral_api_key: str = ""
    # OpenCode Zen: каталог моделей и OpenAI-совместимый чат-эндпоинт.
    # Бесплатные модели определяем по price=0 в /models (см. services.ai).
    opencode_server_url: str = "https://opencode.ai/zen/v1"
    opencode_chat_url: str = "https://opencode.ai/inference/openai/v1/chat/completions"
    opencode_api_key: str = ""
    # LM Studio: локальный OpenAI-совместимый сервер (по умолчанию http://localhost:1234/v1).
    lmstudio_server_url: str = "http://localhost:1234/v1/chat/completions"
    lmstudio_model_name: str = ""
    lmstudio_api_key: str = ""

    clap_enabled: bool = False
    # Аудио-эмбеддинги CPU ONNX (DCLAP-audio / MusiCNN) — opt-in для динозавров.
    # Выкл по умолчанию: скоринг 1в1 как раньше (9 librosa-фич).
    # Вкл: гибрид w*audio_emb + (1-w)*librosa, при отсутствии emb — автофолбек.
    clap_audio_enabled: bool = False
    clap_audio_threads: int = 1  # потоков ONNX на трек; 1 = не душит CPU
    clap_audio_weight: float = 0.7  # вес audio_emb в гибриде (0..1)
    use_gpu_clustering: bool = False

    # Сейф паролей Navidrome (opt-in автообновление вкусов, Fernet).
    # Ключ генерируется один раз и живёт в секретах compose, НЕ в базе.
    taste_vault_key: str = ""

    # Токен связки плеер <-> мозг. Пусто = auth выключен (доверенная LAN, как раньше).
    # Задать один раз: openssl rand -hex 32, вписать в compose И в настройки плеера.
    brain_api_token: str = ""

    yandex_music_token: str = ""
    yandex_music_enabled: bool = False

    # Мост метаданных (MusicBrainz / Last.fm). Адрес задаётся из веб-UI
    # (Настройки → Мост) и хранится в БД; env — только дефолт.
    bridge_url: str = ""
    bridge_enabled: bool = False
    # Last.fm-логин для эндпоинта top-artists (личный топ прослушиваний).
    lastfm_user: str = ""

    # Library Sync — внешний сервис-поставщик треков (адрес + токен).
    # Задаётся из веб-UI (Настройки → Library Sync) и хранится в БД;
    # env — только дефолт для первого запуска.
    library_sync_url: str = ""
    library_sync_token: str = ""

    # Audiobookshelf (книги) — опционально; основной способ настройки — веб-UI
    # мозга (AppSetting.audiobookshelf, токен шифром в Vault). Env — fallback.
    audiobookshelf_url: str = ""
    audiobookshelf_token: str = ""
    audiobookshelf_enabled: bool = True

    # Настоящий аудио-анализ (worker): где лежат файлы и сколько брать за прогон.
    # MUSIC_DIR — та же папка музыки, что у Navidrome (только чтение).
    # Если не задан — worker тянет аудио стримом из Navidrome через Subsonic API.
    music_dir: str = ""
    analysis_sample_seconds: int = 90
    analysis_max_tracks_per_run: int = 40  # размер одного RQ-чанка (0 = 100, но не больше лимита job_timeout)
    analysis_per_track_timeout_sec: int = 180  # дедлайн на один трек (скачка+librosa); превышение = skip
    analysis_max_duration_sec: int = 600  # треки длиннее — пропуск без анализа (skip_long_track): миксы/сборники жгут CPU
    analysis_job_timeout_sec: int = 1800  # RQ job_timeout на чанк: должен быть больше времени 40 треков (~8-10 мин)
    analysis_auto_continue: bool = True  # сам ставить следующий чанк в очередь, пока есть остаток

    mutagen_writeback: bool = False  # если True — пишет mood/genre/key/bpm в теги файлов (только локальные)
    mutagen_writeback_backup: bool = False  # делать .bak копию перед записью

    yandex_music_throttle_sec: float = 1.2  # задержка между запросами к api.music.yandex.net
    yandex_music_cache_ttl_hours: int = 72

    lyrics_providers: list[str] = Field(default_factory=lambda: ["lyrics.ovh", "musixmatch"])
    lyrics_user_agent: str = "Mozilla/5.0 (compatible; KumaFlowBrain/0.1)"

    @property
    def database_url(self) -> str:
        if self.db_url_override:
            return self.db_url_override
        return (
            f"postgresql+psycopg2://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def redis_url(self) -> str:
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"

    # Поля-секреты: значение-плейсхолдер из публичного docker-compose.yml
    # (CHANGE_ME_*) никогда не является валидным секретом — оно известно всем.
    # Пусто = фича выключена (auth off / vault off), это легально.
    #
    # postgres_password здесь НЕТ сознательно: пароль инициализирует pgdata
    # один раз при первом старте, смена env потом НЕ меняет пароль в БД —
    # fail-fast на апгрейде клал бы рабочие связки (backend+postgres с одним
    # плейсхолдером) и толкал бы юзера сменить пароль только в env, что дало
    # бы рассинхрон с pgdata (auth failed). Только warning (см. ниже).
    _SECRET_FIELDS = (
        "brain_api_token",
        "taste_vault_key",
        "navidrome_password",
        "openai_api_key",
        "ollama_cloud_api_key",
        "gemini_api_key",
        "mistral_api_key",
        "opencode_api_key",
        "lmstudio_api_key",
        "yandex_music_token",
        "audiobookshelf_token",
        "jellyfin_token",
        "emby_token",
    )

    @model_validator(mode="after")
    def _reject_placeholder_secrets(self):
        import logging as _logging

        bad = [
            name.upper()
            for name in self._SECRET_FIELDS
            if "CHANGE_ME" in (str(getattr(self, name, "") or "").upper())
        ]
        if bad:
            raise ValueError(
                f"placeholder secret(s) not replaced: {', '.join(bad)}. "
                "Впиши реальные значения в docker-compose.yml на сервере "
                "(репозиторий публичный — плейсхолдеры знают все)."
            )
        # Внутренний пароль postgres с плейсхолдером — работает (обе стороны
        # совпадают), но небезопасно: предупреждаем, не роняем.
        if "CHANGE_ME" in (str(self.postgres_password or "").upper()):
            _logging.getLogger("kumaflow").warning(
                "POSTGRES_PASSWORD — плейсхолдер из публичного репозитория. "
                "Срочно не горит (БД внутри docker-сети), но смени при случае: "
                "ALTER USER ... PASSWORD + тот же пароль в compose для backend "
                "и postgres одновременно (pgdata помнит старый пароль!)."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
