from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _path_env(name: str, default: str) -> Path:
    return Path(os.getenv(name, default)).expanduser()


def _optional_path_env(name: str) -> Path | None:
    raw = os.getenv(name, "").strip()
    return Path(raw).expanduser() if raw else None


def _default_ffmpeg_threads() -> int:
    return max(1, min(4, os.cpu_count() or 1))


@dataclass(frozen=True)
class Settings:
    data_dir: Path = _path_env("HOME_TV_DATA_DIR", "/data")
    transcode_root: Path | None = field(
        default_factory=lambda: _optional_path_env("HOME_TV_TRANSCODE_DIR")
    )
    movies_dir: Path = _path_env("HOME_TV_MOVIES_DIR", "/data/movies")
    tv_dir: Path = _path_env("HOME_TV_TV_DIR", "/data/tv")
    music_dir: Path = _path_env("HOME_TV_MUSIC_DIR", "/data/music")
    downloads_dir: Path = _path_env("HOME_TV_DOWNLOADS_DIR", "/downloads")
    subtitles_dir: Path = _path_env("HOME_TV_SUBTITLES_DIR", "/subtitles")
    plex_config_dir: Path = _path_env("HOME_TV_PLEX_CONFIG_DIR", "/plex-config")
    plex_db_path: str = os.getenv("HOME_TV_PLEX_DB_PATH", "")
    host: str = os.getenv("HOME_TV_HOST", "0.0.0.0")
    port: int = _int_env("HOME_TV_PORT", 8099)
    secret_key: str = os.getenv("HOME_TV_SECRET_KEY", "dev-insecure-change-me")
    admin_users: str = os.getenv("HOME_TV_ADMIN_USERS", "")
    enable_direct_downloads: bool = _bool_env("HOME_TV_ENABLE_DIRECT_DOWNLOADS", True)
    repair_download_permissions: bool = _bool_env("HOME_TV_REPAIR_DOWNLOAD_PERMISSIONS", False)
    max_direct_download_gb: int = _int_env("HOME_TV_MAX_DIRECT_DOWNLOAD_GB", 80)
    probe_on_scan: bool = _bool_env("HOME_TV_PROBE_ON_SCAN", True)
    generate_art: bool = _bool_env("HOME_TV_GENERATE_ART", True)
    opensubtitles_api_key: str = os.getenv("OPENSUBTITLES_API_KEY", "")
    opensubtitles_username: str = os.getenv("OPENSUBTITLES_USERNAME", "")
    opensubtitles_password: str = os.getenv("OPENSUBTITLES_PASSWORD", "")
    opensubtitles_base_url: str = os.getenv(
        "OPENSUBTITLES_BASE_URL", "https://api.opensubtitles.com/api/v1"
    )
    subdl_api_key: str = os.getenv("SUBDL_API_KEY", "")
    subdl_base_url: str = os.getenv("SUBDL_BASE_URL", "https://api.subdl.com/api/v1")
    subdl_download_base_url: str = os.getenv("SUBDL_DOWNLOAD_BASE_URL", "https://dl.subdl.com")
    subtitle_languages: str = os.getenv("HOME_TV_SUBTITLE_LANGUAGES", "en,pl")
    omdb_api_key: str = os.getenv("OMDB_API_KEY", "")
    omdb_base_url: str = os.getenv("OMDB_BASE_URL", "https://www.omdbapi.com/")
    tmdb_api_key: str = os.getenv("TMDB_API_KEY", "")
    tmdb_read_access_token: str = os.getenv("TMDB_READ_ACCESS_TOKEN", "")
    tmdb_base_url: str = os.getenv("TMDB_BASE_URL", "https://api.themoviedb.org/3")
    tmdb_image_base_url: str = os.getenv("TMDB_IMAGE_BASE_URL", "https://image.tmdb.org/t/p/w342")
    tvmaze_enabled: bool = _bool_env("HOME_TV_TVMAZE_ENABLED", True)
    tvmaze_base_url: str = os.getenv("TVMAZE_BASE_URL", "https://api.tvmaze.com")
    musicbrainz_enabled: bool = _bool_env("HOME_TV_MUSICBRAINZ_ENABLED", True)
    musicbrainz_base_url: str = os.getenv("MUSICBRAINZ_BASE_URL", "https://musicbrainz.org/ws/2")
    musicbrainz_user_agent: str = os.getenv(
        "MUSICBRAINZ_USER_AGENT", "HomeTV/0.1.0 (self-hosted media server)"
    )
    ai_api_url: str = os.getenv("AI_API_URL", "")
    ai_api_key: str = os.getenv("AI_API_KEY", "")
    ai_api_model: str = os.getenv("AI_API_MODEL", "")
    ai_api_timeout_seconds: int = _int_env("AI_API_TIMEOUT_SECONDS", 90)
    ai_classification_enabled: bool = _bool_env("HOME_TV_AI_CLASSIFICATION_ENABLED", True)
    ai_classification_max_groups: int = _int_env("HOME_TV_AI_CLASSIFICATION_MAX_GROUPS", 10)
    ai_classification_budget_seconds: int = _int_env("HOME_TV_AI_CLASSIFICATION_BUDGET_SECONDS", 120)
    public_url: str = os.getenv("HOME_TV_PUBLIC_URL", "").rstrip("/")
    mail_provider: str = os.getenv("HOME_TV_MAIL_PROVIDER", "disabled").strip().lower()
    mail_from: str = os.getenv("HOME_TV_MAIL_FROM", "")
    resend_api_key: str = os.getenv("RESEND_API_KEY", "")
    smtp_host: str = os.getenv("HOME_TV_SMTP_HOST", "smtp.gmail.com")
    smtp_port: int = _int_env("HOME_TV_SMTP_PORT", 587)
    smtp_username: str = os.getenv("HOME_TV_SMTP_USERNAME", "")
    smtp_password: str = os.getenv("HOME_TV_SMTP_PASSWORD", "")
    smtp_starttls: bool = _bool_env("HOME_TV_SMTP_STARTTLS", True)
    smtp_ssl: bool = _bool_env("HOME_TV_SMTP_SSL", False)
    mail_poll_seconds: int = _int_env("HOME_TV_MAIL_POLL_SECONDS", 5)
    mail_max_attempts: int = _int_env("HOME_TV_MAIL_MAX_ATTEMPTS", 6)
    playback_conversion_workers: int = _int_env("HOME_TV_PLAYBACK_CONVERSION_WORKERS", 1)
    playback_ffmpeg_threads: int = _int_env("HOME_TV_PLAYBACK_FFMPEG_THREADS", _default_ffmpeg_threads())
    auto_queue_playback_conversions: bool = _bool_env("HOME_TV_AUTO_QUEUE_PLAYBACK_CONVERSIONS", True)
    worker_lease_seconds: int = _int_env("HOME_TV_WORKER_LEASE_SECONDS", 120)
    worker_heartbeat_seconds: int = _int_env("HOME_TV_WORKER_HEARTBEAT_SECONDS", 20)
    publication_staging_root: Path | None = field(default_factory=lambda: _optional_path_env("HOME_TV_PUBLICATION_STAGING_ROOT"))
    publication_max_gb: int = _int_env("HOME_TV_PUBLICATION_MAX_GB", 500)
    publication_min_free_gb: int = _int_env("HOME_TV_PUBLICATION_MIN_FREE_GB", 100)
    publication_reserve_gb: int = _int_env("HOME_TV_PUBLICATION_RESERVE_GB", 64)
    scan_request_file: Path | None = field(default_factory=lambda: _optional_path_env("HOME_TV_SCAN_REQUEST_FILE"))
    scan_request_debounce_seconds: int = _int_env("HOME_TV_SCAN_REQUEST_DEBOUNCE_SECONDS", 20)
    scan_request_poll_seconds: int = _int_env("HOME_TV_SCAN_REQUEST_POLL_SECONDS", 15)
    worker_max_attempts: int = _int_env("HOME_TV_WORKER_MAX_ATTEMPTS", 3)
    worker_priority_order: str = os.getenv("HOME_TV_WORKER_PRIORITY_ORDER", "")
    worker_speed_weights: str = os.getenv("HOME_TV_WORKER_SPEED_WEIGHTS", "")
    worker_throughput_limits: str = os.getenv("HOME_TV_WORKER_THROUGHPUT_LIMITS", "")
    hls_video_encoder: str = os.getenv("HOME_TV_HLS_VIDEO_ENCODER", "libx264")
    hls_nvenc_preset: str = os.getenv("HOME_TV_HLS_NVENC_PRESET", "p4")
    hls_nvenc_cq: int = _int_env("HOME_TV_HLS_NVENC_CQ", 20)
    hls_nvenc_gpu: int = _int_env("HOME_TV_HLS_NVENC_GPU", 0)
    hls_hardware_decode: str = "cpu"
    hls_x264_preset: str = os.getenv("HOME_TV_HLS_X264_PRESET", "veryfast")
    hls_x264_crf: int = _int_env("HOME_TV_HLS_X264_CRF", 20)

    def __post_init__(self) -> None:
        from .conversion_jobs import parse_worker_speed_weights

        parse_worker_speed_weights(self.worker_speed_weights)
        parse_worker_speed_weights(self.worker_throughput_limits)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "home-tv.sqlite"

    @property
    def art_dir(self) -> Path:
        return self.data_dir / "art"

    @property
    def avatar_dir(self) -> Path:
        return self.data_dir / "avatars"

    @property
    def transcode_dir(self) -> Path:
        return self.transcode_root or self.data_dir / "transcodes"

    @property
    def remote_processing_dir(self) -> Path:
        return self.transcode_dir / ".remote-processing"

    @property
    def backend_event_dir(self) -> Path:
        return self.data_dir / "events"

    @property
    def managed_subtitles_dir(self) -> Path:
        return self.data_dir / "subtitles"

    @property
    def libraries(self) -> list[tuple[str, str, Path]]:
        return [
            ("Movies", "movie", self.movies_dir),
            ("TV", "tv", self.tv_dir),
            ("Music", "music", self.music_dir),
            ("Downloads", "download", self.downloads_dir),
        ]

    @property
    def subtitle_language_list(self) -> list[str]:
        return [part.strip() for part in self.subtitle_languages.split(",") if part.strip()]

    @property
    def admin_usernames(self) -> set[str]:
        return {part.strip().lower() for part in self.admin_users.split(",") if part.strip()}

    @property
    def direct_download_limit_bytes(self) -> int:
        return self.max_direct_download_gb * 1024 * 1024 * 1024

    @property
    def ai_enabled(self) -> bool:
        return bool(self.ai_api_url.strip() and self.ai_api_key.strip() and self.ai_api_model.strip())

    @property
    def mail_enabled(self) -> bool:
        if not self.public_url or not self.mail_from.strip():
            return False
        if self.mail_provider == "resend":
            return bool(self.resend_api_key.strip())
        if self.mail_provider == "smtp":
            return bool(self.smtp_host.strip() and self.smtp_username.strip() and self.smtp_password.strip())
        return self.mail_provider == "console"

    def ensure_dirs(self) -> None:
        for path in [
            self.data_dir,
            self.art_dir,
            self.avatar_dir,
            self.transcode_dir,
            self.backend_event_dir,
            self.managed_subtitles_dir,
        ]:
            path.mkdir(parents=True, exist_ok=True)
        try:
            self.downloads_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # External media/download mounts may be read-only or absent in tests.
            pass


settings = Settings()
