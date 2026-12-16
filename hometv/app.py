from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import gzip
import hashlib
import html
import inspect
import itertools
import json
import logging
import mimetypes
import os
import queue
import re
import secrets
import shutil
import sqlite3
import socket
import subprocess
import tempfile
import threading
import time
from collections import Counter, OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Callable, Literal
from urllib.parse import quote

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.background import BackgroundTask

from .auth import hash_password, sign_session, verify_password, verify_session
from .account_recovery import (
    action_token_row,
    enqueue_password_changed_email,
    enqueue_password_reset_email,
    enqueue_verification_email,
    issue_action_token,
    normalize_email,
    record_and_check_rate_limit,
)
from .config import settings
from . import publication_queue
from .conversion_jobs import (
    parse_worker_speed_weights,
    begin_finalization_job,
    claim_media_job,
    claim_next_job,
    complete_job as complete_conversion_job,
    fail_job as fail_conversion_job,
    get_job as get_conversion_job,
    heartbeat_job,
    release_job as release_conversion_job,
    queue_job as queue_conversion_job,
    recover_running_jobs,
    requeue_expired_jobs,
)
from . import __version__ as APP_VERSION
from .database import (
    album_sort_title,
    backfill_media_album_ids,
    catalog_revision,
    connect,
    ensure_album_for_media,
    init_db,
    reconcile_music_albums,
    row_to_dict,
    rows_to_dicts,
)
from .downloads import create_download, run_download
from .email_delivery import EmailDispatcher, enqueue_email
from .iptv import (
    IPTV_PRESET_BY_ID,
    IPTV_PRESETS,
    IPTV_USER_AGENT,
    IptvError,
    channel_by_id,
    channel_client_dict,
    clean_http_url,
    invalidate_source,
    is_hls_response,
    load_source_channels,
    open_remote,
    proxy_target,
    read_limited,
    rewrite_hls_playlist,
    source_public_dict,
)
from .media import (
    MediaScanner,
    dedupe_media_items,
    encode_media_value,
    import_plex,
    mark_duplicate_media,
    media_item_to_dict,
    media_rows_to_dicts,
    music_disc_number_from_path,
    music_sort_title,
    music_track_order,
    normalize_sort_title,
    playback_optimization_reason,
    probe_media,
    repair_catalog_metadata,
    source_fingerprints_match,
    upsert_media,
    upsert_subtitle,
    utcnow,
)
from .subtitles import SubtitleProviderManager, subtitle_body
from .transcode import HLS_IMAGE_SUBTITLE_CODECS, HLS_TEXT_SUBTITLE_CODECS, HlsManager
from .worker_protocol import WORKER_PROTOCOL_VERSION, ensure_volume_identity


SESSION_COOKIE = "home_tv_session"
STATIC_DIR = Path(__file__).parent / "static"
STATIC_SHELL_FILES = ("index.html", "styles.css", "app.js")
ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
GENERATED_ART_SOURCE = "generated"
MAX_AVATAR_BYTES = 2 * 1024 * 1024
AVATAR_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
MOVIE_REQUEST_STATUSES = {"pending", "handled", "added"}
USER_FEEDBACK_STATUSES = {"open", "seen", "handled"}
EMAIL_NOTIFICATION_EVENT_TYPES = {
    "feedback_handled",
    "friend_request",
    "friend_request_accepted",
    "movie_request_added",
    "recommendation",
}
MCP_PROTOCOL_VERSION = "2025-03-26"
EMAIL_DISPATCHER: EmailDispatcher | None = None
TRANSCODE_VOLUME_ID = ""
MEDIA_SORT_ORDERS = {
    "title_asc": "sort_title COLLATE NOCASE ASC, COALESCE(year, 0) ASC, title COLLATE NOCASE ASC, id ASC",
    "title_desc": "sort_title COLLATE NOCASE DESC, COALESCE(year, 0) DESC, title COLLATE NOCASE DESC, id DESC",
    "newest": "added_at DESC, id DESC",
    "oldest": "added_at ASC, id ASC",
    "year_desc": "COALESCE(year, 0) DESC, sort_title COLLATE NOCASE ASC, id ASC",
    "year_asc": "CASE WHEN year IS NULL THEN 1 ELSE 0 END, year ASC, sort_title COLLATE NOCASE ASC, id ASC",
    "rating_desc": "COALESCE(audience_rating, rating, 0) DESC, sort_title COLLATE NOCASE ASC, id ASC",
}
ALBUM_SORT_ORDERS = {
    "artist_asc": "COALESCE(a.artist, '') COLLATE NOCASE ASC, a.sort_title COLLATE NOCASE ASC, a.id ASC",
    "title_asc": "a.sort_title COLLATE NOCASE ASC, COALESCE(a.artist, '') COLLATE NOCASE ASC, a.id ASC",
    "title_desc": "a.sort_title COLLATE NOCASE DESC, COALESCE(a.artist, '') COLLATE NOCASE ASC, a.id DESC",
    "newest": "latest_added_at DESC, a.id DESC",
    "oldest": "earliest_added_at ASC, a.id ASC",
    "year_desc": "COALESCE(display_year, 0) DESC, COALESCE(a.artist, '') COLLATE NOCASE ASC, a.sort_title COLLATE NOCASE ASC, a.id ASC",
    "year_asc": "CASE WHEN display_year IS NULL THEN 1 ELSE 0 END, display_year ASC, COALESCE(a.artist, '') COLLATE NOCASE ASC, a.sort_title COLLATE NOCASE ASC, a.id ASC",
}
SERIES_SORT_ORDERS = {
    "title_asc": "show_title COLLATE NOCASE ASC",
    "title_desc": "show_title COLLATE NOCASE DESC",
    "newest": "latest_added_at DESC, show_title COLLATE NOCASE ASC",
    "oldest": "earliest_added_at ASC, show_title COLLATE NOCASE ASC",
    "year_desc": "COALESCE(first_year, 0) DESC, show_title COLLATE NOCASE ASC",
    "year_asc": "CASE WHEN first_year IS NULL THEN 1 ELSE 0 END, first_year ASC, show_title COLLATE NOCASE ASC",
    "episodes_desc": "episode_count DESC, show_title COLLATE NOCASE ASC",
    "rating_desc": "COALESCE(avg_rating, 0) DESC, show_title COLLATE NOCASE ASC",
}

MEDIA_CARD_COLUMNS = (
    "id",
    "title",
    "sort_title",
    "kind",
    "library",
    "container",
    "year",
    "duration_seconds",
    "artist",
    "album",
    "album_id",
    "track",
    "content_rating",
    "rating",
    "audience_rating",
    "external_ratings",
    "genres",
    "tags",
    "show_title",
    "season_number",
    "episode_number",
    "episode_title",
    "parent_title",
    "grandparent_title",
    "art_source",
    "playback_optimization_candidate",
    "playback_optimization_reason",
    "playback_optimized_at",
    "hls_status",
    "hls_version",
    "added_at",
    "updated_at",
)


MEDIA_FEATURED_COLUMNS = MEDIA_CARD_COLUMNS + (
    "summary",
    "tagline",
    "directors",
    "studio",
    "width",
    "height",
)


def media_card_projection(alias: str | None = None) -> str:
    prefix = f"{alias}." if alias else ""
    return ",\n               ".join(f"{prefix}{column}" for column in MEDIA_CARD_COLUMNS)


def media_featured_projection(alias: str | None = None) -> str:
    prefix = f"{alias}." if alias else ""
    return ",\n               ".join(f"{prefix}{column}" for column in MEDIA_FEATURED_COLUMNS)


IPTV_HTTP_CLIENT: httpx.AsyncClient | None = None
_RESOLVED_DB_PATHS: dict[str, str] = {}
_RENDERED_INDEX_CACHE: tuple[float, str] | None = None


def get_iptv_http_client() -> httpx.AsyncClient:
    global IPTV_HTTP_CLIENT
    if IPTV_HTTP_CLIENT is None or IPTV_HTTP_CLIENT.is_closed:
        IPTV_HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=None, write=15.0, pool=10.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=24),
        )
    return IPTV_HTTP_CLIENT


def wake_email_dispatcher() -> None:
    if EMAIL_DISPATCHER:
        EMAIL_DISPATCHER.wake()


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    startup()
    try:
        yield
    finally:
        shutdown()
        global IPTV_HTTP_CLIENT
        if IPTV_HTTP_CLIENT is not None and not IPTV_HTTP_CLIENT.is_closed:
            await IPTV_HTTP_CLIENT.aclose()
        IPTV_HTTP_CLIENT = None


app = FastAPI(
    title="Home TV",
    version="0.1.0",
    lifespan=app_lifespan,
    swagger_ui_parameters={"persistAuthorization": True},
)
app.mount("/assets", StaticFiles(directory=STATIC_DIR), name="assets")
api_bearer = HTTPBearer(auto_error=False)

scanner = MediaScanner(settings)
subtitle_providers = SubtitleProviderManager(settings)
hls = HlsManager(settings)
SCAN_JOBS: dict[str, dict[str, Any]] = {}
SCAN_JOB_LOCK = threading.Lock()
SCAN_ACTIVE_STATUSES = {"queued", "running"}
METADATA_CLEANUP_JOBS: dict[str, dict[str, Any]] = {}
METADATA_CLEANUP_JOB_LOCK = threading.Lock()
METADATA_CLEANUP_ACTIVE_STATUSES = {"queued", "running"}
PLAYBACK_CONVERSION_JOBS: dict[int, dict[str, Any]] = {}
PLAYBACK_CONVERSION_JOB_LOCK = threading.Lock()
CATALOG_CACHE_MAX_ENTRIES = 256
CATALOG_CACHE: OrderedDict[tuple[str, int, tuple[Any, ...]], Any] = OrderedDict()
CATALOG_CACHE_LOCK = threading.Lock()
CATALOG_CACHE_REVISIONS: dict[str, int] = {}
PLAYBACK_CONVERSION_QUEUE: queue.PriorityQueue[tuple[int, int, int, sqlite3.Row, str]] = queue.PriorityQueue()
PLAYBACK_CONVERSION_QUEUE_SEQUENCE = itertools.count()
PLAYBACK_CONVERSION_QUEUE_TOKENS: dict[int, str] = {}
PLAYBACK_CONVERSION_QUEUE_PRIORITIES: dict[int, int] = {}
PLAYBACK_CONVERSION_PREEMPTIONS: set[int] = set()
PLAYBACK_CONVERSION_WORKERS: list[threading.Thread] = []
PLAYBACK_CONVERSION_WORKER_LOCK = threading.Lock()
BACKEND_EVENTS: deque[dict[str, Any]] = deque(maxlen=600)
BACKEND_EVENT_LOCK = threading.Lock()


def database_cache_namespace(conn: sqlite3.Connection) -> str:
    row = next((row for row in conn.execute("PRAGMA database_list") if row[1] == "main"), None)
    path = str(row[2] or "") if row else ""
    if path:
        resolved = _RESOLVED_DB_PATHS.get(path)
        if resolved is None:
            resolved = str(Path(path).resolve())
            if len(_RESOLVED_DB_PATHS) < 64:
                _RESOLVED_DB_PATHS[path] = resolved
        return resolved
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS catalog_cache_namespace (value TEXT NOT NULL)")
    namespace_row = conn.execute("SELECT value FROM catalog_cache_namespace LIMIT 1").fetchone()
    if namespace_row:
        return f"memory:{namespace_row[0]}"
    value = secrets.token_hex(12)
    conn.execute("INSERT INTO catalog_cache_namespace (value) VALUES (?)", (value,))
    return f"memory:{value}"


def cached_catalog_value(
    conn: sqlite3.Connection,
    key: tuple[Any, ...],
    loader: Callable[[], Any],
) -> tuple[int, Any]:
    """Return a revision-bound copy of catalog data without caching user state."""

    namespace = database_cache_namespace(conn)
    for _attempt in range(2):
        revision = catalog_revision(conn)
        cache_key = (namespace, revision, key)
        cached = None
        with CATALOG_CACHE_LOCK:
            previous_revision = CATALOG_CACHE_REVISIONS.get(namespace)
            if previous_revision != revision:
                stale_keys = [candidate for candidate in CATALOG_CACHE if candidate[0] == namespace]
                for stale_key in stale_keys:
                    CATALOG_CACHE.pop(stale_key, None)
                CATALOG_CACHE_REVISIONS[namespace] = revision
            cached = CATALOG_CACHE.get(cache_key)
            if cached is not None:
                CATALOG_CACHE.move_to_end(cache_key)
        if cached is not None:
            return revision, copy.deepcopy(cached)

        value = loader()
        if catalog_revision(conn) != revision:
            continue
        snapshot = copy.deepcopy(value)
        with CATALOG_CACHE_LOCK:
            CATALOG_CACHE[cache_key] = snapshot
            CATALOG_CACHE.move_to_end(cache_key)
            while len(CATALOG_CACHE) > CATALOG_CACHE_MAX_ENTRIES:
                CATALOG_CACHE.popitem(last=False)
        return revision, value

    revision = catalog_revision(conn)
    return revision, loader()
BACKEND_EVENT_SEQUENCE = 0
BACKEND_EVENT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
AI_LABEL_BATCH_SIZE = 128
TASTE_DESCRIPTION_MAX_LENGTH = 6000
SUPPORTED_UI_LANGUAGES = {"en", "pl", "de", "fr", "it", "es", "zh", "ja"}
AI_LABEL_NOISE_RE = re.compile(
    r"\b(?:"
    r"yts(?:[._-]?(?:am|mx))?|rarbg|eztv|ettv|pmedia|publichd|ctrlhd|sparks|fleet|cakes|ntb|evo|"
    r"1080p|720p|2160p|480p|4k|uhd|hdr|dv|bluray|brrip|bdrip|web(?:-?dl|rip)?|hdtv|dvdrip|"
    r"x264|x265|h264|h265|hevc|avc|aac|dts|flac|remux|proper|repack|extended|unrated|"
    r"10bit|8bit|16bit|44[._-]?1khz|5[._-]?1|7[._-]?1|"
    r"\d+\s*cd|cdm|box\s*set"
    r")\b",
    re.I,
)
AI_LABEL_BRACKET_NOISE_RE = re.compile(
    r"\b(?:"
    r"\d+\s*cd|cdm|cd\s*single|box\s*set|version|selection|fans'? selection|catalog(?:ue)?|"
    r"epc|legacy|sm|flac|mp3|aac|remaster(?:ed)?|anniversary|deluxe|expanded|bonus"
    r")\b",
    re.I,
)
AI_LABEL_MEDIA_EXT_RE = re.compile(r"\.(?:mkv|mp4|m4v|avi|webm|mov|mp3|flac|m4a|aac|ogg|opus|wav)$", re.I)


class Credentials(BaseModel):
    username: str = Field(min_length=2, max_length=80)
    password: str = Field(min_length=8, max_length=256)
    email: str | None = Field(default=None, max_length=254)


class RegistrationRequest(Credentials):
    invitation_token: str | None = Field(default=None, max_length=256)


class InvitationRequest(BaseModel):
    expires_in_days: int = Field(default=7, ge=1, le=30)


class EmailAddressRequest(BaseModel):
    email: str | None = Field(default=None, max_length=254)


class ForgotPasswordRequest(BaseModel):
    identifier: str = Field(min_length=2, max_length=254)


class PasswordResetRequest(BaseModel):
    token: str = Field(min_length=20, max_length=256)
    password: str = Field(min_length=8, max_length=256)


class ActionTokenRequest(BaseModel):
    token: str = Field(min_length=20, max_length=256)


class DownloadRequest(BaseModel):
    url: str
    target: str = "downloads"
    filename: str | None = None


class SubtitleDownloadRequest(BaseModel):
    provider: str = "opensubtitles"
    file_id: str | int
    language: str = "en"
    release: str | None = None


class ProgressUpdate(BaseModel):
    position_seconds: float = Field(ge=0)
    duration_seconds: float | None = Field(default=None, ge=0)
    event: str = "progress"
    completed: bool | None = None


class MediaPreferenceRequest(BaseModel):
    rating: int | None = Field(default=None, ge=1, le=10)
    seen: bool | None = None


class UserListRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: str = Field(default="custom", max_length=32)


class UserListItemRequest(BaseModel):
    item_type: str = "media"
    media_id: int | None = None
    show_title: str | None = Field(default=None, max_length=240)


class RecommendationRequest(BaseModel):
    item_type: str = "media"
    media_id: int | None = None
    show_title: str | None = Field(default=None, max_length=240)
    message: str | None = Field(default=None, max_length=500)


class RecommendationStatusRequest(BaseModel):
    status: str = Field(max_length=24)


class MediaTagsRequest(BaseModel):
    genres: list[str] = Field(default_factory=list, max_length=32)
    tags: list[str] = Field(default_factory=list, max_length=32)


class UserSettingsRequest(BaseModel):
    show_activity: bool | None = None
    show_taste: bool | None = None
    language: str | None = Field(default=None, max_length=8)
    movie_taste_description: str | None = Field(default=None, max_length=TASTE_DESCRIPTION_MAX_LENGTH)
    music_taste_description: str | None = Field(default=None, max_length=TASTE_DESCRIPTION_MAX_LENGTH)
    email_notifications_enabled: bool | None = None


class AdminPasswordResetRequest(BaseModel):
    password: str = Field(min_length=8, max_length=256)


class IptvConfigRequest(BaseModel):
    enabled: bool | None = None
    proxy_streams: bool | None = None
    allow_private_hosts: bool | None = None
    cache_minutes: int | None = Field(default=None, ge=1, le=1440)


class IptvSourceCreateRequest(BaseModel):
    preset_id: str | None = Field(default=None, max_length=80)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    url: str | None = Field(default=None, min_length=8, max_length=2000)
    enabled: bool = True


class IptvSourceUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    url: str | None = Field(default=None, min_length=8, max_length=2000)
    enabled: bool | None = None


class ApiTokenCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    scope: str = Field(default="api", max_length=16)


class WorkerClaimRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    protocol_version: str = Field(min_length=1, max_length=32)
    app_version: str = Field(min_length=1, max_length=64)
    path_prefixes: list[str] = Field(min_length=1, max_length=64)
    concurrency: int = Field(default=1, ge=1, le=64)
    ffmpeg_threads: int = Field(default=1, ge=1, le=256)
    ffmpeg_version: str | None = Field(default=None, max_length=300)
    ffprobe_version: str | None = Field(default=None, max_length=300)
    video_encoder: str = Field(default="libx264", pattern="^(libx264|h264_nvenc)$")
    hardware_decode: str = Field(default="cpu", pattern="^(cpu|cuda|auto)$")
    ssd_publication: bool = False


class WorkerRegistrationRequest(WorkerClaimRequest):
    display_name: str | None = Field(default=None, max_length=128)
    draining: bool = False


class WorkerHeartbeatRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    lease_token: str = Field(min_length=20, max_length=256)
    stage: str | None = Field(default=None, max_length=80)
    detail: str | None = Field(default=None, max_length=500)
    current: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, ge=0)
    percent: float | None = Field(default=None, ge=0, le=100)


class WorkerCompleteRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    lease_token: str = Field(min_length=20, max_length=256)
    staging_id: str = Field(min_length=40, max_length=40)
    version: str = Field(pattern=r"^v[0-9a-f]{16}$")
    probe: dict[str, Any]
    plan: dict[str, Any]


class PublicationReceipt(BaseModel):
    staging_id: str = Field(pattern=r"^[0-9a-f]{40}$")
    copy_seconds: float = Field(default=0, ge=0)
    publish_seconds: float = Field(default=0, ge=0)
    error: str = Field(default="", max_length=2000)
    ssd_cleaned: bool = False


class WorkerDrainRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    draining: bool


class WorkerFailureRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    lease_token: str = Field(min_length=20, max_length=256)
    error: str = Field(min_length=1, max_length=4000)
    retryable: bool = True


class WorkerReleaseRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    lease_token: str = Field(min_length=20, max_length=256)
    reason: str = Field(default="Worker is draining", min_length=1, max_length=1000)


class AvatarUploadRequest(BaseModel):
    data_url: str = Field(min_length=32, max_length=3_000_000)


class MovieRequestCreate(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    year: str | None = Field(default=None, max_length=24)
    provider: str | None = Field(default=None, max_length=80)
    subtitle: str | None = Field(default=None, max_length=240)
    external_url: str | None = Field(default=None, max_length=500)
    image_url: str | None = Field(default=None, max_length=500)


class MovieRequestStatusUpdate(BaseModel):
    status: str = Field(max_length=24)
    force: bool = False


class UserFeedbackCreate(BaseModel):
    message: str = Field(min_length=3, max_length=4000)


class UserFeedbackStatusUpdate(BaseModel):
    status: str = Field(max_length=24)


class AiRecommendationRequest(BaseModel):
    list_id: int | None = None
    media_kind: str = Field(default="movie", max_length=24)
    guidance: str | None = Field(default=None, max_length=1000)
    exclude_media_ids: list[int] = Field(default_factory=list, max_length=50)


class AiListDraftRequest(BaseModel):
    media_kind: str = Field(default="music", max_length=24)
    idea: str | None = Field(default=None, max_length=1000)
    guidance: str | None = Field(default=None, max_length=1000)
    temporary: bool = False
    previous_media_ids: list[int] = Field(default_factory=list, max_length=100)
    exclude_media_ids: list[int] = Field(default_factory=list, max_length=100)


class AiListCommitRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    media_kind: str = Field(default="music", max_length=24)
    media_ids: list[int] = Field(min_length=1, max_length=100)
    temporary: bool = False


class AiLabelCleanupBatchRequest(BaseModel):
    media_ids: list[int] = Field(min_length=1, max_length=256)
    apply: bool = False


class NotificationStatusRequest(BaseModel):
    read: bool = True


def db() -> sqlite3.Connection:
    conn = connect(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


Db = Annotated[sqlite3.Connection, Depends(db)]
BearerCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(api_bearer)]


REMOTE_STAGING_ID = re.compile(r"[0-9a-f]{40}")
REMOTE_COPYING_DIR = re.compile(r"\.copying-([0-9a-f]{40})-[0-9a-f]{32}")


def remove_remote_staging_artifacts(remote_root: Path, staging_id: str) -> int:
    """Remove both published staging and interrupted copy work for one lease."""

    if not REMOTE_STAGING_ID.fullmatch(staging_id):
        return 0
    candidates = [remote_root / staging_id]
    try:
        if remote_root.exists():
            candidates.extend(
                path
                for path in remote_root.glob(f".copying-{staging_id}-*")
                if REMOTE_COPYING_DIR.fullmatch(path.name)
            )
    except OSError:
        pass
    removed = 0
    for path in candidates:
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
            else:
                continue
            removed += 1
        except OSError:
            continue
    return removed


def cleanup_orphaned_remote_staging(
    conn: sqlite3.Connection,
    remote_root: Path,
    *,
    stale_after_seconds: float = 0,
) -> int:
    """Remove remote staging entries not protected by a fresh worker lease."""

    removed = 0
    try:
        if not remote_root.exists():
            return removed
        paths = list(remote_root.iterdir())
    except OSError:
        return removed
    for path in paths:
        copying = REMOTE_COPYING_DIR.fullmatch(path.name)
        staging_id = copying.group(1) if copying else path.name
        if not REMOTE_STAGING_ID.fullmatch(staging_id):
            continue
        if stale_after_seconds > 0:
            try:
                if time.time() - path.stat().st_mtime < stale_after_seconds:
                    continue
            except OSError:
                continue
        active = conn.execute(
            """
            SELECT 1
              FROM playback_conversion_jobs
             WHERE status = 'running'
               AND worker_kind = 'remote'
               AND lease_expires_at > ?
               AND staging_id = ?
             LIMIT 1
            """,
            (utcnow(), staging_id),
        ).fetchone()
        if active:
            continue
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
            else:
                continue
            removed += 1
        except OSError:
            continue
    return removed


def recover_interrupted_playback_conversions(
    conn: sqlite3.Connection,
    transcode_dir: Path | None = None,
) -> dict[str, int]:
    resolved_transcode_dir = transcode_dir or settings.transcode_dir
    processing_root = resolved_transcode_dir / ".processing"
    remote_root = resolved_transcode_dir / ".remote-processing"
    removed = 0
    if processing_root.exists():
        try:
            removed = sum(1 for _ in processing_root.iterdir())
            shutil.rmtree(processing_root)
        except OSError:
            removed = 0
    interrupted_jobs = [*recover_running_jobs(conn), *requeue_expired_jobs(conn)]
    for job in interrupted_jobs:
        staging_id = str(job.get("staging_id") or "")
        removed += remove_remote_staging_artifacts(remote_root, staging_id)
    removed += cleanup_orphaned_remote_staging(
        conn,
        remote_root,
        stale_after_seconds=max(60, int(settings.worker_lease_seconds or 120)),
    )
    now = utcnow()
    cursor = conn.execute(
        """
        UPDATE media
           SET hls_status = 'pending',
               hls_error = NULL,
               hls_updated_at = ?,
               updated_at = ?
         WHERE hls_status IN ('probing', 'processing', 'validating')
           AND NOT EXISTS (
             SELECT 1
               FROM playback_conversion_jobs job
              WHERE job.media_id = media.id
                AND job.status = 'running'
                AND job.worker_kind = 'remote'
                AND job.lease_expires_at > ?
           )
        """,
        (now, now, now),
    )
    media_ids = sorted({int(job["media_id"]) for job in interrupted_jobs if job.get("media_id")})
    if media_ids:
        placeholders = ",".join("?" for _ in media_ids)
        conn.execute(
            f"""
            UPDATE media
               SET hls_status = 'pending', hls_error = NULL, hls_updated_at = ?, updated_at = ?
             WHERE id IN ({placeholders}) AND hls_status != 'ready'
            """,
            (now, now, *media_ids),
        )
    return {"reset": max(0, int(cursor.rowcount or 0)), "removed": removed}


def reconcile_published_playback_conversions(
    conn: sqlite3.Connection,
    hls_manager: HlsManager | None = None,
) -> int:
    manager = hls_manager or hls
    rows = conn.execute(
        """
        SELECT id, hls_version, hls_status, playback_optimized_at
          FROM media
         WHERE hls_status != 'ready'
            OR hls_version IS NULL
            OR playback_optimized_at IS NULL
        """
    ).fetchall()
    now = utcnow()
    repaired = 0
    for row in rows:
        media_id = int(row["id"])
        version = str(manager.current_version(media_id) or "")
        if not version:
            continue
        master = manager.master_path(media_id, version)
        if not master or not master.is_file():
            continue
        # current.json is published only after package validation and an
        # atomic directory promotion, so matching it is durable proof that a
        # completed package exists. Playback still performs full validation.
        cursor = conn.execute(
            """
            UPDATE media
               SET hls_status = 'ready',
                   hls_version = ?,
                   hls_error = NULL,
                   hls_updated_at = COALESCE(hls_updated_at, playback_optimized_at, ?),
                   playback_optimized_at = COALESCE(playback_optimized_at, hls_updated_at, ?),
                   updated_at = ?
             WHERE id = ?
               AND (
                    hls_status != 'ready'
                    OR hls_version IS NULL
                    OR hls_version != ?
                    OR playback_optimized_at IS NULL
               )
            """,
            (version, now, now, now, media_id, version),
        )
        changed = max(0, int(cursor.rowcount or 0))
        if changed:
            conn.execute(
                """
                UPDATE playback_conversion_jobs
                   SET status = 'ready', lease_token_hash = NULL, lease_expires_at = NULL,
                       staging_id = NULL, finalizing_at = NULL, finalize_expires_at = NULL,
                       progress = ?, error = NULL, completed_at = COALESCE(completed_at, ?), updated_at = ?
                 WHERE media_id = ? AND status != 'running'
                """,
                (json.dumps({"stage": "ready", "percent": 100.0}), now, now, media_id),
            )
            with PLAYBACK_CONVERSION_JOB_LOCK:
                cached = PLAYBACK_CONVERSION_JOBS.get(media_id)
                if cached and cached.get("status") != "running":
                    PLAYBACK_CONVERSION_JOBS.pop(media_id, None)
                    PLAYBACK_CONVERSION_QUEUE_TOKENS.pop(media_id, None)
                    PLAYBACK_CONVERSION_QUEUE_PRIORITIES.pop(media_id, None)
        repaired += changed
    return repaired


def playback_conversion_lease_reaper() -> None:
    interval = max(10, min(60, int(settings.worker_heartbeat_seconds or 20)))
    while True:
        try:
            with connect(settings.db_path) as conn:
                expired = requeue_expired_jobs(conn)
                if expired:
                    ids = [int(job["media_id"]) for job in expired]
                    placeholders = ",".join("?" for _ in ids)
                    now = utcnow()
                    conn.execute(
                        f"""
                        UPDATE media
                           SET hls_status = 'pending', hls_error = NULL, hls_updated_at = ?, updated_at = ?
                         WHERE id IN ({placeholders}) AND hls_status != 'ready'
                        """,
                        (now, now, *ids),
                    )
                    rows = conn.execute(
                        f"SELECT * FROM media WHERE id IN ({placeholders}) ORDER BY id", ids
                    ).fetchall()
                    conn.commit()
                else:
                    rows = []
                cleanup_orphaned_remote_staging(
                    conn,
                    settings.remote_processing_dir,
                    stale_after_seconds=max(60, int(settings.worker_lease_seconds or 120)),
                )
            for job in expired:
                staging_id = str(job.get("staging_id") or "")
                remove_remote_staging_artifacts(settings.remote_processing_dir, staging_id)
            if rows:
                with PLAYBACK_CONVERSION_JOB_LOCK:
                    for row in rows:
                        media_id = int(row["id"])
                        PLAYBACK_CONVERSION_JOBS.pop(media_id, None)
                        PLAYBACK_CONVERSION_QUEUE_TOKENS.pop(media_id, None)
                        PLAYBACK_CONVERSION_QUEUE_PRIORITIES.pop(media_id, None)
                queue_playback_conversion_rows(rows, source="scan")
        except Exception:
            pass
        time.sleep(interval)


logger = logging.getLogger(__name__)
SCAN_REQUEST_STOP: threading.Event | None = None
PUBLICATION_BUDGET_WARN_LOCK = threading.Lock()
LAST_PUBLICATION_BUDGET_WARN_AT = 0.0
PUBLICATION_BUDGET_WARN_INTERVAL_SECONDS = 900.0


def cleanup_sqlite_files(path: Path | None) -> None:
    if path is None:
        return
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        candidate.unlink(missing_ok=True)


def cleanup_orphaned_scan_stage_files(data_dir: Path) -> int:
    removed = 0
    if not data_dir.is_dir():
        return 0
    for candidate in data_dir.glob("home-tv-scan-*.sqlite*"):
        if candidate.is_file() or candidate.is_symlink():
            try:
                candidate.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    return removed


def _read_scan_request_marker(request_file: Path) -> tuple[int, str] | None:
    try:
        stat = request_file.stat()
        content = request_file.read_text(encoding="utf-8", errors="replace").strip()[:256]
    except OSError:
        return None
    return (stat.st_mtime_ns, content)


def scan_request_watcher(stop_event: threading.Event) -> None:
    request_file = settings.scan_request_file
    if request_file is None:
        return
    poll_seconds = max(1, int(settings.scan_request_poll_seconds))
    debounce_seconds = max(0, int(settings.scan_request_debounce_seconds))
    last_handled = _read_scan_request_marker(request_file)
    pending_marker: tuple[int, str] | None = None
    pending_since = 0.0
    while not stop_event.wait(poll_seconds):
        marker = _read_scan_request_marker(request_file)
        if marker is None or marker == last_handled:
            continue
        now = time.monotonic()
        if marker != pending_marker:
            pending_marker = marker
            pending_since = now
            if debounce_seconds > 0:
                continue
        if now - pending_since < debounce_seconds:
            continue
        try:
            start_scan_job(full=False)
            last_handled = marker
            pending_marker = None
            logger.info("Triggered incremental library scan from %s", request_file)
        except HTTPException as exc:
            if exc.status_code != 409:
                logger.warning("Scan request trigger failed: %s", exc.detail)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Scan request trigger failed: %s", exc)


def startup() -> None:
    global EMAIL_DISPATCHER, SCAN_REQUEST_STOP, TRANSCODE_VOLUME_ID
    init_db(settings)
    cleanup_orphaned_scan_stage_files(settings.data_dir)
    TRANSCODE_VOLUME_ID = ensure_volume_identity(settings.transcode_dir)
    initialize_backend_events_from_disk()
    with connect(settings.db_path) as conn:
        apply_configured_admins(conn)
        repair_catalog_metadata(conn, settings)
        recovery = recover_interrupted_playback_conversions(conn)
        reconciled = reconcile_published_playback_conversions(conn)
        mark_duplicate_media(conn)
        conn.commit()
    if recovery["reset"] or recovery["removed"]:
        emit_backend_event(
            "playback_conversion",
            "Recovered interrupted HLS work",
            detail=(
                f"Reset {recovery['reset']} interrupted package"
                f"{'s' if recovery['reset'] != 1 else ''}; removed {recovery['removed']} temporary workspace"
                f"{'s' if recovery['removed'] != 1 else ''}."
            ),
            data=recovery,
        )
    if reconciled:
        emit_backend_event(
            "playback_conversion",
            "Reconciled published HLS packages",
            detail=(
                f"Restored {reconciled} published package"
                f"{'s' if reconciled != 1 else ''} from durable HLS metadata."
            ),
            data={"reconciled": reconciled},
        )
    if settings.auto_queue_playback_conversions:
        threading.Thread(
            target=queue_playback_conversions_after_scan,
            name="home-tv-hls-recovery",
            daemon=True,
        ).start()
    EMAIL_DISPATCHER = EmailDispatcher(settings)
    EMAIL_DISPATCHER.start()
    threading.Thread(
        target=playback_conversion_lease_reaper,
        name="home-tv-hls-lease-reaper",
        daemon=True,
    ).start()
    if settings.scan_request_file is not None:
        SCAN_REQUEST_STOP = threading.Event()
        threading.Thread(
            target=scan_request_watcher,
            args=(SCAN_REQUEST_STOP,),
            name="home-tv-scan-request-watcher",
            daemon=True,
        ).start()


def shutdown() -> None:
    global EMAIL_DISPATCHER, SCAN_REQUEST_STOP
    if SCAN_REQUEST_STOP is not None:
        SCAN_REQUEST_STOP.set()
        SCAN_REQUEST_STOP = None
    if EMAIL_DISPATCHER:
        EMAIL_DISPATCHER.close()
        EMAIL_DISPATCHER = None


def api_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_api_token(scope: str = "api") -> str:
    prefix = "htw" if scope == "worker" else "htv"
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def api_token_from_request(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
) -> str | None:
    if credentials and credentials.scheme.lower() == "bearer" and credentials.credentials:
        return credentials.credentials.strip()
    header = request.headers.get("x-home-tv-token", "").strip()
    return header or None


def authenticated_user_from_row(row: sqlite3.Row, auth_method: str, token_id: int | None = None) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    data["avatar_url"] = avatar_url_for(data.get("id"), data.get("avatar_path"), data.get("settings_updated_at"))
    data.pop("avatar_path", None)
    data.pop("settings_updated_at", None)
    data["auth_method"] = auth_method
    if token_id is not None:
        data["api_token_id"] = token_id
    return data


def promote_configured_admin(conn: sqlite3.Connection, data: dict[str, Any]) -> None:
    if is_configured_admin(data.get("username")) and data.get("role") != "admin":
        conn.execute("UPDATE users SET role = 'admin' WHERE id = ?", (data["id"],))
        conn.commit()
        data["role"] = "admin"


def api_token_user(conn: sqlite3.Connection, token: str) -> dict[str, Any] | None:
    token_hash = api_token_hash(token)
    row = conn.execute(
        """
        SELECT t.id AS api_token_id,
               t.scope AS token_scope,
               t.last_used_at AS token_last_used_at,
               u.id,
               u.username,
               u.role,
               u.created_at,
               us.avatar_path,
               us.updated_at AS settings_updated_at
          FROM user_api_tokens t
          JOIN users u ON u.id = t.user_id
          LEFT JOIN user_settings us ON us.user_id = u.id
         WHERE t.token_hash = ?
           AND t.revoked_at IS NULL
        """,
        (token_hash,),
    ).fetchone()
    if not row:
        return None
    should_touch = not row["token_last_used_at"]
    if not should_touch:
        try:
            prev = datetime.fromisoformat(str(row["token_last_used_at"]))
            if (datetime.now(timezone.utc) - prev).total_seconds() >= 60:
                should_touch = True
        except ValueError:
            should_touch = True
    if should_touch:
        conn.execute("UPDATE user_api_tokens SET last_used_at = ? WHERE id = ?", (utcnow(), row["api_token_id"]))
        conn.commit()
    data = authenticated_user_from_row(row, "api_token", int(row["api_token_id"]))
    data.pop("token_last_used_at", None)
    promote_configured_admin(conn, data)
    return data


def session_user(conn: sqlite3.Connection, user_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT u.id,
               u.username,
               u.role,
               u.session_version,
               u.created_at,
               us.avatar_path,
               us.updated_at AS settings_updated_at
          FROM users u
          LEFT JOIN user_settings us ON us.user_id = u.id
         WHERE u.id = ?
        """,
        (user_id,),
    ).fetchone()
    if not row:
        return None
    data = authenticated_user_from_row(row, "session")
    promote_configured_admin(conn, data)
    return data


def current_user(request: Request, conn: Db, credentials: BearerCredentials) -> dict[str, Any]:
    api_token = api_token_from_request(request, credentials)
    if api_token:
        user = api_token_user(conn, api_token)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid API token")
        if user.get("token_scope") == "worker" and not request.url.path.startswith("/api/workers/"):
            raise HTTPException(status_code=403, detail="Worker tokens can only access worker endpoints")
        return user
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    payload = verify_session(token, settings.secret_key)
    if not payload or not payload.get("uid"):
        raise HTTPException(status_code=401, detail="Invalid session")
    user = session_user(conn, int(payload["uid"]))
    if not user:
        raise HTTPException(status_code=401, detail="Invalid session")
    if int(payload.get("sv", -1)) != int(user.get("session_version") or 0):
        raise HTTPException(status_code=401, detail="Invalid session")
    user.pop("session_version", None)
    return user


User = Annotated[dict[str, Any], Depends(current_user)]


DEFAULT_USER_LISTS = (("Watching", "watching"), ("Listening", "listening"))
USER_LIST_KINDS = {"watching", "listening", "custom"}
LIST_ITEM_META_FIELDS = {
    "item_id",
    "item_type",
    "media_id",
    "item_show_title",
    "item_added_at",
    "context_list_id",
    "context_list_name",
    "context_list_kind",
}
LIST_ITEM_SELECT = f"""
SELECT i.id AS item_id,
       i.item_type,
       i.media_id,
       i.show_title AS item_show_title,
       i.created_at AS item_added_at,
       {media_card_projection("m")}
  FROM user_list_items i
  LEFT JOIN media m ON m.id = i.media_id
"""


def is_configured_admin(username: str | None) -> bool:
    return bool(username and username.strip().lower() in settings.admin_usernames)


def apply_configured_admins(conn: sqlite3.Connection) -> int:
    usernames = settings.admin_usernames
    if not usernames:
        return 0
    placeholders = ",".join("?" for _ in usernames)
    cur = conn.execute(
        f"UPDATE users SET role = 'admin' WHERE lower(username) IN ({placeholders}) AND role != 'admin'",
        tuple(usernames),
    )
    return int(cur.rowcount or 0)


def require_admin(user: dict[str, Any]) -> None:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access is required")


def backend_event_date_from_timestamp(value: str | None) -> str:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        parsed = datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).date().isoformat()


def validate_backend_event_date(value: str) -> str:
    if not BACKEND_EVENT_DATE_RE.match(value):
        raise HTTPException(status_code=400, detail="Invalid event date")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid event date") from exc
    return value


def backend_event_log_path(date_value: str) -> Path:
    date_value = validate_backend_event_date(date_value)
    return settings.backend_event_dir / f"backend-events-{date_value}.jsonl"


def backend_event_file_dates() -> list[str]:
    try:
        paths = list(settings.backend_event_dir.glob("backend-events-*.jsonl"))
    except OSError:
        return []
    dates: set[str] = set()
    for path in paths:
        name = path.name
        if not (name.startswith("backend-events-") and name.endswith(".jsonl")):
            continue
        date_value = name.removeprefix("backend-events-").removesuffix(".jsonl")
        if BACKEND_EVENT_DATE_RE.match(date_value):
            dates.add(date_value)
    with BACKEND_EVENT_LOCK:
        for event in BACKEND_EVENTS:
            dates.add(backend_event_date_from_timestamp(str(event.get("created_at") or "")))
    return sorted(dates, reverse=True)


def persist_backend_event(event: dict[str, Any]) -> None:
    date_value = backend_event_date_from_timestamp(str(event.get("created_at") or ""))
    try:
        settings.backend_event_dir.mkdir(parents=True, exist_ok=True)
        with backend_event_log_path(date_value).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str) + "\n")
    except (OSError, TypeError):
        # Event logging should not break scans, cleanup, or conversion jobs.
        return


def read_backend_event_file(date_value: str) -> list[dict[str, Any]]:
    path = backend_event_log_path(date_value)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                event.setdefault("data", {})
                rows.append(event)
    except OSError:
        return []
    return sorted(rows, key=lambda event: int(event.get("id") or 0))


def initialize_backend_events_from_disk() -> None:
    global BACKEND_EVENT_SEQUENCE
    dates = backend_event_file_dates()
    rows: list[dict[str, Any]] = []
    max_id = 0
    for date_value in reversed(dates):
        day_rows = read_backend_event_file(date_value)
        rows.extend(day_rows)
        for row in day_rows:
            max_id = max(max_id, int(row.get("id") or 0))
    rows = sorted(rows, key=lambda event: int(event.get("id") or 0))[-BACKEND_EVENTS.maxlen :]
    with BACKEND_EVENT_LOCK:
        BACKEND_EVENTS.clear()
        BACKEND_EVENTS.extend(rows)
        BACKEND_EVENT_SEQUENCE = max(BACKEND_EVENT_SEQUENCE, max_id)


def emit_backend_event(
    category: str,
    message: str,
    *,
    level: str = "info",
    detail: str | None = None,
    media_id: int | None = None,
    show_title: str | None = None,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    global BACKEND_EVENT_SEQUENCE
    now = utcnow()
    event = {
        "id": 0,
        "created_at": now,
        "updated_at": now,
        "level": level,
        "category": category,
        "message": message,
        "detail": detail or "",
        "media_id": media_id,
        "show_title": show_title,
        "data": data or {},
    }
    with BACKEND_EVENT_LOCK:
        BACKEND_EVENT_SEQUENCE += 1
        event["id"] = BACKEND_EVENT_SEQUENCE
        BACKEND_EVENTS.append(event)
    persist_backend_event(event)
    return dict(event)


def backend_event_rows(
    limit: int = 100,
    after_id: int | None = None,
    before_id: int | None = None,
) -> list[dict[str, Any]]:
    with BACKEND_EVENT_LOCK:
        rows = [dict(item) for item in BACKEND_EVENTS]
    if after_id is not None:
        rows = [row for row in rows if int(row.get("id") or 0) > after_id]
    if before_id is not None:
        rows = [row for row in rows if int(row.get("id") or 0) < before_id]
    return rows[-limit:]


def backend_event_rows_for_date(date_value: str, limit: int) -> tuple[list[dict[str, Any]], int]:
    rows = read_backend_event_file(date_value)
    return rows[-limit:], len(rows)


def latest_backend_event_id() -> int:
    with BACKEND_EVENT_LOCK:
        return BACKEND_EVENT_SEQUENCE


def oldest_backend_event_id() -> int:
    with BACKEND_EVENT_LOCK:
        if not BACKEND_EVENTS:
            return 0
        return int(BACKEND_EVENTS[0].get("id") or 0)


@app.get("/api/admin/events")
def admin_backend_events(
    user: User,
    limit: int = Query(400, ge=1, le=1000),
    after_id: int | None = Query(None, ge=0),
    before_id: int | None = Query(None, ge=1),
    event_date: str | None = Query(None, alias="date"),
) -> dict[str, Any]:
    require_admin(user)
    dates = backend_event_file_dates()
    if event_date:
        selected_date = validate_backend_event_date(event_date)
        items, total = backend_event_rows_for_date(selected_date, limit=limit)
        latest_id = latest_backend_event_id()
        return {
            "items": items,
            "latest_id": latest_id,
            "oldest_id": int(items[0]["id"]) if items else 0,
            "newest_item_id": int(items[-1]["id"]) if items else 0,
            "oldest_item_id": int(items[0]["id"]) if items else 0,
            "has_more_older": False,
            "has_more_newer": False,
            "limit": limit,
            "total": total,
            "truncated": total > len(items),
            "date": selected_date,
            "dates": dates,
        }
    items = backend_event_rows(limit=limit, after_id=after_id, before_id=before_id)
    oldest_retained_id = oldest_backend_event_id()
    oldest_item_id = int(items[0]["id"]) if items else 0
    newest_item_id = int(items[-1]["id"]) if items else 0
    latest_id = latest_backend_event_id()
    return {
        "items": items,
        "latest_id": latest_id,
        "oldest_id": oldest_retained_id,
        "newest_item_id": newest_item_id,
        "oldest_item_id": oldest_item_id,
        "has_more_older": bool(items and oldest_retained_id and oldest_item_id > oldest_retained_id),
        "has_more_newer": bool(items and newest_item_id < latest_id),
        "limit": limit,
        "total": len(items),
        "truncated": False,
        "date": None,
        "dates": dates,
    }


@app.get("/api/admin/events/dates")
def admin_backend_event_dates(user: User) -> dict[str, Any]:
    require_admin(user)
    dates = backend_event_file_dates()
    return {"dates": dates, "latest_date": dates[0] if dates else None}


def clean_list_name(name: str) -> str:
    cleaned = " ".join(name.strip().split())
    if not cleaned:
        raise HTTPException(status_code=400, detail="List name is required")
    return cleaned


def clean_list_kind(kind: str | None) -> str:
    cleaned = (kind or "custom").strip().lower()
    return cleaned if cleaned in USER_LIST_KINDS else "custom"


def is_default_user_list(row: sqlite3.Row | dict[str, Any]) -> bool:
    return any(row["name"] == name and row["kind"] == kind for name, kind in DEFAULT_USER_LISTS)


def ensure_default_user_lists(conn: sqlite3.Connection, user_id: int, *, commit: bool = True) -> None:
    existing = {
        (row["name"], row["kind"])
        for row in conn.execute(
            "SELECT name, kind FROM user_lists WHERE user_id = ? AND kind IN ('watching', 'listening')",
            (user_id,),
        ).fetchall()
    }
    missing = [(name, kind) for name, kind in DEFAULT_USER_LISTS if (name, kind) not in existing]
    if not missing:
        return
    now = utcnow()
    for name, kind in missing:
        conn.execute(
            """
            INSERT OR IGNORE INTO user_lists (user_id, name, kind, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, name, kind, now, now),
        )
    if commit:
        conn.commit()


def ensure_user_settings(conn: sqlite3.Connection, user_id: int, *, commit: bool = True) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
    if row is not None:
        return row
    now = utcnow()
    conn.execute(
        """
        INSERT OR IGNORE INTO user_settings (user_id, show_activity, show_taste, avatar_path, created_at, updated_at)
        VALUES (?, 0, 0, NULL, ?, ?)
        """,
        (user_id, now, now),
    )
    row = conn.execute("SELECT * FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
    if commit:
        conn.commit()
    return row


def avatar_url_for(user_id: Any, avatar_path: str | None, version: str | None = None) -> str | None:
    if not user_id or not avatar_path:
        return None
    url = f"/api/users/{int(user_id)}/avatar"
    if version:
        url = f"{url}?v={quote(str(version), safe='')}"
    return url


def serialize_user_settings(row: sqlite3.Row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    return {
        "show_activity": bool(data.get("show_activity")),
        "show_taste": bool(data.get("show_taste")),
        "language": data.get("language") if data.get("language") in SUPPORTED_UI_LANGUAGES else "en",
        "avatar_url": avatar_url_for(data.get("user_id"), data.get("avatar_path"), data.get("updated_at")),
        "movie_taste_description": data.get("movie_taste_description") or "",
        "music_taste_description": data.get("music_taste_description") or "",
        "email_notifications_enabled": bool(data.get("email_notifications_enabled")),
        "ai_enabled": settings.ai_enabled,
        "updated_at": data.get("updated_at"),
    }


def serialize_settings_for_user(
    conn: sqlite3.Connection,
    user_id: int,
    row: sqlite3.Row | None = None,
) -> dict[str, Any]:
    settings_row = row or ensure_user_settings(conn, user_id)
    data = serialize_user_settings(settings_row)
    account = conn.execute(
        "SELECT email, email_verified_at FROM users WHERE id = ?",
        (int(user_id),),
    ).fetchone()
    data.update(
        {
            "email": account["email"] if account else None,
            "email_verified": bool(account and account["email_verified_at"]),
            "email_delivery_available": settings.mail_enabled,
        }
    )
    return data


def ensure_iptv_config(conn: sqlite3.Connection) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM iptv_config WHERE id = 1").fetchone()
    if row is not None:
        return row
    conn.execute(
        """
        INSERT OR IGNORE INTO iptv_config (
          id, enabled, proxy_streams, allow_private_hosts, cache_minutes, updated_at
        ) VALUES (1, 0, 1, 0, 30, ?)
        """,
        (utcnow(),),
    )
    row = conn.execute("SELECT * FROM iptv_config WHERE id = 1").fetchone()
    conn.commit()
    return row


def serialize_iptv_config(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = row_to_dict(row) if isinstance(row, sqlite3.Row) else dict(row)
    data = data or {}
    return {
        "enabled": bool(data.get("enabled")),
        "proxy_streams": bool(data.get("proxy_streams", 1)),
        "allow_private_hosts": bool(data.get("allow_private_hosts")),
        "cache_minutes": int(data.get("cache_minutes") or 30),
        "updated_at": data.get("updated_at"),
    }


def iptv_source_rows(conn: sqlite3.Connection, *, enabled_only: bool = False) -> list[dict[str, Any]]:
    where = "WHERE enabled = 1" if enabled_only else ""
    rows = conn.execute(
        f"SELECT * FROM iptv_sources {where} ORDER BY name COLLATE NOCASE, id"
    ).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def clean_iptv_source_name(value: str | None) -> str:
    name = " ".join(str(value or "").strip().split())
    if not name:
        raise HTTPException(status_code=400, detail="IPTV source name is required")
    return name[:120]


def clean_iptv_source_url(value: str | None) -> str:
    try:
        return clean_http_url(str(value or ""))
    except IptvError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def media_state_rows(conn: sqlite3.Connection, user_id: int, media_ids: list[int]) -> dict[int, sqlite3.Row]:
    ids = sorted({int(media_id) for media_id in media_ids if media_id})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT media_id, position_seconds, duration_seconds, completed, user_rating, seen_at, last_watched_at
          FROM user_media_progress
         WHERE user_id = ?
           AND media_id IN ({placeholders})
        """,
        (user_id, *ids),
    ).fetchall()
    return {int(row["media_id"]): row for row in rows}


def apply_user_media_state(item: dict[str, Any], row: sqlite3.Row | None) -> dict[str, Any]:
    completed = item.get("progress_completed")
    if row:
        item.setdefault("progress_seconds", row["position_seconds"])
        item.setdefault("progress_duration_seconds", row["duration_seconds"])
        item.setdefault("last_watched_at", row["last_watched_at"])
        completed = row["completed"]
        item["user_rating"] = row["user_rating"]
        item["seen_at"] = row["seen_at"]
    else:
        item.setdefault("user_rating", None)
        item.setdefault("seen_at", None)
    item["progress_completed"] = int(bool(completed))
    item["user_seen"] = bool(completed)
    return item


def playback_conversion_job_update(media_id: int, **updates: Any) -> dict[str, Any]:
    now = utcnow()
    with PLAYBACK_CONVERSION_JOB_LOCK:
        job = dict(
            PLAYBACK_CONVERSION_JOBS.get(media_id)
            or {
                "media_id": media_id,
                "status": "queued",
                "created_at": now,
                "updated_at": now,
            }
        )
        job.update(updates)
        job["media_id"] = media_id
        job["updated_at"] = now
        PLAYBACK_CONVERSION_JOBS[media_id] = job
        return dict(job)


def playback_conversion_job_for(media_id: int | None) -> dict[str, Any] | None:
    if not media_id:
        return None
    with PLAYBACK_CONVERSION_JOB_LOCK:
        job = PLAYBACK_CONVERSION_JOBS.get(int(media_id))
        return dict(job) if job else None


def reconcile_failed_playback_conversion_job(
    conn: sqlite3.Connection,
    media_id: int,
    version: str,
) -> bool:
    """Mark a failed conversion ready when its published package validates."""

    now = utcnow()
    cursor = conn.execute(
        """
        UPDATE playback_conversion_jobs
           SET status = 'ready',
               lease_token_hash = NULL,
               lease_expires_at = NULL,
               staging_id = NULL,
               finalizing_at = NULL,
               finalize_expires_at = NULL,
               progress = ?,
               error = NULL,
               cancel_requested = 0,
               completed_at = ?,
               updated_at = ?
         WHERE media_id = ?
           AND status = 'error'
        """,
        (json.dumps({"stage": "ready", "percent": 100.0}), now, now, int(media_id)),
    )
    conn.commit()
    cache_changed = False
    with PLAYBACK_CONVERSION_JOB_LOCK:
        job = PLAYBACK_CONVERSION_JOBS.get(int(media_id))
        if job and job.get("status") == "error":
            job.update(
                {
                    "status": "ready",
                    "detail": "HLS playback is ready.",
                    "current": 1,
                    "total": 1,
                    "track_current": None,
                    "track_total": None,
                    "percent": 100.0,
                    "overall_percent": 100.0,
                    "stage": "ready",
                    "eta_seconds": 0.0,
                    "estimated_completion_at": now,
                    "error": "",
                    "version": version,
                    "manifest": f"{version}/master.m3u8",
                    "updated_at": now,
                }
            )
            PLAYBACK_CONVERSION_QUEUE_TOKENS.pop(int(media_id), None)
            PLAYBACK_CONVERSION_QUEUE_PRIORITIES.pop(int(media_id), None)
            cache_changed = True
    return cursor.rowcount == 1 or cache_changed


def playback_conversion_title(item: dict[str, Any]) -> str:
    return str(item.get("episode_title") or item.get("title") or item.get("show_title") or f"#{item.get('id')}")


def playback_conversion_eta_seconds(
    *,
    track_started_at: float,
    now: float,
    expected_duration_seconds: float | None,
    converted_seconds: float | None,
    track_number: int,
    track_total: int,
) -> float | None:
    elapsed_wall = max(0.0, now - track_started_at)
    expected = float(expected_duration_seconds or 0)
    converted = float(converted_seconds or 0)
    if elapsed_wall < 1 or expected <= 0 or converted <= 0 or track_number < 1 or track_total < 1:
        return None
    estimated_track_wall_total = elapsed_wall * (expected / converted)
    current_track_remaining = max(0.0, estimated_track_wall_total - elapsed_wall)
    remaining_tracks = max(0, track_total - track_number) * estimated_track_wall_total
    return max(0.0, current_track_remaining + remaining_tracks)


def playback_conversion_estimated_completion_at(eta_seconds: float | None) -> str | None:
    if eta_seconds is None:
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=max(0.0, eta_seconds))).isoformat()


def playback_conversion_eta_label(eta_seconds: float | None) -> str | None:
    if eta_seconds is None:
        return None
    total = max(0, int(round(eta_seconds)))
    if total < 60:
        return f"{total}s"
    minutes = int(round(total / 60))
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    rest = minutes % 60
    return f"{hours}h {rest}m" if rest else f"{hours}h"


def playback_conversion_state_from_job(job: dict[str, Any]) -> dict[str, Any]:
    status = str(job.get("status") or "queued")
    labels = {
        "queued": "Queued",
        "running": "Converting",
        "ready": "Converted",
        "error": "Conversion failed",
    }
    return {
        "status": status,
        "label": labels.get(status, status.title()),
        "detail": job.get("detail") or job.get("error") or "",
        "current": job.get("current"),
        "total": job.get("total"),
        "track_current": job.get("track_current"),
        "track_total": job.get("track_total"),
        "percent": job.get("percent"),
        "overall_percent": job.get("overall_percent"),
        "stage": job.get("stage"),
        "seconds": job.get("seconds"),
        "eta_seconds": job.get("eta_seconds"),
        "estimated_completion_at": job.get("estimated_completion_at"),
        "audio_tracks": job.get("audio_tracks") or [],
        "updated_at": job.get("updated_at"),
        "error": job.get("error") or "",
    }


def apply_playback_conversion_state(
    item: dict[str, Any],
    *,
    validate_package: bool = True,
) -> dict[str, Any]:
    if item.get("kind") == "music":
        item.pop("playback_conversion", None)
        return item
    media_id = item.get("id")
    job = playback_conversion_job_for(int(media_id)) if media_id else None
    if job and job.get("status") in {"queued", "running", "ready", "error"}:
        item["playback_conversion"] = playback_conversion_state_from_job(job)
        return item
    if int(item.get("playback_optimization_candidate") or 0) != 1:
        item.pop("playback_conversion", None)
        return item
    package_ready = (
        playback_conversion_ready(item)
        if validate_package
        else item.get("hls_status") == "ready" and bool(item.get("hls_version"))
    )
    if item.get("playback_optimized_at") and package_ready:
        item["playback_conversion"] = {
            "status": "ready",
            "label": "Converted",
            "detail": "Browser-safe playback is ready.",
            "current": None,
            "total": None,
            "audio_tracks": playback_conversion_audio_tracks(item),
            "updated_at": item.get("playback_optimized_at"),
            "error": "",
        }
        return item
    item["playback_conversion"] = {
        "status": "needed",
        "label": "Needs conversion",
        "detail": item.get("playback_optimization_reason") or "This title may need browser-safe playback.",
        "current": None,
        "total": None,
        "audio_tracks": playback_conversion_audio_tracks(item),
        "updated_at": None,
        "error": "",
    }
    return item


def aggregate_playback_conversion_state(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    states = [item.get("playback_conversion") for item in items if item.get("playback_conversion")]
    if not states:
        return None
    counts = Counter(str(state.get("status") or "needed") for state in states)
    priority = ["error", "running", "queued", "needed", "ready"]
    status = next((candidate for candidate in priority if counts.get(candidate)), "ready")
    labels = {
        "error": "Conversion failed",
        "running": "Converting",
        "queued": "Queued",
        "needed": "Needs conversion",
        "ready": "Converted",
    }
    total = len(states)
    ready = counts.get("ready", 0)
    progress_units = float(ready)
    running_states = [state for state in states if state.get("status") == "running"]
    eta_values: list[float] = []
    for state in running_states:
        track_current = state.get("track_current")
        track_total = state.get("track_total")
        percent = state.get("percent")
        overall_percent = state.get("overall_percent")
        try:
            track_total_number = float(track_total or 0)
            track_current_number = float(track_current or 0)
            percent_number = float(percent or 0)
            overall_percent_number = float(overall_percent) if overall_percent is not None else None
        except (TypeError, ValueError):
            track_total_number = 0
            track_current_number = 0
            percent_number = 0
            overall_percent_number = None
        if overall_percent_number is not None:
            progress_units += max(0.0, min(1.0, overall_percent_number / 100.0))
        elif track_total_number > 0:
            completed_tracks = max(0.0, track_current_number - 1)
            progress_units += max(0.0, min(1.0, (completed_tracks + (percent_number / 100.0)) / track_total_number))
        try:
            eta = float(state.get("eta_seconds"))
        except (TypeError, ValueError):
            eta = 0
        if eta > 0:
            eta_values.append(eta)
    percent = max(0.0, min(100.0, (progress_units / total) * 100.0)) if total else None
    detail_parts = [f"{ready}/{total} title{'s' if total != 1 else ''} converted"]
    if counts.get("running"):
        detail_parts.append(f"{counts['running']} running")
    if counts.get("queued"):
        detail_parts.append(f"{counts['queued']} queued")
    if counts.get("error"):
        detail_parts.append(f"{counts['error']} failed")
    return {
        "status": status,
        "label": labels.get(status, status.title()),
        "detail": " · ".join(detail_parts),
        "current": ready,
        "total": total,
        "percent": percent,
        "eta_seconds": max(eta_values) if eta_values else None,
        "ready": ready,
        "running": counts.get("running", 0),
        "queued": counts.get("queued", 0),
        "needed": counts.get("needed", 0),
        "error": counts.get("error", 0),
    }


def attach_series_playback_conversion_state(
    conn: sqlite3.Connection,
    series_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    titles = [str(item.get("show_title") or "") for item in series_items if item.get("show_title")]
    if not titles:
        return series_items
    placeholders = ",".join("?" for _ in titles)
    rows = conn.execute(
        f"""
        SELECT id,
               show_title,
               kind,
               playback_optimization_candidate,
               playback_optimization_reason,
               playback_optimized_at,
               hls_status,
               hls_version
         FROM media
         WHERE kind = 'tv'
           AND duplicate_of_id IS NULL
           AND show_title IS NOT NULL
           AND show_title != ''
           AND show_title IN ({placeholders})
        """,
        tuple(titles),
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        item = row_to_dict(row) or {}
        apply_playback_conversion_state(item, validate_package=False)
        grouped[str(item.get("show_title") or "")].append(item)
    for series in series_items:
        state = aggregate_playback_conversion_state(grouped.get(str(series.get("show_title") or ""), []))
        if state:
            series["playback_conversion"] = state
        else:
            series.pop("playback_conversion", None)
    return series_items


def annotate_media_items_with_user_state(
    conn: sqlite3.Connection,
    user_id: int,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    states = media_state_rows(conn, user_id, [int(item["id"]) for item in items if item.get("id")])
    for item in items:
        media_id = item.get("id")
        apply_user_media_state(item, states.get(int(media_id)) if media_id else None)
        apply_playback_conversion_state(item, validate_package=False)
    return items


def avatar_file_path(name: str | None) -> Path | None:
    if not name:
        return None
    path = (settings.avatar_dir / Path(name).name).resolve()
    try:
        path.relative_to(settings.avatar_dir.resolve())
    except ValueError:
        return None
    return path


def avatar_magic_matches(body: bytes, mime_type: str) -> bool:
    if mime_type == "image/jpeg":
        return body.startswith(b"\xff\xd8\xff")
    if mime_type == "image/png":
        return body.startswith(b"\x89PNG\r\n\x1a\n")
    if mime_type == "image/webp":
        return len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP"
    if mime_type == "image/gif":
        return body.startswith((b"GIF87a", b"GIF89a"))
    return False


def decode_avatar_upload(data_url: str) -> tuple[str, bytes]:
    try:
        header, encoded = data_url.split(",", 1)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Avatar upload must be a data URL") from exc
    header_parts = header.split(";")
    mime_type = header_parts[0].removeprefix("data:").lower()
    if mime_type not in AVATAR_MIME_EXTENSIONS or "base64" not in header_parts[1:]:
        raise HTTPException(status_code=400, detail="Avatar must be a JPEG, PNG, WebP, or GIF image")
    try:
        body = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Avatar image data is invalid") from exc
    if not body:
        raise HTTPException(status_code=400, detail="Avatar image is empty")
    if len(body) > MAX_AVATAR_BYTES:
        raise HTTPException(status_code=413, detail="Avatar image must be 2 MB or smaller")
    if not avatar_magic_matches(body, mime_type):
        raise HTTPException(status_code=400, detail="Avatar image type does not match the uploaded file")
    return mime_type, body


def store_avatar(conn: sqlite3.Connection, user_id: int, mime_type: str, body: bytes) -> sqlite3.Row:
    settings.avatar_dir.mkdir(parents=True, exist_ok=True)
    for stale in settings.avatar_dir.glob(f"{user_id}.*"):
        stale.unlink(missing_ok=True)
    filename = f"{user_id}{AVATAR_MIME_EXTENSIONS[mime_type]}"
    path = settings.avatar_dir / filename
    path.write_bytes(body)
    now = utcnow()
    conn.execute(
        "UPDATE user_settings SET avatar_path = ?, updated_at = ? WHERE user_id = ?",
        (filename, now, user_id),
    )
    conn.commit()
    return conn.execute("SELECT * FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()


def clean_token_name(name: str) -> str:
    cleaned = " ".join(name.strip().split())
    if not cleaned:
        raise HTTPException(status_code=400, detail="Token name is required")
    return cleaned[:80]


def serialize_api_token(row: sqlite3.Row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    data["revoked"] = bool(data.get("revoked_at"))
    return data


def require_worker_token(user: dict[str, Any]) -> None:
    if (
        user.get("auth_method") != "api_token"
        or user.get("token_scope") != "worker"
        or user.get("role") != "admin"
    ):
        raise HTTPException(status_code=403, detail="A worker-scoped admin token is required")


def require_worker_protocol(protocol_version: str) -> None:
    if protocol_version != WORKER_PROTOCOL_VERSION:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Worker protocol {protocol_version} is incompatible with server protocol "
                f"{WORKER_PROTOCOL_VERSION}"
            ),
        )


def register_conversion_worker(
    conn: sqlite3.Connection,
    payload: WorkerClaimRequest | WorkerRegistrationRequest,
    *,
    status: str,
    last_error: str | None = None,
) -> None:
    now = utcnow()
    display_name = getattr(payload, "display_name", None) or payload.worker_id
    if payload.worker_id == "local":
        raise HTTPException(status_code=400, detail="The worker ID 'local' is reserved for the server pool")
    conn.execute(
        """
        INSERT INTO conversion_workers (
          worker_id, display_name, protocol_version, app_version, ffmpeg_version,
          ffprobe_version, path_prefixes, concurrency, ffmpeg_threads, status,
          active_jobs, last_error, first_seen_at, last_seen_at, video_encoder, hardware_decode
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
        ON CONFLICT(worker_id) DO UPDATE SET
          display_name = excluded.display_name,
          protocol_version = excluded.protocol_version,
          app_version = excluded.app_version,
          ffmpeg_version = excluded.ffmpeg_version,
          ffprobe_version = excluded.ffprobe_version,
          path_prefixes = excluded.path_prefixes,
          concurrency = excluded.concurrency,
          ffmpeg_threads = excluded.ffmpeg_threads,
          video_encoder = excluded.video_encoder,
          hardware_decode = excluded.hardware_decode,
          status = excluded.status,
          last_error = excluded.last_error,
          last_seen_at = excluded.last_seen_at
        """,
        (
            payload.worker_id,
            display_name,
            payload.protocol_version,
            payload.app_version,
            payload.ffmpeg_version,
            payload.ffprobe_version,
            json.dumps(payload.path_prefixes, separators=(",", ":")),
            int(payload.concurrency),
            int(payload.ffmpeg_threads),
            status,
            last_error,
            now,
            now,
            payload.video_encoder,
            payload.hardware_decode,
        ),
    )
    conn.commit()


def touch_conversion_worker(
    conn: sqlite3.Connection,
    worker_id: str,
    *,
    status: str,
    last_error: str | None = None,
) -> None:
    active = conn.execute(
        "SELECT COUNT(*) AS count FROM playback_conversion_jobs WHERE status = 'running' AND worker_kind = 'remote' AND worker_id = ?",
        (worker_id,),
    ).fetchone()["count"]
    conn.execute(
        """
        UPDATE conversion_workers
           SET status = ?, active_jobs = ?, last_error = ?, last_seen_at = ?
         WHERE worker_id = ?
        """,
        (status, int(active or 0), last_error, utcnow(), worker_id),
    )
    conn.commit()


def payload_field_names(payload: BaseModel) -> set[str]:
    fields = getattr(payload, "model_fields_set", None)
    if fields is None:
        fields = getattr(payload, "__fields_set__", set())
    return set(fields)


def serialize_notification(row: sqlite3.Row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    metadata = data.get("metadata")
    try:
        data["metadata"] = json.loads(metadata) if metadata else {}
    except (TypeError, json.JSONDecodeError):
        data["metadata"] = {}
    data["read"] = bool(data.get("read_at"))
    return data


def create_notification(
    conn: sqlite3.Connection,
    user_id: int,
    event_type: str,
    title: str,
    body: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> sqlite3.Row:
    now = utcnow()
    cur = conn.execute(
        """
        INSERT INTO user_notifications (user_id, event_type, title, body, metadata, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (user_id, event_type, title, body, json.dumps(metadata or {}, separators=(",", ":")), now),
    )
    row = conn.execute("SELECT * FROM user_notifications WHERE id = ?", (cur.lastrowid,)).fetchone()
    if settings.mail_enabled and event_type in EMAIL_NOTIFICATION_EVENT_TYPES:
        recipient = conn.execute(
            """
            SELECT users.email
              FROM users
              JOIN user_settings ON user_settings.user_id = users.id
             WHERE users.id = ?
               AND users.email IS NOT NULL
               AND users.email_verified_at IS NOT NULL
               AND user_settings.email_notifications_enabled = 1
            """,
            (int(user_id),),
        ).fetchone()
        if recipient:
            message_body = body or title
            link = settings.public_url
            enqueue_email(
                conn,
                recipient=str(recipient["email"]),
                subject=f"HomeTV: {title}",
                text_body=f"{title}\n\n{message_body}\n\nOpen HomeTV: {link}\n",
                html_body=(
                    f"<h2>{html.escape(title)}</h2><p>{html.escape(message_body)}</p>"
                    f'<p><a href="{html.escape(link, quote=True)}">Open HomeTV</a></p>'
                ),
                kind="notification",
                user_id=int(user_id),
                dedupe_key=f"notification:{int(cur.lastrowid)}",
            )
    return row


def notification_unread_count(conn: sqlite3.Connection, user_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS count FROM user_notifications WHERE user_id = ? AND read_at IS NULL",
        (user_id,),
    ).fetchone()
    return int(row["count"] if row else 0)


def user_list_rows(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    ensure_default_user_lists(conn, user_id)
    return conn.execute(
        """
        SELECT l.*,
               COUNT(i.id) AS item_count
          FROM user_lists l
          LEFT JOIN user_list_items i ON i.list_id = l.id
         WHERE l.user_id = ?
         GROUP BY l.id
         ORDER BY CASE l.kind
                    WHEN 'watching' THEN 0
                    WHEN 'listening' THEN 1
                    ELSE 2
                  END,
                  CASE WHEN l.is_temporary = 1 THEN 0 ELSE 1 END,
                  lower(l.name)
        """,
        (user_id,),
    ).fetchall()


def get_user_list(conn: sqlite3.Connection, user_id: int, list_id: int) -> sqlite3.Row:
    ensure_default_user_lists(conn, user_id)
    row = conn.execute(
        """
        SELECT l.*,
               COUNT(i.id) AS item_count
          FROM user_lists l
          LEFT JOIN user_list_items i ON i.list_id = l.id
         WHERE l.user_id = ? AND l.id = ?
         GROUP BY l.id
        """,
        (user_id, list_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="List not found")
    return row


def series_summary(conn: sqlite3.Connection, show_title: str) -> dict[str, Any]:
    def load_summary() -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT ? AS show_title,
                   COUNT(*) AS episode_count,
                   COUNT(DISTINCT COALESCE(season_number, 0)) AS season_count,
                   MIN(year) AS first_year,
                   MAX(year) AS last_year,
                   COALESCE(MIN(CASE WHEN art_path IS NOT NULL THEN id END), MIN(id)) AS art_media_id
             FROM media
             WHERE kind = 'tv'
               AND duplicate_of_id IS NULL
               AND show_title IS NOT NULL
               AND show_title != ''
               AND show_title = ?
            """,
            (show_title, show_title),
        ).fetchone()
        return row_to_dict(row) or {
            "show_title": show_title,
            "episode_count": 0,
            "season_count": 0,
            "first_year": None,
            "last_year": None,
            "art_media_id": None,
        }

    _revision, summary = cached_catalog_value(conn, ("series-summary", show_title), load_summary)
    return summary


def local_search_results(conn: sqlite3.Connection, query: str, limit: int) -> list[dict[str, Any]]:
    query = " ".join(query.strip().split())
    like = f"%{query}%"
    folded = query.lower()
    sort_query = normalize_sort_title(query)
    title_prefix = f"{folded}%"
    sort_prefix = f"{sort_query}%"
    title_word_prefix = f"% {folded}%"
    sort_word_prefix = f"% {sort_query}%"
    contains = f"%{folded}%"
    media_rows = conn.execute(
        f"""
        SELECT {media_card_projection()}
          FROM media
         WHERE duplicate_of_id IS NULL
           AND (
             (
               kind = 'tv'
               AND (title LIKE ? OR episode_title LIKE ? OR genres LIKE ? OR tags LIKE ?)
             )
             OR (
               kind != 'tv'
               AND (title LIKE ? OR artist LIKE ? OR album LIKE ? OR genres LIKE ? OR tags LIKE ? OR collections LIKE ? OR directors LIKE ? OR actors LIKE ?)
             )
           )
         ORDER BY CASE
                    WHEN lower(COALESCE(title, '')) = ? OR lower(COALESCE(sort_title, '')) = ? THEN 0
                    WHEN lower(COALESCE(title, '')) LIKE ? OR lower(COALESCE(sort_title, '')) LIKE ? THEN 1
                    WHEN lower(COALESCE(title, '')) LIKE ? OR lower(COALESCE(sort_title, '')) LIKE ? THEN 2
                    WHEN kind = 'tv' AND lower(COALESCE(show_title, '')) LIKE ? THEN 3
                    WHEN kind = 'tv' AND lower(COALESCE(episode_title, '')) LIKE ? THEN 4
                    WHEN kind = 'music' AND (lower(COALESCE(album, '')) LIKE ? OR lower(COALESCE(artist, '')) LIKE ?) THEN 5
                    ELSE 6
                  END,
                  CASE kind
                    WHEN 'movie' THEN 0
                    WHEN 'video' THEN 1
                    WHEN 'tv' THEN 2
                    WHEN 'music' THEN 3
                    ELSE 4
                  END,
                  sort_title,
                  title
         LIMIT ?
        """,
        (
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            like,
            folded,
            sort_query,
            title_prefix,
            sort_prefix,
            title_word_prefix,
            sort_word_prefix,
            contains,
            contains,
            contains,
            contains,
            limit,
        ),
    ).fetchall()
    media_results = [
        {
            "scope": "local",
            "type": "media",
            "kind": item.get("kind"),
            "media": item,
            "title": search_media_title(item),
            "subtitle": search_media_subtitle(item),
            "image_media_id": item.get("id"),
        }
        for item in media_rows_to_dicts(media_rows)
    ]
    series_results = local_series_search_results(conn, query, max(3, limit // 3))
    album_results = local_album_search_results(conn, query, max(3, limit // 3))
    if not series_results and not album_results:
        return media_results[:limit]
    if len(media_results) + len(series_results) + len(album_results) <= limit:
        return media_results + series_results + album_results
    reserved_series = min(len(series_results), max(1, limit // 4))
    reserved_albums = min(len(album_results), max(1, limit // 4))
    primary_media = max(1, limit - reserved_series - reserved_albums)
    combined = (
        media_results[:primary_media]
        + series_results[:reserved_series]
        + album_results[:reserved_albums]
    )
    if len(combined) < limit:
        leftovers = (
            media_results[primary_media:]
            + series_results[reserved_series:]
            + album_results[reserved_albums:]
        )
        combined.extend(leftovers[: limit - len(combined)])
    return combined[:limit]


def search_media_title(item: dict[str, Any]) -> str:
    if item.get("kind") == "tv" and item.get("show_title"):
        season = item.get("season_number")
        episode = item.get("episode_number")
        code = f"S{int(season):02d}E{int(episode):02d}" if season is not None and episode is not None else ""
        return " ".join(part for part in [code, item.get("episode_title") or item.get("title")] if part).strip()
    return str(item.get("title") or "Untitled")


def search_media_subtitle(item: dict[str, Any]) -> str:
    parts: list[str] = []
    kind = item.get("kind")
    if kind == "tv":
        if item.get("show_title"):
            parts.append(str(item["show_title"]))
        if item.get("year"):
            parts.append(str(item["year"]))
    elif kind == "music":
        if item.get("artist"):
            parts.append(str(item["artist"]))
        if item.get("album"):
            parts.append(str(item["album"]))
        if item.get("year"):
            parts.append(str(item["year"]))
    else:
        if item.get("year"):
            parts.append(str(item["year"]))
        for genre in (item.get("genres") or [])[:2]:
            parts.append(str(genre))
    if item.get("library"):
        parts.append(str(item["library"]))
    return " · ".join(parts)


def local_series_search_results(conn: sqlite3.Connection, query: str, limit: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT show_title,
               COUNT(*) AS episode_count,
               COUNT(DISTINCT COALESCE(season_number, 0)) AS season_count,
               MIN(year) AS first_year,
               MAX(year) AS last_year,
               COALESCE(MIN(CASE WHEN art_path IS NOT NULL THEN id END), MIN(id)) AS art_media_id
          FROM media
         WHERE kind = 'tv'
           AND duplicate_of_id IS NULL
           AND show_title IS NOT NULL
           AND show_title != ''
           AND show_title LIKE ?
         GROUP BY show_title
         ORDER BY show_title
         LIMIT ?
        """,
        (f"%{query}%", limit),
    ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows_to_dicts(rows):
        parts = ["Series"]
        if row.get("season_count"):
            parts.append(f"{row['season_count']} seasons")
        if row.get("episode_count"):
            parts.append(f"{row['episode_count']} episodes")
        year = row.get("first_year")
        if year:
            parts.append(str(year))
        results.append(
            {
                "scope": "local",
                "type": "series",
                "kind": "series",
                "series": row,
                "title": row.get("show_title") or "Series",
                "subtitle": " · ".join(parts),
                "image_media_id": row.get("art_media_id"),
            }
        )
    return results


def local_album_search_results(conn: sqlite3.Connection, query: str, limit: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT a.id,
               a.artist,
               a.title AS album,
               a.folder_key,
               COUNT(m.id) AS track_count,
               COALESCE(a.year, MIN(m.year)) AS year,
               COALESCE(a.art_media_id, MIN(CASE WHEN m.art_path IS NOT NULL THEN m.id END), MIN(m.id)) AS art_media_id
          FROM albums a
          JOIN media m ON m.album_id = a.id
         WHERE m.kind = 'music'
           AND m.duplicate_of_id IS NULL
           AND (a.title LIKE ? OR a.artist LIKE ?)
         GROUP BY a.id
         ORDER BY COALESCE(a.artist, ''), a.title
         LIMIT ?
        """,
        (f"%{query}%", f"%{query}%", limit),
    ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows_to_dicts(rows):
        parts = ["Album"]
        if row.get("artist"):
            parts.append(str(row["artist"]))
        if row.get("year"):
            parts.append(str(row["year"]))
        if row.get("track_count"):
            parts.append(f"{row['track_count']} tracks")
        results.append(
            {
                "scope": "local",
                "type": "album",
                "kind": "music",
                "album": row,
                "title": row.get("album") or "Album",
                "subtitle": " · ".join(parts),
                "image_media_id": row.get("art_media_id"),
            }
        )
    return results


async def remote_search_results(app_settings: Any, query: str, limit: int) -> list[dict[str, Any]]:
    if len(query) < 3:
        return []
    per_provider_limit = max(3, min(5, limit))
    async with httpx.AsyncClient(timeout=4.0, follow_redirects=True) as client:
        if app_settings.tmdb_api_key or app_settings.tmdb_read_access_token:
            media_tasks = [search_tmdb_multi(client, app_settings, query, per_provider_limit * 2)]
        else:
            movie_task = (
                search_omdb_movies(client, app_settings, query, per_provider_limit)
                if app_settings.omdb_api_key
                else search_itunes_movies(client, query, per_provider_limit)
            )
            media_tasks = [
                movie_task,
                search_tvmaze_series(client, app_settings, query, per_provider_limit),
            ]
        music_task = (
            search_musicbrainz_albums(client, app_settings, query, per_provider_limit)
            if app_settings.musicbrainz_enabled
            else search_itunes_music(client, query, per_provider_limit)
        )
        tasks = [*media_tasks, music_task]
        responses = await asyncio.gather(*tasks, return_exceptions=True)
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str | None]] = set()
    for response in responses:
        if isinstance(response, Exception):
            continue
        for item in response:
            key = (str(item.get("type") or ""), str(item.get("title") or "").lower(), item.get("year"))
            if key in seen:
                continue
            seen.add(key)
            results.append(item)
            if len(results) >= limit:
                return results
    return results


async def search_tmdb_multi(client: httpx.AsyncClient, app_settings: Any, query: str, limit: int) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "query": query,
        "include_adult": "false",
        "language": "en-US",
        "page": 1,
    }
    headers: dict[str, str] = {}
    if app_settings.tmdb_read_access_token:
        headers["Authorization"] = f"Bearer {app_settings.tmdb_read_access_token}"
    else:
        params["api_key"] = app_settings.tmdb_api_key
    response = await client.get(
        f"{str(app_settings.tmdb_base_url).rstrip('/')}/search/multi",
        params=params,
        headers=headers,
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    results: list[dict[str, Any]] = []
    tmdb_items = [item for item in items if isinstance(item, dict)]
    for item in sorted(tmdb_items, key=lambda value: tmdb_result_rank(value, query)):
        media_type = item.get("media_type")
        if media_type not in {"movie", "tv"}:
            continue
        title = str(item.get("title") or item.get("name") or "").strip()
        tmdb_id = item.get("id")
        if not title or not tmdb_id:
            continue
        release_date = str(item.get("release_date") or item.get("first_air_date") or "")
        year = release_date[:4] or None
        vote_average = item.get("vote_average")
        rating = f"rating {float(vote_average):.1f}" if isinstance(vote_average, int | float) and vote_average else ""
        result_type = "movie" if media_type == "movie" else "series"
        label = "Movie" if result_type == "movie" else "Series"
        poster_path = str(item.get("poster_path") or "")
        results.append(
            {
                "scope": "remote",
                "provider": "TMDb",
                "type": result_type,
                "kind": result_type,
                "title": title,
                "subtitle": " · ".join(part for part in [label, year, rating] if part),
                "year": year,
                "image_url": f"{str(app_settings.tmdb_image_base_url).rstrip('/')}{poster_path}"
                if poster_path
                else None,
                "external_url": f"https://www.themoviedb.org/{media_type}/{tmdb_id}",
            }
        )
        if len(results) >= limit:
            break
    return results


def tmdb_result_rank(item: dict[str, Any], query: str) -> tuple[int, int, float]:
    title = str(item.get("title") or item.get("name") or "").strip().lower()
    folded = query.strip().lower()
    normalized = normalize_sort_title(title)
    normalized_query = normalize_sort_title(query)
    if title == folded or normalized == normalized_query:
        relevance = 0
    elif title.startswith(folded) or normalized.startswith(normalized_query):
        relevance = 1
    elif f" {folded}" in title or f" {normalized_query}" in normalized:
        relevance = 2
    else:
        relevance = 3
    media_order = 0 if item.get("media_type") == "movie" else 1
    popularity = item.get("popularity")
    popularity_value = float(popularity) if isinstance(popularity, int | float) else 0.0
    return relevance, media_order, -popularity_value


async def search_omdb_movies(client: httpx.AsyncClient, app_settings: Any, query: str, limit: int) -> list[dict[str, Any]]:
    response = await client.get(
        str(app_settings.omdb_base_url),
        params={"apikey": app_settings.omdb_api_key, "s": query, "type": "movie", "page": 1},
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("Search") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    results: list[dict[str, Any]] = []
    for item in items[:limit]:
        title = str(item.get("Title") or "").strip()
        if not title:
            continue
        year = str(item.get("Year") or "").strip() or None
        imdb_id = str(item.get("imdbID") or "").strip()
        poster = str(item.get("Poster") or "").strip()
        results.append(
            {
                "scope": "remote",
                "provider": "OMDb",
                "type": "movie",
                "kind": "movie",
                "title": title,
                "subtitle": " · ".join(part for part in ["Movie", year] if part),
                "year": year,
                "image_url": poster if poster and poster != "N/A" else None,
                "external_url": f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else None,
            }
        )
    return results


async def search_tvmaze_series(client: httpx.AsyncClient, app_settings: Any, query: str, limit: int) -> list[dict[str, Any]]:
    if not app_settings.tvmaze_enabled:
        return []
    response = await client.get(f"{str(app_settings.tvmaze_base_url).rstrip('/')}/search/shows", params={"q": query})
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list):
        return []
    results: list[dict[str, Any]] = []
    for item in payload[:limit]:
        show = item.get("show") if isinstance(item, dict) else None
        if not isinstance(show, dict):
            continue
        title = str(show.get("name") or "").strip()
        if not title:
            continue
        year = str(show.get("premiered") or "")[:4] or None
        genres = show.get("genres") if isinstance(show.get("genres"), list) else []
        image = show.get("image") if isinstance(show.get("image"), dict) else {}
        summary_parts = ["Series", year, ", ".join(str(genre) for genre in genres[:2])]
        results.append(
            {
                "scope": "remote",
                "provider": "TVMaze",
                "type": "series",
                "kind": "series",
                "title": title,
                "subtitle": " · ".join(part for part in summary_parts if part),
                "year": year,
                "image_url": image.get("medium") or image.get("original"),
                "external_url": show.get("url"),
            }
        )
    return results


async def search_itunes_movies(client: httpx.AsyncClient, query: str, limit: int) -> list[dict[str, Any]]:
    response = await client.get(ITUNES_SEARCH_URL, params={"term": query, "media": "movie", "entity": "movie", "limit": limit})
    response.raise_for_status()
    payload = response.json()
    return [itunes_result(item, "movie", "Movie", "trackName") for item in payload.get("results", []) if isinstance(item, dict)]


async def search_itunes_music(client: httpx.AsyncClient, query: str, limit: int) -> list[dict[str, Any]]:
    response = await client.get(ITUNES_SEARCH_URL, params={"term": query, "media": "music", "entity": "album", "limit": limit})
    response.raise_for_status()
    payload = response.json()
    return [itunes_result(item, "music", "Album", "collectionName") for item in payload.get("results", []) if isinstance(item, dict)]


async def search_musicbrainz_albums(client: httpx.AsyncClient, app_settings: Any, query: str, limit: int) -> list[dict[str, Any]]:
    response = await client.get(
        f"{str(app_settings.musicbrainz_base_url).rstrip('/')}/release-group",
        params={"query": query, "fmt": "json", "limit": limit},
        headers={"User-Agent": app_settings.musicbrainz_user_agent},
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("release-groups") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    results: list[dict[str, Any]] = []
    for item in items[:limit]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        release_group_id = str(item.get("id") or "").strip()
        if not title:
            continue
        artists = []
        for credit in item.get("artist-credit") or []:
            if isinstance(credit, dict) and isinstance(credit.get("artist"), dict):
                artist_name = str(credit["artist"].get("name") or "").strip()
                if artist_name:
                    artists.append(artist_name)
        first_release_date = str(item.get("first-release-date") or "")
        year = first_release_date[:4] or None
        primary_type = str(item.get("primary-type") or "Album").strip()
        parts = [primary_type or "Album", ", ".join(artists[:2]), year]
        results.append(
            {
                "scope": "remote",
                "provider": "MusicBrainz",
                "type": "album",
                "kind": "music",
                "title": title,
                "subtitle": " · ".join(part for part in parts if part),
                "year": year,
                "image_url": None,
                "external_url": f"https://musicbrainz.org/release-group/{release_group_id}"
                if release_group_id
                else None,
            }
        )
    return results


def itunes_result(item: dict[str, Any], kind: str, label: str, title_key: str) -> dict[str, Any]:
    title = str(item.get(title_key) or item.get("trackName") or item.get("collectionName") or "").strip()
    artist = str(item.get("artistName") or "").strip()
    year = str(item.get("releaseDate") or "")[:4] or None
    genre = str(item.get("primaryGenreName") or "").strip()
    art = str(item.get("artworkUrl100") or "").replace("100x100bb", "200x200bb")
    subtitle = " · ".join(part for part in [label, artist if kind == "music" else year, genre] if part)
    return {
        "scope": "remote",
        "provider": "iTunes",
        "type": "album" if kind == "music" else "movie",
        "kind": kind,
        "title": title or "Untitled",
        "subtitle": subtitle,
        "year": year,
        "image_url": art or None,
        "external_url": item.get("trackViewUrl") or item.get("collectionViewUrl"),
    }


def serialize_list_item(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    item = {
        "id": row["item_id"],
        "item_type": row["item_type"],
        "created_at": row["item_added_at"],
    }
    if "context_list_id" in row.keys():
        item["list"] = {
            "id": row["context_list_id"],
            "name": row["context_list_name"],
            "kind": row["context_list_kind"],
        }
    if row["item_type"] == "series":
        item["series"] = series_summary(conn, row["item_show_title"])
        return item
    media_data = {key: row[key] for key in row.keys() if key not in LIST_ITEM_META_FIELDS}
    item["media"] = media_item_to_dict(media_data)
    return item


def list_items(conn: sqlite3.Connection, list_id: int, limit: int | None = None) -> list[dict[str, Any]]:
    sql = f"""
        {LIST_ITEM_SELECT}
         WHERE i.list_id = ?
         ORDER BY i.created_at DESC, i.id DESC
    """
    params: list[Any] = [list_id]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    return [serialize_list_item(conn, row) for row in rows]


def list_membership_rows(
    conn: sqlite3.Connection,
    user_id: int,
    item_type: str,
    media_id: int | None = None,
    show_title: str | None = None,
) -> list[sqlite3.Row]:
    cleaned_type = item_type.strip().lower()
    if cleaned_type == "media":
        if media_id is None:
            raise HTTPException(status_code=400, detail="media_id is required")
        condition = "i.item_type = 'media' AND i.media_id = ?"
        params: tuple[Any, ...] = (user_id, media_id)
    elif cleaned_type == "series":
        cleaned_show = clean_list_name(show_title or "")
        condition = "i.item_type = 'series' AND i.show_title = ?"
        params = (user_id, cleaned_show)
    else:
        raise HTTPException(status_code=400, detail="Unsupported list item type")
    return conn.execute(
        f"""
        SELECT i.id AS item_id,
               l.id AS list_id,
               l.name AS list_name,
               l.kind AS list_kind,
               i.created_at AS item_added_at
          FROM user_list_items i
          JOIN user_lists l ON l.id = i.list_id
         WHERE l.user_id = ?
           AND {condition}
         ORDER BY l.kind, lower(l.name)
        """,
        params,
    ).fetchall()


def serialize_user_list(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    preview_limit: int | None = None,
) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    data["item_count"] = int(data.get("item_count") or 0)
    data["is_temporary"] = bool(data.get("is_temporary"))
    if preview_limit is not None:
        data["items"] = list_items(conn, int(data["id"]), preview_limit)
    return data


def user_lists_with_items(conn: sqlite3.Connection, user_id: int, preview_limit: int = 6) -> list[dict[str, Any]]:
    return [serialize_user_list(conn, row, preview_limit) for row in user_list_rows(conn, user_id)]


def public_user(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = row_to_dict(row) if isinstance(row, sqlite3.Row) else dict(row)
    return {
        "id": data.get("id"),
        "username": data.get("username"),
        "role": data.get("role"),
        "created_at": data.get("created_at"),
        "avatar_url": avatar_url_for(data.get("id"), data.get("avatar_path"), data.get("settings_updated_at")),
    }


def friendship_pair(user_id: int, other_user_id: int) -> tuple[int, int]:
    if user_id == other_user_id:
        raise HTTPException(status_code=400, detail="Cannot use your own user for this")
    return (user_id, other_user_id) if user_id < other_user_id else (other_user_id, user_id)


def get_public_user(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT u.id,
               u.username,
               u.role,
               u.created_at,
               us.avatar_path,
               us.updated_at AS settings_updated_at
          FROM users u
          LEFT JOIN user_settings us ON us.user_id = u.id
         WHERE u.id = ?
        """,
        (user_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    return row


def friendship_row(conn: sqlite3.Connection, user_id: int, other_user_id: int) -> sqlite3.Row | None:
    low_id, high_id = friendship_pair(user_id, other_user_id)
    return conn.execute(
        "SELECT * FROM user_friendships WHERE user_low_id = ? AND user_high_id = ?",
        (low_id, high_id),
    ).fetchone()


def friendship_status_for_user(row: sqlite3.Row | None, user_id: int) -> str:
    if not row:
        return "none"
    if row["status"] == "accepted":
        return "friends"
    if row["status"] == "pending":
        return "incoming" if row["addressee_id"] == user_id else "outgoing"
    return "none"


def are_friends(conn: sqlite3.Connection, user_id: int, other_user_id: int) -> bool:
    row = friendship_row(conn, user_id, other_user_id)
    return bool(row and row["status"] == "accepted")


def require_friendship(conn: sqlite3.Connection, user_id: int, other_user_id: int) -> None:
    if not are_friends(conn, user_id, other_user_id):
        raise HTTPException(status_code=403, detail="Friendship is required")


def serialize_user_for_directory(conn: sqlite3.Connection, row: sqlite3.Row, viewer_id: int) -> dict[str, Any]:
    friendship = friendship_row(conn, viewer_id, int(row["id"]))
    data = public_user(row) or {}
    data["friendship_status"] = friendship_status_for_user(friendship, viewer_id)
    data["friendship_id"] = friendship["id"] if friendship else None
    return data


def serialize_friendship(conn: sqlite3.Connection, row: sqlite3.Row, viewer_id: int) -> dict[str, Any]:
    other_id = row["addressee_id"] if row["requester_id"] == viewer_id else row["requester_id"]
    user_row = get_public_user(conn, int(other_id))
    return {
        "id": row["id"],
        "status": row["status"],
        "direction": "incoming" if row["addressee_id"] == viewer_id else "outgoing",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "user": public_user(user_row),
    }


def friend_rows(conn: sqlite3.Connection, user_id: int, status: str | None = None) -> list[sqlite3.Row]:
    clauses = ["(requester_id = ? OR addressee_id = ?)"]
    params: list[Any] = [user_id, user_id]
    if status:
        clauses.append("status = ?")
        params.append(status)
    return conn.execute(
        f"""
        SELECT *
          FROM user_friendships
         WHERE {' AND '.join(clauses)}
         ORDER BY updated_at DESC, id DESC
        """,
        params,
    ).fetchall()


def accepted_friend_ids(conn: sqlite3.Connection, user_id: int) -> list[int]:
    ids: list[int] = []
    for row in friend_rows(conn, user_id, "accepted"):
        ids.append(int(row["addressee_id"] if row["requester_id"] == user_id else row["requester_id"]))
    return ids


def recommendation_message(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = " ".join(value.strip().split())
    return cleaned or None


def validate_recommendation_item(
    conn: sqlite3.Connection,
    item_type: str,
    media_id: int | None,
    show_title: str | None,
) -> tuple[str, int | None, str | None]:
    cleaned_type = item_type.strip().lower()
    if cleaned_type == "media":
        if media_id is None:
            raise HTTPException(status_code=400, detail="media_id is required")
        if not conn.execute("SELECT id FROM media WHERE id = ?", (media_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Media not found")
        return "media", media_id, None
    if cleaned_type == "series":
        cleaned_show = clean_list_name(show_title or "")
        if not conn.execute(
            "SELECT 1 FROM media WHERE kind = 'tv' AND show_title = ? LIMIT 1",
            (cleaned_show,),
        ).fetchone():
            raise HTTPException(status_code=404, detail="Series not found")
        return "series", None, cleaned_show
    raise HTTPException(status_code=400, detail="Unsupported recommendation type")


def clean_label_list(values: list[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        label = " ".join(str(value).strip().split())
        if not label:
            continue
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(label[:80])
    return cleaned[:32]


def merge_labels(*groups: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for label in group or []:
            key = label.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(label)
    return merged[:32]


def clean_request_text(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    cleaned = " ".join(str(value).strip().split())
    return cleaned[:limit] if cleaned else None


def normalize_request_year(value: str | None) -> str | None:
    cleaned = clean_request_text(value, 24)
    if not cleaned:
        return None
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    return digits[:4] if len(digits) >= 4 else cleaned[:24]


def movie_request_key(title: str) -> str:
    return normalize_sort_title(title).strip().lower()


def movie_exists_in_library(conn: sqlite3.Connection, title: str, year: str | None = None) -> bool:
    normalized = movie_request_key(title)
    if not normalized:
        return False
    year_value = int(year) if year and year.isdigit() and len(year) == 4 else None
    params: list[Any] = [normalized, title.strip().lower()]
    year_clause = ""
    if year_value is not None:
        year_clause = "AND (year = ? OR year IS NULL)"
        params.append(year_value)
    row = conn.execute(
        f"""
        SELECT 1
          FROM media
         WHERE kind IN ('movie', 'video')
           AND duplicate_of_id IS NULL
           AND (lower(sort_title) = ? OR lower(title) = ?)
           {year_clause}
         LIMIT 1
        """,
        params,
    ).fetchone()
    return bool(row)


def request_row_for_user(
    conn: sqlite3.Connection,
    user_id: int,
    normalized_title: str,
    year: str | None,
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT *
          FROM movie_requests
         WHERE user_id = ?
           AND normalized_title = ?
           AND COALESCE(year, '') = COALESCE(?, '')
         ORDER BY created_at DESC, id DESC
         LIMIT 1
        """,
        (user_id, normalized_title, year),
    ).fetchone()


def annotate_remote_search_results(
    conn: sqlite3.Connection,
    user_id: int,
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    annotated: list[dict[str, Any]] = []
    for item in results:
        data = dict(item)
        if data.get("type") == "movie" or data.get("kind") == "movie":
            title = str(data.get("title") or "")
            year = normalize_request_year(str(data.get("year") or "") or None)
            in_library = movie_exists_in_library(conn, title, year)
            data["in_library"] = in_library
            data["requestable"] = not in_library
            if not in_library:
                row = request_row_for_user(conn, user_id, movie_request_key(title), year)
                data["request_status"] = row["status"] if row else None
                data["request_id"] = row["id"] if row else None
        annotated.append(data)
    return annotated


def serialize_movie_request(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    user_id = data.get("user_id")
    handled_by_user_id = data.get("handled_by_user_id")
    data["user"] = public_user(get_public_user(conn, int(user_id))) if user_id else None
    data["handled_by_user"] = public_user(get_public_user(conn, int(handled_by_user_id))) if handled_by_user_id else None
    return data


def update_movie_request_status_value(
    conn: sqlite3.Connection,
    request_id: int,
    status: str,
    actor: dict[str, Any],
    force: bool = False,
) -> dict[str, Any]:
    cleaned_status = status.strip().lower()
    if cleaned_status not in MOVIE_REQUEST_STATUSES:
        raise HTTPException(status_code=400, detail="Unsupported movie request status")
    row = conn.execute("SELECT * FROM movie_requests WHERE id = ?", (request_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Movie request not found")
    if cleaned_status == "added" and not movie_exists_in_library(conn, row["title"], row["year"]):
        if not force:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "movie_not_in_library",
                    "message": f"{row['title']} was not found in the library.",
                    "requires_confirmation": True,
                },
            )
    now = utcnow()
    handled_by = None if cleaned_status == "pending" else int(actor["id"])
    handled_at = None if cleaned_status == "pending" else now
    conn.execute(
        """
        UPDATE movie_requests
           SET status = ?,
               handled_by_user_id = ?,
               handled_at = ?,
               updated_at = ?
         WHERE id = ?
        """,
        (cleaned_status, handled_by, handled_at, now, request_id),
    )
    if cleaned_status == "added" and row["status"] != "added" and row["user_id"]:
        create_notification(
            conn,
            int(row["user_id"]),
            "movie_request_added",
            f"{row['title']} was added",
            "Your movie request has been marked as added.",
            {"movie_request_id": request_id, "title": row["title"], "year": row["year"]},
        )
    conn.commit()
    updated = conn.execute("SELECT * FROM movie_requests WHERE id = ?", (request_id,)).fetchone()
    return serialize_movie_request(conn, updated)


def serialize_user_feedback(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    user_id = data.get("user_id")
    handled_by_user_id = data.get("handled_by_user_id")
    data["user"] = public_user(get_public_user(conn, int(user_id))) if user_id else None
    data["handled_by_user"] = public_user(get_public_user(conn, int(handled_by_user_id))) if handled_by_user_id else None
    return data


def update_user_feedback_status_value(
    conn: sqlite3.Connection,
    feedback_id: int,
    status: str,
    actor: dict[str, Any],
) -> dict[str, Any]:
    cleaned_status = status.strip().lower()
    if cleaned_status not in USER_FEEDBACK_STATUSES:
        raise HTTPException(status_code=400, detail="Unsupported feedback status")
    row = conn.execute("SELECT * FROM user_feedback WHERE id = ?", (feedback_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Feedback not found")
    now = utcnow()
    handled_by = int(actor["id"]) if cleaned_status == "handled" else None
    handled_at = now if cleaned_status == "handled" else None
    conn.execute(
        """
        UPDATE user_feedback
           SET status = ?,
               handled_by_user_id = ?,
               handled_at = ?,
               updated_at = ?
         WHERE id = ?
        """,
        (cleaned_status, handled_by, handled_at, now, feedback_id),
    )
    if cleaned_status == "handled" and row["status"] != "handled" and row["user_id"]:
        create_notification(
            conn,
            int(row["user_id"]),
            "feedback_handled",
            "Feedback handled",
            "An admin marked your feedback as handled.",
            {"feedback_id": feedback_id},
        )
    conn.commit()
    updated = conn.execute("SELECT * FROM user_feedback WHERE id = ?", (feedback_id,)).fetchone()
    return serialize_user_feedback(conn, updated)


def ai_chat_completions_url() -> str:
    base = settings.ai_api_url.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def media_platform_score(item: dict[str, Any]) -> float:
    external = item.get("external_ratings") if isinstance(item.get("external_ratings"), list) else []
    percents = [float(rating["percent"]) / 10 for rating in external if isinstance(rating, dict) and isinstance(rating.get("percent"), (int, float))]
    if percents:
        return max(percents)
    if item.get("rating") is not None:
        return float(item.get("rating") or 0)
    if item.get("audience_rating") is not None:
        return float(item.get("audience_rating") or 0)
    return 0.0


def normalize_ai_media_kind(value: str | None) -> str:
    cleaned = (value or "movie").strip().lower()
    if cleaned in {"movie", "movies", "video", "videos"}:
        return "movie"
    if cleaned in {"series", "show", "shows", "tv", "episode", "episodes"}:
        return "series"
    if cleaned in {"music", "track", "tracks", "album", "albums"}:
        return "music"
    raise HTTPException(status_code=400, detail="Unsupported AI recommendation section")


def ai_candidate_media(
    conn: sqlite3.Connection,
    user_id: int,
    media_kind: str,
    excluded_ids: set[int],
    limit: int = 80,
) -> list[dict[str, Any]]:
    if media_kind == "movie":
        where = "kind IN ('movie', 'video') AND duplicate_of_id IS NULL"
        order = "COALESCE(rating, audience_rating, 0) DESC, COALESCE(year, 0) DESC, sort_title"
    elif media_kind == "music":
        where = "kind = 'music' AND duplicate_of_id IS NULL"
        order = "COALESCE(year, 0) DESC, COALESCE(album, ''), COALESCE(track, 9999), sort_title"
    else:
        where = "kind = 'tv' AND show_title IS NOT NULL AND show_title != '' AND duplicate_of_id IS NULL"
        order = "COALESCE(rating, audience_rating, 0) DESC, COALESCE(year, 0) DESC, show_title, COALESCE(season_number, 0), COALESCE(episode_number, 0)"
    rows = conn.execute(
        f"""
        SELECT *
          FROM media
         WHERE {where}
         ORDER BY {order}
         LIMIT 400
        """
    ).fetchall()
    raw_items = [media_item_to_dict(row) or {} for row in rows]
    if media_kind == "series":
        seen_shows: set[str] = set()
        items = []
        for item in raw_items:
            show = str(item.get("show_title") or "").strip().lower()
            if not show or show in seen_shows:
                continue
            seen_shows.add(show)
            items.append(item)
    else:
        items = raw_items
    filtered = [item for item in items if item.get("id") and int(item["id"]) not in excluded_ids]
    filtered.sort(
        key=lambda item: (
            media_platform_score(item),
            int(item.get("year") or 0),
            str(item.get("show_title") or item.get("album") or ""),
            str(item.get("title") or ""),
        ),
        reverse=True,
    )
    return annotate_media_items_with_user_state(conn, user_id, filtered[:limit])


def ai_candidate_movies(
    conn: sqlite3.Connection,
    user_id: int,
    excluded_ids: set[int],
    limit: int = 80,
) -> list[dict[str, Any]]:
    return ai_candidate_media(conn, user_id, "movie", excluded_ids, limit)


def watched_media_context(
    conn: sqlite3.Connection,
    user_id: int,
    media_kind: str,
    limit: int = 40,
) -> tuple[list[dict[str, Any]], set[int]]:
    if media_kind == "music":
        kinds = ("music",)
    elif media_kind == "series":
        kinds = ("movie", "video", "tv")
    else:
        kinds = ("movie", "video")
    placeholders = ", ".join("?" for _ in kinds)
    rows = conn.execute(
        f"""
        SELECT m.*,
               p.user_rating,
               p.seen_at,
               p.last_watched_at,
               p.completed AS progress_completed
          FROM user_media_progress p
          JOIN media m ON m.id = p.media_id
         WHERE p.user_id = ?
           AND p.completed = 1
           AND m.kind IN ({placeholders})
           AND m.duplicate_of_id IS NULL
         ORDER BY COALESCE(p.user_rating, 0) DESC,
                  p.last_watched_at DESC
         LIMIT ?
        """,
        (user_id, *kinds, limit),
    ).fetchall()
    items = [media_item_to_dict(row) or {} for row in rows]
    return items, {int(item["id"]) for item in items if item.get("id")}


def watched_movie_context(conn: sqlite3.Connection, user_id: int, limit: int = 40) -> tuple[list[dict[str, Any]], set[int]]:
    return watched_media_context(conn, user_id, "movie", limit)


def list_context_items(
    conn: sqlite3.Connection,
    user_id: int,
    list_id: int | None,
    limit: int = 60,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], set[int]]:
    if not list_id:
        ensure_default_user_lists(conn, user_id)
        rows = conn.execute(
            f"""
            SELECT i.id AS item_id,
                   i.item_type,
                   i.media_id,
                   i.show_title AS item_show_title,
                   i.created_at AS item_added_at,
                   l.id AS context_list_id,
                   l.name AS context_list_name,
                   l.kind AS context_list_kind,
                   {media_card_projection("m")}
              FROM user_list_items i
              JOIN user_lists l ON l.id = i.list_id
              LEFT JOIN media m ON m.id = i.media_id
             WHERE l.user_id = ?
             ORDER BY CASE l.kind
                        WHEN 'watching' THEN 0
                        WHEN 'listening' THEN 1
                        ELSE 2
                      END,
                      i.created_at DESC,
                      i.id DESC
             LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        items = [serialize_list_item(conn, row) for row in rows]
        media_ids = {int(item["media"]["id"]) for item in items if (item.get("media") or {}).get("id")}
        list_info = {"name": "All lists", "item_count": len(items)} if items else None
        return list_info, items, media_ids
    list_row = get_user_list(conn, user_id, list_id)
    rows = conn.execute(
        f"""
        {LIST_ITEM_SELECT}
         WHERE i.list_id = ?
         ORDER BY i.created_at DESC, i.id DESC
         LIMIT ?
        """,
        (list_id, limit),
    ).fetchall()
    items = [serialize_list_item(conn, row) for row in rows]
    media_ids = {int(item["media"]["id"]) for item in items if (item.get("media") or {}).get("id")}
    return serialize_user_list(conn, list_row, preview_limit=0), items, media_ids


def ai_media_line(item: dict[str, Any]) -> str:
    title = str(item.get("title") or "Untitled")
    if item.get("kind") == "tv" and item.get("show_title"):
        title = f"{item.get('show_title')} - {item.get('episode_title') or title}"
    elif item.get("kind") == "music":
        title = " - ".join(part for part in [item.get("artist"), item.get("album"), item.get("title")] if part) or title
    bits = [f"#{item.get('id')}", title]
    if item.get("year"):
        bits.append(str(item["year"]))
    if item.get("kind"):
        bits.append(str(item["kind"]))
    labels = item.get("genres") or item.get("tags") or []
    if labels:
        bits.append(", ".join(labels[:4]))
    score = media_platform_score(item)
    if score:
        bits.append(f"platform score {score:.1f}/10")
    if item.get("user_rating"):
        bits.append(f"user score {item['user_rating']}/10")
    return " | ".join(bits)


def build_ai_recommendation_prompt(
    media_kind: str,
    taste: str,
    watched: list[dict[str, Any]],
    list_info: dict[str, Any] | None,
    list_items: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    guidance: str | None,
) -> list[dict[str, str]]:
    list_lines = []
    for item in list_items[:40]:
        prefix = f"{item.get('list', {}).get('name')}: " if item.get("list", {}).get("name") else ""
        if item.get("media"):
            list_lines.append(f"{prefix}{ai_media_line(item['media'])}")
        elif item.get("series"):
            list_lines.append(f"{prefix}Series | {item['series'].get('show_title')}")
    user_text = {
        "media_kind": media_kind,
        "taste_description": taste or "No explicit taste description provided.",
        "additional_guidance": guidance or "",
        "active_list": list_info.get("name") if list_info else None,
        "watched_movies": [ai_media_line(item) for item in watched[:40]],
        "watched_titles": [ai_media_line(item) for item in watched[:40]],
        "list_items": list_lines,
        "candidate_movies": [ai_media_line(item) for item in candidates],
        "candidate_titles": [ai_media_line(item) for item in candidates],
    }
    label = {"movie": "movie", "series": "series", "music": "music track"}[media_kind]
    return [
        {
            "role": "system",
            "content": (
                f"You recommend one {label} that already exists in the Home TV library. "
                "Choose exactly one candidate by media_id. Respond only as compact JSON with keys "
                "media_id, title, reason, and question. The question should ask whether the title is ok "
                "and invite more guidance for a better recommendation."
            ),
        },
        {"role": "user", "content": json.dumps(user_text, ensure_ascii=False)},
    ]


def parse_ai_json(content: str) -> dict[str, Any]:
    text = content.strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("AI response was not JSON") from None
        parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("AI response was not an object")
    return parsed


async def request_ai_recommendation(messages: list[dict[str, str]]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=max(5, settings.ai_api_timeout_seconds)) as client:
        response = await client.post(
            ai_chat_completions_url(),
            headers={
                "Authorization": f"Bearer {settings.ai_api_key.strip()}",
                "Content-Type": "application/json",
            },
            json={
                "model": settings.ai_api_model.strip(),
                "messages": messages,
                "temperature": 0.7,
            },
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(ai_response_error_message(exc.response)) from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise ValueError(f"AI response envelope was not JSON: {ai_response_body_excerpt(response)}") from exc
    content = payload.get("choices", [{}])[0].get("message", {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("AI response was empty")
    return parse_ai_json(content)


def ai_response_error_message(response: httpx.Response) -> str:
    body = ai_response_body_excerpt(response)
    return f"AI request failed with HTTP {response.status_code}: {body or response.reason_phrase}"


def ai_response_body_excerpt(response: httpx.Response) -> str:
    try:
        body = json.dumps(response.json(), ensure_ascii=False)
    except Exception:  # noqa: BLE001
        body = response.text
    body = " ".join(str(body or "").split())
    if len(body) > 1600:
        body = f"{body[:1600]}..."
    return body


def ai_configuration_error() -> str:
    missing = []
    if not settings.ai_api_url.strip():
        missing.append("AI_API_URL")
    if not settings.ai_api_key.strip():
        missing.append("AI_API_KEY")
    if not settings.ai_api_model.strip():
        missing.append("AI_API_MODEL")
    if missing:
        return f"AI recommendations are not configured. Missing: {', '.join(missing)}."
    return "AI recommendations are not configured."


def local_recommendation_payload(candidates: list[dict[str, Any]], reason: str | None = None, media_kind: str = "movie") -> dict[str, Any]:
    if not candidates:
        label = {"movie": "movies", "series": "series", "music": "music tracks"}.get(media_kind, "titles")
        raise HTTPException(status_code=404, detail=f"No eligible {label} found in the library")
    item = max(candidates, key=lambda candidate: (media_platform_score(candidate), int(candidate.get("year") or 0)))
    return {
        "media_id": int(item["id"]),
        "title": item.get("title") or "Untitled",
        "reason": reason or "This is the strongest library match based on platform score and your current filters.",
        "question": "Does this title work, or should I adjust the mood, pace, genre, or era?",
    }


def recommendation_from_ai_payload(
    payload: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    by_id = {int(item["id"]): item for item in candidates if item.get("id")}
    media_id = payload.get("media_id")
    try:
        media_id = int(media_id)
    except (TypeError, ValueError):
        media_id = None
    if media_id not in by_id:
        title = str(payload.get("title") or "").strip().lower()
        matches = [item for item in candidates if str(item.get("title") or "").strip().lower() == title]
        if matches:
            media_id = int(matches[0]["id"])
    if media_id not in by_id:
        raise ValueError("AI did not choose an eligible library title")
    item = by_id[media_id]
    return {
        "media_id": media_id,
        "title": item.get("title") or payload.get("title") or "Untitled",
        "reason": str(payload.get("reason") or "Recommended from your library context.").strip(),
        "question": str(payload.get("question") or "Does this title work, or should I adjust the recommendation?").strip(),
    }


async def build_ai_recommendation(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    payload: AiRecommendationRequest,
) -> dict[str, Any]:
    if not settings.ai_enabled:
        raise HTTPException(status_code=503, detail=ai_configuration_error())
    media_kind = normalize_ai_media_kind(payload.media_kind)
    user_id = int(user["id"])
    settings_row = ensure_user_settings(conn, user_id)
    settings_data = row_to_dict(settings_row) or {}
    taste = (settings_data.get("music_taste_description") if media_kind == "music" else settings_data.get("movie_taste_description")) or ""
    watched, watched_ids = watched_media_context(conn, user_id, media_kind)
    list_info, list_items, list_media_ids = list_context_items(conn, user_id, payload.list_id)
    explicit_excludes = {int(media_id) for media_id in payload.exclude_media_ids if media_id}
    active_list_excludes = list_media_ids if payload.list_id is not None else set()
    excluded = watched_ids | active_list_excludes | explicit_excludes
    candidates = ai_candidate_media(conn, user_id, media_kind, excluded)
    if not candidates:
        candidates = ai_candidate_media(conn, user_id, media_kind, active_list_excludes | explicit_excludes)
    ai_error = None
    source = "ai"
    try:
        ai_payload = await request_ai_recommendation(
            build_ai_recommendation_prompt(media_kind, taste, watched, list_info, list_items, candidates, payload.guidance)
        )
        recommendation = recommendation_from_ai_payload(ai_payload, candidates)
    except Exception as exc:  # noqa: BLE001
        ai_error = str(exc)
        source = "local_fallback"
        recommendation = local_recommendation_payload(
            candidates,
            "AI could not return a valid library title, so this is a local fallback.",
            media_kind,
        )
    item = get_media(int(recommendation["media_id"]), user, conn)
    return {
        "item": item,
        "reason": recommendation["reason"],
        "question": recommendation["question"],
        "source": source,
        "ai_error": ai_error,
        "list": list_info,
        "media_kind": media_kind,
    }


def ai_list_kind_for_media_kind(media_kind: str) -> str:
    return "listening" if media_kind == "music" else "watching"


def ai_list_label(media_kind: str) -> str:
    return {"movie": "movie list", "series": "series list", "music": "music playlist"}[media_kind]


def ai_list_item_target(media_kind: str) -> str:
    return {"movie": "movies", "series": "series", "music": "tracks"}[media_kind]


def ai_list_item_singular(media_kind: str) -> str:
    return {"movie": "movie", "series": "series", "music": "track"}[media_kind]


def compact_list_name(value: str | None, fallback: str) -> str:
    cleaned = " ".join(str(value or "").strip().split())
    if not cleaned:
        cleaned = fallback
    return cleaned[:80]


def unique_user_list_name(conn: sqlite3.Connection, user_id: int, name: str) -> str:
    base = compact_list_name(name, "AI list")
    existing = {
        str(row["name"]).lower()
        for row in conn.execute("SELECT name FROM user_lists WHERE user_id = ?", (user_id,)).fetchall()
    }
    if base.lower() not in existing:
        return base
    for index in range(2, 100):
        suffix = f" {index}"
        candidate = f"{base[: 80 - len(suffix)]}{suffix}"
        if candidate.lower() not in existing:
            return candidate
    return f"{base[:74]} {secrets.token_hex(2)}"


def media_rows_by_ids(
    conn: sqlite3.Connection,
    user_id: int,
    media_kind: str,
    media_ids: list[int],
) -> list[dict[str, Any]]:
    clean_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in media_ids:
        try:
            media_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if media_id > 0 and media_id not in seen:
            clean_ids.append(media_id)
            seen.add(media_id)
    if not clean_ids:
        return []
    placeholders = ", ".join("?" for _ in clean_ids)
    if media_kind == "music":
        kind_filter = "kind = 'music'"
    elif media_kind == "series":
        kind_filter = "kind = 'tv' AND show_title IS NOT NULL AND show_title != ''"
    else:
        kind_filter = "kind IN ('movie', 'video')"
    rows = conn.execute(
        f"""
        SELECT *
          FROM media
         WHERE id IN ({placeholders})
           AND {kind_filter}
           AND duplicate_of_id IS NULL
        """,
        clean_ids,
    ).fetchall()
    by_id = {int(row["id"]): media_item_to_dict(row) or {} for row in rows}
    ordered = [by_id[media_id] for media_id in clean_ids if media_id in by_id]
    return annotate_media_items_with_user_state(conn, user_id, ordered)


def build_ai_list_prompt(
    media_kind: str,
    taste: str,
    watched: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    idea: str | None,
    guidance: str | None,
    previous_items: list[dict[str, Any]],
    temporary: bool,
) -> list[dict[str, str]]:
    target_count = "12 to 30" if media_kind == "music" else "6 to 14"
    user_text = {
        "media_kind": media_kind,
        "list_type": ai_list_label(media_kind),
        "temporary_playlist": temporary,
        "user_idea": idea or "",
        "refinement_guidance": guidance or "",
        "taste_description": taste or "No explicit taste description provided.",
        "watched_titles": [ai_media_line(item) for item in watched[:40]],
        "previous_draft": [ai_media_line(item) for item in previous_items[:40]],
        "candidate_titles": [ai_media_line(item) for item in candidates],
    }
    return [
        {
            "role": "system",
            "content": (
                f"Create one {ai_list_label(media_kind)} using only Home TV library candidates. "
                f"Choose {target_count} {ai_list_item_target(media_kind)} unless the idea clearly needs fewer. "
                "For music, order tracks like a listenable playlist. For movie and series lists, order by fit. "
                "Use only media_id values from candidate_titles. Respond only as compact JSON with keys "
                "name, description, and media_ids. name must be at most 60 characters. media_ids must be "
                "an array of integers in the desired order."
            ),
        },
        {"role": "user", "content": json.dumps(user_text, ensure_ascii=False)},
    ]


def local_ai_list_payload(
    candidates: list[dict[str, Any]],
    media_kind: str,
    idea: str | None,
    temporary: bool,
    reason: str | None = None,
) -> dict[str, Any]:
    if not candidates:
        raise HTTPException(status_code=404, detail=f"No eligible {ai_list_item_target(media_kind)} found in the library")
    limit = 18 if media_kind == "music" else 10
    selected = candidates[:limit]
    if temporary and media_kind == "music":
        fallback_name = "Temporary AI playlist"
    else:
        fallback_name = f"AI {ai_list_label(media_kind)}"
    idea_name = compact_list_name(idea, fallback_name)
    name = fallback_name if temporary and media_kind == "music" else f"AI: {idea_name}"[:80]
    return {
        "name": name,
        "description": reason or "AI could not return a valid list, so this draft uses the strongest local matches.",
        "media_ids": [int(item["id"]) for item in selected if item.get("id")],
    }


def ai_list_from_payload(
    payload: dict[str, Any],
    candidates: list[dict[str, Any]],
    media_kind: str,
    idea: str | None,
    temporary: bool,
) -> dict[str, Any]:
    by_id = {int(item["id"]): item for item in candidates if item.get("id")}
    selected_ids: list[int] = []
    seen: set[int] = set()

    raw_ids = payload.get("media_ids") or payload.get("mediaIds") or []
    if isinstance(raw_ids, list):
        for raw_id in raw_ids:
            try:
                media_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if media_id in by_id and media_id not in seen:
                selected_ids.append(media_id)
                seen.add(media_id)

    if not selected_ids and isinstance(payload.get("items"), list):
        for raw_item in payload["items"]:
            if not isinstance(raw_item, dict):
                continue
            try:
                media_id = int(raw_item.get("media_id") or raw_item.get("id"))
            except (TypeError, ValueError):
                media_id = 0
            if media_id in by_id and media_id not in seen:
                selected_ids.append(media_id)
                seen.add(media_id)

    if not selected_ids:
        raise ValueError("AI did not choose eligible library titles")

    fallback_name = "Temporary AI playlist" if temporary and media_kind == "music" else f"AI {ai_list_label(media_kind)}"
    return {
        "name": compact_list_name(payload.get("name"), compact_list_name(idea, fallback_name)),
        "description": str(payload.get("description") or "Created from your idea and library context.").strip(),
        "media_ids": selected_ids[:60],
    }


async def build_ai_list_draft(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    payload: AiListDraftRequest,
) -> dict[str, Any]:
    if not settings.ai_enabled:
        raise HTTPException(status_code=503, detail=ai_configuration_error())
    media_kind = normalize_ai_media_kind(payload.media_kind)
    temporary = bool(payload.temporary and media_kind == "music")
    user_id = int(user["id"])
    settings_row = ensure_user_settings(conn, user_id)
    settings_data = row_to_dict(settings_row) or {}
    taste = (settings_data.get("music_taste_description") if media_kind == "music" else settings_data.get("movie_taste_description")) or ""
    watched, watched_ids = watched_media_context(conn, user_id, media_kind)
    explicit_excludes = {int(media_id) for media_id in payload.exclude_media_ids if media_id}
    candidates = ai_candidate_media(conn, user_id, media_kind, watched_ids | explicit_excludes, limit=140)
    if not candidates:
        candidates = ai_candidate_media(conn, user_id, media_kind, explicit_excludes, limit=140)
    previous_items = media_rows_by_ids(conn, user_id, media_kind, payload.previous_media_ids)
    ai_error = None
    source = "ai"
    try:
        ai_payload = await request_ai_recommendation(
            build_ai_list_prompt(
                media_kind,
                taste,
                watched,
                candidates,
                payload.idea,
                payload.guidance,
                previous_items,
                temporary,
            )
        )
        draft = ai_list_from_payload(ai_payload, candidates, media_kind, payload.idea, temporary)
    except Exception as exc:  # noqa: BLE001
        ai_error = str(exc)
        source = "local_fallback"
        draft = local_ai_list_payload(candidates, media_kind, payload.idea, temporary)
    items = media_rows_by_ids(conn, user_id, media_kind, draft["media_ids"])
    media_ids = [int(item["id"]) for item in items if item.get("id")]
    if not media_ids:
        raise HTTPException(status_code=404, detail=f"No eligible {ai_list_item_target(media_kind)} found in the library")
    return {
        "name": draft["name"],
        "description": draft["description"],
        "media_kind": media_kind,
        "temporary": temporary,
        "media_ids": media_ids,
        "items": items,
        "source": source,
        "ai_error": ai_error,
    }


def commit_ai_list(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    payload: AiListCommitRequest,
) -> dict[str, Any]:
    media_kind = normalize_ai_media_kind(payload.media_kind)
    temporary = bool(payload.temporary and media_kind == "music")
    if payload.temporary and media_kind != "music":
        raise HTTPException(status_code=400, detail="Temporary playlists are only supported for music")
    user_id = int(user["id"])
    ensure_default_user_lists(conn, user_id)
    items = media_rows_by_ids(conn, user_id, media_kind, payload.media_ids)
    if not items:
        raise HTTPException(status_code=400, detail="No eligible library items were selected")
    kind = ai_list_kind_for_media_kind(media_kind)
    name = "Temporary AI playlist" if temporary else unique_user_list_name(conn, user_id, payload.name)
    now = utcnow()
    if temporary:
        conn.execute(
            "DELETE FROM user_lists WHERE user_id = ? AND kind = 'listening' AND is_temporary = 1",
            (user_id,),
        )
    try:
        cur = conn.execute(
            """
            INSERT INTO user_lists (user_id, name, kind, is_temporary, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, name, kind, 1 if temporary else 0, now, now),
        )
    except sqlite3.IntegrityError:
        if temporary:
            cur = conn.execute(
                """
                INSERT INTO user_lists (user_id, name, kind, is_temporary, created_at, updated_at)
                VALUES (?, ?, ?, 1, ?, ?)
                """,
                (user_id, unique_user_list_name(conn, user_id, name), kind, now, now),
            )
        else:
            raise HTTPException(status_code=409, detail="List already exists") from None
    list_id = int(cur.lastrowid)
    base_time = datetime.now(timezone.utc)
    ordered_ids = [int(item["id"]) for item in items if item.get("id")]
    for index, media_id in enumerate(ordered_ids):
        created_at = (base_time + timedelta(microseconds=len(ordered_ids) - index)).isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO user_list_items (list_id, item_type, media_id, created_at)
            VALUES (?, 'media', ?, ?)
            """,
            (list_id, media_id, created_at),
        )
    conn.execute("UPDATE user_lists SET updated_at = ? WHERE id = ?", (utcnow(), list_id))
    create_notification(
        conn,
        user_id,
        "list_created",
        f"Created {name}",
        f"{pluralize_for_notification(len(ordered_ids), ai_list_item_singular(media_kind))} from AI",
        {"list_id": list_id, "list_kind": kind, "temporary": temporary},
    )
    conn.commit()
    row = get_user_list(conn, user_id, list_id)
    return serialize_user_list(conn, row, preview_limit=50)


def pluralize_for_notification(count: int, word: str) -> str:
    if word == "series":
        return f"{count} series"
    return f"{count} {word if count == 1 else word + 's'}"


def ai_label_candidates(conn: sqlite3.Connection, force_all: bool = False) -> list[dict[str, Any]]:
    dirty_filter = "" if force_all else "AND COALESCE(label_dirty, 1) != 0"
    rows = conn.execute(
        f"""
        SELECT *
          FROM media
         WHERE kind IN ('movie', 'video', 'tv', 'music')
           {dirty_filter}
         ORDER BY kind, id
        """
    ).fetchall()
    return media_rows_to_dicts(rows)


def ai_label_input(item: dict[str, Any]) -> dict[str, Any]:
    path = Path(str(item.get("path") or ""))
    parent_parts = list(path.parts[-5:-1]) if path.parts else []
    return {
        "id": item.get("id"),
        "kind": item.get("kind"),
        "path": item.get("path"),
        "path_tail": "/".join(parent_parts + [path.name]) if path.name else item.get("path"),
        "filename": path.name,
        "current": {
            "title": item.get("title"),
            "year": item.get("year"),
            "show_title": item.get("show_title"),
            "season_number": item.get("season_number"),
            "episode_number": item.get("episode_number"),
            "episode_title": item.get("episode_title"),
            "artist": item.get("artist"),
            "album": item.get("album"),
            "track": item.get("track"),
            "parent_title": item.get("parent_title"),
            "grandparent_title": item.get("grandparent_title"),
        },
    }


def build_ai_label_prompt(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                "Infer canonical Home TV display metadata from the full file path, filename, folder names, and current metadata. "
                "Return only compact JSON with key items. items must be an array with one object per input id. "
                "This is identity inference, not string trimming: return canonical public titles when the identity is clear. "
                "Never echo release filenames, release group names, uploader initials, catalog numbers, codec/format tags, "
                "source tags, edition packaging notes, bitrate/sample-rate notes, or bracket/brace release metadata. "
                "Return status='clean' and confidence from 0 to 1 when you are confident enough to update labels. "
                "Return status='uncertain' with confidence below 0.7 when the title, show, album, artist, or episode "
                "cannot be inferred from the available evidence; use null for uncertain fields. "
                "Years belong only in the year field unless they are truly part of the official title. "
                "Parentheses belong in a title only when they are part of the official title. "
                "For music, infer the canonical album/work title only; do not include disc counts, catalog numbers, "
                "label codes, format notes, packaging notes, country/version notes, remaster/limited-edition notes, "
                "release group tags, or brace/bracket metadata. "
                "For movies/videos return id, status, confidence, title, year. "
                "For TV return id, status, confidence, show_title, season_number, episode_number, episode_title, year. "
                "For music return id, status, confidence, artist, album, title, track, year."
            ),
        },
        {
            "role": "user",
            "content": json.dumps({"items": [ai_label_input(item) for item in items]}, ensure_ascii=False),
        },
    ]


def request_ai_label_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
    async def request() -> dict[str, Any]:
        return await request_ai_recommendation(build_ai_label_prompt(items))

    return asyncio.run(request())


def clean_ai_label_text(value: Any, max_length: int = 240) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).strip().split())
    if not text:
        return None
    text = AI_LABEL_MEDIA_EXT_RE.sub("", text)
    return text[:max_length] or None


def clean_ai_float(value: Any, minimum: float | None = None, maximum: float | None = None) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if minimum is not None and number < minimum:
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def clean_ai_int(value: Any, minimum: int | None = None, maximum: int | None = None) -> int | None:
    if value is None or value == "":
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if minimum is not None and number < minimum:
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def ai_label_items_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    items = payload.get("items")
    if not isinstance(items, list):
        raise ValueError("AI label response did not include an items array")
    return [item for item in items if isinstance(item, dict)]


def ai_label_update_is_confident(update: dict[str, Any]) -> bool:
    status = str(update.get("status") or "clean").strip().lower()
    if status in {"uncertain", "unknown", "skip", "ambiguous"}:
        return False
    confidence = clean_ai_float(update.get("confidence"), 0, 1)
    return confidence is None or confidence >= 0.7


def ai_label_text_has_release_noise(value: Any) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    if AI_LABEL_MEDIA_EXT_RE.search(text) or AI_LABEL_NOISE_RE.search(text):
        return True
    if "{" in text or "}" in text:
        return True
    if re.search(r"\b((?:19|20)\d{2})\b.*\b\1\b", text):
        return True
    if re.search(r"[★☆⭐]", text):
        return True
    if " " not in text and text.count(".") >= 2:
        return True
    for bracketed in re.findall(r"[\[(]([^\])]+)[\])]", text):
        content = bracketed.strip()
        if re.fullmatch(r"(?:19|20)\d{2}", content) or AI_LABEL_NOISE_RE.search(content) or AI_LABEL_BRACKET_NOISE_RE.search(content):
            return True
    return False


def ai_label_item_has_release_noise(item: dict[str, Any]) -> bool:
    kind = str(item.get("kind") or "")
    if kind == "music":
        fields = ["artist", "album", "title"]
    elif kind == "tv":
        fields = ["show_title", "episode_title", "title"]
    else:
        fields = ["title"]
    return any(ai_label_text_has_release_noise(item.get(field)) for field in fields)


def mark_noisy_clean_labels_dirty(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        """
        SELECT *
          FROM media
         WHERE kind IN ('movie', 'video', 'tv', 'music')
           AND COALESCE(label_dirty, 1) = 0
        """
    ).fetchall()
    now = utcnow()
    dirty_ids = [
        int(row["id"])
        for row in rows
        if ai_label_item_has_release_noise(media_item_to_dict(row) or {})
    ]
    for media_id in dirty_ids:
        conn.execute(
            "UPDATE media SET label_dirty = 1, updated_at = ? WHERE id = ?",
            (now, media_id),
        )
    return len(dirty_ids)


def image_extension_from_response(content_type: str | None, body: bytes) -> str | None:
    normalized = (content_type or "").split(";")[0].strip().lower()
    if normalized in {"image/jpeg", "image/jpg"} or body.startswith(b"\xff\xd8"):
        return ".jpg"
    if normalized == "image/png" or body.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if normalized == "image/webp" or (body.startswith(b"RIFF") and body[8:12] == b"WEBP"):
        return ".webp"
    return None


def tmdb_headers() -> dict[str, str]:
    if settings.tmdb_read_access_token.strip():
        return {"Authorization": f"Bearer {settings.tmdb_read_access_token.strip()}"}
    return {}


def tmdb_params(base: dict[str, Any]) -> dict[str, Any]:
    params = dict(base)
    if settings.tmdb_api_key.strip() and not settings.tmdb_read_access_token.strip():
        params["api_key"] = settings.tmdb_api_key.strip()
    return params


def clean_remote_metadata_text(value: Any, max_length: int = 5000) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).strip().split())
    return text[:max_length] or None


def media_art_is_generated(item: dict[str, Any]) -> bool:
    source = str(item.get("art_source") or "").strip().lower()
    if source == GENERATED_ART_SOURCE:
        return True
    if source:
        return False
    art_path = str(item.get("art_path") or "").strip()
    return bool(art_path and re.search(r"-thumb\.(?:jpe?g|png|webp)$", Path(art_path).name, flags=re.I))


def media_has_existing_art(item: dict[str, Any]) -> bool:
    existing = item.get("art_path")
    return bool(existing and Path(str(existing)).exists() and not media_art_is_generated(item))


def tmdb_image_url(path: Any) -> str | None:
    image_path = str(path or "").strip()
    if not image_path:
        return None
    return f"{settings.tmdb_image_base_url.rstrip('/')}{image_path}"


def tmdb_search_result_rank(result: dict[str, Any], query: str, year: int | None, kind: str) -> tuple[int, int, float]:
    title = str(result.get("name") if kind == "tv" else result.get("title") or result.get("name") or "").strip()
    normalized_title = normalize_sort_title(title)
    normalized_query = normalize_sort_title(query)
    if normalized_title == normalized_query:
        title_rank = 0
    elif normalized_title.startswith(normalized_query) or normalized_query.startswith(normalized_title):
        title_rank = 1
    elif normalized_query and (normalized_query in normalized_title or normalized_title in normalized_query):
        title_rank = 2
    else:
        title_rank = 3
    date = str(result.get("first_air_date") if kind == "tv" else result.get("release_date") or "")
    result_year = clean_ai_int(date[:4], 1800, 2100)
    year_rank = 0 if year is None or result_year == year else 1
    popularity = result.get("popularity")
    popularity_value = float(popularity) if isinstance(popularity, int | float) else 0.0
    return (year_rank, title_rank, -popularity_value)


def fetch_tmdb_clean_metadata(item: dict[str, Any]) -> dict[str, Any]:
    if not (settings.tmdb_api_key.strip() or settings.tmdb_read_access_token.strip()):
        return {}
    kind = str(item.get("kind") or "")
    if kind not in {"movie", "video", "tv"}:
        return {}
    title = str((item.get("show_title") if kind == "tv" else item.get("title")) or "").strip()
    if not title:
        return {}
    endpoint = "search/tv" if kind == "tv" else "search/movie"
    params: dict[str, Any] = {"query": title, "include_adult": "false", "language": "en-US"}
    year = clean_ai_int(item.get("year"), 1800, 2100)
    if year:
        params["first_air_date_year" if kind == "tv" else "year"] = year
    url = f"{settings.tmdb_base_url.rstrip('/')}/{endpoint}"
    try:
        with httpx.Client(timeout=8, follow_redirects=True) as client:
            response = client.get(url, params=tmdb_params(params), headers=tmdb_headers())
            response.raise_for_status()
            payload = response.json()
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, list):
                return {}
            candidates = [result for result in results if isinstance(result, dict)]
            if not candidates:
                return {}
            result = sorted(candidates, key=lambda candidate: tmdb_search_result_rank(candidate, title, year, kind))[0]
            summary = clean_remote_metadata_text(result.get("overview"))
            if kind == "tv":
                tmdb_id = clean_ai_int(result.get("id"), 1)
                season = clean_ai_int(item.get("season_number"), 0, 999)
                episode = clean_ai_int(item.get("episode_number"), 0, 9999)
                if tmdb_id is not None and season is not None and episode is not None:
                    episode_url = f"{settings.tmdb_base_url.rstrip('/')}/tv/{tmdb_id}/season/{season}/episode/{episode}"
                    try:
                        episode_response = client.get(
                            episode_url,
                            params=tmdb_params({"language": "en-US"}),
                            headers=tmdb_headers(),
                        )
                        episode_response.raise_for_status()
                        episode_payload = episode_response.json()
                        episode_summary = clean_remote_metadata_text(
                            episode_payload.get("overview") if isinstance(episode_payload, dict) else None
                        )
                        if episode_summary:
                            summary = episode_summary
                    except Exception:  # noqa: BLE001
                        pass
    except Exception:  # noqa: BLE001
        return {}
    metadata: dict[str, Any] = {}
    poster_url = tmdb_image_url(result.get("poster_path"))
    if poster_url:
        metadata["poster_url"] = poster_url
    if summary:
        metadata["summary"] = summary
    return metadata


def fetch_tmdb_poster_url(item: dict[str, Any]) -> str | None:
    metadata = fetch_tmdb_clean_metadata(item)
    poster_url = metadata.get("poster_url")
    return str(poster_url) if poster_url else None


def fetch_itunes_music_art_url(item: dict[str, Any]) -> str | None:
    kind = str(item.get("kind") or "")
    if kind != "music":
        return None
    album = str(item.get("album") or "").strip()
    artist = str(item.get("artist") or item.get("grandparent_title") or "").strip()
    title = str(item.get("title") or "").strip()
    query = " ".join(part for part in [artist, album or title] if part).strip()
    if not query:
        return None
    target_album = normalize_sort_title(album)
    target_artist = normalize_sort_title(artist)
    target_year = clean_ai_int(item.get("year"), 1800, 2100)

    def result_rank(result: dict[str, Any]) -> tuple[int, int, int]:
        result_album = normalize_sort_title(str(result.get("collectionName") or ""))
        result_artist = normalize_sort_title(str(result.get("artistName") or ""))
        album_rank = 0 if target_album and result_album == target_album else 1
        if album_rank and target_album and result_album and (target_album in result_album or result_album in target_album):
            album_rank = 1
        elif album_rank:
            album_rank = 2
        artist_rank = 0 if target_artist and result_artist == target_artist else 1
        release_year = clean_ai_int(str(result.get("releaseDate") or "")[:4], 1800, 2100)
        year_rank = 0 if target_year is None or release_year == target_year else 1
        return (album_rank, artist_rank, year_rank)

    try:
        with httpx.Client(timeout=8, follow_redirects=True) as client:
            response = client.get(
                ITUNES_SEARCH_URL,
                params={"term": query, "media": "music", "entity": "album", "limit": 8},
            )
            response.raise_for_status()
            payload = response.json()
    except Exception:  # noqa: BLE001
        return None
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        return None
    candidates = [result for result in results if isinstance(result, dict)]
    for result in sorted(candidates, key=result_rank):
        artwork = str(result.get("artworkUrl100") or "").strip()
        if artwork:
            return re.sub(r"\d+x\d+bb", "600x600bb", artwork)
    return None


def download_remote_art(conn: sqlite3.Connection, media_id: int, image_url: str) -> bool:
    try:
        with httpx.Client(timeout=12, follow_redirects=True) as client:
            response = client.get(image_url)
            response.raise_for_status()
            body = response.content
            content_type = response.headers.get("content-type")
    except Exception:  # noqa: BLE001
        return False
    suffix = image_extension_from_response(content_type, body)
    if not suffix:
        return False
    destination = settings.art_dir / f"{media_id}{suffix}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    for stale in settings.art_dir.glob(f"{media_id}.*"):
        if stale != destination:
            stale.unlink(missing_ok=True)
    for stale in settings.art_dir.glob(f"{media_id}-thumb.*"):
        stale.unlink(missing_ok=True)
    destination.write_bytes(body)
    conn.execute(
        "UPDATE media SET art_path = ?, art_source = ?, updated_at = ? WHERE id = ?",
        (str(destination), "remote", utcnow(), media_id),
    )
    return True


def attach_existing_album_art(conn: sqlite3.Connection, item: dict[str, Any], media_id: int) -> bool:
    album_id = clean_ai_int(item.get("album_id"), 1)
    if album_id is None:
        return False
    rows = conn.execute(
        """
        SELECT id, art_path, art_source
          FROM media
         WHERE kind = 'music'
           AND album_id = ?
           AND art_path IS NOT NULL
           AND art_path != ''
         ORDER BY CASE WHEN id = (SELECT art_media_id FROM albums WHERE id = ?) THEN 0 ELSE 1 END,
                  id
         LIMIT 8
        """,
        (album_id, album_id),
    ).fetchall()
    for row in rows:
        art_path = str(row["art_path"] or "")
        if not art_path or not Path(art_path).exists():
            continue
        now = utcnow()
        art_source = str(row["art_source"] or "").strip() or "propagated"
        conn.execute(
            "UPDATE media SET art_path = ?, art_source = ?, updated_at = ? WHERE id = ?",
            (art_path, art_source, now, media_id),
        )
        conn.execute(
            "UPDATE albums SET art_media_id = COALESCE(art_media_id, ?), updated_at = ? WHERE id = ?",
            (media_id, now, album_id),
        )
        return True
    return False


def update_album_art_media_id(conn: sqlite3.Connection, item: dict[str, Any], media_id: int) -> None:
    album_id = clean_ai_int(item.get("album_id"), 1)
    if album_id is None:
        return
    conn.execute(
        "UPDATE albums SET art_media_id = ?, updated_at = ? WHERE id = ?",
        (media_id, utcnow(), album_id),
    )


def fetch_remote_metadata_for_clean_item(conn: sqlite3.Connection, item: dict[str, Any]) -> bool:
    kind = str(item.get("kind") or "")
    if kind not in {"movie", "video", "tv"}:
        return False
    media_id = clean_ai_int(item.get("id"), 1)
    if media_id is None:
        return False
    if clean_remote_metadata_text(item.get("summary")):
        return False
    metadata = item.get("_remote_metadata")
    if not isinstance(metadata, dict):
        metadata = fetch_tmdb_clean_metadata(item)
        item["_remote_metadata"] = metadata
    summary = clean_remote_metadata_text(metadata.get("summary"))
    if not summary:
        return False
    conn.execute(
        """
        UPDATE media
           SET summary = ?,
               metadata_source = COALESCE(NULLIF(metadata_source, ''), ?),
               updated_at = ?
         WHERE id = ?
        """,
        (summary, "tmdb", utcnow(), media_id),
    )
    item["summary"] = summary
    if not item.get("metadata_source"):
        item["metadata_source"] = "tmdb"
    return True


def fetch_remote_art_for_clean_item(conn: sqlite3.Connection, item: dict[str, Any]) -> bool:
    kind = str(item.get("kind") or "")
    if kind not in {"movie", "video", "tv", "music"}:
        return False
    media_id = clean_ai_int(item.get("id"), 1)
    if media_id is None:
        return False
    if media_has_existing_art(item):
        return False
    if kind == "music":
        if attach_existing_album_art(conn, item, media_id):
            return True
        image_url = fetch_itunes_music_art_url(item)
    else:
        metadata = item.get("_remote_metadata")
        if not isinstance(metadata, dict):
            metadata = fetch_tmdb_clean_metadata(item)
            item["_remote_metadata"] = metadata
        image_url = str(metadata.get("poster_url") or "").strip()
    if not image_url:
        return False
    if not download_remote_art(conn, media_id, image_url):
        return False
    if kind == "music":
        update_album_art_media_id(conn, item, media_id)
    return True


def enrich_clean_media_item(conn: sqlite3.Connection, item: dict[str, Any]) -> dict[str, int]:
    result = {"metadata": 0, "artwork": 0}
    if fetch_remote_metadata_for_clean_item(conn, item):
        result["metadata"] += 1
    if fetch_remote_art_for_clean_item(conn, item):
        result["artwork"] += 1
    return result


def repair_music_album_index(conn: sqlite3.Connection) -> int:
    return backfill_media_album_ids(conn) + reconcile_music_albums(conn)


def music_album_id_for_item(
    conn: sqlite3.Connection,
    item: dict[str, Any],
    now: str,
) -> int | None:
    if item.get("kind") != "music":
        return None
    album_id = clean_ai_int(item.get("album_id"), 1)
    if album_id is not None:
        row = conn.execute("SELECT id FROM albums WHERE id = ?", (album_id,)).fetchone()
        if row:
            return album_id
    album_id = ensure_album_for_media(conn, item, now)
    media_id = clean_ai_int(item.get("id"), 1)
    if album_id is not None and media_id is not None:
        conn.execute("UPDATE media SET album_id = ?, updated_at = ? WHERE id = ?", (album_id, now, media_id))
        item["album_id"] = album_id
    return album_id


def update_music_album_entity(
    conn: sqlite3.Connection,
    current: dict[str, Any],
    changes: dict[str, Any],
    now: str,
) -> int:
    if current.get("kind") != "music":
        return 0
    album_changes = {
        field: changes[field]
        for field in ["artist", "album", "year"]
        if field in changes
    }
    if not album_changes:
        return 0
    album_id = music_album_id_for_item(conn, current, now)
    if album_id is None:
        return 0

    assignments: list[str] = []
    values: list[Any] = []
    if "artist" in album_changes:
        assignments.append("artist = ?")
        values.append(album_changes["artist"])
    if "album" in album_changes:
        artist_for_sort = album_changes.get("artist") or current.get("artist")
        assignments.extend(["title = ?", "sort_title = ?"])
        values.extend([album_changes["album"], album_sort_title(str(album_changes["album"]), artist_for_sort)])
    elif "artist" in album_changes:
        assignments.append("sort_title = ?")
        values.append(album_sort_title(str(current.get("album") or ""), album_changes["artist"]))
    if "year" in album_changes:
        assignments.append("year = ?")
        values.append(album_changes["year"])
    if assignments:
        assignments.append("updated_at = ?")
        values.extend([now, album_id])
        conn.execute(f"UPDATE albums SET {', '.join(assignments)} WHERE id = ?", values)

    rows = conn.execute(
        """
        SELECT *
          FROM media
         WHERE kind = 'music'
           AND album_id = ?
        """,
        (album_id,),
    ).fetchall()
    updated = 0
    for row in rows:
        sibling = media_item_to_dict(row) or {}
        sibling_changes = {
            field: value
            for field, value in album_changes.items()
            if sibling.get(field) != value
        }
        if not sibling_changes:
            continue
        next_sibling = {**sibling, **sibling_changes}
        sibling_changes["sort_title"] = music_sort_title(next_sibling)
        assignments = [f"{column} = ?" for column in sibling_changes]
        values = [sibling_changes[column] for column in sibling_changes]
        assignments.append("updated_at = ?")
        values.extend([now, sibling["id"]])
        conn.execute(f"UPDATE media SET {', '.join(assignments)} WHERE id = ?", values)
        updated += 1
    return updated


def apply_ai_label_update(conn: sqlite3.Connection, current: dict[str, Any], update: dict[str, Any]) -> bool:
    media_id = current.get("id")
    try:
        media_id = int(media_id)
    except (TypeError, ValueError):
        return False
    if not ai_label_update_is_confident(update):
        conn.execute(
            "UPDATE media SET label_dirty = 1, updated_at = ? WHERE id = ?",
            (utcnow(), media_id),
        )
        return False
    kind = str(current.get("kind") or "")
    changes: dict[str, Any] = {}

    if kind == "music":
        for field in ["title", "artist", "album"]:
            text = clean_ai_label_text(update.get(field))
            if text and text != current.get(field):
                changes[field] = text
        track = clean_ai_int(update.get("track"), 1, 999)
        if track is not None and track != current.get("track"):
            changes["track"] = track
        year = clean_ai_int(update.get("year"), 1800, 2100)
        if year is not None and year != current.get("year"):
            changes["year"] = year
        album_for_hint = changes.get("album") or current.get("album")
        if album_for_hint and current.get("parent_title"):
            parent_key = re.sub(r"[^a-z0-9]+", " ", str(current.get("parent_title") or "").lower()).strip()
            album_key = re.sub(r"[^a-z0-9]+", " ", str(album_for_hint).lower()).strip()
            if album_key and (album_key in parent_key or parent_key in album_key):
                changes["parent_title"] = None
        next_item = {**current, **changes}
        if changes:
            changes["sort_title"] = music_sort_title(next_item)
    elif kind == "tv":
        for field in ["show_title", "episode_title"]:
            text = clean_ai_label_text(update.get(field))
            if text and text != current.get(field):
                changes[field] = text
        season = clean_ai_int(update.get("season_number"), 0, 999)
        episode = clean_ai_int(update.get("episode_number"), 0, 9999)
        year = clean_ai_int(update.get("year"), 1800, 2100)
        if season is not None and season != current.get("season_number"):
            changes["season_number"] = season
        if episode is not None and episode != current.get("episode_number"):
            changes["episode_number"] = episode
        if year is not None and year != current.get("year"):
            changes["year"] = year
        if "episode_title" in changes and changes["episode_title"] != current.get("title"):
            changes["title"] = changes["episode_title"]
        next_item = {**current, **changes}
        if changes:
            title = next_item.get("episode_title") or next_item.get("title") or ""
            show = next_item.get("show_title") or ""
            season_number = clean_ai_int(next_item.get("season_number"), 0, 999) or 0
            episode_number = clean_ai_int(next_item.get("episode_number"), 0, 9999) or 0
            changes["sort_title"] = normalize_sort_title(f"{show} {season_number:02d} {episode_number:03d} {title}")
    else:
        title = clean_ai_label_text(update.get("title"))
        if title and title != current.get("title"):
            changes["title"] = title
        year = clean_ai_int(update.get("year"), 1800, 2100)
        if year is not None and year != current.get("year"):
            changes["year"] = year
        if "title" in changes:
            changes["sort_title"] = normalize_sort_title(changes["title"])

    next_item = {**current, **changes}
    clean = not ai_label_item_has_release_noise(next_item)
    now = utcnow()
    changes["label_dirty"] = 0 if clean else 1
    # A confident cleanup is an accepted metadata revision even when a
    # conservative noise check asks for a follow-up pass. Keep that revision
    # durable across scans instead of falling back to the source filename.
    changes["label_cleaned_at"] = now
    assignments = [f"{column} = ?" for column in changes]
    values = [changes[column] for column in changes]
    assignments.append("updated_at = ?")
    values.extend([now, media_id])
    conn.execute(f"UPDATE media SET {', '.join(assignments)} WHERE id = ?", values)
    if kind == "music":
        update_music_album_entity(conn, current, changes, now)
    return clean


def ai_label_snapshot(item: dict[str, Any] | None) -> dict[str, Any]:
    if not item:
        return {}
    fields = [
        "title",
        "year",
        "show_title",
        "season_number",
        "episode_number",
        "episode_title",
        "artist",
        "album",
        "track",
        "parent_title",
        "grandparent_title",
    ]
    return {field: item.get(field) for field in fields if item.get(field) not in {None, ""}}


def ai_label_path_tail(item: dict[str, Any]) -> str:
    path = Path(str(item.get("path") or ""))
    if not path.parts:
        return str(item.get("path") or "")
    return "/".join(path.parts[-4:])


def ai_label_log_entry(
    before_item: dict[str, Any],
    after_item: dict[str, Any] | None,
    update: dict[str, Any],
    clean: bool,
    confident: bool,
) -> dict[str, Any]:
    before = ai_label_snapshot(before_item)
    after = ai_label_snapshot(after_item)
    changed_fields = sorted(
        field
        for field in set(before) | set(after)
        if before.get(field) != after.get(field)
    )
    if clean:
        status = "updated" if changed_fields else "unchanged"
    elif not confident:
        status = "uncertain"
    else:
        status = "rejected"
    return {
        "id": before_item.get("id"),
        "kind": before_item.get("kind"),
        "path": before_item.get("path"),
        "path_tail": ai_label_path_tail(before_item),
        "status": status,
        "confidence": clean_ai_float(update.get("confidence"), 0, 1),
        "changed_fields": changed_fields,
        "before": before,
        "after": after,
    }


def exception_chain_messages(exc: BaseException) -> list[str]:
    messages: list[str] = []
    current: BaseException | None = exc
    while current:
        text = str(current).strip() or current.__class__.__name__
        label = current.__class__.__name__
        message = text if text.startswith(label) else f"{label}: {text}"
        if message not in messages:
            messages.append(message)
        current = current.__cause__ or current.__context__
    return messages


def ai_label_batch_sample(item: dict[str, Any]) -> dict[str, Any]:
    current = ai_label_input(item).get("current") or {}
    return {
        "id": item.get("id"),
        "kind": item.get("kind"),
        "path_tail": ai_label_path_tail(item),
        "title": current.get("title"),
        "artist": current.get("artist"),
        "album": current.get("album"),
        "show_title": current.get("show_title"),
    }


def ai_label_error_log_entry(batch_index: int, batch: list[dict[str, Any]], exc: BaseException) -> dict[str, Any]:
    messages = exception_chain_messages(exc)
    return {
        "status": "error",
        "batch": batch_index,
        "message": messages[0] if messages else "Cleanup batch failed",
        "details": messages,
        "error_type": exc.__class__.__name__,
        "item_count": len(batch),
        "ids": [item.get("id") for item in batch],
        "samples": [ai_label_batch_sample(item) for item in batch[:8]],
    }


def ai_label_error_response_fields(error_entry: dict[str, Any]) -> dict[str, Any]:
    error_code = str(error_entry.get("error_type") or "CleanupBatchError")
    message = str(error_entry.get("message") or "Cleanup batch failed")
    return {
        "error_code": error_code,
        "error_message": message,
    }


def normalized_media_ids(media_ids: list[int]) -> list[int]:
    normalized: list[int] = []
    seen: set[int] = set()
    for value in media_ids:
        media_id = clean_ai_int(value, 1)
        if media_id is None or media_id in seen:
            continue
        normalized.append(media_id)
        seen.add(media_id)
    return normalized


def media_items_by_ids(conn: sqlite3.Connection, media_ids: list[int]) -> tuple[list[dict[str, Any]], list[int]]:
    ids = normalized_media_ids(media_ids)
    if not ids:
        return [], []
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(f"SELECT * FROM media WHERE id IN ({placeholders})", ids).fetchall()
    items_by_id = {
        int(item["id"]): item
        for item in media_rows_to_dicts(rows)
        if item.get("id") is not None
    }
    return [items_by_id[media_id] for media_id in ids if media_id in items_by_id], ids


def ai_label_suggestion_snapshot(update: dict[str, Any]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for field in ["title", "show_title", "episode_title", "artist", "album", "parent_title", "grandparent_title"]:
        text = clean_ai_label_text(update.get(field))
        if text:
            snapshot[field] = text
    for field, maximum in [
        ("year", 2100),
        ("season_number", 999),
        ("episode_number", 9999),
        ("track", 999),
    ]:
        value = clean_ai_int(update.get(field), 0 if field != "year" else 1800, maximum)
        if value is not None:
            snapshot[field] = value
    return snapshot


def ai_label_preview_log_entry(before_item: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    confident = ai_label_update_is_confident(update)
    return {
        "id": before_item.get("id"),
        "kind": before_item.get("kind"),
        "path": before_item.get("path"),
        "path_tail": ai_label_path_tail(before_item),
        "status": "suggested" if confident else "uncertain",
        "confidence": clean_ai_float(update.get("confidence"), 0, 1),
        "changed_fields": [],
        "before": ai_label_snapshot(before_item),
        "suggested": ai_label_suggestion_snapshot(update),
    }


def run_ai_label_cleanup_batch(
    conn: sqlite3.Connection,
    candidates: list[dict[str, Any]],
    requested_ids: list[int],
    apply_updates: bool = False,
    commit: bool = True,
) -> dict[str, Any]:
    found_ids = [int(item["id"]) for item in candidates if item.get("id") is not None]
    found_id_set = set(found_ids)
    missing_ids = [media_id for media_id in requested_ids if media_id not in found_id_set]
    if not settings.ai_enabled:
        raise HTTPException(status_code=503, detail="AI label cleanup is not configured")
    if not candidates:
        return {
            "status": "ok",
            "requested": len(requested_ids),
            "found": 0,
            "missing_ids": missing_ids,
            "apply": apply_updates,
            "elapsed_ms": 0,
            "summary": {
                "ai_labels": 0,
                "ai_label_suggestions": 0,
                "ai_label_batches": 0,
                "ai_label_errors": 0,
                "ai_label_artwork": 0,
                "ai_label_metadata": 0,
                "album_repairs": 0,
                "ai_label_changes": 0,
                "ai_label_uncertain": 0,
                "ai_label_total": 0,
            },
            "log": [],
            "items": [],
        }

    started = time.perf_counter()
    try:
        payload = request_ai_label_batch(candidates)
        label_items = ai_label_items_from_payload(payload)
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        error_entry = ai_label_error_log_entry(1, candidates, exc)
        return {
            "status": "error",
            **ai_label_error_response_fields(error_entry),
            "requested": len(requested_ids),
            "found": len(candidates),
            "missing_ids": missing_ids,
            "apply": apply_updates,
            "elapsed_ms": elapsed_ms,
            "summary": {
                "ai_labels": 0,
                "ai_label_suggestions": 0,
                "ai_label_batches": 1,
                "ai_label_errors": 1,
                "ai_label_artwork": 0,
                "ai_label_metadata": 0,
                "album_repairs": 0,
                "ai_label_changes": 0,
                "ai_label_uncertain": 0,
                "ai_label_total": len(candidates),
            },
            "log": [error_entry],
            "items": candidates,
        }

    updated = 0
    suggestions = 0
    changes = 0
    uncertain = 0
    artwork = 0
    metadata = 0
    album_repairs = 0
    cleanup_log: list[dict[str, Any]] = []
    by_id = {int(item["id"]): item for item in candidates if item.get("id") is not None}
    for label_item in label_items:
        media_id = clean_ai_int(label_item.get("id"), 1)
        if media_id is None or media_id not in by_id:
            continue
        before_item = by_id[media_id]
        confident = ai_label_update_is_confident(label_item)
        if apply_updates:
            clean = apply_ai_label_update(conn, before_item, label_item)
            row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
            after_item = media_item_to_dict(row) or {}
            entry = ai_label_log_entry(before_item, after_item, label_item, clean, confident)
            if entry["status"] == "updated":
                changes += 1
            elif entry["status"] == "uncertain":
                uncertain += 1
            if clean:
                updated += 1
                if row:
                    enrichment = enrich_clean_media_item(conn, after_item)
                    artwork += enrichment["artwork"]
                    metadata += enrichment["metadata"]
                    if entry and (enrichment["artwork"] or enrichment["metadata"]):
                        entry["enrichment"] = enrichment
        else:
            entry = ai_label_preview_log_entry(before_item, label_item)
            if confident:
                suggestions += 1
            else:
                uncertain += 1
        cleanup_log.append(entry)
    if apply_updates:
        album_repairs = repair_music_album_index(conn)
        mark_duplicate_media(conn)
        if commit:
            conn.commit()
    items, _ = media_items_by_ids(conn, found_ids)
    elapsed_ms = round((time.perf_counter() - started) * 1000)
    return {
        "status": "ok",
        "requested": len(requested_ids),
        "found": len(candidates),
        "missing_ids": missing_ids,
        "apply": apply_updates,
        "elapsed_ms": elapsed_ms,
        "summary": {
            "ai_labels": updated,
            "ai_label_suggestions": suggestions,
            "ai_label_batches": 1,
            "ai_label_errors": 0,
            "ai_label_artwork": artwork,
            "ai_label_metadata": metadata,
            "album_repairs": album_repairs,
            "ai_label_changes": changes,
            "ai_label_uncertain": uncertain,
            "ai_label_total": len(candidates),
        },
        "log": cleanup_log,
        "ai_payload": payload,
        "items": items,
    }


def run_ai_label_cleanup(
    conn: sqlite3.Connection,
    progress: Callable[[str, str | None, int | None, int | None], None] | None = None,
    commit: bool = True,
    force_all: bool = False,
    include_log: bool = False,
    log_callback: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    if not settings.ai_enabled:
        if progress:
            progress("ai_labels", "AI label cleanup skipped; AI is not configured", None, None)
        result = {"ai_labels": 0, "ai_label_batches": 0, "ai_label_errors": 0}
        result["ai_label_artwork"] = 0
        result["ai_label_metadata"] = 0
        result["album_repairs"] = 0
        if include_log:
            result["ai_label_log"] = []
        return result
    requeued = 0 if force_all else mark_noisy_clean_labels_dirty(conn)
    candidates = ai_label_candidates(conn, force_all=force_all)
    if not candidates:
        if progress:
            detail = "No catalog items found for AI cleanup" if force_all else "No noisy labels found for AI cleanup"
            progress("ai_labels", detail, 0, 0)
        result = {
            "ai_labels": 0,
            "ai_label_batches": 0,
            "ai_label_errors": 0,
            "ai_label_requeued": requeued,
            "ai_label_artwork": 0,
            "ai_label_metadata": 0,
            "album_repairs": 0,
            "ai_label_changes": 0,
            "ai_label_uncertain": 0,
        }
        if include_log:
            result["ai_label_log"] = []
        return result
    updated = 0
    changes = 0
    uncertain = 0
    artwork = 0
    metadata = 0
    album_repairs = 0
    errors = 0
    cleanup_log: list[dict[str, Any]] = []
    batches = [candidates[index : index + AI_LABEL_BATCH_SIZE] for index in range(0, len(candidates), AI_LABEL_BATCH_SIZE)]

    def summary() -> dict[str, Any]:
        return {
            "ai_labels": updated,
            "ai_label_batches": len(batches),
            "ai_label_errors": errors,
            "ai_label_requeued": requeued,
            "ai_label_artwork": artwork,
            "ai_label_metadata": metadata,
            "album_repairs": album_repairs,
            "ai_label_changes": changes,
            "ai_label_uncertain": uncertain,
            "ai_label_total": len(candidates),
        }

    def append_log_entry(entry: dict[str, Any]) -> None:
        if include_log:
            cleanup_log.append(entry)
        if log_callback:
            log_callback(entry, summary())

    for batch_index, batch in enumerate(batches, start=1):
        processed_before_batch = min((batch_index - 1) * AI_LABEL_BATCH_SIZE, len(candidates))
        if progress:
            progress(
                "ai_labels",
                f"Cleaning labels with AI batch {batch_index}/{len(batches)}",
                processed_before_batch,
                len(candidates),
            )
        by_id = {int(item["id"]): item for item in batch if item.get("id")}
        try:
            payload = request_ai_label_batch(batch)
            for label_item in ai_label_items_from_payload(payload):
                media_id = clean_ai_int(label_item.get("id"))
                if media_id is None or media_id not in by_id:
                    continue
                before_item = by_id[media_id]
                confident = ai_label_update_is_confident(label_item)
                clean = apply_ai_label_update(conn, before_item, label_item)
                row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
                after_item = media_item_to_dict(row) or {}
                entry: dict[str, Any] | None = None
                if include_log:
                    entry = ai_label_log_entry(before_item, after_item, label_item, clean, confident)
                    if entry["status"] == "updated":
                        changes += 1
                    elif entry["status"] == "uncertain":
                        uncertain += 1
                else:
                    before_snapshot = ai_label_snapshot(before_item)
                    after_snapshot = ai_label_snapshot(after_item)
                    if clean and before_snapshot != after_snapshot:
                        changes += 1
                    elif not confident:
                        uncertain += 1
                if clean:
                    updated += 1
                    if row:
                        enrichment = enrich_clean_media_item(conn, after_item)
                        artwork += enrichment["artwork"]
                        metadata += enrichment["metadata"]
                        if entry and (enrichment["artwork"] or enrichment["metadata"]):
                            entry["enrichment"] = enrichment
                if entry:
                    append_log_entry(entry)
        except Exception as exc:  # noqa: BLE001
            errors += 1
            append_log_entry(ai_label_error_log_entry(batch_index, batch, exc))
        album_repairs += repair_music_album_index(conn)
        if commit:
            conn.commit()
        if progress:
            progress(
                "ai_labels",
                f"Cleaning labels with AI batch {batch_index}/{len(batches)}",
                min(batch_index * AI_LABEL_BATCH_SIZE, len(candidates)),
                len(candidates),
            )
    mark_duplicate_media(conn)
    if commit:
        conn.commit()
    result = summary()
    if include_log:
        result["ai_label_log"] = cleanup_log
    return result


def backfill_existing_movie_tags(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        """
        SELECT id, genres, tags
          FROM media
         WHERE kind IN ('movie', 'video', 'tv')
           AND genres IS NOT NULL
           AND genres != ''
        """
    ).fetchall()
    updated = 0
    now = utcnow()
    for row in rows:
        item = media_item_to_dict(row) or {}
        genres = clean_label_list(item.get("genres") or [])
        tags = clean_label_list(item.get("tags") or [])
        merged = merge_labels(tags, genres)
        if not genres or merged == tags:
            continue
        conn.execute(
            "UPDATE media SET tags = ?, updated_at = ? WHERE id = ?",
            (encode_media_value("tags", merged), now, row["id"]),
        )
        updated += 1
    return updated


def serialize_recommendation(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    data["from_user"] = public_user(get_public_user(conn, int(row["from_user_id"])))
    data["to_user"] = public_user(get_public_user(conn, int(row["to_user_id"])))
    if row["item_type"] == "series":
        data["series"] = series_summary(conn, row["show_title"])
        data["media"] = None
    else:
        media_row = conn.execute("SELECT * FROM media WHERE id = ?", (row["media_id"],)).fetchone()
        data["media"] = media_item_to_dict(media_row)
        data["series"] = None
    return data


def recommendation_items(conn: sqlite3.Connection, user_id: int) -> dict[str, list[dict[str, Any]]]:
    incoming = conn.execute(
        """
        SELECT *
          FROM user_recommendations
         WHERE to_user_id = ?
         ORDER BY created_at DESC, id DESC
         LIMIT 60
        """,
        (user_id,),
    ).fetchall()
    outgoing = conn.execute(
        """
        SELECT *
          FROM user_recommendations
         WHERE from_user_id = ?
         ORDER BY created_at DESC, id DESC
         LIMIT 60
        """,
        (user_id,),
    ).fetchall()
    all_rows = list(incoming) + list(outgoing)
    if not all_rows:
        return {"incoming": [], "outgoing": []}
    user_ids = sorted({int(row["from_user_id"]) for row in all_rows} | {int(row["to_user_id"]) for row in all_rows})
    user_placeholders = ", ".join("?" for _ in user_ids)
    user_rows = conn.execute(
        f"""
        SELECT u.id, u.username, u.role, u.created_at, us.avatar_path, us.updated_at AS settings_updated_at
          FROM users u
          LEFT JOIN user_settings us ON us.user_id = u.id
         WHERE u.id IN ({user_placeholders})
        """,
        user_ids,
    ).fetchall()
    users_by_id = {int(row["id"]): public_user(row) for row in user_rows}
    media_ids = sorted({int(row["media_id"]) for row in all_rows if row["item_type"] != "series" and row["media_id"]})
    media_by_id: dict[int, dict[str, Any]] = {}
    if media_ids:
        media_placeholders = ", ".join("?" for _ in media_ids)
        media_rows = conn.execute(
            f"SELECT {media_card_projection()} FROM media WHERE id IN ({media_placeholders})",
            media_ids,
        ).fetchall()
        for item in media_rows_to_dicts(media_rows):
            media_by_id[int(item["id"])] = item
    series_cache: dict[str, dict[str, Any] | None] = {}

    def serialize_batch_row(row: sqlite3.Row) -> dict[str, Any]:
        data = row_to_dict(row) or {}
        data["from_user"] = users_by_id.get(int(row["from_user_id"])) or public_user(get_public_user(conn, int(row["from_user_id"])))
        data["to_user"] = users_by_id.get(int(row["to_user_id"])) or public_user(get_public_user(conn, int(row["to_user_id"])))
        if row["item_type"] == "series":
            title = str(row["show_title"] or "")
            if title not in series_cache:
                series_cache[title] = series_summary(conn, title)
            data["series"] = series_cache[title]
            data["media"] = None
        else:
            mid = int(row["media_id"]) if row["media_id"] else 0
            data["media"] = media_by_id.get(mid)
            data["series"] = None
        return data

    return {
        "incoming": [serialize_batch_row(row) for row in incoming],
        "outgoing": [serialize_batch_row(row) for row in outgoing],
    }


def friend_activity_items(
    conn: sqlite3.Connection,
    viewer_id: int,
    friend_id: int | None = None,
    limit: int = 60,
) -> list[dict[str, Any]]:
    if friend_id is not None:
        require_friendship(conn, viewer_id, friend_id)
        friend_ids = [friend_id]
    else:
        friend_ids = accepted_friend_ids(conn, viewer_id)
    if not friend_ids:
        return []
    placeholders = ", ".join("?" for _ in friend_ids)
    rows = conn.execute(
        f"""
        SELECT u.id AS friend_id,
               u.username AS friend_username,
               u.role AS friend_role,
               u.created_at AS friend_created_at,
               us.avatar_path AS friend_avatar_path,
               us.updated_at AS friend_settings_updated_at,
               p.position_seconds AS progress_seconds,
               p.duration_seconds AS progress_duration_seconds,
               p.completed AS progress_completed,
               p.last_watched_at,
               p.play_count,
               m.*
          FROM user_media_progress p
          JOIN users u ON u.id = p.user_id
          LEFT JOIN user_settings us ON us.user_id = p.user_id
          JOIN media m ON m.id = p.media_id
         WHERE p.user_id IN ({placeholders})
           AND COALESCE(us.show_activity, 0) = 1
           AND m.kind IN ('movie', 'tv', 'video')
         ORDER BY p.last_watched_at DESC
         LIMIT ?
        """,
        (*friend_ids, limit),
    ).fetchall()
    items: list[dict[str, Any]] = []
    meta_fields = {
        "friend_id",
        "friend_username",
        "friend_role",
        "friend_created_at",
        "friend_avatar_path",
        "friend_settings_updated_at",
    }
    for row in rows:
        media_data = media_item_to_dict({key: row[key] for key in row.keys() if key not in meta_fields}) or {}
        items.append(
            {
                "friend": {
                    "id": row["friend_id"],
                    "username": row["friend_username"],
                    "role": row["friend_role"],
                    "created_at": row["friend_created_at"],
                    "avatar_url": avatar_url_for(row["friend_id"], row["friend_avatar_path"], row["friend_settings_updated_at"]),
                },
                "media": media_data,
                "last_watched_at": row["last_watched_at"],
                "completed": bool(row["progress_completed"]),
                "play_count": row["play_count"],
            }
        )
    return items


def user_activity_items(conn: sqlite3.Connection, user_id: int, limit: int = 12) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT m.*,
               p.position_seconds AS progress_seconds,
               p.duration_seconds AS progress_duration_seconds,
               p.completed AS progress_completed,
               p.last_watched_at,
               p.play_count
          FROM user_media_progress p
          JOIN media m ON m.id = p.media_id
         WHERE p.user_id = ?
           AND m.kind IN ('movie', 'tv', 'video', 'music')
           AND m.duplicate_of_id IS NULL
         ORDER BY p.last_watched_at DESC
         LIMIT ?
        """,
        (user_id, limit),
    ).fetchall()
    return media_with_progress_rows(rows)


def static_shell_version() -> str:
    digest = hashlib.sha256()
    for filename in STATIC_SHELL_FILES:
        digest.update(filename.encode("utf-8"))
        digest.update(b"\0")
        digest.update((STATIC_DIR / filename).read_bytes())
    return digest.hexdigest()[:16]


STATIC_ASSET_VERSION = static_shell_version()


COMPRESSIBLE_CONTENT_TYPES = (
    "application/json",
    "application/javascript",
    "text/javascript",
    "text/css",
    "text/html",
    "text/plain",
    "text/vtt",
    "image/svg+xml",
    "application/vnd.apple.mpegurl",
)


_GZIP_STATIC_CACHE: dict[tuple[str, str], bytes] = {}


@app.middleware("http")
async def cache_versioned_static_assets(request: Request, call_next: Callable[..., Any]) -> Response:
    response = await call_next(request)
    if (
        response.status_code == 200
        and request.url.path.startswith("/assets/")
        and request.query_params.get("v") == STATIC_ASSET_VERSION
    ):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    accept_encoding = request.headers.get("accept-encoding", "")
    if (
        request.method == "GET"
        and response.status_code == 200
        and "gzip" in accept_encoding.lower()
        and "range" not in request.headers
        and "content-encoding" not in response.headers
        and "content-range" not in response.headers
    ):
        content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if content_type in COMPRESSIBLE_CONTENT_TYPES:
            raw_len_hdr = response.headers.get("content-length")
            declared_len = int(raw_len_hdr) if raw_len_hdr and raw_len_hdr.isdigit() else None
            if declared_len is not None and (declared_len < 1024 or declared_len > 8 * 1024 * 1024):
                return response
            etag = response.headers.get("etag") or ""
            cache_key = (request.url.path, etag) if request.url.path.startswith("/assets/") and etag else None
            compressed = _GZIP_STATIC_CACHE.get(cache_key) if cache_key else None
            body_len: int | None = declared_len
            if compressed is None:
                body = getattr(response, "body", None)
                if not isinstance(body, (bytes, bytearray)):
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.body_iterator:
                        chunk_bytes = chunk if isinstance(chunk, (bytes, bytearray)) else bytes(chunk)
                        chunks.append(chunk_bytes)
                        total += len(chunk_bytes)
                    body = b"".join(chunks)
                body_len = len(body)
                if body_len < 1024 or body_len > 8 * 1024 * 1024:
                    return Response(
                        content=body,
                        status_code=response.status_code,
                        headers=dict(response.headers),
                        media_type=response.media_type,
                    )
                compressed = gzip.compress(body, compresslevel=5)
                if cache_key and len(compressed) < body_len:
                    if len(_GZIP_STATIC_CACHE) > 32:
                        _GZIP_STATIC_CACHE.clear()
                    _GZIP_STATIC_CACHE[cache_key] = compressed
            else:
                # Drain/close wrapped iterator cleanly if cache hit
                iterator = getattr(response, "body_iterator", None)
                aclose = getattr(iterator, "aclose", None)
                if callable(aclose):
                    await aclose()
            if body_len is None or len(compressed) < body_len:
                headers = {
                    k: v
                    for k, v in response.headers.items()
                    if k.lower() not in {"content-length", "accept-ranges"}
                }
                headers["content-encoding"] = "gzip"
                headers["content-length"] = str(len(compressed))
                vary = headers.get("vary") or headers.get("Vary") or ""
                if "accept-encoding" not in vary.lower():
                    headers["vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
                return Response(
                    content=compressed,
                    status_code=response.status_code,
                    headers=headers,
                    media_type=response.media_type,
                )
    return response


def rendered_index_html() -> str:
    global _RENDERED_INDEX_CACHE
    index_path = STATIC_DIR / "index.html"
    mtime = index_path.stat().st_mtime
    if _RENDERED_INDEX_CACHE and _RENDERED_INDEX_CACHE[0] == mtime:
        return _RENDERED_INDEX_CACHE[1]
    template = index_path.read_text(encoding="utf-8")
    rendered = template.replace("{{ASSET_VERSION}}", STATIC_ASSET_VERSION)
    _RENDERED_INDEX_CACHE = (mtime, rendered)
    return rendered


def set_session_cookie(response: Response, user_id: int, session_version: int = 0) -> None:
    token = sign_session({"uid": user_id, "sv": int(session_version)}, settings.secret_key)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=False,
        max_age=60 * 60 * 24 * 30,
    )


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(
        rendered_index_html(),
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/docs", include_in_schema=False)
def api_docs() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/api/auth/config")
def auth_config(conn: Db) -> dict[str, Any]:
    return {"invite_only": True, "setup_required": conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None}


@app.post("/api/auth/register")
def register(credentials: RegistrationRequest, response: Response, conn: Db) -> dict[str, Any]:
    username = credentials.username.strip()
    if len(username) < 2:
        raise HTTPException(status_code=400, detail="Username must be at least 2 characters")
    try:
        email = normalize_email(credentials.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    password_hash = hash_password(credentials.password)
    try:
        with conn:
            # Serialize first-account setup and invite redemption across requests.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            count = conn.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]
            invitation = None
            now = utcnow()
            if count > 0 or credentials.invitation_token:
                invitation = conn.execute(
                    """SELECT i.id FROM user_invitations i JOIN users u ON u.id = i.created_by_user_id
                       WHERE i.token_hash = ? AND i.used_at IS NULL AND i.revoked_at IS NULL
                         AND i.expires_at > ? AND u.role = 'admin'""",
                    (hashlib.sha256((credentials.invitation_token or "").encode()).hexdigest(), now),
                ).fetchone()
                if not invitation:
                    raise HTTPException(status_code=403, detail="A valid invitation is required to create an account")
            role = "admin" if count == 0 or is_configured_admin(username) else "user"
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, email, role, created_at) VALUES (?, ?, ?, ?, ?)",
                (username, password_hash, email, role, now),
            )
            user_id = int(cur.lastrowid)
            if invitation:
                conn.execute(
                    "UPDATE user_invitations SET used_at = ?, used_by_user_id = ? WHERE id = ?",
                    (now, user_id, invitation["id"]),
                )
            ensure_default_user_lists(conn, user_id, commit=False)
            ensure_user_settings(conn, user_id, commit=False)
            if email and settings.mail_enabled:
                token = issue_action_token(
                    conn, user_id=user_id, purpose="verify_email", email=email, ttl_minutes=24 * 60,
                )
                enqueue_verification_email(
                    conn, settings, user_id=user_id, username=username, email=email, token=token,
                )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Username or email already exists") from None
    set_session_cookie(response, user_id, 0)
    return {"id": user_id, "username": username, "role": role}


@app.post("/api/auth/login")
def login(credentials: Credentials, response: Response, conn: Db) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM users WHERE username = ?", (credentials.username.strip(),)).fetchone()
    if not row or not verify_password(credentials.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    ensure_default_user_lists(conn, int(row["id"]))
    ensure_user_settings(conn, int(row["id"]))
    set_session_cookie(response, int(row["id"]), int(row["session_version"] or 0))
    return {"id": row["id"], "username": row["username"], "role": row["role"]}


@app.post("/api/auth/logout")
def logout(response: Response) -> dict[str, str]:
    response.delete_cookie(SESSION_COOKIE)
    return {"status": "ok"}


@app.post("/api/auth/forgot-password", status_code=202)
def forgot_password(payload: ForgotPasswordRequest, request: Request, conn: Db) -> dict[str, str]:
    identifier = payload.identifier.strip()
    source = request.client.host if request.client else "unknown"
    allowed = record_and_check_rate_limit(
        conn,
        settings,
        request_type="password_reset",
        identifier=identifier,
        source=source,
    )
    if allowed and settings.mail_enabled:
        row = conn.execute(
            """
            SELECT id, username, email FROM users
             WHERE (lower(username) = lower(?) OR lower(email) = lower(?))
               AND email IS NOT NULL
               AND email_verified_at IS NOT NULL
             LIMIT 1
            """,
            (identifier, identifier),
        ).fetchone()
        if row:
            token = issue_action_token(
                conn,
                user_id=int(row["id"]),
                purpose="password_reset",
                email=str(row["email"]),
                ttl_minutes=45,
            )
            enqueue_password_reset_email(
                conn,
                settings,
                user_id=int(row["id"]),
                username=str(row["username"]),
                email=str(row["email"]),
                token=token,
            )
    conn.commit()
    wake_email_dispatcher()
    return {"status": "accepted"}


@app.post("/api/auth/reset-password")
def reset_password(payload: PasswordResetRequest, conn: Db) -> dict[str, str]:
    conn.execute("BEGIN IMMEDIATE")
    row = action_token_row(conn, payload.token, "password_reset")
    if not row:
        conn.rollback()
        raise HTTPException(status_code=400, detail="Reset link is invalid or expired")
    now = utcnow()
    user_id = int(row["user_id"])
    conn.execute(
        "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?",
        (hash_password(payload.password), user_id),
    )
    conn.execute(
        "UPDATE account_action_tokens SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
        (now, user_id),
    )
    conn.execute(
        "UPDATE user_api_tokens SET revoked_at = COALESCE(revoked_at, ?) WHERE user_id = ?",
        (now, user_id),
    )
    if row["email"]:
        enqueue_password_changed_email(
            conn,
            user_id=user_id,
            username=str(row["username"]),
            email=str(row["email"]),
        )
    conn.commit()
    wake_email_dispatcher()
    return {"status": "ok"}


@app.post("/api/auth/verify-email")
def verify_email(payload: ActionTokenRequest, conn: Db) -> dict[str, str]:
    conn.execute("BEGIN IMMEDIATE")
    row = action_token_row(conn, payload.token, "verify_email")
    if not row or not row["email"] or str(row["current_email"] or "").lower() != str(row["email"]).lower():
        conn.rollback()
        raise HTTPException(status_code=400, detail="Verification link is invalid or expired")
    now = utcnow()
    conn.execute("UPDATE users SET email_verified_at = ? WHERE id = ?", (now, int(row["user_id"])))
    conn.execute("UPDATE account_action_tokens SET used_at = ? WHERE id = ?", (now, int(row["id"])))
    conn.commit()
    return {"status": "verified"}


@app.get("/api/me")
def me(user: User) -> dict[str, Any]:
    return user


@app.get("/api/settings")
def get_settings(user: User, conn: Db) -> dict[str, Any]:
    return serialize_settings_for_user(conn, int(user["id"]))


@app.patch("/api/settings")
def update_settings(payload: UserSettingsRequest, user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    ensure_user_settings(conn, user_id)
    updates: list[str] = []
    values: list[Any] = []
    if payload.show_activity is not None:
        updates.append("show_activity = ?")
        values.append(int(payload.show_activity))
    if payload.show_taste is not None:
        updates.append("show_taste = ?")
        values.append(int(payload.show_taste))
    if payload.language is not None:
        language = payload.language.strip().lower()
        if language not in SUPPORTED_UI_LANGUAGES:
            raise HTTPException(status_code=400, detail="Unsupported language")
        updates.append("language = ?")
        values.append(language)
    if payload.movie_taste_description is not None:
        updates.append("movie_taste_description = ?")
        values.append(payload.movie_taste_description.strip()[:TASTE_DESCRIPTION_MAX_LENGTH])
    if payload.music_taste_description is not None:
        updates.append("music_taste_description = ?")
        values.append(payload.music_taste_description.strip()[:TASTE_DESCRIPTION_MAX_LENGTH])
    if payload.email_notifications_enabled is not None:
        if payload.email_notifications_enabled:
            if not settings.mail_enabled:
                raise HTTPException(status_code=503, detail="Email delivery is not configured")
            account = conn.execute(
                "SELECT email, email_verified_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not account or not account["email"] or not account["email_verified_at"]:
                raise HTTPException(status_code=400, detail="Verify an email address before enabling email notifications")
        updates.append("email_notifications_enabled = ?")
        values.append(int(payload.email_notifications_enabled))
    if updates:
        updates.append("updated_at = ?")
        values.extend([utcnow(), user_id])
        conn.execute(f"UPDATE user_settings SET {', '.join(updates)} WHERE user_id = ?", values)
        conn.commit()
    row = conn.execute("SELECT * FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
    return serialize_settings_for_user(conn, user_id, row)


@app.put("/api/settings/email")
def update_account_email(payload: EmailAddressRequest, user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    try:
        email = normalize_email(payload.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    account = conn.execute("SELECT username, email FROM users WHERE id = ?", (user_id,)).fetchone()
    if not account:
        raise HTTPException(status_code=404, detail="User not found")
    try:
        conn.execute(
            "UPDATE users SET email = ?, email_verified_at = NULL WHERE id = ?",
            (email, user_id),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Email address is already in use") from None
    conn.execute(
        "UPDATE account_action_tokens SET used_at = ? WHERE user_id = ? AND purpose = 'verify_email' AND used_at IS NULL",
        (utcnow(), user_id),
    )
    if not email:
        conn.execute(
            "UPDATE user_settings SET email_notifications_enabled = 0, updated_at = ? WHERE user_id = ?",
            (utcnow(), user_id),
        )
    elif settings.mail_enabled:
        token = issue_action_token(
            conn,
            user_id=user_id,
            purpose="verify_email",
            email=email,
            ttl_minutes=24 * 60,
        )
        enqueue_verification_email(
            conn,
            settings,
            user_id=user_id,
            username=str(account["username"]),
            email=email,
            token=token,
        )
    conn.commit()
    wake_email_dispatcher()
    return serialize_settings_for_user(conn, user_id)


@app.post("/api/settings/email/resend")
def resend_account_verification(user: User, conn: Db) -> dict[str, str]:
    user_id = int(user["id"])
    account = conn.execute(
        "SELECT username, email, email_verified_at FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if not account or not account["email"]:
        raise HTTPException(status_code=400, detail="Add an email address first")
    if account["email_verified_at"]:
        return {"status": "verified"}
    if not settings.mail_enabled:
        raise HTTPException(status_code=503, detail="Email delivery is not configured")
    token = issue_action_token(
        conn,
        user_id=user_id,
        purpose="verify_email",
        email=str(account["email"]),
        ttl_minutes=24 * 60,
    )
    enqueue_verification_email(
        conn,
        settings,
        user_id=user_id,
        username=str(account["username"]),
        email=str(account["email"]),
        token=token,
    )
    conn.commit()
    wake_email_dispatcher()
    return {"status": "sent"}


@app.get("/api/admin/invitations")
def admin_invitations(user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    rows = conn.execute(
        """SELECT i.id, i.created_at, i.expires_at, i.used_at, i.revoked_at,
                  u.username AS created_by, accepted.username AS used_by
             FROM user_invitations i
             JOIN users u ON u.id = i.created_by_user_id
             LEFT JOIN users accepted ON accepted.id = i.used_by_user_id
            ORDER BY i.id DESC LIMIT 100""",
    ).fetchall()
    return {"items": rows_to_dicts(rows)}


@app.post("/api/admin/invitations", status_code=201)
def create_invitation(payload: InvitationRequest, user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(days=payload.expires_in_days)).isoformat()
    cur = conn.execute(
        """INSERT INTO user_invitations (token_hash, created_by_user_id, created_at, expires_at)
           VALUES (?, ?, ?, ?)""",
        (hashlib.sha256(token.encode()).hexdigest(), int(user["id"]), now.isoformat(), expires_at),
    )
    conn.commit()
    return {"id": cur.lastrowid, "token": token, "expires_at": expires_at}


@app.delete("/api/admin/invitations/{invitation_id}")
def revoke_invitation(invitation_id: int, user: User, conn: Db) -> dict[str, str]:
    require_admin(user)
    cur = conn.execute(
        "UPDATE user_invitations SET revoked_at = COALESCE(revoked_at, ?) WHERE id = ?",
        (utcnow(), invitation_id),
    )
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail="Invitation not found")
    conn.commit()
    return {"status": "ok"}


@app.get("/api/admin/users")
def admin_users(user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    rows = conn.execute(
        "SELECT id, username, role, created_at FROM users ORDER BY lower(username), id"
    ).fetchall()
    return {"items": [row_to_dict(row) for row in rows]}


@app.put("/api/admin/users/{target_user_id}/password")
def admin_reset_user_password(
    target_user_id: int,
    payload: AdminPasswordResetRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    require_admin(user)
    row = conn.execute(
        "SELECT id, username, role FROM users WHERE id = ?",
        (target_user_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    now = utcnow()
    conn.execute(
        "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?",
        (hash_password(payload.password), target_user_id),
    )
    conn.execute(
        "UPDATE user_api_tokens SET revoked_at = COALESCE(revoked_at, ?) WHERE user_id = ?",
        (now, target_user_id),
    )
    conn.execute(
        "UPDATE account_action_tokens SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
        (now, target_user_id),
    )
    conn.commit()
    return {"status": "ok", "user": row_to_dict(row)}


@app.get("/api/admin/iptv")
def admin_iptv_settings(user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    config = serialize_iptv_config(ensure_iptv_config(conn))
    sources = [source_public_dict(source, include_url=True) for source in iptv_source_rows(conn)]
    return {
        "config": config,
        "sources": sources,
        "presets": [dict(preset) for preset in IPTV_PRESETS],
    }


def cached_iptv_channel_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM app_state WHERE key = 'iptv_channel_count'").fetchone()
    return int(row["value"] if row else 0)


def set_cached_iptv_channel_count(conn: sqlite3.Connection, count: int) -> None:
    normalized = max(0, int(count))
    existing = conn.execute("SELECT value FROM app_state WHERE key = 'iptv_channel_count'").fetchone()
    if existing is not None and int(existing["value"]) == normalized:
        return
    conn.execute(
        """
        INSERT INTO app_state (key, value, updated_at)
        VALUES ('iptv_channel_count', ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (normalized, utcnow()),
    )
    conn.commit()


@app.patch("/api/admin/iptv")
def update_admin_iptv_settings(payload: IptvConfigRequest, user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    ensure_iptv_config(conn)
    updates: list[str] = []
    values: list[Any] = []
    for field in ("enabled", "proxy_streams", "allow_private_hosts"):
        value = getattr(payload, field)
        if value is not None:
            updates.append(f"{field} = ?")
            values.append(int(value))
    if payload.cache_minutes is not None:
        updates.append("cache_minutes = ?")
        values.append(int(payload.cache_minutes))
    if updates:
        updates.append("updated_at = ?")
        values.append(utcnow())
        conn.execute(f"UPDATE iptv_config SET {', '.join(updates)} WHERE id = 1", values)
        conn.commit()
        if payload.enabled is False:
            set_cached_iptv_channel_count(conn, 0)
        if payload.allow_private_hosts is not None or payload.cache_minutes is not None:
            invalidate_source()
    row = conn.execute("SELECT * FROM iptv_config WHERE id = 1").fetchone()
    return serialize_iptv_config(row)


@app.post("/api/admin/iptv/sources")
def create_iptv_source(payload: IptvSourceCreateRequest, user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    preset_id = str(payload.preset_id or "").strip()
    preset = IPTV_PRESET_BY_ID.get(preset_id) if preset_id else None
    if preset_id and not preset:
        raise HTTPException(status_code=400, detail="Unknown IPTV preset")
    name = clean_iptv_source_name(preset["name"] if preset else payload.name)
    url = clean_iptv_source_url(preset["url"] if preset else payload.url)
    now = utcnow()
    try:
        cur = conn.execute(
            """
            INSERT INTO iptv_sources (name, url, preset_id, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (name, url, preset_id or None, int(payload.enabled), now, now),
        )
        conn.commit()
        set_cached_iptv_channel_count(conn, 0)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="That IPTV source is already configured") from None
    row = conn.execute("SELECT * FROM iptv_sources WHERE id = ?", (cur.lastrowid,)).fetchone()
    return source_public_dict(row_to_dict(row) or {}, include_url=True)


@app.patch("/api/admin/iptv/sources/{source_id}")
def update_iptv_source(
    source_id: int,
    payload: IptvSourceUpdateRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    require_admin(user)
    existing = conn.execute("SELECT * FROM iptv_sources WHERE id = ?", (source_id,)).fetchone()
    if not existing:
        raise HTTPException(status_code=404, detail="IPTV source not found")
    updates: list[str] = []
    values: list[Any] = []
    if payload.name is not None:
        updates.append("name = ?")
        values.append(clean_iptv_source_name(payload.name))
    if payload.url is not None:
        updates.extend(["url = ?", "preset_id = NULL"])
        values.append(clean_iptv_source_url(payload.url))
    if payload.enabled is not None:
        updates.append("enabled = ?")
        values.append(int(payload.enabled))
    if updates:
        updates.append("updated_at = ?")
        values.extend([utcnow(), source_id])
        try:
            conn.execute(f"UPDATE iptv_sources SET {', '.join(updates)} WHERE id = ?", values)
            conn.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="That IPTV source is already configured") from None
        invalidate_source(source_id)
        set_cached_iptv_channel_count(conn, 0)
    row = conn.execute("SELECT * FROM iptv_sources WHERE id = ?", (source_id,)).fetchone()
    return source_public_dict(row_to_dict(row) or {}, include_url=True)


@app.delete("/api/admin/iptv/sources/{source_id}")
def delete_iptv_source(source_id: int, user: User, conn: Db) -> dict[str, str]:
    require_admin(user)
    cur = conn.execute("DELETE FROM iptv_sources WHERE id = ?", (source_id,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="IPTV source not found")
    conn.commit()
    invalidate_source(source_id)
    set_cached_iptv_channel_count(conn, 0)
    return {"status": "ok"}


async def refresh_iptv_source_channels(
    source: dict[str, Any],
    config: dict[str, Any],
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    try:
        return await load_source_channels(
            source,
            cache_minutes=int(config["cache_minutes"]),
            allow_private_hosts=bool(config["allow_private_hosts"]),
            force=force,
        )
    except IptvError:
        raise
    except (httpx.HTTPError, OSError) as exc:
        raise IptvError("Could not load the IPTV source") from exc


@app.post("/api/admin/iptv/sources/{source_id}/refresh")
async def refresh_iptv_source(source_id: int, user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    row = conn.execute("SELECT * FROM iptv_sources WHERE id = ?", (source_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="IPTV source not found")
    config = serialize_iptv_config(ensure_iptv_config(conn))
    try:
        channels = await refresh_iptv_source_channels(row_to_dict(row) or {}, config, force=True)
    except IptvError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if len(iptv_source_rows(conn, enabled_only=True)) == 1:
        set_cached_iptv_channel_count(conn, len(channels))
    return {
        "status": "ok",
        "channels": len(channels),
        "channel_count": cached_iptv_channel_count(conn),
        "source_id": source_id,
    }


def _iptv_facet_values(channels: list[dict[str, Any]], field: str) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    for channel in channels:
        for value in channel.get(field) or []:
            if value:
                counts[str(value)] += 1
    return [
        {"name": name, "count": count}
        for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0].casefold()))
    ]


@app.get("/api/iptv/channels")
async def list_iptv_channels(
    user: User,
    conn: Db,
    source_id: int | None = None,
    category: str | None = None,
    country: str | None = None,
    language: str | None = None,
    q: str | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(240, ge=1, le=500),
) -> dict[str, Any]:
    config = serialize_iptv_config(ensure_iptv_config(conn))
    sources = iptv_source_rows(conn, enabled_only=True)
    public_sources = [source_public_dict(source) for source in sources]
    if not config["enabled"]:
        return {
            "enabled": False,
            "items": [],
            "total": 0,
            "sources": public_sources,
            "facets": {"categories": [], "countries": [], "languages": []},
            "channel_count": 0,
            "errors": [],
        }
    selected_sources = [source for source in sources if source_id is None or int(source["id"]) == source_id]
    tasks = [refresh_iptv_source_channels(source, config) for source in selected_sources]
    results = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []
    channels: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for source, result in zip(selected_sources, results):
        if isinstance(result, BaseException):
            errors.append({"source_id": int(source["id"]), "source_name": source["name"], "detail": str(result)})
            continue
        for channel in result:
            url_key = str(channel.get("url") or "")
            if url_key in seen_urls:
                continue
            seen_urls.add(url_key)
            channels.append(channel)
    channels.sort(key=lambda item: (str(item.get("source_name") or "").casefold(), str(item.get("title") or "").casefold()))
    facet_source = list(channels)
    if source_id is None:
        set_cached_iptv_channel_count(conn, len(facet_source))
    channel_count = len(facet_source) if source_id is None else cached_iptv_channel_count(conn)
    needle = " ".join(str(q or "").strip().casefold().split())
    if needle:
        channels = [
            channel
            for channel in channels
            if needle in " ".join(
                [
                    str(channel.get("title") or ""),
                    str(channel.get("tvg_id") or ""),
                    str(channel.get("source_name") or ""),
                    " ".join(channel.get("categories") or []),
                    " ".join(channel.get("countries") or []),
                    " ".join(channel.get("languages") or []),
                ]
            ).casefold()
        ]
    if category:
        channels = [channel for channel in channels if category.casefold() in {str(value).casefold() for value in channel.get("categories") or []}]
    if country:
        channels = [channel for channel in channels if country.casefold() in {str(value).casefold() for value in channel.get("countries") or []}]
    if language:
        channels = [channel for channel in channels if language.casefold() in {str(value).casefold() for value in channel.get("languages") or []}]
    total = len(channels)
    items = [channel_client_dict(channel, proxy_streams=bool(config["proxy_streams"])) for channel in channels[offset : offset + limit]]
    return {
        "enabled": True,
        "items": items,
        "total": total,
        "offset": offset,
        "limit": limit,
        "sources": public_sources,
        "channel_count": channel_count,
        "facets": {
            "categories": _iptv_facet_values(facet_source, "categories"),
            "countries": _iptv_facet_values(facet_source, "countries"),
            "languages": _iptv_facet_values(facet_source, "languages"),
        },
        "errors": errors,
    }


async def resolve_iptv_channel(conn: sqlite3.Connection, channel_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    config = serialize_iptv_config(ensure_iptv_config(conn))
    if not config["enabled"]:
        raise HTTPException(status_code=404, detail="Live TV is disabled")
    channel = channel_by_id(channel_id)
    enabled_source_ids = {int(source["id"]) for source in iptv_source_rows(conn, enabled_only=True)}
    if channel and int(channel.get("source_id") or 0) in enabled_source_ids:
        return channel, config
    for source in iptv_source_rows(conn, enabled_only=True):
        try:
            await refresh_iptv_source_channels(source, config)
        except IptvError:
            continue
        channel = channel_by_id(channel_id)
        if channel and int(channel.get("source_id") or 0) == int(source["id"]):
            return channel, config
    raise HTTPException(status_code=404, detail="IPTV channel not found; refresh the TV guide")


async def iptv_proxy_response(url: str, allow_private_hosts: bool, request: Request) -> Response:
    headers = {"User-Agent": IPTV_USER_AGENT, "Accept": "*/*"}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]
    client = get_iptv_http_client()
    try:
        upstream = await open_remote(
            client,
            url,
            allow_private_hosts=allow_private_hosts,
            headers=headers,
        )
    except (IptvError, httpx.HTTPError, OSError) as exc:
        detail = str(exc) if isinstance(exc, IptvError) else "Could not connect to the IPTV stream"
        raise HTTPException(status_code=502, detail=detail) from exc
    if upstream.status_code >= 400:
        status_code = upstream.status_code
        await upstream.aclose()
        raise HTTPException(status_code=502, detail=f"IPTV stream returned HTTP {status_code}")
    if is_hls_response(upstream):
        try:
            body = await read_limited(upstream)
            manifest = rewrite_hls_playlist(
                body.decode("utf-8-sig", errors="replace"),
                str(upstream.url),
                allow_private_hosts,
            )
        except IptvError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await upstream.aclose()
        return Response(
            content=manifest,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    async def close_upstream() -> None:
        await upstream.aclose()

    response_headers: dict[str, str] = {"Cache-Control": "no-store"}
    for header in ("content-length", "content-range", "accept-ranges"):
        if upstream.headers.get(header):
            response_headers[header] = upstream.headers[header]
    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "application/octet-stream").split(";", 1)[0],
        headers=response_headers,
        background=BackgroundTask(close_upstream),
    )


@app.get("/api/iptv/stream/{channel_id}")
async def stream_iptv_channel(channel_id: str, request: Request, user: User, conn: Db) -> Response:
    channel, config = await resolve_iptv_channel(conn, channel_id)
    return await iptv_proxy_response(str(channel["url"]), bool(config["allow_private_hosts"]), request)


@app.get("/api/iptv/proxy/{token}")
async def proxy_iptv_resource(token: str, request: Request, user: User) -> Response:
    target = proxy_target(token)
    if not target:
        raise HTTPException(status_code=404, detail="IPTV stream link expired; reopen the channel")
    return await iptv_proxy_response(target.url, target.allow_private_hosts, request)


@app.get("/api/tokens")
def list_api_tokens(user: User, conn: Db) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT id, name, token_prefix, scope, created_at, last_used_at, revoked_at
          FROM user_api_tokens
         WHERE user_id = ?
         ORDER BY revoked_at IS NOT NULL, created_at DESC, id DESC
        """,
        (int(user["id"]),),
    ).fetchall()
    return {"items": [serialize_api_token(row) for row in rows]}


@app.post("/api/tokens")
def create_api_token(payload: ApiTokenCreateRequest, user: User, conn: Db) -> dict[str, Any]:
    scope = payload.scope.strip().lower()
    if scope not in {"api", "worker"}:
        raise HTTPException(status_code=400, detail="Token scope must be api or worker")
    if scope == "worker":
        require_admin(user)
    token = new_api_token(scope)
    now = utcnow()
    name = clean_token_name(payload.name)
    cur = conn.execute(
        """
        INSERT INTO user_api_tokens (user_id, name, token_hash, token_prefix, scope, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (int(user["id"]), name, api_token_hash(token), token[:12], scope, now),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id, name, token_prefix, scope, created_at, last_used_at, revoked_at FROM user_api_tokens WHERE id = ?",
        (cur.lastrowid,),
    ).fetchone()
    return {"token": token, "item": serialize_api_token(row)}


@app.delete("/api/tokens/{token_id}")
def revoke_api_token(token_id: int, user: User, conn: Db) -> dict[str, Any]:
    cur = conn.execute(
        """
        UPDATE user_api_tokens
           SET revoked_at = COALESCE(revoked_at, ?)
         WHERE id = ? AND user_id = ?
        """,
        (utcnow(), token_id, int(user["id"])),
    )
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="API token not found")
    conn.commit()
    return {"status": "ok"}


@app.post("/api/ai/recommendations")
async def ai_recommendation(payload: AiRecommendationRequest, user: User, conn: Db) -> dict[str, Any]:
    return await build_ai_recommendation(conn, user, payload)


@app.post("/api/ai/lists/draft")
async def ai_list_draft(payload: AiListDraftRequest, user: User, conn: Db) -> dict[str, Any]:
    return await build_ai_list_draft(conn, user, payload)


@app.post("/api/ai/lists/commit")
def ai_list_commit(payload: AiListCommitRequest, user: User, conn: Db) -> dict[str, Any]:
    return commit_ai_list(conn, user, payload)


@app.put("/api/settings/avatar")
def upload_avatar(payload: AvatarUploadRequest, user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    ensure_user_settings(conn, user_id)
    mime_type, body = decode_avatar_upload(payload.data_url)
    return serialize_settings_for_user(conn, user_id, store_avatar(conn, user_id, mime_type, body))


@app.delete("/api/settings/avatar")
def delete_avatar(user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    row = ensure_user_settings(conn, user_id)
    path = avatar_file_path(row["avatar_path"])
    if path:
        path.unlink(missing_ok=True)
    conn.execute("UPDATE user_settings SET avatar_path = NULL, updated_at = ? WHERE user_id = ?", (utcnow(), user_id))
    conn.commit()
    row = conn.execute("SELECT * FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
    return serialize_settings_for_user(conn, user_id, row)


@app.get("/api/users/{target_user_id}/avatar")
def user_avatar(target_user_id: int, request: Request, user: User, conn: Db) -> Response:
    get_public_user(conn, target_user_id)
    row = conn.execute(
        "SELECT avatar_path, updated_at FROM user_settings WHERE user_id = ?",
        (target_user_id,),
    ).fetchone()
    path = avatar_file_path(row["avatar_path"]) if row else None
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="Avatar not found")
    cache_control = (
        "private, max-age=31536000, immutable"
        if request.query_params.get("v")
        else "private, max-age=3600, stale-while-revalidate=86400"
    )
    return FileResponse(
        path,
        media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        headers={"Cache-Control": cache_control},
    )


@app.get("/api/notifications")
def list_notifications(user: User, conn: Db, limit: int = Query(60, ge=1, le=200)) -> dict[str, Any]:
    user_id = int(user["id"])
    rows = conn.execute(
        """
        SELECT *
          FROM user_notifications
         WHERE user_id = ?
         ORDER BY created_at DESC, id DESC
         LIMIT ?
        """,
        (user_id, limit),
    ).fetchall()
    return {
        "items": [serialize_notification(row) for row in rows],
        "unread_count": notification_unread_count(conn, user_id),
    }


@app.put("/api/notifications/read")
def mark_all_notifications_read(user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    conn.execute(
        "UPDATE user_notifications SET read_at = COALESCE(read_at, ?) WHERE user_id = ?",
        (utcnow(), user_id),
    )
    conn.commit()
    return {"status": "ok", "unread_count": notification_unread_count(conn, user_id)}


@app.put("/api/notifications/{notification_id}/read")
def update_notification_read(
    notification_id: int,
    payload: NotificationStatusRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    read_at = utcnow() if payload.read else None
    cur = conn.execute(
        "UPDATE user_notifications SET read_at = ? WHERE id = ? AND user_id = ?",
        (read_at, notification_id, int(user["id"])),
    )
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Notification not found")
    conn.commit()
    row = conn.execute("SELECT * FROM user_notifications WHERE id = ?", (notification_id,)).fetchone()
    return {
        "status": "ok",
        "notification": serialize_notification(row),
        "unread_count": notification_unread_count(conn, int(user["id"])),
    }


@app.get("/api/users")
def list_users(
    user: User,
    conn: Db,
    q: str | None = None,
    limit: int = Query(5, ge=1, le=50),
) -> dict[str, Any]:
    user_id = int(user["id"])
    filters = ["u.id != ?"]
    params: list[Any] = [user_id]
    query = " ".join((q or "").strip().split())
    if query:
        filters.append("lower(u.username) LIKE ?")
        params.append(f"%{query.lower()}%")
    total = conn.execute(
        f"SELECT COUNT(*) AS count FROM users u WHERE {' AND '.join(filters)}",
        params,
    ).fetchone()["count"]
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT u.id,
               u.username,
               u.role,
               u.created_at,
               us.avatar_path,
               us.updated_at AS settings_updated_at
          FROM users u
          LEFT JOIN user_settings us ON us.user_id = u.id
         WHERE {' AND '.join(filters)}
         ORDER BY u.created_at DESC, u.id DESC
         LIMIT ?
        """,
        params,
    ).fetchall()
    return {
        "items": [serialize_user_for_directory(conn, row, user_id) for row in rows],
        "total": int(total or 0),
        "limit": limit,
        "query": query,
    }


@app.get("/api/users/{target_user_id}/profile")
def user_profile(
    target_user_id: int,
    user: User,
    conn: Db,
    limit: int = Query(12, ge=1, le=50),
) -> dict[str, Any]:
    viewer_id = int(user["id"])
    row = get_public_user(conn, target_user_id)
    profile_user = serialize_user_for_directory(conn, row, viewer_id) if target_user_id != viewer_id else public_user(row) or {}
    if target_user_id == viewer_id:
        profile_user["friendship_status"] = "self"
        profile_user["friendship_id"] = None
    settings_row = ensure_user_settings(conn, target_user_id)
    list_count = conn.execute(
        "SELECT COUNT(*) AS count FROM user_lists WHERE user_id = ?",
        (target_user_id,),
    ).fetchone()["count"]
    completed_count = conn.execute(
        "SELECT COUNT(*) AS count FROM user_media_progress WHERE user_id = ? AND completed = 1",
        (target_user_id,),
    ).fetchone()["count"]
    progress_count = conn.execute(
        "SELECT COUNT(*) AS count FROM user_media_progress WHERE user_id = ?",
        (target_user_id,),
    ).fetchone()["count"]
    can_view_activity = target_user_id == viewer_id or (
        are_friends(conn, viewer_id, target_user_id) and bool(settings_row["show_activity"])
    )
    can_view_taste = target_user_id == viewer_id or (
        are_friends(conn, viewer_id, target_user_id) and bool(settings_row["show_taste"])
    )
    return {
        "user": profile_user,
        "stats": {
            "lists": int(list_count or 0),
            "completed": int(completed_count or 0),
            "activity_items": int(progress_count or 0),
        },
        "activity_visible": can_view_activity,
        "activity": user_activity_items(conn, target_user_id, limit) if can_view_activity else [],
        "taste_visible": can_view_taste,
        "taste": {
            "movie": settings_row["movie_taste_description"] or "",
            "music": settings_row["music_taste_description"] or "",
        }
        if can_view_taste
        else None,
    }


@app.get("/api/friends")
def list_friends(user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    rows = friend_rows(conn, user_id)
    accepted = [serialize_friendship(conn, row, user_id) for row in rows if row["status"] == "accepted"]
    incoming = [
        serialize_friendship(conn, row, user_id)
        for row in rows
        if row["status"] == "pending" and row["addressee_id"] == user_id
    ]
    outgoing = [
        serialize_friendship(conn, row, user_id)
        for row in rows
        if row["status"] == "pending" and row["requester_id"] == user_id
    ]
    return {"accepted": accepted, "incoming": incoming, "outgoing": outgoing}


@app.post("/api/users/{target_user_id}/friend-request")
def request_friend(target_user_id: int, user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    get_public_user(conn, target_user_id)
    low_id, high_id = friendship_pair(user_id, target_user_id)
    now = utcnow()
    row = friendship_row(conn, user_id, target_user_id)
    if row:
        if row["status"] == "accepted":
            return {"status": "ok", "friendship": serialize_friendship(conn, row, user_id)}
        if row["status"] == "pending" and row["addressee_id"] == user_id:
            conn.execute(
                "UPDATE user_friendships SET status = 'accepted', updated_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            create_notification(
                conn,
                int(row["requester_id"]),
                "friend_request_accepted",
                f"{user['username']} accepted your friend request",
                None,
                {"friendship_id": row["id"], "user_id": user_id},
            )
        elif row["status"] == "declined":
            conn.execute(
                """
                UPDATE user_friendships
                   SET requester_id = ?, addressee_id = ?, status = 'pending', updated_at = ?
                 WHERE id = ?
                """,
                (user_id, target_user_id, now, row["id"]),
            )
        conn.commit()
        updated = conn.execute("SELECT * FROM user_friendships WHERE id = ?", (row["id"],)).fetchone()
        return {"status": "ok", "friendship": serialize_friendship(conn, updated, user_id)}
    cur = conn.execute(
        """
        INSERT INTO user_friendships (
          user_low_id, user_high_id, requester_id, addressee_id, status, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, 'pending', ?, ?)
        """,
        (low_id, high_id, user_id, target_user_id, now, now),
    )
    create_notification(
        conn,
        target_user_id,
        "friend_request",
        f"{user['username']} sent you a friend request",
        None,
        {"friendship_id": cur.lastrowid, "user_id": user_id},
    )
    conn.commit()
    created = conn.execute("SELECT * FROM user_friendships WHERE id = ?", (cur.lastrowid,)).fetchone()
    return {"status": "ok", "friendship": serialize_friendship(conn, created, user_id)}


@app.post("/api/friends/{friendship_id}/accept")
def accept_friend(friendship_id: int, user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    row = conn.execute("SELECT * FROM user_friendships WHERE id = ?", (friendship_id,)).fetchone()
    if not row or row["addressee_id"] != user_id or row["status"] != "pending":
        raise HTTPException(status_code=404, detail="Friend request not found")
    conn.execute(
        "UPDATE user_friendships SET status = 'accepted', updated_at = ? WHERE id = ?",
        (utcnow(), friendship_id),
    )
    create_notification(
        conn,
        int(row["requester_id"]),
        "friend_request_accepted",
        f"{user['username']} accepted your friend request",
        None,
        {"friendship_id": friendship_id, "user_id": user_id},
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM user_friendships WHERE id = ?", (friendship_id,)).fetchone()
    return {"status": "ok", "friendship": serialize_friendship(conn, updated, user_id)}


@app.post("/api/friends/{friendship_id}/decline")
def decline_friend(friendship_id: int, user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    row = conn.execute("SELECT * FROM user_friendships WHERE id = ?", (friendship_id,)).fetchone()
    if not row or row["addressee_id"] != user_id or row["status"] != "pending":
        raise HTTPException(status_code=404, detail="Friend request not found")
    conn.execute(
        "UPDATE user_friendships SET status = 'declined', updated_at = ? WHERE id = ?",
        (utcnow(), friendship_id),
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM user_friendships WHERE id = ?", (friendship_id,)).fetchone()
    return {"status": "ok", "friendship": serialize_friendship(conn, updated, user_id)}


@app.delete("/api/friends/{friendship_id}")
def remove_friend(friendship_id: int, user: User, conn: Db) -> dict[str, str]:
    user_id = int(user["id"])
    cur = conn.execute(
        """
        DELETE FROM user_friendships
         WHERE id = ?
           AND (requester_id = ? OR addressee_id = ?)
        """,
        (friendship_id, user_id, user_id),
    )
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Friendship not found")
    conn.commit()
    return {"status": "ok"}


@app.get("/api/recommendations")
def list_recommendations(user: User, conn: Db) -> dict[str, Any]:
    return recommendation_items(conn, int(user["id"]))


@app.post("/api/users/{target_user_id}/recommendations")
def create_recommendation(
    target_user_id: int,
    payload: RecommendationRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    user_id = int(user["id"])
    get_public_user(conn, target_user_id)
    require_friendship(conn, user_id, target_user_id)
    item_type, media_id, show_title = validate_recommendation_item(
        conn,
        payload.item_type,
        payload.media_id,
        payload.show_title,
    )
    now = utcnow()
    cur = conn.execute(
        """
        INSERT INTO user_recommendations (
          from_user_id, to_user_id, item_type, media_id, show_title, message, status, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 'unread', ?, ?)
        """,
        (user_id, target_user_id, item_type, media_id, show_title, recommendation_message(payload.message), now, now),
    )
    if item_type == "series":
        item_title = show_title or "Series"
    else:
        media_row = conn.execute("SELECT title FROM media WHERE id = ?", (media_id,)).fetchone()
        item_title = media_row["title"] if media_row else "Media"
    create_notification(
        conn,
        target_user_id,
        "recommendation",
        f"{user['username']} recommended {item_title}",
        recommendation_message(payload.message),
        {
            "recommendation_id": cur.lastrowid,
            "item_type": item_type,
            "media_id": media_id,
            "show_title": show_title,
        },
    )
    conn.commit()
    row = conn.execute("SELECT * FROM user_recommendations WHERE id = ?", (cur.lastrowid,)).fetchone()
    return {"status": "ok", "recommendation": serialize_recommendation(conn, row)}


@app.put("/api/recommendations/{recommendation_id}")
def update_recommendation_status(
    recommendation_id: int,
    payload: RecommendationStatusRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    status = payload.status.strip().lower()
    if status not in {"unread", "seen", "dismissed"}:
        raise HTTPException(status_code=400, detail="Unsupported recommendation status")
    cur = conn.execute(
        """
        UPDATE user_recommendations
           SET status = ?, updated_at = ?
         WHERE id = ? AND to_user_id = ?
        """,
        (status, utcnow(), recommendation_id, int(user["id"])),
    )
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    conn.commit()
    row = conn.execute("SELECT * FROM user_recommendations WHERE id = ?", (recommendation_id,)).fetchone()
    return {"status": "ok", "recommendation": serialize_recommendation(conn, row)}


@app.get("/api/friends/activity")
def list_friend_activity(user: User, conn: Db, limit: int = Query(60, ge=1, le=200)) -> dict[str, Any]:
    return {"items": friend_activity_items(conn, int(user["id"]), limit=limit)}


@app.get("/api/friends/{friend_user_id}/activity")
def list_single_friend_activity(
    friend_user_id: int,
    user: User,
    conn: Db,
    limit: int = Query(60, ge=1, le=200),
) -> dict[str, Any]:
    get_public_user(conn, friend_user_id)
    return {"items": friend_activity_items(conn, int(user["id"]), friend_id=friend_user_id, limit=limit)}


@app.get("/api/status")
def status(user: User, conn: Db) -> dict[str, Any]:
    iptv_config = serialize_iptv_config(ensure_iptv_config(conn))
    return {
        "user": user,
        "libraries": [
            {"name": name, "kind": kind, "path": str(path), "exists": path.exists()}
            for name, kind, path in settings.libraries
        ],
        "plex_config_dir": str(settings.plex_config_dir),
        "subtitle_providers": subtitle_providers.status(),
        "opensubtitles_configured": any(
            provider["name"] == "opensubtitles" and provider["configured"]
            for provider in subtitle_providers.status()
        ),
        "direct_downloads_enabled": settings.enable_direct_downloads,
        "iptv": {
            "enabled": bool(iptv_config["enabled"]),
            "source_count": len(iptv_source_rows(conn, enabled_only=True)),
            "channel_count": cached_iptv_channel_count(conn) if iptv_config["enabled"] else 0,
        },
    }


@app.get("/api/sidebar")
def sidebar_counts(user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    is_admin_user = user.get("role") == "admin"

    def load_catalog_sidebar() -> dict[str, int]:
        kind_rows = conn.execute(
            "SELECT kind, COUNT(*) AS count FROM media WHERE duplicate_of_id IS NULL GROUP BY kind"
        ).fetchall()
        series_count = conn.execute(
            """
            SELECT COUNT(DISTINCT show_title) AS count
              FROM media
             WHERE kind = 'tv'
               AND show_title IS NOT NULL
               AND show_title != ''
               AND duplicate_of_id IS NULL
            """
        ).fetchone()["count"]
        media_counts = {row["kind"]: int(row["count"]) for row in kind_rows}
        movie_like_count = media_counts.get("movie", 0) + media_counts.get("video", 0)
        catalog_total = sum(media_counts.values())
        return {
            "dashboard": catalog_total,
            "movies": movie_like_count,
            "series": int(series_count or 0),
            "music": media_counts.get("music", 0),
            "catalog": catalog_total,
        }

    _, catalog_counts = cached_catalog_value(conn, ("sidebar",), load_catalog_sidebar)
    list_count = conn.execute("SELECT COUNT(*) AS count FROM user_lists WHERE user_id = ?", (user_id,)).fetchone()["count"]
    people_count = conn.execute("SELECT COUNT(*) AS count FROM users WHERE id != ?", (user_id,)).fetchone()["count"]
    import_count = conn.execute("SELECT COUNT(*) AS count FROM downloads").fetchone()["count"] if is_admin_user else 0
    movie_request_count = (
        conn.execute("SELECT COUNT(*) AS count FROM movie_requests WHERE status = 'pending'").fetchone()["count"]
        if is_admin_user
        else 0
    )
    feedback_count = (
        conn.execute("SELECT COUNT(*) AS count FROM user_feedback WHERE status != 'handled'").fetchone()["count"]
        if is_admin_user
        else 0
    )
    iptv_row = conn.execute("SELECT enabled FROM iptv_config WHERE id = 1").fetchone()
    iptv_count = cached_iptv_channel_count(conn) if iptv_row and iptv_row["enabled"] else 0
    return {
        "counts": {
            "dashboard": catalog_counts["dashboard"],
            "movies": catalog_counts["movies"],
            "series": catalog_counts["series"],
            "iptv": iptv_count,
            "music": catalog_counts["music"],
            "catalog": catalog_counts["catalog"],
            "lists": int(list_count or 0),
            "people": int(people_count or 0),
            "downloads": int(import_count or 0),
            "feedback": int(feedback_count or 0),
            "movie_requests": int(movie_request_count or 0),
            "notifications": notification_unread_count(conn, user_id),
        }
    }


def group_count_rows(rows: list[sqlite3.Row]) -> dict[str, int]:
    return {str(row["name"] or "unknown"): int(row["count"] or 0) for row in rows}


def metric_rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [row_to_dict(row) or {} for row in rows]


def conversion_worker_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    cutoff = datetime.now(timezone.utc) - timedelta(
        seconds=max(30, int(settings.worker_heartbeat_seconds) * 3)
    )
    order = list(dict.fromkeys(name.strip() for name in settings.worker_priority_order.split(",") if name.strip()))
    weights = parse_worker_speed_weights(settings.worker_speed_weights)
    limits = parse_worker_speed_weights(settings.worker_throughput_limits)
    items: list[dict[str, Any]] = []
    for row in conn.execute("SELECT * FROM conversion_workers ORDER BY lower(display_name), worker_id").fetchall():
        item = row_to_dict(row) or {}
        try:
            item["path_prefixes"] = json.loads(str(item.get("path_prefixes") or "[]"))
        except json.JSONDecodeError:
            item["path_prefixes"] = []
        try:
            last_seen = datetime.fromisoformat(str(item.get("last_seen_at") or ""))
            online = last_seen >= cutoff
        except ValueError:
            online = False
        item["online"] = online
        item["speed_weight"] = weights.get(item["worker_id"], 1.0)
        item["throughput_limit"] = limits.get(item["worker_id"])
        item["priority_rank"] = order.index(item["worker_id"]) if item["worker_id"] in order else len(order)
        if not online:
            item["status"] = "offline"
        items.append(item)
    jobs = conn.execute(
        """
        SELECT media_id, worker_id, progress, lease_expires_at, finalizing_at, updated_at
          FROM playback_conversion_jobs
         WHERE status = 'running' AND worker_kind = 'remote'
         ORDER BY updated_at DESC
        """
    ).fetchall()
    admission: dict[str, Any] | None = None
    if settings.publication_staging_root is not None:
        try:
            admission = publication_queue.admission_status(settings, conn)
        except Exception as exc:  # noqa: BLE001
            admission = {"available": False, "reason": "staging_unavailable", "error": str(exc)}
    return {"items": items, "active_jobs": rows_to_dicts(jobs), "publication_admission": admission}


def health_check(name: str, status: str, detail: str, label: str | None = None) -> dict[str, str]:
    default_labels = {
        "healthy": "Healthy",
        "warning": "Attention",
        "error": "Unavailable",
        "disabled": "Not configured",
    }
    return {
        "name": name,
        "status": status,
        "label": label or default_labels.get(status, status.title()),
        "detail": detail,
    }


def app_health_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    generated_at = datetime.now(timezone.utc)
    conn.execute("SELECT 1").fetchone()
    database_size = settings.db_path.stat().st_size if settings.db_path.exists() else 0

    backend_items = [
        health_check("Backend API", "healthy", f"Home TV {APP_VERSION} is responding."),
        health_check("Database", "healthy", f"SQLite is responding · {database_size} bytes on disk."),
    ]
    for name, path in (("Data directory", settings.data_dir), ("Transcode directory", settings.transcode_dir)):
        exists = path.exists()
        writable = exists and os.access(path, os.W_OK)
        backend_items.append(
            health_check(
                name,
                "healthy" if writable else "error",
                f"{path} · {'writable' if writable else 'missing or not writable'}",
                "Writable" if writable else "Unavailable",
            )
        )
    for name, _kind, path in settings.libraries:
        backend_items.append(
            health_check(
                f"{name} library",
                "healthy" if path.exists() else "warning",
                str(path),
                "Mounted" if path.exists() else "Missing",
            )
        )

    desired_local_workers = max(0, int(settings.playback_conversion_workers))
    with PLAYBACK_CONVERSION_WORKER_LOCK:
        alive_local_workers = sum(worker.is_alive() for worker in PLAYBACK_CONVERSION_WORKERS)
    if desired_local_workers == 0:
        local_worker_check = health_check(
            "Local conversion workers",
            "disabled",
            "Local conversion is disabled; queued work requires a remote worker.",
            "Remote only",
        )
    elif alive_local_workers == 0:
        local_worker_check = health_check(
            "Local conversion workers",
            "healthy",
            (
                f"{desired_local_workers} worker"
                f"{'' if desired_local_workers == 1 else 's'} configured; "
                "threads start when conversion work is queued."
            ),
            "Ready on demand",
        )
    else:
        local_worker_check = health_check(
            "Local conversion workers",
            "healthy" if alive_local_workers >= desired_local_workers else "warning",
            f"{alive_local_workers} of {desired_local_workers} configured workers are running.",
            f"{alive_local_workers}/{desired_local_workers} online",
        )

    remote_snapshot = conversion_worker_snapshot(conn)
    remote_workers = remote_snapshot["items"]
    online_remote_workers = [worker for worker in remote_workers if worker.get("online")]
    errored_remote_workers = [
        worker for worker in remote_workers if worker.get("last_error") or worker.get("status") == "error"
    ]
    if not remote_workers:
        remote_worker_check = health_check(
            "Remote conversion workers",
            "disabled",
            "No remote conversion workers have registered.",
            "None registered",
        )
    else:
        remote_status = "healthy"
        if errored_remote_workers or len(online_remote_workers) < len(remote_workers):
            remote_status = "warning"
        remote_worker_check = health_check(
            "Remote conversion workers",
            remote_status,
            (
                f"{len(online_remote_workers)} online of {len(remote_workers)} registered"
                f" · {len(remote_snapshot['active_jobs'])} active jobs."
            ),
            f"{len(online_remote_workers)}/{len(remote_workers)} online",
        )

    conversion_counts = group_count_rows(
        conn.execute(
            "SELECT status AS name, COUNT(*) AS count FROM playback_conversion_jobs GROUP BY status"
        ).fetchall()
    )
    failed_conversions = int(conversion_counts.get("error", 0))
    conversion_queue_check = health_check(
        "Conversion queue",
        "warning" if failed_conversions else "healthy",
        (
            f"{conversion_counts.get('queued', 0)} queued · "
            f"{conversion_counts.get('running', 0)} running · "
            f"{failed_conversions} failed."
        ),
        "Failures present" if failed_conversions else "Operational",
    )
    worker_items = [local_worker_check, remote_worker_check, conversion_queue_check]
    admission = remote_snapshot.get("publication_admission")
    if isinstance(admission, dict):
        if admission.get("available"):
            free_gib = float(admission.get("free_bytes", 0)) / publication_queue.GIB
            req_gib = float(admission.get("required_free_bytes", 0)) / publication_queue.GIB
            worker_items.append(
                health_check(
                    "SSD publication queue",
                    "healthy",
                    f"{free_gib:.1f} GiB free on staging volume ({req_gib:.1f} GiB required to admit).",
                    "Admitting",
                )
            )
        elif admission.get("reason") == "staging_unavailable":
            worker_items.append(
                health_check(
                    "SSD publication queue",
                    "error",
                    str(admission.get("error") or "SSD publication staging root is unavailable."),
                    "Unavailable",
                )
            )
        else:
            free_gib = float(admission.get("free_bytes", 0)) / publication_queue.GIB
            req_gib = float(admission.get("required_free_bytes", 0)) / publication_queue.GIB
            worker_items.append(
                health_check(
                    "SSD publication queue",
                    "warning",
                    (
                        f"Workers paused ({admission.get('reason')}): "
                        f"{free_gib:.1f} GiB free on {admission.get('staging_root')} "
                        f"({req_gib:.1f} GiB required)."
                    ),
                    "Paused (low space)",
                )
            )
    worker_items.extend(
        health_check(
            str(worker.get("display_name") or worker.get("worker_id") or "Remote worker"),
            "healthy" if worker.get("online") and not worker.get("last_error") else "warning",
            (
                f"{worker.get('status') or 'unknown'} · "
                f"{worker.get('active_jobs') or 0}/{worker.get('concurrency') or 1} active · "
                f"last seen {worker.get('last_seen_at') or 'never'}"
                + (f" · {worker.get('last_error')}" if worker.get("last_error") else "")
            ),
            "Online" if worker.get("online") else "Offline",
        )
        for worker in remote_workers
    )

    tmdb_configured = bool(settings.tmdb_api_key.strip() or settings.tmdb_read_access_token.strip())
    omdb_configured = bool(settings.omdb_api_key.strip())
    if tmdb_configured:
        movie_discovery_detail = "TMDb is the primary movie and series discovery provider."
        movie_discovery_status = "healthy"
        movie_discovery_label = "TMDb"
    elif omdb_configured:
        movie_discovery_detail = "OMDb provides movie results; TVMaze provides series results."
        movie_discovery_status = "healthy"
        movie_discovery_label = "OMDb + TVMaze"
    else:
        movie_discovery_detail = "Using credential-free iTunes fallback for movies; results may be limited by region."
        movie_discovery_status = "warning"
        movie_discovery_label = "Fallback only"
    search_items = [
        health_check(
            "Movie and series discovery",
            movie_discovery_status,
            movie_discovery_detail,
            movie_discovery_label,
        ),
        health_check(
            "TMDb",
            "healthy" if tmdb_configured else "disabled",
            "Primary movie and series search, artwork, and metadata.",
            "Configured" if tmdb_configured else "Not configured",
        ),
        health_check(
            "OMDb",
            "healthy" if omdb_configured else "disabled",
            "Movie search fallback and ratings metadata.",
            "Configured" if omdb_configured else "Not configured",
        ),
        health_check(
            "TVMaze",
            "healthy" if settings.tvmaze_enabled else "disabled",
            "Series discovery and episode metadata matching.",
            "Enabled" if settings.tvmaze_enabled else "Disabled",
        ),
        health_check(
            "MusicBrainz",
            "healthy" if settings.musicbrainz_enabled else "disabled",
            "Public album discovery.",
            "Enabled" if settings.musicbrainz_enabled else "iTunes fallback",
        ),
    ]

    subtitle_status = subtitle_providers.status()
    configured_subtitles = [provider for provider in subtitle_status if provider["configured"]]
    subtitle_items = [
        health_check(
            "Subtitle search",
            "healthy" if configured_subtitles else "warning",
            (
                f"{len(configured_subtitles)} provider"
                f"{'' if len(configured_subtitles) == 1 else 's'} configured · "
                f"languages: {', '.join(settings.subtitle_language_list) or 'none'}."
            ),
            "Ready" if configured_subtitles else "Setup required",
        )
    ]
    subtitle_items.extend(
        health_check(
            str(provider["label"]),
            "healthy" if provider["configured"] else "disabled",
            "Subtitle search and download provider.",
            "Configured" if provider["configured"] else "Not configured",
        )
        for provider in subtitle_status
    )

    iptv_config = serialize_iptv_config(ensure_iptv_config(conn))
    secret_key_secure = (
        len(settings.secret_key) >= 32
        and settings.secret_key not in {"dev-insecure-change-me", "change-me-generate-a-long-random-value"}
    )
    if settings.mail_provider == "disabled":
        mail_status = "disabled"
        mail_label = "Disabled"
    elif settings.mail_enabled:
        mail_status = "healthy"
        mail_label = settings.mail_provider.title()
    else:
        mail_status = "warning"
        mail_label = "Incomplete"
    setup_items = [
        health_check(
            "Session signing key",
            "healthy" if secret_key_secure else "error",
            "Protects authenticated browser sessions.",
            "Secure" if secret_key_secure else "Default or too short",
        ),
        health_check(
            "AI recommendations",
            "healthy" if settings.ai_enabled else "disabled",
            "Requires API URL, API key, and model.",
            "Configured" if settings.ai_enabled else "Not configured",
        ),
        health_check(
            "Email delivery",
            mail_status,
            "Account recovery and important notification delivery.",
            mail_label,
        ),
        health_check(
            "Direct imports",
            "healthy" if settings.enable_direct_downloads else "disabled",
            f"Maximum direct import size: {settings.max_direct_download_gb} GB.",
            "Enabled" if settings.enable_direct_downloads else "Disabled",
        ),
        health_check(
            "Live TV",
            "healthy" if iptv_config["enabled"] else "disabled",
            (
                f"{len(iptv_source_rows(conn, enabled_only=True))} enabled sources · "
                f"{cached_iptv_channel_count(conn) if iptv_config['enabled'] else 0} cached channels."
            ),
            "Enabled" if iptv_config["enabled"] else "Disabled",
        ),
    ]

    sections = [
        {"id": "backend", "title": "Backend", "icon": "server", "items": backend_items},
        {"id": "workers", "title": "Conversion workers", "icon": "cpu", "items": worker_items},
        {"id": "search", "title": "Search integrations", "icon": "search", "items": search_items},
        {"id": "subtitles", "title": "Subtitle integrations", "icon": "captions", "items": subtitle_items},
        {"id": "setup", "title": "Setup", "icon": "settings-2", "items": setup_items},
    ]
    counts = {"healthy": 0, "warning": 0, "error": 0, "disabled": 0}
    for section in sections:
        for item in section["items"]:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
    overall_status = "error" if counts["error"] else "warning" if counts["warning"] else "healthy"
    return {
        "generated_at": generated_at.isoformat(),
        "overall_status": overall_status,
        "counts": counts,
        "sections": sections,
    }


@app.get("/api/admin/health")
def app_health(user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    return app_health_snapshot(conn)


@app.get("/api/admin/metrics")
def app_metrics(user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    now = datetime.now(timezone.utc)
    week_cutoff = (now - timedelta(days=7)).isoformat()
    media_rows = conn.execute(
        """
        SELECT CASE
                 WHEN kind IN ('movie', 'video') THEN 'movie'
                 WHEN kind = 'tv' THEN 'series'
                 ELSE kind
               END AS name,
               COUNT(*) AS count,
               COALESCE(SUM(size_bytes), 0) AS size_bytes,
               COALESCE(SUM(duration_seconds), 0) AS duration_seconds
          FROM media
         WHERE duplicate_of_id IS NULL
         GROUP BY name
         ORDER BY CASE name
                    WHEN 'movie' THEN 0
                    WHEN 'series' THEN 1
                    WHEN 'music' THEN 2
                    ELSE 4
                  END,
                  name
        """
    ).fetchall()
    library_rows = conn.execute(
        """
        SELECT library AS name,
               COUNT(*) AS count,
               COALESCE(SUM(size_bytes), 0) AS size_bytes
          FROM media
         WHERE duplicate_of_id IS NULL
         GROUP BY library
         ORDER BY count DESC, library
        """
    ).fetchall()
    storage_total = conn.execute(
        "SELECT COALESCE(SUM(size_bytes), 0) AS size_bytes FROM media WHERE duplicate_of_id IS NULL"
    ).fetchone()["size_bytes"]
    media_total = conn.execute("SELECT COUNT(*) AS count FROM media WHERE duplicate_of_id IS NULL").fetchone()["count"]
    duplicate_count = conn.execute("SELECT COUNT(*) AS count FROM media WHERE duplicate_of_id IS NOT NULL").fetchone()["count"]
    subtitle_count = conn.execute("SELECT COUNT(*) AS count FROM subtitles").fetchone()["count"]
    art_count = conn.execute("SELECT COUNT(*) AS count FROM media WHERE duplicate_of_id IS NULL AND art_path IS NOT NULL").fetchone()["count"]
    db_size = settings.db_path.stat().st_size if settings.db_path.exists() else 0
    user_rows = conn.execute(
        """
        SELECT role AS name,
               COUNT(*) AS count
          FROM users
         GROUP BY role
         ORDER BY role
        """
    ).fetchall()
    sharing_users = conn.execute("SELECT COUNT(*) AS count FROM user_settings WHERE show_activity = 1").fetchone()["count"]
    list_rows = conn.execute(
        """
        SELECT kind AS name,
               COUNT(*) AS count
          FROM user_lists
         GROUP BY kind
         ORDER BY kind
        """
    ).fetchall()
    download_rows = conn.execute(
        """
        SELECT status AS name,
               COUNT(*) AS count,
               COALESCE(SUM(bytes_downloaded), 0) AS bytes_downloaded,
               COALESCE(SUM(bytes_total), 0) AS bytes_total
          FROM downloads
         GROUP BY status
         ORDER BY status
        """
    ).fetchall()
    recent_downloads = conn.execute(
        """
        SELECT id, filename, target, status, bytes_downloaded, bytes_total, created_at, updated_at
          FROM downloads
         ORDER BY updated_at DESC
         LIMIT 6
        """
    ).fetchall()
    recent_events = conn.execute(
        """
        SELECT event_type, title, body, created_at
          FROM user_notifications
         WHERE event_type IN ('library_scan', 'download_queued', 'list_item_added', 'list_item_removed')
         ORDER BY created_at DESC
         LIMIT 8
        """
    ).fetchall()
    return {
        "generated_at": now.isoformat(),
        "app": {
            "database_size_bytes": int(db_size),
            "open_registration": False,
            "invite_only": True,
            "direct_downloads_enabled": settings.enable_direct_downloads,
            "generate_art": settings.generate_art,
            "tvmaze_enabled": settings.tvmaze_enabled,
            "configured_admin_users": len(settings.admin_usernames),
        },
        "users": {
            "total": int(sum(row["count"] for row in user_rows)),
            "by_role": group_count_rows(user_rows),
            "sharing_activity": int(sharing_users or 0),
        },
        "media": {
            "total": int(media_total or 0),
            "storage_bytes": int(storage_total or 0),
            "duplicates": int(duplicate_count or 0),
            "subtitles": int(subtitle_count or 0),
            "with_art": int(art_count or 0),
            "by_kind": metric_rows(media_rows),
            "by_library": metric_rows(library_rows),
        },
        "playback": {
            "active_sessions": int(conn.execute("SELECT COUNT(*) AS count FROM user_playback_state").fetchone()["count"] or 0),
            "in_progress": int(
                conn.execute("SELECT COUNT(*) AS count FROM user_media_progress WHERE completed = 0 AND position_seconds > 0").fetchone()["count"] or 0
            ),
            "completed": int(conn.execute("SELECT COUNT(*) AS count FROM user_media_progress WHERE completed = 1").fetchone()["count"] or 0),
            "events_7d": int(conn.execute("SELECT COUNT(*) AS count FROM user_watch_events WHERE created_at >= ?", (week_cutoff,)).fetchone()["count"] or 0),
        },
        "lists": {
            "total": int(conn.execute("SELECT COUNT(*) AS count FROM user_lists").fetchone()["count"] or 0),
            "items": int(conn.execute("SELECT COUNT(*) AS count FROM user_list_items").fetchone()["count"] or 0),
            "by_kind": group_count_rows(list_rows),
        },
        "social": {
            "friendships": group_count_rows(
                conn.execute("SELECT status AS name, COUNT(*) AS count FROM user_friendships GROUP BY status").fetchall()
            ),
            "recommendations": group_count_rows(
                conn.execute("SELECT status AS name, COUNT(*) AS count FROM user_recommendations GROUP BY status").fetchall()
            ),
        },
        "downloads": {
            "total": int(conn.execute("SELECT COUNT(*) AS count FROM downloads").fetchone()["count"] or 0),
            "by_status": metric_rows(download_rows),
            "recent": rows_to_dicts(recent_downloads),
        },
        "recent_events": rows_to_dicts(recent_events),
    }


def scanner_scan(
    conn: sqlite3.Connection,
    progress: Callable[[str, str | None, int | None, int | None], None] | None = None,
    full: bool = False,
) -> dict[str, int]:
    parameters = inspect.signature(scanner.scan).parameters
    kwargs: dict[str, Any] = {}
    if "progress" in parameters:
        kwargs["progress"] = progress
    if "commit" in parameters:
        kwargs["commit"] = False
    if "full" in parameters:
        kwargs["full"] = full
    if kwargs:
        return scanner.scan(conn, **kwargs)
    return scanner.scan(conn)


def run_library_scan(
    conn: sqlite3.Connection,
    progress: Callable[[str, str | None, int | None, int | None], None] | None = None,
    full: bool = False,
) -> dict[str, Any]:
    started_at = utcnow()
    if progress:
        progress("starting", "Starting library scan", None, None)
    result: dict[str, Any] = dict(scanner_scan(conn, progress=progress, full=full))
    result["mode"] = "full" if full else "incremental"
    result["new_movies"] = int(
        conn.execute(
            """
            SELECT COUNT(*) AS count
              FROM media
             WHERE kind IN ('movie', 'video')
               AND duplicate_of_id IS NULL
               AND added_at >= ?
            """,
            (started_at,),
        ).fetchone()["count"]
        or 0
    )
    conn.execute("ANALYZE")
    conn.commit()
    if progress:
        progress("cataloged", "Catalog scan complete; preparing publication", None, None)
    return result


def create_scan_stage_db() -> Path:
    settings.ensure_dirs()
    with tempfile.NamedTemporaryFile(prefix="home-tv-scan-", suffix=".sqlite", dir=settings.data_dir, delete=False) as handle:
        stage_path = Path(handle.name)
    stage_conn = sqlite3.connect(stage_path)
    try:
        with connect(settings.db_path) as live_conn:
            live_conn.backup(stage_conn)
    finally:
        stage_conn.close()
    return stage_path


def media_paths(conn: sqlite3.Connection) -> set[str]:
    return {str(row["path"]) for row in conn.execute("SELECT path FROM media").fetchall()}


def rebind_moved_stage_media(
    live_conn: sqlite3.Connection,
    media_rows: list[sqlite3.Row],
    pruned_paths: set[str],
) -> set[str]:
    """Preserve media IDs when a staged scan proves an exact file moved.

    ``upsert_media`` reuses the staged row by source fingerprint. Mirror that
    path change in the live database before pruning so HLS packages, progress,
    lists, and watch history keep their stable media ID across mount changes.
    """
    rebound: set[str] = set()
    now = utcnow()
    for row in media_rows:
        stage_id = int(row["id"])
        stage_path = str(row["path"])
        stage_fingerprint = str(row["source_fingerprint"] or row["scan_fingerprint"] or "")
        if not stage_fingerprint:
            continue
        live_row = live_conn.execute(
            "SELECT id, path, source_fingerprint, scan_fingerprint FROM media WHERE id = ?",
            (stage_id,),
        ).fetchone()
        if not live_row:
            continue
        old_path = str(live_row["path"])
        if old_path == stage_path or old_path not in pruned_paths:
            continue
        if not source_fingerprints_match(
            live_row["source_fingerprint"] or live_row["scan_fingerprint"], stage_fingerprint
        ):
            continue
        path_owner = live_conn.execute("SELECT id FROM media WHERE path = ?", (stage_path,)).fetchone()
        if path_owner and int(path_owner["id"]) != stage_id:
            continue
        live_conn.execute(
            "UPDATE media SET path = ?, library = ?, updated_at = ?, last_seen_at = ? WHERE id = ?",
            (stage_path, row["library"], now, now, stage_id),
        )
        rebound.add(old_path)
    return rebound


def publish_staged_catalog(
    stage_path: Path,
    pruned_paths: set[str],
    started_at: str,
    progress: Callable[[str, str | None, int | None, int | None], None] | None = None,
    changed_paths: set[str] | None = None,
) -> dict[str, int]:
    with connect(stage_path) as stage_conn, connect(settings.db_path) as live_conn:
        media_rows = stage_conn.execute("SELECT * FROM media ORDER BY id").fetchall()
        subtitle_rows = stage_conn.execute(
            """
            SELECT s.*, m.path AS media_path
              FROM subtitles s
              JOIN media m ON m.id = s.media_id
             ORDER BY s.id
            """
        ).fetchall()
        total = max(len(media_rows) + len(subtitle_rows) + 1, 1)
        current = 0
        published = 0
        if progress:
            progress("publishing", "Publishing updated catalog", current, total)
        live_conn.execute("BEGIN IMMEDIATE")
        try:
            moved_paths = rebind_moved_stage_media(live_conn, media_rows, pruned_paths)
            for path in pruned_paths - moved_paths:
                live_conn.execute("DELETE FROM media WHERE path = ?", (path,))
            stage_to_live_media_ids: dict[int, int] = {}
            path_to_live_media_ids: dict[str, int] = {}
            live_media = {str(row["path"]): row for row in live_conn.execute("SELECT * FROM media")}
            for row in media_rows:
                live_row = live_media.get(str(row["path"]))
                if changed_paths is not None and str(row["path"]) not in changed_paths:
                    if live_row:
                        stage_to_live_media_ids[int(row["id"])] = int(live_row["id"])
                        path_to_live_media_ids[str(row["path"])] = int(live_row["id"])
                    current += 1
                    continue
                item = media_item_to_dict(row) or {}
                item.pop("id", None)
                item.pop("album_id", None)
                if live_row and str(live_row["updated_at"] or "") > started_at:
                    live_item = media_item_to_dict(live_row) or {}
                    item["genres"] = live_item.get("genres")
                    item["tags"] = live_item.get("tags")
                live_media_id = upsert_media(live_conn, item)
                published += 1
                stage_to_live_media_ids[int(row["id"])] = live_media_id
                path_to_live_media_ids[str(row["path"])] = live_media_id
                current += 1
                if progress and (current == len(media_rows) or current % 100 == 0):
                    progress("publishing", "Publishing media catalog", current, total)
            live_subtitles = {
                (int(row["media_id"]), str(row["path"])): row
                for row in live_conn.execute("SELECT * FROM subtitles")
            }
            for row in subtitle_rows:
                media_id = path_to_live_media_ids.get(str(row["media_path"]))
                if not media_id:
                    media_id = stage_to_live_media_ids.get(int(row["media_id"]))
                if not media_id:
                    continue
                existing_subtitle = live_subtitles.get((media_id, str(row["path"])))
                if existing_subtitle and all(
                    existing_subtitle[field] == row[field]
                    for field in ("language", "label", "format", "source")
                ):
                    current += 1
                    continue
                live_conn.execute(
                    """
                    INSERT INTO subtitles (media_id, path, language, label, format, source, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(media_id, path) DO UPDATE SET
                      language = excluded.language,
                      label = excluded.label,
                      format = excluded.format,
                      source = excluded.source
                    """,
                    (
                        media_id,
                        row["path"],
                        row["language"],
                        row["label"],
                        row["format"],
                        row["source"],
                        row["created_at"],
                    ),
                )
                current += 1
                if progress and (current == len(media_rows) + len(subtitle_rows) or current % 100 == 0):
                    progress("publishing", "Publishing subtitles", current, total)
            album_repairs = reconcile_music_albums(live_conn) if published or pruned_paths else 0
            duplicates = (
                mark_duplicate_media(live_conn) if published or pruned_paths else
                int(live_conn.execute("SELECT COUNT(*) FROM media WHERE duplicate_of_id IS NOT NULL").fetchone()[0])
            )
            live_conn.execute("ANALYZE")
            current = total
            if progress:
                progress("publishing", "Finalizing updated catalog", current, total)
            live_conn.commit()
        except Exception:
            live_conn.rollback()
            raise
    return {"published": published, "album_repairs": album_repairs, "duplicates": duplicates}


def playback_conversion_candidate_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT *
          FROM media
         WHERE duplicate_of_id IS NULL
         ORDER BY added_at DESC, id DESC
        """
    ).fetchall()
    # A previously published package that becomes incompatible is rebuilt on
    # demand when playback starts. Auto-queueing it here turns a format change
    # into an unbounded whole-library migration after every restart or scan.
    return [
        row
        for row in rows
        if str(row["hls_status"] or "") != "ready" and not playback_conversion_ready(row)
    ]


def playback_conversion_queue_priority(source: str) -> int:
    if source == "playback":
        return 0
    if source in {"manual", "manual_series"}:
        return 5
    return 20


def playback_conversion_worker() -> None:
    deferred: list[tuple[Any, ...]] = []
    while True:
        try:
            _priority, _sequence, media_id, row, token = PLAYBACK_CONVERSION_QUEUE.get(timeout=1)
        except queue.Empty:
            for entry in deferred:
                PLAYBACK_CONVERSION_QUEUE.put(entry)
            deferred.clear()
            continue
        try:
            with PLAYBACK_CONVERSION_JOB_LOCK:
                job = PLAYBACK_CONVERSION_JOBS.get(media_id)
                if (
                    not job
                    or job.get("status") != "queued"
                    or PLAYBACK_CONVERSION_QUEUE_TOKENS.get(media_id) != token
                ):
                    continue
            worker_id = f"{socket.gethostname()}:{os.getpid()}:{threading.current_thread().name}"
            claimed: dict[str, Any] | None = None
            persistent = False
            try:
                with connect(settings.db_path) as job_conn:
                    persistent = get_conversion_job(job_conn, media_id) is not None
                    if persistent:
                        claimed = claim_media_job(
                            job_conn,
                            media_id,
                            worker_kind="local",
                            worker_id=worker_id,
                            lease_seconds=7 * 24 * 60 * 60,
                            worker_priority_order=settings.worker_priority_order,
                            worker_speed_weights=settings.worker_speed_weights,
                            worker_throughput_limits=settings.worker_throughput_limits,
                            worker_online_seconds=max(30, settings.worker_heartbeat_seconds * 3),
                            local_worker_capacity=settings.playback_conversion_workers,
                        )
            except sqlite3.Error:
                persistent = False
            if persistent and not claimed:
                # A preferred worker may claim this later. Keep the local entry
                # available for overflow/offline fallback instead of losing it.
                with connect(settings.db_path) as job_conn:
                    pending = get_conversion_job(job_conn, media_id)
                if pending and pending["status"] == "queued":
                    deferred.append((_priority, _sequence, media_id, row, token))
                continue
            # Return deferred GPU work before starting a CPU job so other local
            # slots can reconsider it. A busy fast worker must not block the
            # whole local queue, including jobs assigned to the CPU by pressure.
            for entry in deferred:
                PLAYBACK_CONVERSION_QUEUE.put(entry)
            deferred.clear()
            with PLAYBACK_CONVERSION_JOB_LOCK:
                job = PLAYBACK_CONVERSION_JOBS.get(media_id)
                if not job or PLAYBACK_CONVERSION_QUEUE_TOKENS.get(media_id) != token:
                    continue
                job["status"] = "running"
                job["detail"] = "Starting HLS packaging."
                job["updated_at"] = utcnow()
            conversion_error: Exception | None = None
            try:
                optimize_playback_row(row)
            except Exception as exc:  # noqa: BLE001
                conversion_error = exc
            finally:
                preempted = False
                with PLAYBACK_CONVERSION_JOB_LOCK:
                    preempted = media_id in PLAYBACK_CONVERSION_PREEMPTIONS
                    PLAYBACK_CONVERSION_PREEMPTIONS.discard(media_id)
                    if PLAYBACK_CONVERSION_QUEUE_TOKENS.get(media_id) == token:
                        PLAYBACK_CONVERSION_QUEUE_TOKENS.pop(media_id, None)
                        PLAYBACK_CONVERSION_QUEUE_PRIORITIES.pop(media_id, None)
                state: str | None = None
                if claimed:
                    try:
                        with connect(settings.db_path) as job_conn:
                            if conversion_error is None:
                                complete_conversion_job(
                                    job_conn,
                                    media_id,
                                    worker_id=worker_id,
                                    lease_token=str(claimed["lease_token"]),
                                    progress={"stage": "ready", "percent": 100.0},
                                )
                            else:
                                state = fail_conversion_job(
                                    job_conn,
                                    media_id,
                                    worker_id=worker_id,
                                    lease_token=str(claimed["lease_token"]),
                                    error=str(conversion_error),
                                    retryable=True,
                                    max_attempts=settings.worker_max_attempts,
                                )
                    except sqlite3.Error:
                        state = None
                if conversion_error is not None and state == "queued" and not preempted:
                    _persist_hls_state(media_id, hls_status="pending", hls_error=None, hls_updated_at=utcnow())
                    queue_playback_conversion_rows([row], source="scan")
                if preempted:
                    hls.clear_cancel(media_id)
                    _persist_hls_state(media_id, hls_status="pending", hls_error=None, hls_updated_at=utcnow())
                    queue_playback_conversion_rows([row], source="scan")
        finally:
            PLAYBACK_CONVERSION_QUEUE.task_done()


def ensure_playback_conversion_workers() -> None:
    desired = max(0, int(settings.playback_conversion_workers))
    with PLAYBACK_CONVERSION_WORKER_LOCK:
        PLAYBACK_CONVERSION_WORKERS[:] = [worker for worker in PLAYBACK_CONVERSION_WORKERS if worker.is_alive()]
        while len(PLAYBACK_CONVERSION_WORKERS) < desired:
            index = len(PLAYBACK_CONVERSION_WORKERS) + 1
            worker = threading.Thread(
                target=playback_conversion_worker,
                name=f"home-tv-hls-worker-{index}",
                daemon=True,
            )
            worker.start()
            PLAYBACK_CONVERSION_WORKERS.append(worker)


def preempt_background_conversion_for_playback(media_id: int) -> int | None:
    desired = max(0, int(settings.playback_conversion_workers))
    if desired == 0:
        return None
    victim_id: int | None = None
    with PLAYBACK_CONVERSION_JOB_LOCK:
        target = PLAYBACK_CONVERSION_JOBS.get(int(media_id))
        if target and target.get("status") == "running":
            return None
        running = [
            (candidate_id, job)
            for candidate_id, job in PLAYBACK_CONVERSION_JOBS.items()
            if job.get("status") == "running"
        ]
        if len(running) < desired:
            return None
        candidates = [
            (candidate_id, job)
            for candidate_id, job in running
            if candidate_id != int(media_id)
            and job.get("source") == "scan"
            and candidate_id not in PLAYBACK_CONVERSION_PREEMPTIONS
        ]
        if not candidates:
            return None
        victim_id, victim = min(candidates, key=lambda candidate: str(candidate[1].get("updated_at") or ""))
        PLAYBACK_CONVERSION_PREEMPTIONS.add(victim_id)
        victim["detail"] = "Yielding to an on-demand playback request."
        victim["updated_at"] = utcnow()
    hls.request_cancel(victim_id)
    return victim_id


def queue_playback_conversion_rows(
    rows: list[sqlite3.Row],
    *,
    source: str,
    show_title: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    if not rows:
        return 0
    queued_rows: list[sqlite3.Row] = []
    priority = playback_conversion_queue_priority(source)
    persistent_jobs: dict[int, dict[str, Any] | None] = {}
    if conn is not None:
        for row in rows:
            media_id = int(row["id"])
            queue_conversion_job(conn, media_id, priority=priority, source=source)
            persistent_jobs[media_id] = get_conversion_job(conn, media_id)
        conn.commit()
    for row in rows:
        item = media_item_to_dict(row) or {}
        media_id = int(row["id"])
        persistent_job = persistent_jobs.get(media_id)
        if persistent_job and persistent_job.get("status") == "running":
            continue
        token = secrets.token_urlsafe(12)
        with PLAYBACK_CONVERSION_JOB_LOCK:
            existing_job = PLAYBACK_CONVERSION_JOBS.get(media_id)
            if existing_job and existing_job.get("status") == "running":
                continue
            if existing_job and existing_job.get("status") == "queued":
                existing_priority = PLAYBACK_CONVERSION_QUEUE_PRIORITIES.get(media_id, priority)
                if existing_priority <= priority:
                    continue
            PLAYBACK_CONVERSION_QUEUE_TOKENS[media_id] = token
            PLAYBACK_CONVERSION_QUEUE_PRIORITIES[media_id] = priority
        queued_rows.append(row)
        audio_tracks = playback_conversion_audio_tracks(item)
        playback_conversion_job_update(
            media_id,
            status="queued",
            source=source,
            title=playback_conversion_title(item),
            show_title=item.get("show_title") or show_title,
            detail="Waiting for a conversion worker.",
            current=0,
            total=len(audio_tracks),
            track_current=None,
            track_total=len(audio_tracks),
            percent=None,
            overall_percent=None,
            stage=None,
            seconds=None,
            eta_seconds=None,
            estimated_completion_at=None,
            audio_tracks=audio_tracks,
            reason=item.get("playback_optimization_reason") or "",
            error="",
        )
        if int(settings.playback_conversion_workers) > 0:
            PLAYBACK_CONVERSION_QUEUE.put((priority, next(PLAYBACK_CONVERSION_QUEUE_SEQUENCE), media_id, row, token))
    if not queued_rows:
        return 0
    if int(settings.playback_conversion_workers) > 0:
        ensure_playback_conversion_workers()
    if source == "playback":
        for row in queued_rows:
            preempt_background_conversion_for_playback(int(row["id"]))
    emit_backend_event(
        "playback_conversion",
        "Queued HLS packages",
        detail=f"{len(queued_rows)} title{'s' if len(queued_rows) != 1 else ''} queued from {source}.",
        show_title=show_title,
        data={"source": source, "total": len(queued_rows)},
    )
    return len(queued_rows)


def queue_playback_conversions_after_scan() -> int:
    with connect(settings.db_path) as conn:
        rows = playback_conversion_candidate_rows(conn)
        return queue_playback_conversion_rows(rows, source="scan", conn=conn)


def playback_conversion_candidate_count() -> int:
    with connect(settings.db_path) as conn:
        return len(playback_conversion_candidate_rows(conn))


def scan_job_update(job_id: str, **updates: Any) -> None:
    with SCAN_JOB_LOCK:
        job = SCAN_JOBS.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = utcnow()


def scan_job_progress(job_id: str) -> Callable[[str, str | None, int | None, int | None], None]:
    last_event: dict[str, Any] = {"step": None, "detail": None}

    def progress(step: str, detail: str | None = None, current: int | None = None, total: int | None = None) -> None:
        detail_text = detail or ""
        scan_job_update(
            job_id,
            step=step,
            detail=detail_text,
            current=current,
            total=total,
            status="running",
        )
        should_emit = step != last_event.get("step") or detail_text != last_event.get("detail")
        if should_emit:
            last_event["step"] = step
            last_event["detail"] = detail_text
            emit_backend_event(
                "scan",
                detail or step.replace("_", " ").title(),
                detail=detail_text,
                data={"job_id": job_id, "step": step, "current": current, "total": total},
            )

    return progress


def run_scan_job(job_id: str, full: bool = False) -> None:
    stage_path: Path | None = None
    try:
        emit_backend_event("scan", "Scan started", detail="Preparing library scan.", data={"job_id": job_id})
        progress = scan_job_progress(job_id)
        started_at = utcnow()
        progress("staging", "Preparing scan workspace", None, None)
        stage_path = create_scan_stage_db()
        with connect(stage_path) as scan_conn:
            initial_media = {str(row["path"]): tuple(row) for row in scan_conn.execute("SELECT * FROM media")}
            result = run_library_scan(scan_conn, progress=progress, full=full)
            final_media = {str(row["path"]): tuple(row) for row in scan_conn.execute("SELECT * FROM media")}
            changed_paths = {path for path, row in final_media.items() if initial_media.get(path) != row}
        publish_result = publish_staged_catalog(
            stage_path, initial_media.keys() - final_media.keys(), started_at,
            progress=progress, changed_paths=changed_paths,
        )
        result.update(publish_result)
        with connect(settings.db_path) as conn:
            result["playback_conversions_reconciled"] = reconcile_published_playback_conversions(conn)
            if result["playback_conversions_reconciled"] or result["published"] or result.get("pruned"):
                result["duplicates"] = mark_duplicate_media(conn)
            conn.commit()
        result["playback_conversion_candidates"] = playback_conversion_candidate_count()
        result["playback_conversions_queued"] = (
            queue_playback_conversions_after_scan() if settings.auto_queue_playback_conversions else 0
        )
        if result["playback_conversion_candidates"] and not result["playback_conversions_queued"]:
            emit_backend_event(
                "playback_conversion",
                "Playback conversion candidates flagged",
                detail=(
                    f"{result['playback_conversion_candidates']} title"
                    f"{'s' if result['playback_conversion_candidates'] != 1 else ''} flagged. "
                    "No conversions were queued automatically."
                ),
                data={
                    "job_id": job_id,
                    "candidates": result["playback_conversion_candidates"],
                    "auto_queue": bool(settings.auto_queue_playback_conversions),
                },
            )
        scan_job_update(job_id, status="complete", step="complete", detail="Scan complete", result={"status": "ok", **result})
        emit_backend_event(
            "scan",
            "Scan complete",
            detail=(
                f"{result.get('published', 0)} titles published; "
                f"{result.get('playback_conversion_candidates', 0)} playback conversion candidates; "
                f"{result.get('playback_conversions_queued', 0)} playback conversions queued."
            ),
            data={"job_id": job_id, **result},
        )
    except Exception as exc:  # noqa: BLE001
        scan_job_update(job_id, status="error", step="error", detail=str(exc), error=str(exc))
        emit_backend_event("scan", "Scan failed", level="error", detail=str(exc), data={"job_id": job_id})
    finally:
        cleanup_sqlite_files(stage_path)


def active_scan_job_locked() -> dict[str, Any] | None:
    for job in sorted(SCAN_JOBS.values(), key=lambda item: str(item.get("created_at") or ""), reverse=True):
        if job.get("status") in SCAN_ACTIVE_STATUSES:
            return dict(job)
    return None


def start_scan_job(full: bool = False) -> dict[str, Any]:
    job_id = secrets.token_urlsafe(12)
    now = utcnow()
    with SCAN_JOB_LOCK:
        active = active_scan_job_locked()
        if active:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "A library scan is already running.",
                    "job_id": active.get("id"),
                    "status": active.get("status"),
                },
            )
        SCAN_JOBS[job_id] = {
            "id": job_id,
            "mode": "full" if full else "incremental",
            "status": "queued",
            "step": "queued",
            "detail": "Queued library scan",
            "current": None,
            "total": None,
            "created_at": now,
            "updated_at": now,
            "result": None,
            "error": None,
        }
    thread = threading.Thread(target=run_scan_job, args=(job_id, full), name=f"home-tv-scan-{job_id}", daemon=True)
    thread.start()
    return {"status": "running", "job_id": job_id, "mode": "full" if full else "incremental"}


@app.post("/api/libraries/scan")
def scan_libraries(
    user: User,
    background: bool = Query(True),
    full: bool = Query(False),
) -> dict[str, Any]:
    return start_scan_job(full=full)


@app.get("/api/libraries/scan/jobs/{job_id}")
def scan_job_status(job_id: str, user: User) -> dict[str, Any]:
    with SCAN_JOB_LOCK:
        job = dict(SCAN_JOBS.get(job_id) or {})
    if not job:
        raise HTTPException(status_code=404, detail="Scan job not found")
    return job


@app.get("/api/libraries/scan")
def current_scan_status(user: User) -> dict[str, Any]:
    """Allow refreshed pages and other clients to reconnect to a running scan."""
    with SCAN_JOB_LOCK:
        active = active_scan_job_locked()
        latest = max(SCAN_JOBS.values(), key=lambda job: str(job.get("created_at") or ""), default=None)
        return {"active_job": active, "latest_job": dict(latest) if latest else None}


def metadata_cleanup_job_update(job_id: str, **updates: Any) -> None:
    with METADATA_CLEANUP_JOB_LOCK:
        job = METADATA_CLEANUP_JOBS.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = utcnow()


def metadata_cleanup_job_append_log(job_id: str, entry: dict[str, Any], summary: dict[str, Any]) -> None:
    with METADATA_CLEANUP_JOB_LOCK:
        job = METADATA_CLEANUP_JOBS.get(job_id)
        if not job:
            return
        log = list(job.get("log") or [])
        log.append(entry)
        job["log"] = log
        job["summary"] = summary
        job["updated_at"] = utcnow()


def metadata_cleanup_job_progress(job_id: str) -> Callable[[str, str | None, int | None, int | None], None]:
    last_event: dict[str, Any] = {"step": None, "bucket": None}

    def progress(step: str, detail: str | None = None, current: int | None = None, total: int | None = None) -> None:
        metadata_cleanup_job_update(
            job_id,
            step=step,
            detail=detail or "",
            current=current,
            total=total,
            status="running",
        )
        bucket = int(current / 128) if isinstance(current, int) and current >= 0 else None
        should_emit = step != last_event.get("step") or (bucket is not None and bucket != last_event.get("bucket"))
        if should_emit:
            last_event["step"] = step
            last_event["bucket"] = bucket
            emit_backend_event(
                "metadata_cleanup",
                detail or step.replace("_", " ").title(),
                detail=detail or "",
                data={"job_id": job_id, "step": step, "current": current, "total": total},
            )

    return progress


def run_metadata_cleanup_job(job_id: str) -> None:
    try:
        emit_backend_event("metadata_cleanup", "Metadata cleanup started", data={"job_id": job_id})
        progress = metadata_cleanup_job_progress(job_id)
        progress("ai_labels", "Preparing metadata cleanup", 0, None)

        def log_callback(entry: dict[str, Any], summary: dict[str, Any]) -> None:
            metadata_cleanup_job_append_log(job_id, entry, summary)

        with connect(settings.db_path) as cleanup_conn:
            result = run_ai_label_cleanup(
                cleanup_conn,
                progress=progress,
                commit=True,
                force_all=True,
                include_log=True,
                log_callback=log_callback,
            )
        metadata_cleanup_job_update(
            job_id,
            status="complete",
            step="complete",
            detail="Metadata cleanup complete",
            current=result.get("ai_label_total"),
            total=result.get("ai_label_total"),
            result={"status": "ok", **result},
            log=result.get("ai_label_log") or [],
            summary=result,
        )
        emit_backend_event(
            "metadata_cleanup",
            "Metadata cleanup complete",
            detail=f"{result.get('ai_label_total', 0)} titles checked; {result.get('ai_label_changed', 0)} changed.",
            data={
                "job_id": job_id,
                "total": result.get("ai_label_total", 0),
                "changed": result.get("ai_label_changed", 0),
                "failed_batches": result.get("ai_label_failed_batches", 0),
            },
        )
    except Exception as exc:  # noqa: BLE001
        metadata_cleanup_job_update(job_id, status="error", step="error", detail=str(exc), error=str(exc))
        emit_backend_event("metadata_cleanup", "Metadata cleanup failed", level="error", detail=str(exc), data={"job_id": job_id})


def active_metadata_cleanup_job_locked() -> dict[str, Any] | None:
    for job in sorted(METADATA_CLEANUP_JOBS.values(), key=lambda item: str(item.get("created_at") or ""), reverse=True):
        if job.get("status") in METADATA_CLEANUP_ACTIVE_STATUSES:
            return dict(job)
    return None


def start_metadata_cleanup_job() -> dict[str, Any]:
    job_id = secrets.token_urlsafe(12)
    now = utcnow()
    with METADATA_CLEANUP_JOB_LOCK:
        active = active_metadata_cleanup_job_locked()
        if active:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "A metadata cleanup is already running.",
                    "job_id": active.get("id"),
                    "status": active.get("status"),
                },
            )
        METADATA_CLEANUP_JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "step": "queued",
            "detail": "Queued metadata cleanup",
            "current": None,
            "total": None,
            "created_at": now,
            "updated_at": now,
            "result": None,
            "error": None,
            "log": [],
            "summary": None,
        }
    thread = threading.Thread(
        target=run_metadata_cleanup_job,
        args=(job_id,),
        name=f"home-tv-metadata-cleanup-{job_id}",
        daemon=True,
    )
    thread.start()
    return {"status": "running", "job_id": job_id}


@app.post("/api/admin/metadata-cleanup")
def start_metadata_cleanup(user: User) -> dict[str, Any]:
    require_admin(user)
    return start_metadata_cleanup_job()


@app.get("/api/admin/metadata-cleanup/jobs/{job_id}")
def metadata_cleanup_job_status(job_id: str, user: User) -> dict[str, Any]:
    require_admin(user)
    with METADATA_CLEANUP_JOB_LOCK:
        job = dict(METADATA_CLEANUP_JOBS.get(job_id) or {})
    if not job:
        raise HTTPException(status_code=404, detail="Metadata cleanup job not found")
    return job


@app.post("/api/admin/metadata-cleanup/media/{media_id}")
def cleanup_single_media_label(
    media_id: int,
    user: User,
    conn: Db,
    apply_updates: bool = Query(False, alias="apply"),
) -> dict[str, Any]:
    require_admin(user)
    items, requested_ids = media_items_by_ids(conn, [media_id])
    if not items:
        raise HTTPException(status_code=404, detail="Media item not found")
    return run_ai_label_cleanup_batch(conn, items, requested_ids, apply_updates=apply_updates)


@app.post("/api/admin/metadata-cleanup/batch")
def cleanup_media_label_batch(payload: AiLabelCleanupBatchRequest, user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    items, requested_ids = media_items_by_ids(conn, payload.media_ids)
    if not items:
        raise HTTPException(status_code=404, detail="No matching media items found")
    return run_ai_label_cleanup_batch(conn, items, requested_ids, apply_updates=payload.apply)


def admin_catalog_json_response(
    conn: sqlite3.Connection,
    *,
    kind: str | None,
    library: str | None,
    q: str | None,
    dirty_only: bool,
    include_duplicates: bool,
    ai_label_input_mode: bool,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if not include_duplicates:
        clauses.append("duplicate_of_id IS NULL")
    if kind and kind != "all":
        clauses.append("kind = ?")
        params.append(kind)
    if library:
        clauses.append("library = ?")
        params.append(library)
    if dirty_only:
        clauses.append("COALESCE(label_dirty, 1) != 0")
    if q:
        like = f"%{q.strip()}%"
        clauses.append(
            "(title LIKE ? OR artist LIKE ? OR album LIKE ? OR show_title LIKE ? OR path LIKE ? OR library LIKE ?)"
        )
        params.extend([like, like, like, like, like, like])
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    total = int(conn.execute(f"SELECT COUNT(*) AS count FROM media {where}", params).fetchone()["count"])
    rows = conn.execute(
        f"""
        SELECT *
          FROM media
          {where}
         ORDER BY id
         LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()
    media_items = media_rows_to_dicts(rows)
    if ai_label_input_mode:
        items: list[dict[str, Any]] = [
            {"media": item, "ai_label_input": ai_label_input(item)}
            for item in media_items
        ]
    else:
        items = media_items
    next_offset = offset + len(items) if offset + len(items) < total else None
    return {
        "items": items,
        "total": total,
        "offset": offset,
        "limit": limit,
        "next_offset": next_offset,
    }


@app.get("/api/admin/catalog")
@app.get("/api/admin/catalog-json")
def admin_catalog_json(
    user: User,
    conn: Db,
    kind: str | None = Query(None, max_length=24),
    library: str | None = Query(None, max_length=120),
    q: str | None = Query(None, max_length=120),
    dirty_only: bool = False,
    include_duplicates: bool = True,
    ai_label_input: bool = False,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
) -> dict[str, Any]:
    require_admin(user)
    return admin_catalog_json_response(
        conn,
        kind=kind,
        library=library,
        q=q,
        dirty_only=dirty_only,
        include_duplicates=include_duplicates,
        ai_label_input_mode=ai_label_input,
        offset=offset,
        limit=limit,
    )


@app.get("/api/admin/catalog/search")
def admin_catalog_search(
    user: User,
    conn: Db,
    q: str = Query(..., min_length=1, max_length=120),
    kind: str | None = Query(None, max_length=24),
    library: str | None = Query(None, max_length=120),
    dirty_only: bool = False,
    include_duplicates: bool = True,
    ai_label_input: bool = False,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
) -> dict[str, Any]:
    require_admin(user)
    return admin_catalog_json_response(
        conn,
        kind=kind,
        library=library,
        q=q,
        dirty_only=dirty_only,
        include_duplicates=include_duplicates,
        ai_label_input_mode=ai_label_input,
        offset=offset,
        limit=limit,
    )


@app.post("/api/libraries/plex-import")
def plex_import(user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    result = import_plex(conn, settings)
    return {"status": "ok", **result}


@app.get("/api/search")
async def global_search(
    user: User,
    conn: Db,
    q: str = Query(..., min_length=1, max_length=120),
    limit: int = Query(8, ge=1, le=20),
    scope: Literal["all", "local", "remote"] = "all",
) -> dict[str, Any]:
    query = " ".join(q.strip().split())
    if len(query) < 2:
        return {"query": query, "local": [], "remote": []}
    local = local_search_results(conn, query, limit) if scope != "remote" else []
    remote = (
        annotate_remote_search_results(conn, int(user["id"]), await remote_search_results(settings, query, limit))
        if scope != "local" else []
    )
    return {"query": query, "local": local, "remote": remote}


@app.post("/api/movie-requests")
def create_movie_request(payload: MovieRequestCreate, user: User, conn: Db) -> dict[str, Any]:
    title = clean_request_text(payload.title, 240)
    if not title:
        raise HTTPException(status_code=400, detail="Movie title is required")
    year = normalize_request_year(payload.year)
    normalized_title = movie_request_key(title)
    if not normalized_title:
        raise HTTPException(status_code=400, detail="Movie title is required")
    if movie_exists_in_library(conn, title, year):
        raise HTTPException(status_code=409, detail="This movie is already in the library")
    user_id = int(user["id"])
    existing = request_row_for_user(conn, user_id, normalized_title, year)
    if existing:
        return {"status": "ok", "created": False, "request": serialize_movie_request(conn, existing)}
    now = utcnow()
    cur = conn.execute(
        """
        INSERT INTO movie_requests (
          user_id, title, normalized_title, year, provider, subtitle, external_url, image_url,
          status, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
        """,
        (
            user_id,
            title,
            normalized_title,
            year,
            clean_request_text(payload.provider, 80),
            clean_request_text(payload.subtitle, 240),
            clean_request_text(payload.external_url, 500),
            clean_request_text(payload.image_url, 500),
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM movie_requests WHERE id = ?", (cur.lastrowid,)).fetchone()
    return {"status": "ok", "created": True, "request": serialize_movie_request(conn, row)}


@app.post("/api/feedback")
def create_user_feedback(payload: UserFeedbackCreate, user: User, conn: Db) -> dict[str, Any]:
    message = " ".join(payload.message.strip().split())
    if len(message) < 3:
        raise HTTPException(status_code=400, detail="Feedback is required")
    now = utcnow()
    cur = conn.execute(
        """
        INSERT INTO user_feedback (user_id, message, status, created_at, updated_at)
        VALUES (?, ?, 'open', ?, ?)
        """,
        (int(user["id"]), message, now, now),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM user_feedback WHERE id = ?", (cur.lastrowid,)).fetchone()
    return {"status": "ok", "feedback": serialize_user_feedback(conn, row)}


@app.get("/api/admin/feedback")
def list_user_feedback(
    user: User,
    conn: Db,
    status: str | None = None,
    include_handled: bool = False,
    limit: int = Query(100, ge=1, le=250),
) -> dict[str, Any]:
    require_admin(user)
    status_filter = status.strip().lower() if status else None
    if status_filter and status_filter not in USER_FEEDBACK_STATUSES:
        raise HTTPException(status_code=400, detail="Unsupported feedback status")
    clauses: list[str] = []
    params: list[Any] = []
    if status_filter:
        clauses.append("status = ?")
        params.append(status_filter)
    elif not include_handled:
        clauses.append("status != 'handled'")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT *
          FROM user_feedback
          {where}
         ORDER BY CASE status
                    WHEN 'open' THEN 0
                    WHEN 'seen' THEN 1
                    WHEN 'handled' THEN 2
                    ELSE 3
                  END,
                  updated_at DESC,
                  id DESC
         LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    count_rows = conn.execute(
        "SELECT status AS name, COUNT(*) AS count FROM user_feedback GROUP BY status"
    ).fetchall()
    return {
        "items": [serialize_user_feedback(conn, row) for row in rows],
        "counts": group_count_rows(count_rows),
    }


@app.patch("/api/admin/feedback/{feedback_id}")
def update_user_feedback(
    feedback_id: int,
    payload: UserFeedbackStatusUpdate,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    require_admin(user)
    return {"status": "ok", "feedback": update_user_feedback_status_value(conn, feedback_id, payload.status, user)}


@app.get("/api/admin/movie-requests")
def list_movie_requests(
    user: User,
    conn: Db,
    status: str | None = None,
    limit: int = Query(100, ge=1, le=250),
) -> dict[str, Any]:
    require_admin(user)
    status_filter = status.strip().lower() if status else None
    if status_filter and status_filter not in MOVIE_REQUEST_STATUSES:
        raise HTTPException(status_code=400, detail="Unsupported movie request status")
    clauses: list[str] = []
    params: list[Any] = []
    if status_filter:
        clauses.append("status = ?")
        params.append(status_filter)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT *
          FROM movie_requests
          {where}
         ORDER BY CASE status
                    WHEN 'pending' THEN 0
                    WHEN 'handled' THEN 1
                    WHEN 'added' THEN 2
                    ELSE 3
                  END,
                  updated_at DESC,
                  id DESC
         LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    count_rows = conn.execute(
        "SELECT status AS name, COUNT(*) AS count FROM movie_requests GROUP BY status"
    ).fetchall()
    return {
        "items": [serialize_movie_request(conn, row) for row in rows],
        "counts": group_count_rows(count_rows),
    }


@app.patch("/api/admin/movie-requests/{request_id}")
def update_movie_request(
    request_id: int,
    payload: MovieRequestStatusUpdate,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    require_admin(user)
    return {"status": "ok", "request": update_movie_request_status_value(conn, request_id, payload.status, user, payload.force)}


@app.get("/api/media")
def list_media(
    user: User,
    conn: Db,
    kind: str | None = None,
    q: str | None = None,
    library: str | None = None,
    genre: str | None = None,
    tag: str | None = None,
    collection: str | None = None,
    year: int | None = None,
    show: str | None = None,
    season: int | None = None,
    artist: str | None = None,
    album: str | None = None,
    added_within_days: int | None = Query(None, ge=1, le=3650),
    limit: int = Query(80, ge=1, le=500),
    offset: int = Query(0, ge=0),
    sort: str = Query("title_asc"),
) -> dict[str, Any]:
    clauses = ["duplicate_of_id IS NULL"]
    params: list[Any] = []
    if kind and kind != "all":
        if kind in {"movie", "video"}:
            clauses.append("kind IN ('movie', 'video')")
        else:
            clauses.append("kind = ?")
            params.append(kind)
    if q:
        clauses.append(
            "(title LIKE ? OR artist LIKE ? OR album LIKE ? OR show_title LIKE ? OR summary LIKE ? OR genres LIKE ? OR tags LIKE ? OR collections LIKE ?)"
        )
        like = f"%{q}%"
        params.extend([like, like, like, like, like, like, like, like])
    if library:
        clauses.append("library = ?")
        params.append(library)
    if genre:
        clauses.append("genres LIKE ?")
        params.append(f"%{genre}%")
    if tag:
        clauses.append("tags LIKE ?")
        params.append(f"%{tag}%")
    if collection:
        clauses.append("collections LIKE ?")
        params.append(f"%{collection}%")
    if year:
        clauses.append("year = ?")
        params.append(year)
    if show:
        clauses.append("show_title = ?")
        params.append(show)
    if season is not None:
        clauses.append("season_number = ?")
        params.append(season)
    if artist:
        clauses.append("artist = ?")
        params.append(artist)
    if album:
        clauses.append("album = ?")
        params.append(album)
    if added_within_days:
        cutoff_day = (datetime.now(timezone.utc) - timedelta(days=added_within_days)).date().isoformat()
        cutoff = f"{cutoff_day}T00:00:00+00:00"
        clauses.append("added_at >= ?")
        params.append(cutoff)
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    sort_key = sort if sort in MEDIA_SORT_ORDERS else "title_asc"
    order_by = MEDIA_SORT_ORDERS[sort_key]
    cache_key = (
        "media",
        kind,
        q,
        library,
        genre,
        tag,
        collection,
        year,
        show,
        season,
        artist,
        album,
        added_within_days,
        datetime.now(timezone.utc).date().isoformat() if added_within_days else None,
        limit,
        offset,
        sort_key,
    )

    def load_page() -> dict[str, Any]:
        total = conn.execute(f"SELECT COUNT(*) AS count FROM media {where}", params).fetchone()["count"]
        rows = conn.execute(
            f"""
            SELECT {media_card_projection()}
              FROM media
              {where}
             ORDER BY {order_by}
             LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        return {"items": media_rows_to_dicts(rows), "total": int(total or 0)}

    revision, page = cached_catalog_value(conn, cache_key, load_page)
    items = annotate_media_items_with_user_state(conn, int(user["id"]), page["items"])
    return {
        "items": items,
        "total": page["total"],
        "limit": limit,
        "offset": offset,
        "sort": sort_key,
        "catalog_revision": revision,
    }


def media_with_progress_rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return dedupe_media_items([media_item_to_dict(row) or {} for row in rows])


def current_playback(conn: sqlite3.Connection, user_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        f"""
        SELECT {media_card_projection("m")},
               s.position_seconds AS progress_seconds,
               s.duration_seconds AS progress_duration_seconds,
               s.status AS playback_status,
               s.started_at AS playback_started_at,
               s.updated_at AS playback_updated_at
          FROM user_playback_state s
          JOIN media m ON m.id = s.media_id
         WHERE s.user_id = ?
           AND NOT EXISTS (
             SELECT 1
               FROM user_media_progress p
              WHERE p.user_id = s.user_id
                AND p.media_id = s.media_id
                AND p.completed = 1
           )
         ORDER BY s.updated_at DESC
         LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    if not row:
        return None
    item = media_item_to_dict(row)
    if not item:
        return None
    states = media_state_rows(conn, user_id, [int(item["id"])])
    return apply_user_media_state(item, states.get(int(item["id"])))


def _enrich_progress_metrics(item: dict[str, Any]) -> dict[str, Any]:
    position = float(item.get("progress_seconds") or 0)
    duration = float(item.get("progress_duration_seconds") or item.get("duration_seconds") or 0)
    if duration > 0 and position > 0:
        remaining = max(0.0, duration - position)
        percent = max(0.0, min(100.0, (position / duration) * 100.0))
        item["remaining_seconds"] = round(remaining, 1)
        item["progress_percent"] = round(percent, 1)
    else:
        item["remaining_seconds"] = None
        item["progress_percent"] = 0.0
    return item


def _up_next_tv_episodes(
    conn: sqlite3.Connection,
    user_id: int,
    exclude_shows: set[str],
    limit: int = 6,
) -> list[dict[str, Any]]:
    completed_shows = conn.execute(
        """
        SELECT m.show_title,
               MAX(p.last_watched_at) AS last_watched_at
          FROM user_media_progress p
          JOIN media m ON m.id = p.media_id
         WHERE p.user_id = ?
           AND p.completed = 1
           AND m.kind = 'tv'
           AND m.duplicate_of_id IS NULL
           AND m.show_title IS NOT NULL
           AND m.show_title != ''
         GROUP BY m.show_title
         ORDER BY last_watched_at DESC
         LIMIT 12
        """,
        (user_id,),
    ).fetchall()
    up_next: list[dict[str, Any]] = []
    for show_row in completed_shows:
        show_title = str(show_row["show_title"] or "")
        if not show_title or show_title in exclude_shows:
            continue
        next_ep = conn.execute(
            f"""
            SELECT {media_card_projection("m")}
              FROM media m
              LEFT JOIN user_media_progress p
                ON p.media_id = m.id AND p.user_id = ?
             WHERE m.kind = 'tv'
               AND m.duplicate_of_id IS NULL
               AND m.show_title = ?
               AND COALESCE(p.completed, 0) = 0
             ORDER BY CASE WHEN COALESCE(m.season_number, 0) = 0 THEN 1 ELSE 0 END,
                      COALESCE(m.season_number, 0) ASC,
                      COALESCE(m.episode_number, 0) ASC,
                      m.sort_title COLLATE NOCASE ASC,
                      m.id ASC
             LIMIT 1
            """,
            (user_id, show_title),
        ).fetchone()
        if next_ep:
            ep_dict = media_item_to_dict(next_ep) or {}
            ep_dict["up_next"] = True
            ep_dict["last_watched_at"] = show_row["last_watched_at"]
            up_next.append(ep_dict)
            if len(up_next) >= limit:
                break
    return up_next


@app.get("/api/dashboard")
def dashboard(user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).date().isoformat()
    now_playing = current_playback(conn, user_id)
    continue_rows = conn.execute(
        f"""
        SELECT {media_card_projection("m")},
               p.position_seconds AS progress_seconds,
               p.duration_seconds AS progress_duration_seconds,
               p.completed AS progress_completed,
               p.last_watched_at,
               p.play_count
          FROM user_media_progress p
          JOIN media m ON m.id = p.media_id
         WHERE p.user_id = ?
           AND p.completed = 0
           AND p.position_seconds > 0
           AND m.duplicate_of_id IS NULL
           AND (p.duration_seconds IS NULL OR p.position_seconds < p.duration_seconds * 0.92)
         ORDER BY CASE
                    WHEN ? IS NOT NULL AND m.id = ? THEN 0
                    ELSE 1
                  END,
                  p.last_watched_at DESC
         LIMIT 10
        """,
        (user_id, now_playing.get("id") if now_playing else None, now_playing.get("id") if now_playing else None),
    ).fetchall()
    recent_rows = conn.execute(
        f"""
        SELECT {media_card_projection("m")},
               p.position_seconds AS progress_seconds,
               p.duration_seconds AS progress_duration_seconds,
               p.completed AS progress_completed,
               p.last_watched_at,
               p.play_count
          FROM user_media_progress p
          JOIN media m ON m.id = p.media_id
         WHERE p.user_id = ?
           AND m.duplicate_of_id IS NULL
         ORDER BY p.last_watched_at DESC
         LIMIT 10
        """,
        (user_id,),
    ).fetchall()

    def load_dashboard_catalog() -> dict[str, Any]:
        new_movie_rows = conn.execute(
            f"""
            SELECT {media_card_projection()}
              FROM media
             WHERE kind IN ('movie', 'video') AND added_at >= ?
               AND duplicate_of_id IS NULL
             ORDER BY added_at DESC, sort_title COLLATE NOCASE
             LIMIT 10
            """,
            (cutoff,),
        ).fetchall()
        recent_movie_rows = conn.execute(
            f"""
            SELECT {media_card_projection()}
              FROM media
             WHERE kind IN ('movie', 'video')
               AND duplicate_of_id IS NULL
             ORDER BY added_at DESC, id DESC
             LIMIT 14
            """
        ).fetchall()
        featured_movie_rows = conn.execute(
            f"""
            SELECT {media_featured_projection()}
              FROM media
             WHERE kind IN ('movie', 'video')
               AND duplicate_of_id IS NULL
             ORDER BY CASE WHEN art_path IS NOT NULL THEN 0 ELSE 1 END,
                      CASE WHEN summary IS NOT NULL AND summary != '' THEN 0 ELSE 1 END,
                      COALESCE(rating, audience_rating, 0) DESC,
                      added_at DESC,
                      id DESC
             LIMIT 6
            """
        ).fetchall()
        featured_series_rows = conn.execute(
            """
            SELECT show_title,
                   COUNT(*) AS episode_count,
                   COUNT(DISTINCT COALESCE(season_number, 0)) AS season_count,
                   MIN(year) AS first_year,
                   MAX(year) AS last_year,
                   AVG(COALESCE(audience_rating, rating)) AS avg_rating,
                   MAX(added_at) AS latest_added_at,
                   COALESCE(MIN(CASE WHEN art_path IS NOT NULL THEN id END), MIN(id)) AS art_media_id
              FROM media
             WHERE kind = 'tv'
               AND duplicate_of_id IS NULL
               AND show_title IS NOT NULL
               AND show_title != ''
             GROUP BY show_title
             ORDER BY latest_added_at DESC, show_title COLLATE NOCASE ASC
             LIMIT 10
            """
        ).fetchall()
        recent_album_rows = conn.execute(
            """
            SELECT a.id,
                   a.artist,
                   a.title AS album,
                   a.folder_key,
                   COUNT(m.id) AS track_count,
                   COALESCE(a.year, MIN(m.year)) AS year,
                   a.folder_title,
                   COALESCE(a.art_media_id, MIN(CASE WHEN m.art_path IS NOT NULL THEN m.id END), MIN(m.id)) AS art_media_id,
                   MAX(m.added_at) AS latest_added_at
              FROM albums a
              JOIN media m ON m.album_id = a.id
             WHERE m.kind = 'music'
               AND m.duplicate_of_id IS NULL
             GROUP BY a.id
             ORDER BY latest_added_at DESC, a.id DESC
             LIMIT 8
            """
        ).fetchall()
        kind_stat_rows = conn.execute(
            """
            SELECT kind,
                   COUNT(*) AS count,
                   COALESCE(SUM(size_bytes), 0) AS size_bytes
              FROM media
             WHERE duplicate_of_id IS NULL
             GROUP BY kind
            """
        ).fetchall()
        media_stats: dict[str, int] = {}
        storage_stats: dict[str, int] = {}
        for row in kind_stat_rows:
            media_stats[row["kind"]] = int(row["count"] or 0)
            storage_stats[row["kind"]] = int(row["size_bytes"] or 0)
        media_stats["movie"] = media_stats.get("movie", 0) + media_stats.get("video", 0)
        storage_stats["movie"] = storage_stats.get("movie", 0) + storage_stats.get("video", 0)
        return {
            "new_movies": media_rows_to_dicts(new_movie_rows),
            "recently_added": media_rows_to_dicts(recent_movie_rows),
            "featured_catalog": media_rows_to_dicts(featured_movie_rows),
            "featured_series": rows_to_dicts(featured_series_rows),
            "recent_albums": rows_to_dicts(recent_album_rows),
            "media_stats": media_stats,
            "storage_stats": storage_stats,
        }

    revision, catalog_data = cached_catalog_value(conn, ("dashboard", cutoff), load_dashboard_catalog)
    completed = conn.execute(
        "SELECT COUNT(*) AS count FROM user_media_progress WHERE user_id = ? AND completed = 1",
        (user_id,),
    ).fetchone()["count"]
    continue_items = [_enrich_progress_metrics(item) for item in media_rows_to_dicts(continue_rows)]
    recent_items = [_enrich_progress_metrics(item) for item in media_rows_to_dicts(recent_rows)]
    new_movie_items = list(catalog_data["new_movies"])
    recently_added_items = list(catalog_data["recently_added"])
    featured_catalog = list(catalog_data["featured_catalog"])

    in_progress_shows = {
        str(item.get("show_title") or "")
        for item in continue_items
        if item.get("kind") == "tv" and item.get("show_title")
    }
    up_next_items = _up_next_tv_episodes(conn, user_id, in_progress_shows, limit=6)

    # Batch user-state lookup across all dashboard media lists in a single query.
    all_dashboard_items = continue_items + recent_items + new_movie_items + recently_added_items + featured_catalog + up_next_items
    all_media_ids = [int(item["id"]) for item in all_dashboard_items if item.get("id")]
    if all_media_ids:
        states = media_state_rows(conn, user_id, all_media_ids)
        for item in all_dashboard_items:
            mid = item.get("id")
            if mid:
                apply_user_media_state(item, states.get(int(mid)))
                if item in continue_items or item in recent_items:
                    _enrich_progress_metrics(item)

    # Build cinematic Hero featured carousel: prioritize active/in-progress video items, then curated catalog picks.
    featured_items: list[dict[str, Any]] = []
    seen_hero_ids: set[int] = set()
    hero_video_candidates = [
        item for item in ([now_playing] if now_playing else []) + continue_items
        if item and item.get("id") and item.get("kind") != "music"
    ]
    hero_ids_needing_detail = [int(item["id"]) for item in hero_video_candidates[:2] if int(item["id"]) not in seen_hero_ids]
    hero_details_by_id: dict[int, dict[str, Any]] = {}
    if hero_ids_needing_detail:
        placeholders = ", ".join("?" for _ in hero_ids_needing_detail)
        detail_rows = conn.execute(
            f"SELECT {media_featured_projection()} FROM media WHERE id IN ({placeholders})",
            hero_ids_needing_detail,
        ).fetchall()
        for detail in media_rows_to_dicts(detail_rows):
            hero_details_by_id[int(detail["id"])] = detail
    for candidate in hero_video_candidates[:2]:
        mid = int(candidate["id"])
        if mid in seen_hero_ids:
            continue
        seen_hero_ids.add(mid)
        enriched = {**(hero_details_by_id.get(mid) or {}), **candidate}
        _enrich_progress_metrics(enriched)
        enriched["hero_reason"] = "continue"
        featured_items.append(enriched)
    for pick in featured_catalog:
        mid = int(pick["id"])
        if mid in seen_hero_ids:
            continue
        seen_hero_ids.add(mid)
        enriched = dict(pick)
        enriched["hero_reason"] = "featured"
        featured_items.append(enriched)
        if len(featured_items) >= 5:
            break

    continue_listening = [item for item in recent_items if item.get("kind") == "music"][:4]
    return {
        "stats": {
            "media": catalog_data["media_stats"],
            "storage": catalog_data["storage_stats"],
            "completed": completed,
        },
        "featured": featured_items,
        "continue_watching": continue_items,
        "up_next": up_next_items,
        "continue_listening": continue_listening,
        "recently_watched": recent_items,
        "new_movies": new_movie_items,
        "recently_added": recently_added_items,
        "featured_series": catalog_data["featured_series"],
        "recent_albums": catalog_data["recent_albums"],
        "lists": user_lists_with_items(conn, user_id),
        "now_playing": now_playing,
        "resume_items": recent_items,
        "current_playback": now_playing,
        "ai_enabled": settings.ai_enabled,
        "catalog_revision": revision,
    }


@app.get("/api/playback/current")
def get_current_playback(user: User, conn: Db) -> dict[str, Any]:
    return {"item": current_playback(conn, int(user["id"]))}


@app.get("/api/lists")
def get_lists(user: User, conn: Db) -> dict[str, Any]:
    return {"items": user_lists_with_items(conn, int(user["id"]))}


@app.get("/api/lists/memberships")
def get_list_memberships(
    user: User,
    conn: Db,
    item_type: str = "media",
    media_id: int | None = None,
    show_title: str | None = None,
) -> dict[str, Any]:
    rows = list_membership_rows(conn, int(user["id"]), item_type, media_id=media_id, show_title=show_title)
    return {"items": rows_to_dicts(rows)}


@app.post("/api/lists")
def create_list(payload: UserListRequest, user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    ensure_default_user_lists(conn, user_id)
    name = clean_list_name(payload.name)
    kind = clean_list_kind(payload.kind)
    now = utcnow()
    try:
        cur = conn.execute(
            """
            INSERT INTO user_lists (user_id, name, kind, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, name, kind, now, now),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="List already exists") from None
    create_notification(
        conn,
        user_id,
        "list_created",
        f"Created {name}",
        f"{kind.title()} list",
        {"list_id": cur.lastrowid, "list_kind": kind},
    )
    conn.commit()
    row = get_user_list(conn, user_id, int(cur.lastrowid))
    return serialize_user_list(conn, row, preview_limit=6)


@app.get("/api/lists/{list_id}")
def get_list(list_id: int, user: User, conn: Db, limit: int = Query(200, ge=1, le=500)) -> dict[str, Any]:
    row = get_user_list(conn, int(user["id"]), list_id)
    return serialize_user_list(conn, row, preview_limit=limit)


@app.delete("/api/lists/{list_id}")
def delete_list(list_id: int, user: User, conn: Db) -> dict[str, str]:
    user_id = int(user["id"])
    row = get_user_list(conn, user_id, list_id)
    if is_default_user_list(row):
        raise HTTPException(status_code=400, detail="Default lists cannot be deleted")
    list_name = row["name"]
    list_kind = row["kind"]
    cur = conn.execute("DELETE FROM user_lists WHERE id = ? AND user_id = ?", (list_id, user_id))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="List not found")
    create_notification(
        conn,
        user_id,
        "list_deleted",
        f"Deleted {list_name}",
        f"{list_kind.title()} list",
        {"list_kind": list_kind},
    )
    conn.commit()
    return {"status": "ok"}


@app.post("/api/lists/{list_id}/items")
def add_list_item(list_id: int, payload: UserListItemRequest, user: User, conn: Db) -> dict[str, Any]:
    user_id = int(user["id"])
    get_user_list(conn, user_id, list_id)
    item_type = payload.item_type.strip().lower()
    now = utcnow()
    if item_type == "media":
        if payload.media_id is None:
            raise HTTPException(status_code=400, detail="media_id is required")
        media_row = conn.execute("SELECT title FROM media WHERE id = ?", (payload.media_id,)).fetchone()
        if not media_row:
            raise HTTPException(status_code=404, detail="Media not found")
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO user_list_items (list_id, item_type, media_id, created_at)
            VALUES (?, 'media', ?, ?)
            """,
            (list_id, payload.media_id, now),
        )
        params: tuple[Any, ...] = (list_id, payload.media_id)
        condition = "i.list_id = ? AND i.item_type = 'media' AND i.media_id = ?"
        item_title = media_row["title"]
    elif item_type == "series":
        show_title = clean_list_name(payload.show_title or "")
        if not conn.execute(
            "SELECT 1 FROM media WHERE kind = 'tv' AND show_title = ? LIMIT 1",
            (show_title,),
        ).fetchone():
            raise HTTPException(status_code=404, detail="Series not found")
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO user_list_items (list_id, item_type, show_title, created_at)
            VALUES (?, 'series', ?, ?)
            """,
            (list_id, show_title, now),
        )
        params = (list_id, show_title)
        condition = "i.list_id = ? AND i.item_type = 'series' AND i.show_title = ?"
        item_title = show_title
    else:
        raise HTTPException(status_code=400, detail="Unsupported list item type")
    list_row = get_user_list(conn, user_id, list_id)
    if cur.rowcount:
        create_notification(
            conn,
            user_id,
            "list_item_added",
            f"Added to {list_row['name']}",
            item_title,
            {"list_id": list_id, "item_type": item_type, "media_id": payload.media_id, "show_title": payload.show_title},
        )
    conn.execute("UPDATE user_lists SET updated_at = ? WHERE id = ?", (now, list_id))
    conn.commit()
    row = conn.execute(f"{LIST_ITEM_SELECT} WHERE {condition}", params).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="List item not found")
    list_row = get_user_list(conn, user_id, list_id)
    return {
        "status": "ok",
        "item": serialize_list_item(conn, row),
        "list": serialize_user_list(conn, list_row, preview_limit=6),
    }


@app.delete("/api/lists/{list_id}/items/{item_id}")
def remove_list_item(list_id: int, item_id: int, user: User, conn: Db) -> dict[str, Any]:
    list_row = get_user_list(conn, int(user["id"]), list_id)
    item_row = conn.execute(f"{LIST_ITEM_SELECT} WHERE i.list_id = ? AND i.id = ?", (list_id, item_id)).fetchone()
    if not item_row:
        raise HTTPException(status_code=404, detail="List item not found")
    item = serialize_list_item(conn, item_row)
    item_title = item.get("series", {}).get("show_title") if item.get("item_type") == "series" else (item.get("media") or {}).get("title")
    cur = conn.execute("DELETE FROM user_list_items WHERE list_id = ? AND id = ?", (list_id, item_id))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="List item not found")
    create_notification(
        conn,
        int(user["id"]),
        "list_item_removed",
        f"Removed from {list_row['name']}",
        item_title,
        {"list_id": list_id, "item_id": item_id},
    )
    conn.execute("UPDATE user_lists SET updated_at = ? WHERE id = ?", (utcnow(), list_id))
    conn.commit()
    list_row = get_user_list(conn, int(user["id"]), list_id)
    return {
        "status": "ok",
        "item": item,
        "list": serialize_user_list(conn, list_row, preview_limit=6),
    }


def counter_rows(counter: Counter[str], limit: int = 100) -> list[dict[str, Any]]:
    return [
        {"name": name, "count": count}
        for name, count in sorted(counter.items(), key=lambda item: (-item[1], item[0].lower()))[:limit]
    ]


@app.get("/api/catalog")
def catalog(user: User, conn: Db) -> dict[str, Any]:
    def load_catalog() -> dict[str, Any]:
        rows = conn.execute(
            """
            SELECT kind,
                   library,
                   year,
                   content_rating,
                   source,
                   genres,
                   tags,
                   collections,
                   show_title,
                   artist,
                   album
              FROM media
             WHERE duplicate_of_id IS NULL
            """
        ).fetchall()
        items = media_rows_to_dicts(rows)
        kinds: Counter[str] = Counter()
        libraries: Counter[str] = Counter()
        years: Counter[str] = Counter()
        content_ratings: Counter[str] = Counter()
        sources: Counter[str] = Counter()
        genres: Counter[str] = Counter()
        tags: Counter[str] = Counter()
        collections: Counter[str] = Counter()
        shows: Counter[str] = Counter()
        artists: Counter[str] = Counter()
        albums: Counter[str] = Counter()
        for item in items:
            kinds.update([item["kind"]])
            libraries.update([item["library"]])
            if item.get("year"):
                years.update([str(item["year"])])
            if item.get("content_rating"):
                content_ratings.update([item["content_rating"]])
            if item.get("source"):
                sources.update([item["source"]])
            genres.update(item.get("genres") or [])
            tags.update(item.get("tags") or [])
            collections.update(item.get("collections") or [])
            if item.get("show_title"):
                shows.update([item["show_title"]])
            if item.get("artist"):
                artists.update([item["artist"]])
            if item.get("album"):
                albums.update([item["album"]])
        return {
            "total": len(items),
            "kinds": counter_rows(kinds),
            "libraries": counter_rows(libraries),
            "years": counter_rows(years),
            "content_ratings": counter_rows(content_ratings),
            "sources": counter_rows(sources),
            "genres": counter_rows(genres),
            "tags": counter_rows(tags),
            "collections": counter_rows(collections),
            "shows": counter_rows(shows),
            "artists": counter_rows(artists),
            "albums": counter_rows(albums),
        }

    revision, result = cached_catalog_value(conn, ("catalog",), load_catalog)
    result["catalog_revision"] = revision
    return result


@app.get("/api/catalog/revision")
def get_catalog_revision(response: Response, user: User, conn: Db) -> dict[str, int]:
    response.headers["Cache-Control"] = "no-store"
    return {"catalog_revision": catalog_revision(conn)}


@app.get("/api/albums")
def list_albums(
    user: User,
    conn: Db,
    q: str | None = None,
    limit: int = Query(120, ge=1, le=500),
    offset: int = Query(0, ge=0),
    sort: str = Query("artist_asc"),
) -> dict[str, Any]:
    clauses = ["m.kind = 'music'", "m.duplicate_of_id IS NULL"]
    params: list[Any] = []
    if q:
        clauses.append("(a.title LIKE ? OR a.artist LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like])
    where = " AND ".join(clauses)
    sort_key = sort if sort in ALBUM_SORT_ORDERS else "artist_asc"
    order_by = ALBUM_SORT_ORDERS[sort_key]
    def load_page() -> dict[str, Any]:
        total = conn.execute(
            f"""
            SELECT COUNT(DISTINCT a.id) AS count
              FROM albums a
              JOIN media m ON m.album_id = a.id
             WHERE {where}
            """,
            params,
        ).fetchone()["count"]
        rows = conn.execute(
            f"""
            SELECT a.id,
                   a.artist,
                   a.title AS album,
                   a.folder_key,
                   COUNT(m.id) AS track_count,
                   COALESCE(a.year, MIN(m.year)) AS year,
                   COALESCE(a.year, MIN(m.year)) AS display_year,
                   a.folder_title,
                   COALESCE(a.art_media_id, MIN(CASE WHEN m.art_path IS NOT NULL THEN m.id END), MIN(m.id)) AS art_media_id,
                   MIN(m.sort_title) AS first_sort_title,
                   MIN(m.added_at) AS earliest_added_at,
                   MAX(m.added_at) AS latest_added_at
              FROM albums a
              JOIN media m ON m.album_id = a.id
             WHERE {where}
             GROUP BY a.id
             ORDER BY {order_by}
             LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        return {"items": rows_to_dicts(rows), "total": int(total or 0)}

    revision, page = cached_catalog_value(conn, ("albums", q, limit, offset, sort_key), load_page)
    return {
        "items": page["items"],
        "total": page["total"],
        "limit": limit,
        "offset": offset,
        "sort": sort_key,
        "catalog_revision": revision,
    }


@app.get("/api/albums/detail")
def get_album(
    user: User,
    conn: Db,
    album_id: int | None = Query(None, ge=1),
    artist: str | None = None,
    album: str | None = None,
    folder_key: str | None = None,
) -> dict[str, Any]:
    album_row: sqlite3.Row | None = None
    rows: list[sqlite3.Row] = []
    if album_id is not None:
        album_row = conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
        if album_row:
            rows = conn.execute(
                """
                SELECT *
                  FROM media
                 WHERE kind = 'music'
                   AND duplicate_of_id IS NULL
                   AND album_id = ?
                 ORDER BY sort_title, title
                """,
                (album_id,),
            ).fetchall()
        if not album_row or not rows:
            if album is None or artist is None:
                raise HTTPException(status_code=404, detail="Album not found")
            album_row = None
            album_id = None
            folder_key = None
    if album_id is None:
        if album is None or artist is None:
            raise HTTPException(status_code=422, detail="album_id or artist and album are required")
        clauses = [
            "kind = 'music'",
            "duplicate_of_id IS NULL",
            "album = ?",
            "(artist = ? OR (artist IS NULL AND ? = ''))",
        ]
        params: list[Any] = [album, artist, artist]
        if folder_key is not None:
            clauses.append("COALESCE(parent_title, '') = ?")
            params.append(folder_key)
        rows = conn.execute(
            f"""
            SELECT *
              FROM media
             WHERE {' AND '.join(clauses)}
             ORDER BY sort_title, title
            """,
            params,
        ).fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail="Album not found")
    tracks = sorted(media_rows_to_dicts(rows), key=music_track_order)
    tracks = annotate_media_items_with_user_state(conn, int(user["id"]), tracks)
    for track in tracks:
        track["disc_number"] = music_disc_number_from_path(track.get("path"))
        track.pop("media_probe", None)
        track.pop("processing_plan", None)
    album_data = row_to_dict(album_row) if album_row else None
    art_media_id = (album_data or {}).get("art_media_id") or next((track["id"] for track in tracks if track.get("art_path")), tracks[0]["id"])
    year = next((track.get("year") for track in tracks if track.get("year")), None)
    disc_numbers = {track.get("disc_number") for track in tracks if track.get("disc_number")}
    total_duration_seconds = round(sum(float(track.get("duration_seconds") or 0) for track in tracks), 1)
    genre_seen: set[str] = set()
    album_genres: list[str] = []
    for track in tracks:
        for genre in track.get("genres") or []:
            key = str(genre).strip().lower()
            if key and key not in genre_seen:
                genre_seen.add(key)
                album_genres.append(str(genre).strip())
    display_album = str((album_data or {}).get("title") or album or tracks[0].get("album") or "")
    display_artist = str((album_data or {}).get("artist") or tracks[0].get("artist") or artist or "")
    return {
        "id": album_id or tracks[0].get("album_id"),
        "artist": display_artist,
        "album": display_album,
        "year": (album_data or {}).get("year") or year,
        "folder_key": (album_data or {}).get("folder_key") or (folder_key if folder_key is not None else ""),
        "folder_title": (album_data or {}).get("folder_title")
        or next((track.get("parent_title") for track in tracks if track.get("parent_title") and track.get("parent_title") != display_album), None),
        "disc_count": len(disc_numbers) or 1,
        "track_count": len(tracks),
        "total_duration_seconds": total_duration_seconds,
        "genres": album_genres[:4],
        "art_media_id": art_media_id,
        "tracks": tracks,
    }


@app.get("/api/series")
def list_series(
    user: User,
    conn: Db,
    q: str | None = None,
    limit: int = Query(80, ge=1, le=500),
    offset: int = Query(0, ge=0),
    sort: str = Query("title_asc"),
) -> dict[str, Any]:
    clauses = ["kind = 'tv'", "duplicate_of_id IS NULL", "show_title IS NOT NULL", "show_title != ''"]
    params: list[Any] = []
    if q:
        clauses.append("show_title LIKE ?")
        params.append(f"%{q}%")
    where = " AND ".join(clauses)
    sort_key = sort if sort in SERIES_SORT_ORDERS else "title_asc"
    order_by = SERIES_SORT_ORDERS[sort_key]
    def load_page() -> dict[str, Any]:
        total = conn.execute(
            f"""
            SELECT COUNT(*) AS count
              FROM (
                SELECT show_title
                  FROM media
                 WHERE {where}
                 GROUP BY show_title
              )
            """,
            params,
        ).fetchone()["count"]
        rows = conn.execute(
            f"""
            SELECT show_title,
                   COUNT(*) AS episode_count,
                   COUNT(DISTINCT COALESCE(season_number, 0)) AS season_count,
                   MIN(year) AS first_year,
                   MAX(year) AS last_year,
                   AVG(COALESCE(audience_rating, rating)) AS avg_rating,
                   MIN(added_at) AS earliest_added_at,
                   MAX(added_at) AS latest_added_at,
                   MAX(COALESCE(playback_optimization_candidate, 0)) AS playback_optimization_candidate,
                   COALESCE(MIN(CASE WHEN art_path IS NOT NULL THEN id END), MIN(id)) AS art_media_id
              FROM media
             WHERE {where}
             GROUP BY show_title
             ORDER BY {order_by}
             LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        return {"items": rows_to_dicts(rows), "total": int(total or 0)}

    revision, page = cached_catalog_value(conn, ("series", q, limit, offset, sort_key), load_page)
    items = attach_series_playback_conversion_state(conn, page["items"])
    return {
        "items": items,
        "total": page["total"],
        "limit": limit,
        "offset": offset,
        "sort": sort_key,
        "catalog_revision": revision,
    }


@app.get("/api/series/{show_title:path}")
def get_series(show_title: str, user: User, conn: Db) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT *
         FROM media
         WHERE kind = 'tv'
           AND duplicate_of_id IS NULL
           AND show_title IS NOT NULL
           AND show_title != ''
           AND show_title = ?
         ORDER BY COALESCE(season_number, 0), COALESCE(episode_number, 0), sort_title
        """,
        (show_title,),
    ).fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail="Series not found")
    items = annotate_media_items_with_user_state(conn, int(user["id"]), media_rows_to_dicts(rows))
    for item in items:
        item.pop("media_probe", None)
        item.pop("processing_plan", None)
        _enrich_progress_metrics(item)
    watched_items = [item for item in items if item.get("last_watched_at")]
    last_watched_episode = max(
        watched_items,
        key=lambda item: str(item.get("last_watched_at") or ""),
        default=None,
    )
    watched_episode_count = sum(1 for item in items if item.get("progress_completed") or item.get("user_seen"))
    ordered_for_next = sorted(
        items,
        key=lambda ep: (
            1 if int(ep.get("season_number") or 0) == 0 else 0,
            int(ep.get("season_number") or 0),
            int(ep.get("episode_number") or 0),
            int(ep.get("id") or 0),
        ),
    )
    next_episode: dict[str, Any] | None = None
    if last_watched_episode and not last_watched_episode.get("progress_completed"):
        next_episode = last_watched_episode
    elif last_watched_episode:
        try:
            idx = next(i for i, ep in enumerate(ordered_for_next) if int(ep["id"]) == int(last_watched_episode["id"]))
            next_episode = next(
                (ep for ep in ordered_for_next[idx + 1 :] if not ep.get("progress_completed")),
                None,
            )
        except StopIteration:
            next_episode = None
    if next_episode is None:
        next_episode = next((ep for ep in ordered_for_next if not ep.get("progress_completed")), ordered_for_next[0] if ordered_for_next else None)

    next_episode_code = None
    if next_episode:
        s_num = next_episode.get("season_number")
        e_num = next_episode.get("episode_number")
        if s_num is not None and e_num is not None:
            next_episode_code = f"S{int(s_num):02d}E{int(e_num):02d}"

    seasons: dict[int, list[dict[str, Any]]] = defaultdict(list)
    years: list[int] = []
    ratings: list[float] = []
    genres_seen: set[str] = set()
    series_genres: list[str] = []
    series_summary_text: str | None = None
    for item in items:
        seasons[int(item.get("season_number") or 0)].append(item)
        if item.get("year"):
            years.append(int(item["year"]))
        score = item.get("audience_rating") or item.get("rating")
        if score:
            ratings.append(float(score))
        if not series_summary_text and item.get("summary"):
            series_summary_text = str(item["summary"])
        for genre in item.get("genres") or []:
            g_key = str(genre).strip().lower()
            if g_key and g_key not in genres_seen:
                genres_seen.add(g_key)
                series_genres.append(str(genre).strip())
    art_media_id = next((item["id"] for item in items if item.get("art_path")), items[0]["id"])
    return {
        "show_title": show_title,
        "season_count": len(seasons),
        "episode_count": len(items),
        "watched_episode_count": watched_episode_count,
        "first_year": min(years) if years else None,
        "last_year": max(years) if years else None,
        "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "genres": series_genres[:5],
        "summary": series_summary_text,
        "art_media_id": art_media_id,
        "last_watched_episode_id": last_watched_episode.get("id") if last_watched_episode else None,
        "next_episode_id": next_episode.get("id") if next_episode else None,
        "next_episode_code": next_episode_code,
        "next_episode_title": (next_episode.get("episode_title") or next_episode.get("title")) if next_episode else None,
        "next_episode_resuming": bool(next_episode and float(next_episode.get("progress_seconds") or 0) > 20 and not next_episode.get("progress_completed")),
        "playback_optimization_candidate": 1 if any(int(item.get("playback_optimization_candidate") or 0) for item in items) else 0,
        "playback_conversion": aggregate_playback_conversion_state(items),
        "seasons": [
            {"season_number": season_number, "episodes": episodes}
            for season_number, episodes in sorted(seasons.items())
        ],
    }


@app.post("/api/media/tags/backfill")
def backfill_media_tags(user: User, conn: Db) -> dict[str, Any]:
    updated = backfill_existing_movie_tags(conn)
    conn.commit()
    return {"status": "ok", "updated": updated}


@app.get("/api/media/{media_id}")
def get_media(media_id: int, user: User, conn: Db) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    item = media_item_to_dict(row) or {}
    apply_user_media_state(item, media_state_rows(conn, int(user["id"]), [media_id]).get(media_id))
    needs_audio_probe = item.get("kind") != "music" and row["audio_tracks"] is None
    if item.get("duration_seconds") is None or needs_audio_probe:
        updates = probe_media(Path(item["path"]))
        if updates:
            audio_tracks_value = encode_media_value("audio_tracks", updates.get("audio_tracks")) if "audio_tracks" in updates else None
            candidate_item = {**item, **updates}
            optimization_reason = playback_optimization_reason(candidate_item)
            conn.execute(
                """
                UPDATE media
                   SET duration_seconds = COALESCE(?, duration_seconds),
                       width = COALESCE(?, width),
                       height = COALESCE(?, height),
                       audio_tracks = COALESCE(?, audio_tracks),
                       playback_optimization_candidate = ?,
                       playback_optimization_reason = ?,
                       playback_optimized_at = CASE WHEN ? = 1 THEN playback_optimized_at ELSE NULL END,
                       updated_at = ?
                 WHERE id = ?
                """,
                (
                    updates.get("duration_seconds"),
                    updates.get("width"),
                    updates.get("height"),
                    audio_tracks_value,
                    1 if optimization_reason else 0,
                    optimization_reason,
                    1 if optimization_reason else 0,
                    utcnow(),
                    media_id,
                ),
            )
            conn.commit()
            item.update(updates)
            item["playback_optimization_candidate"] = 1 if optimization_reason else 0
            item["playback_optimization_reason"] = optimization_reason
            if not optimization_reason:
                item["playback_optimized_at"] = None
    apply_playback_conversion_state(item)
    item.pop("media_probe", None)
    item.pop("processing_plan", None)
    return item


@app.patch("/api/media/{media_id}/tags")
def update_media_tags(media_id: int, payload: MediaTagsRequest, user: User, conn: Db) -> dict[str, Any]:
    if not conn.execute("SELECT id FROM media WHERE id = ?", (media_id,)).fetchone():
        raise HTTPException(status_code=404, detail="Media not found")
    genres = clean_label_list(payload.genres)
    tags = clean_label_list(payload.tags)
    conn.execute(
        """
        UPDATE media
           SET genres = ?,
               tags = ?,
               updated_at = ?
         WHERE id = ?
        """,
        (
            encode_media_value("genres", genres),
            encode_media_value("tags", tags),
            utcnow(),
            media_id,
        ),
    )
    conn.commit()
    return get_media(media_id, user, conn)


@app.get("/api/media/{media_id}/progress")
def get_progress(media_id: int, user: User, conn: Db) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM user_media_progress WHERE user_id = ? AND media_id = ?",
        (int(user["id"]), media_id),
    ).fetchone()
    return row_to_dict(row) or {
        "user_id": int(user["id"]),
        "media_id": media_id,
        "position_seconds": 0,
        "duration_seconds": None,
        "completed": 0,
        "user_rating": None,
        "seen_at": None,
    }


@app.post("/api/media/{media_id}/progress")
def save_progress_beacon(media_id: int, payload: ProgressUpdate, user: User, conn: Db) -> dict[str, Any]:
    return save_progress(media_id, payload, user, conn)


@app.put("/api/media/{media_id}/progress")
def save_progress(media_id: int, payload: ProgressUpdate, user: User, conn: Db) -> dict[str, Any]:
    if not conn.execute("SELECT id FROM media WHERE id = ?", (media_id,)).fetchone():
        raise HTTPException(status_code=404, detail="Media not found")
    user_id = int(user["id"])
    now = utcnow()
    duration = payload.duration_seconds
    completed = bool(payload.completed)
    explicit_stop = payload.event in {"stop", "closed", "close"}
    if payload.event == "ended":
        completed = True
    elif duration and duration > 0 and payload.position_seconds >= duration * 0.92:
        completed = True
    seen_at = now if completed else None
    increments_play = payload.event in {"start", "resume"}
    conn.execute(
        """
        INSERT INTO user_media_progress (
          user_id, media_id, position_seconds, duration_seconds, completed,
          user_rating, seen_at, play_count, first_started_at, last_watched_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, media_id) DO UPDATE SET
          position_seconds = excluded.position_seconds,
          duration_seconds = COALESCE(excluded.duration_seconds, user_media_progress.duration_seconds),
          completed = excluded.completed,
          seen_at = CASE
            WHEN excluded.completed = 1 THEN COALESCE(user_media_progress.seen_at, excluded.seen_at)
            ELSE user_media_progress.seen_at
          END,
          play_count = user_media_progress.play_count + ?,
          last_watched_at = excluded.last_watched_at,
          updated_at = excluded.updated_at
        """,
        (
            user_id,
            media_id,
            payload.position_seconds,
            duration,
            int(completed),
            seen_at,
            1 if increments_play else 0,
            now,
            now,
            now,
            1 if increments_play else 0,
        ),
    )
    if completed or explicit_stop:
        conn.execute(
            "DELETE FROM user_playback_state WHERE user_id = ? AND media_id = ?",
            (user_id, media_id),
        )
    else:
        playback_status = "paused" if payload.event == "pause" else "active"
        conn.execute(
            """
            INSERT INTO user_playback_state (
              user_id, media_id, position_seconds, duration_seconds, status, started_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
              media_id = excluded.media_id,
              position_seconds = excluded.position_seconds,
              duration_seconds = COALESCE(excluded.duration_seconds, user_playback_state.duration_seconds),
              status = excluded.status,
              updated_at = excluded.updated_at
            """,
            (
                user_id,
                media_id,
                payload.position_seconds,
                duration,
                playback_status,
                now,
                now,
            ),
        )
    conn.execute(
        """
        INSERT INTO user_watch_events (user_id, media_id, event, position_seconds, duration_seconds, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (user_id, media_id, payload.event, payload.position_seconds, duration, now),
    )
    conn.commit()
    return get_progress(media_id, user, conn)


def update_media_preference_value(
    conn: sqlite3.Connection,
    user_id: int,
    media_id: int,
    payload: MediaPreferenceRequest,
) -> dict[str, Any]:
    media_row = conn.execute("SELECT id, duration_seconds FROM media WHERE id = ?", (media_id,)).fetchone()
    if not media_row:
        raise HTTPException(status_code=404, detail="Media not found")
    fields = payload_field_names(payload)
    if not fields:
        return get_progress(media_id, {"id": user_id}, conn)
    existing = conn.execute(
        "SELECT * FROM user_media_progress WHERE user_id = ? AND media_id = ?",
        (user_id, media_id),
    ).fetchone()
    now = utcnow()
    position = float(existing["position_seconds"] if existing else 0)
    duration = existing["duration_seconds"] if existing and existing["duration_seconds"] is not None else media_row["duration_seconds"]
    completed = int(existing["completed"] if existing else 0)
    seen_at = existing["seen_at"] if existing else None
    rating = existing["user_rating"] if existing else None
    if "rating" in fields:
        rating = payload.rating
    if "seen" in fields and payload.seen is not None:
        completed = 1 if payload.seen else 0
        seen_at = now if payload.seen else None
        if payload.seen and duration:
            position = float(duration)
    if existing:
        conn.execute(
            """
            UPDATE user_media_progress
               SET position_seconds = ?,
                   duration_seconds = COALESCE(?, duration_seconds),
                   completed = ?,
                   user_rating = ?,
                   seen_at = ?,
                   last_watched_at = CASE WHEN ? = 1 THEN ? ELSE last_watched_at END,
                   updated_at = ?
             WHERE user_id = ?
               AND media_id = ?
            """,
            (position, duration, completed, rating, seen_at, completed, now, now, user_id, media_id),
        )
    else:
        conn.execute(
            """
            INSERT INTO user_media_progress (
              user_id, media_id, position_seconds, duration_seconds, completed,
              user_rating, seen_at, play_count, first_started_at, last_watched_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (user_id, media_id, position, duration, completed, rating, seen_at, now, now, now),
        )
    if completed:
        conn.execute("DELETE FROM user_playback_state WHERE user_id = ? AND media_id = ?", (user_id, media_id))
    conn.commit()
    return get_progress(media_id, {"id": user_id}, conn)


@app.put("/api/media/{media_id}/preference")
def update_media_preference(
    media_id: int,
    payload: MediaPreferenceRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    return update_media_preference_value(conn, int(user["id"]), media_id, payload)


@app.get("/api/media/{media_id}/download")
def download_media(media_id: int, user: User, conn: Db) -> Response:
    row = conn.execute("SELECT path FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    path = Path(row["path"])
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        path,
        media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        filename=path.name,
    )


@app.get("/api/media/{media_id}/art")
def media_art(media_id: int, request: Request, user: User, conn: Db) -> Response:
    row = conn.execute("SELECT art_path, hls_version FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    cache_control = (
        "private, max-age=31536000, immutable"
        if request.query_params.get("v")
        else "private, max-age=86400, stale-while-revalidate=604800"
    )
    if row["art_path"]:
        imported_art = Path(row["art_path"])
        if imported_art.exists():
            return FileResponse(
                imported_art,
                media_type=mimetypes.guess_type(imported_art.name)[0] or "image/jpeg",
                headers={"Cache-Control": cache_control},
            )
    # Browsing only serves saved artwork. FFmpeg belongs to conversion workers.
    candidates: list[Path | None] = []
    if row["hls_version"]:
        candidates.append(hls.version_dir(media_id, str(row["hls_version"])) / "thumbnail.jpg")
    candidates.append(hls.thumbnail_path(media_id))
    candidates.append(settings.art_dir / f"{media_id}-thumb.jpg")
    for art_path in candidates:
        if art_path and art_path.is_file():
            return FileResponse(art_path, media_type="image/jpeg", headers={"Cache-Control": cache_control})
    return PlainTextResponse("", status_code=204, headers={"Cache-Control": "private, max-age=300"})



def embedded_subtitle_items(row: sqlite3.Row | dict[str, Any] | None) -> list[dict[str, Any]]:
    media = media_item_to_dict(row) or {}
    tracks = media.get("subtitle_tracks") if isinstance(media.get("subtitle_tracks"), list) else []
    items: list[dict[str, Any]] = []
    hls_track_index = 0
    for fallback_index, value in enumerate(tracks):
        if not isinstance(value, dict):
            continue
        track = dict(value)
        try:
            track_index = max(0, int(track.get("index", fallback_index)))
        except (TypeError, ValueError):
            track_index = fallback_index
        codec = str(track.get("codec") or "unknown").strip().lower()
        inferred_kind = (
            "text"
            if codec in HLS_TEXT_SUBTITLE_CODECS
            else "image"
            if codec in HLS_IMAGE_SUBTITLE_CODECS
            else "unsupported"
        )
        kind = inferred_kind
        playable = kind == "text"
        item = {
            **track,
            "id": f"embedded:{track_index}",
            "index": track_index,
            "codec": codec,
            "format": codec,
            "kind": kind,
            "source": "embedded",
            "embedded": True,
            "playable": playable,
            "hls_track_index": hls_track_index if playable else None,
        }
        if playable:
            hls_track_index += 1
        items.append(item)
    return items


@app.get("/api/media/{media_id}/subtitles")
def list_subtitles(media_id: int, user: User, conn: Db) -> dict[str, Any]:
    media = conn.execute("SELECT subtitle_tracks FROM media WHERE id = ?", (media_id,)).fetchone()
    rows = conn.execute(
        "SELECT * FROM subtitles WHERE media_id = ? ORDER BY language, label", (media_id,)
    ).fetchall()
    return {"items": rows_to_dicts(rows), "embedded_items": embedded_subtitle_items(media)}


@app.get("/api/media/{media_id}/subtitles/{subtitle_id}/content")
def get_subtitle(
    media_id: int,
    subtitle_id: int,
    user: User,
    conn: Db,
    offset_seconds: float = Query(0, ge=0),
) -> Response:
    row = conn.execute(
        "SELECT * FROM subtitles WHERE id = ? AND media_id = ?", (subtitle_id, media_id)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Subtitle not found")
    subtitle_path = Path(row["path"])
    if not subtitle_path.is_file():
        raise HTTPException(status_code=404, detail="Subtitle file not found")
    body, media_type = subtitle_body(subtitle_path, offset_seconds=offset_seconds)
    return PlainTextResponse(body, media_type=media_type)


@app.get("/api/media/{media_id}/subtitles/search")
async def search_subtitles(
    media_id: int,
    user: User,
    conn: Db,
    languages: str | None = None,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    item = media_item_to_dict(row) or {}
    if item.get("kind") == "music":
        return {"items": [], "providers": subtitle_providers.status(), "errors": []}
    langs = [part.strip() for part in (languages or ",".join(settings.subtitle_language_list)).split(",") if part.strip()]
    return await subtitle_providers.search(item, langs)


@app.post("/api/media/{media_id}/subtitles/download")
async def download_subtitle(
    media_id: int,
    payload: SubtitleDownloadRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    row = conn.execute("SELECT title FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    try:
        subtitle = await subtitle_providers.download(payload.provider, str(payload.file_id))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    target_dir = settings.managed_subtitles_dir / str(media_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_lang = "".join(ch for ch in payload.language.lower() if ch.isalnum() or ch in {"-", "_"})
    safe_id = "".join(ch for ch in str(payload.file_id) if ch.isalnum() or ch in {"-", "_"})[-48:] or "download"
    subtitle_path = target_dir / f"{media_id}.{safe_lang or 'und'}.{payload.provider}.{safe_id}.{subtitle.extension}"
    subtitle_path.write_bytes(subtitle.body)
    subtitle_id = upsert_subtitle(conn, media_id, subtitle_path, source=payload.provider, language=safe_lang or "und")
    if payload.release:
        release_label = re.sub(r"\s+", " ", payload.release).strip()[:180]
        if release_label:
            language_label = (safe_lang or "und").upper()
            conn.execute("UPDATE subtitles SET label = ? WHERE id = ?", (f"{language_label} · {release_label}", subtitle_id))
    conn.commit()
    saved = conn.execute("SELECT * FROM subtitles WHERE id = ?", (subtitle_id,)).fetchone()
    return {"status": "ok", "path": str(subtitle_path), "subtitle": row_to_dict(saved)}


def _worker_source_identity(path: Path) -> dict[str, Any]:
    try:
        stat = path.stat()
        return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    except OSError:
        return {"size": None, "mtime_ns": None}


def _worker_sidecar_identity(path: Path) -> dict[str, Any]:
    try:
        stat = path.stat()
        return {"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    except OSError:
        return {"path": str(path), "missing": True}


def _worker_subtitle_sources(conn: sqlite3.Connection, media_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT path, language, label, format, source
          FROM subtitles
         WHERE media_id = ?
         ORDER BY language, id
        """,
        (int(media_id),),
    ).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def _worker_version_context(
    source: Path,
    subtitle_sources: list[dict[str, Any]],
    plan: dict[str, Any],
) -> dict[str, Any]:
    return {
        "source_path": str(source),
        "source_identity": _worker_source_identity(source),
        "sidecar_identity": [
            _worker_sidecar_identity(Path(str(item.get("path") or ""))) for item in subtitle_sources
        ],
        "plan": plan,
    }


@app.get("/api/workers/info")
def worker_server_info(user: User) -> dict[str, Any]:
    require_worker_token(user)
    volume_id = ensure_volume_identity(settings.transcode_dir)
    return {
        "server_version": APP_VERSION,
        "protocol_version": WORKER_PROTOCOL_VERSION,
        "volume_id": volume_id,
        "heartbeat_seconds": max(5, int(settings.worker_heartbeat_seconds)),
        "publication_volume_id": (ensure_volume_identity(settings.publication_staging_root) if settings.publication_staging_root else None),
    }


@app.post("/api/workers/register")
def register_worker(payload: WorkerRegistrationRequest, user: User, conn: Db) -> dict[str, Any]:
    require_worker_token(user)
    require_worker_protocol(payload.protocol_version)
    register_conversion_worker(
        conn,
        payload,
        status="draining" if payload.draining else "idle",
    )
    return worker_server_info(user)


@app.get("/api/admin/conversion-workers")
def admin_conversion_workers(user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    return conversion_worker_snapshot(conn)


PUBLICATION_ADMISSION_LOCK = threading.Lock()


def _warn_publication_storage_budget(admission: dict[str, Any], worker_id: str) -> None:
    global LAST_PUBLICATION_BUDGET_WARN_AT
    now = time.monotonic()
    with PUBLICATION_BUDGET_WARN_LOCK:
        if now - LAST_PUBLICATION_BUDGET_WARN_AT < PUBLICATION_BUDGET_WARN_INTERVAL_SECONDS:
            return
        LAST_PUBLICATION_BUDGET_WARN_AT = now
    free_gib = float(admission.get("free_bytes", 0)) / publication_queue.GIB
    req_gib = float(admission.get("required_free_bytes", 0)) / publication_queue.GIB
    detail = (
        f"SSD publication paused ({admission.get('reason')}): "
        f"{free_gib:.1f} GiB free on {admission.get('staging_root')} "
        f"({req_gib:.1f} GiB required). Worker {worker_id} could not claim work."
    )
    logger.warning(detail)
    emit_backend_event(
        "playback_conversion",
        "SSD publication paused: insufficient staging space",
        level="warning",
        detail=detail,
        data={"worker_id": worker_id, **admission},
    )


@app.post("/api/workers/conversions/claim")
def claim_worker_conversion(payload: WorkerClaimRequest, user: User, conn: Db) -> dict[str, Any]:
    with PUBLICATION_ADMISSION_LOCK:
        return _claim_worker_conversion(payload, user, conn)


def _claim_worker_conversion(payload: WorkerClaimRequest, user: User, conn: Db) -> dict[str, Any]:
    require_worker_token(user)
    require_worker_protocol(payload.protocol_version)
    draining = bool(conn.execute("SELECT 1 FROM conversion_worker_drains WHERE worker_id=?", (payload.worker_id,)).fetchone())
    register_conversion_worker(conn, payload, status="draining" if draining else "idle")
    if draining:
        return {"job": None, "retry_after_seconds": 5, "reason": "draining"}
    use_ssd = bool(payload.ssd_publication and settings.publication_staging_root)
    if use_ssd:
        admission = publication_queue.admission_status(settings, conn)
        if not admission["available"]:
            _warn_publication_storage_budget(admission, payload.worker_id)
            return {
                "job": None,
                "retry_after_seconds": 15,
                "reason": "publication_storage_budget",
                "publication_admission": admission,
            }
    expired = requeue_expired_jobs(conn)
    conn.commit()
    for stale in expired:
        staging_id = str(stale.get("staging_id") or "")
        remove_remote_staging_artifacts(settings.remote_processing_dir, staging_id)
    claimed = claim_next_job(
        conn,
        worker_kind="remote",
        worker_id=payload.worker_id,
        lease_seconds=settings.worker_lease_seconds,
        eligible_path_prefixes=payload.path_prefixes,
        worker_priority_order=settings.worker_priority_order,
        worker_speed_weights=settings.worker_speed_weights,
        worker_throughput_limits=settings.worker_throughput_limits,
        worker_online_seconds=max(30, settings.worker_heartbeat_seconds * 3),
        local_worker_capacity=settings.playback_conversion_workers,
    )
    if not claimed:
        touch_conversion_worker(conn, payload.worker_id, status="idle")
        return {"job": None, "retry_after_seconds": 5}
    if use_ssd:
        publication_queue.reserve(settings, conn, claimed)
    media_id = int(claimed["media_id"])
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        fail_conversion_job(
            conn,
            media_id,
            worker_id=payload.worker_id,
            lease_token=str(claimed["lease_token"]),
            error="Media row disappeared while the job was being claimed",
            retryable=False,
            max_attempts=settings.worker_max_attempts,
        )
        return {"job": None, "retry_after_seconds": 5}
    now = utcnow()
    conn.execute(
        """
        UPDATE media
           SET hls_status = 'processing', hls_error = NULL, hls_updated_at = ?, updated_at = ?
         WHERE id = ? AND hls_status != 'ready'
        """,
        (now, now, media_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    item = media_item_to_dict(row) or {}
    source = Path(str(row["path"]))
    subtitle_sources = _worker_subtitle_sources(conn, media_id)
    with PLAYBACK_CONVERSION_JOB_LOCK:
        PLAYBACK_CONVERSION_QUEUE_TOKENS.pop(media_id, None)
        PLAYBACK_CONVERSION_QUEUE_PRIORITIES.pop(media_id, None)
    playback_conversion_job_update(
        media_id,
        status="running",
        source="remote",
        detail=f"Claimed by {payload.worker_id}.",
        percent=0.0,
        error="",
    )
    touch_conversion_worker(conn, payload.worker_id, status="working")
    return {
        "job": {
            "media_id": media_id,
            "publication_mode": "ssd" if use_ssd else "direct",
            "title": playback_conversion_title(item),
            "show_title": item.get("show_title"),
            "source_path": str(source),
            "source_identity": _worker_source_identity(source),
            "probe": item.get("media_probe") if isinstance(item.get("media_probe"), dict) else None,
            "subtitle_sources": [
                {**subtitle, "identity": _worker_sidecar_identity(Path(str(subtitle.get("path") or "")))}
                for subtitle in subtitle_sources
            ],
            "lease_token": claimed["lease_token"],
            "lease_expires_at": claimed["lease_expires_at"],
            "staging_id": claimed["staging_id"],
            "heartbeat_seconds": max(5, int(settings.worker_heartbeat_seconds)),
            "protocol_version": WORKER_PROTOCOL_VERSION,
            "volume_id": ensure_volume_identity(settings.transcode_dir),
            "hls": {
                "ffmpeg_threads": max(1, int(settings.playback_ffmpeg_threads)),
                "generate_art": settings.generate_art,
                "x264_preset": settings.hls_x264_preset,
                "x264_crf": settings.hls_x264_crf,
            },
        }
    }


@app.post("/api/workers/conversions/{media_id}/heartbeat")
def heartbeat_worker_conversion(
    media_id: int,
    payload: WorkerHeartbeatRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    require_worker_token(user)
    progress = {
        key: value
        for key, value in {
            "stage": payload.stage,
            "detail": payload.detail,
            "current": payload.current,
            "total": payload.total,
            "percent": payload.percent,
        }.items()
        if value is not None
    }
    job = heartbeat_job(
        conn,
        media_id,
        worker_id=payload.worker_id,
        lease_token=payload.lease_token,
        lease_seconds=settings.worker_lease_seconds,
        progress=progress,
    )
    if not job:
        raise HTTPException(status_code=409, detail="Conversion lease is no longer valid")
    if job.get("finalizing_at"):
        progress = {**job["progress"], "detail": "Server is validating the uploaded package."}
    playback_conversion_job_update(
        media_id,
        status="running",
        source="remote",
        detail=progress.get("detail") or "Remote HLS packaging is running.",
        current=progress.get("current"),
        total=progress.get("total"),
        percent=progress.get("percent"),
        overall_percent=progress.get("percent"),
        stage=progress.get("stage"),
        error="",
    )
    touch_conversion_worker(conn, payload.worker_id, status="working")
    return {"status": "ok", "cancel_requested": bool(job.get("cancel_requested"))}


def validate_worker_publication(media_id: int, payload: WorkerCompleteRequest, conn: sqlite3.Connection):
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    source = Path(str(row["path"]))
    subtitle_sources = _worker_subtitle_sources(conn, media_id)
    plan = payload.plan
    if not isinstance(plan.get("hls"), dict) or not isinstance(plan.get("source"), dict):
        raise HTTPException(status_code=400, detail="Worker returned an invalid HLS plan")
    if str(plan["source"].get("path") or "") != str(source):
        raise HTTPException(status_code=409, detail="Worker plan does not reference the canonical source path")
    allowed_sidecars = {str(item.get("path") or "") for item in subtitle_sources}
    plan_sidecars = {
        str(item.get("path") or "")
        for item in plan["hls"].get("subtitles", [])
        if isinstance(item, dict) and item.get("sidecar")
    }
    if not plan_sidecars.issubset(allowed_sidecars):
        raise HTTPException(status_code=409, detail="Worker plan references an unknown subtitle file")
    version_context = _worker_version_context(source, subtitle_sources, plan)
    expected_version = hls.package_version(source, plan, version_context=version_context)
    if payload.version != expected_version:
        raise HTTPException(status_code=409, detail="Source or HLS plan changed while the job was running")
    return row, plan


@app.post("/api/workers/drain")
def drain_conversion_worker(payload: WorkerDrainRequest, user: User, conn: Db):
    require_worker_token(user)
    if payload.draining:
        conn.execute("INSERT OR REPLACE INTO conversion_worker_drains VALUES (?,?)", (payload.worker_id, "SSD queue rollout"))
    else:
        conn.execute("DELETE FROM conversion_worker_drains WHERE worker_id=?", (payload.worker_id,))
    conn.commit()
    return {"draining": payload.draining}


@app.get("/api/workers/publications")
def publication_status(user: User, conn: Db):
    require_worker_token(user)
    return publication_queue.queue_snapshot(conn)


@app.post("/api/workers/conversions/{media_id}/stage")
def stage_worker_conversion(media_id: int, payload: WorkerCompleteRequest, user: User, conn: Db):
    require_worker_token(user)
    if not settings.publication_staging_root:
        raise HTTPException(status_code=409, detail="SSD publication is disabled")
    validate_worker_publication(media_id, payload, conn)
    try:
        return publication_queue.enqueue(settings, conn, media_id, payload.model_dump(), hls)
    except (ValueError, RuntimeError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/workers/publications/next")
def next_staged_publication(user: User, conn: Db):
    require_worker_token(user)
    return {"job": publication_queue.next_publication(conn)}


@app.post("/api/workers/publications/{media_id}/ack")
def acknowledge_publication(media_id: int, payload: PublicationReceipt, user: User, conn: Db):
    require_worker_token(user)
    try:
        return publication_queue.acknowledge(settings, conn, media_id, payload.staging_id,
            payload.copy_seconds, payload.publish_seconds, cleanup_done=payload.ssd_cleaned)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/workers/publications/{media_id}/retry")
def retry_publication(media_id: int, payload: PublicationReceipt, user: User, conn: Db):
    require_worker_token(user)
    publication_queue.retry(conn, media_id, payload.staging_id, payload.error)
    return {"status": "queued"}


@app.post("/api/workers/conversions/{media_id}/complete")
def complete_worker_conversion(
    media_id: int,
    payload: WorkerCompleteRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    require_worker_token(user)
    if not re.fullmatch(r"[0-9a-f]{40}", payload.staging_id):
        raise HTTPException(status_code=400, detail="Invalid staging identifier")
    job = begin_finalization_job(
        conn,
        media_id,
        worker_id=payload.worker_id,
        lease_token=payload.lease_token,
        finalization_seconds=max(15 * 60, int(settings.worker_lease_seconds) * 3),
    )
    if not job or job.get("staging_id") != payload.staging_id:
        raise HTTPException(status_code=409, detail="Conversion lease or staging identifier is no longer valid")
    row, plan = validate_worker_publication(media_id, payload, conn)
    settings.remote_processing_dir.mkdir(parents=True, exist_ok=True)
    staging_root = (settings.remote_processing_dir / payload.staging_id).resolve()
    if staging_root.parent != settings.remote_processing_dir.resolve():
        raise HTTPException(status_code=400, detail="Invalid staging path")
    now = utcnow()
    conn.execute(
        "UPDATE media SET hls_status = 'validating', hls_error = NULL, hls_updated_at = ?, updated_at = ? WHERE id = ?",
        (now, now, media_id),
    )
    conn.commit()
    touch_conversion_worker(conn, payload.worker_id, status="idle")
    try:
        validation = hls.publish_staged_package(media_id, payload.version, staging_root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Staged HLS package failed validation: {exc}") from exc
    audio_tracks, subtitle_tracks, video = hls_track_metadata(plan)
    conn.execute(
        """
        UPDATE media
           SET hls_status = 'ready', hls_version = ?, hls_error = NULL, hls_updated_at = ?,
               playback_optimized_at = ?, media_probe = ?, processing_plan = ?, audio_tracks = ?,
               subtitle_tracks = ?, duration_seconds = ?, width = ?, height = ?, updated_at = ?
         WHERE id = ?
        """,
        (
            payload.version,
            now,
            now,
            encode_media_value("media_probe", payload.probe),
            encode_media_value("processing_plan", plan),
            encode_media_value("audio_tracks", audio_tracks),
            encode_media_value("subtitle_tracks", subtitle_tracks),
            plan["source"].get("duration_seconds"),
            video.get("width"),
            video.get("height"),
            now,
            media_id,
        ),
    )
    if not complete_conversion_job(
        conn,
        media_id,
        worker_id=payload.worker_id,
        lease_token=payload.lease_token,
        progress={"stage": "ready", "percent": 100.0},
        commit=False,
    ):
        conn.rollback()
        raise HTTPException(status_code=409, detail="Conversion lease expired during publication")
    if payload.worker_id == publication_queue.PUBLISHER_ID:
        # Publication owns the live lease; retain the encoder's attribution in
        # completed conversion history and keep publisher timings in the outbox.
        conn.execute("""UPDATE playback_conversion_jobs SET worker_id=(
            SELECT original_worker_id FROM publication_queue p WHERE p.media_id=playback_conversion_jobs.media_id)
            WHERE media_id=? AND EXISTS (SELECT 1 FROM publication_queue p WHERE p.media_id=playback_conversion_jobs.media_id)""", (media_id,))
    conn.commit()
    playback_conversion_job_update(
        media_id,
        status="ready",
        source="remote",
        detail="HLS playback is ready.",
        percent=100.0,
        version=payload.version,
        manifest=f"{payload.version}/master.m3u8",
        error="",
    )
    emit_backend_event(
        "playback_conversion",
        "Remote HLS package published",
        detail=f"{playback_conversion_title(media_item_to_dict(row) or {})}: {payload.version}",
        media_id=media_id,
        show_title=row["show_title"],
        data={"version": payload.version, "worker_id": payload.worker_id, "validation": validation},
    )
    return {"status": "ready", "version": payload.version, "validation": validation}


@app.post("/api/workers/conversions/{media_id}/release")
def release_worker_conversion(
    media_id: int,
    payload: WorkerReleaseRequest,
    user: User,
    conn: Db,
) -> dict[str, str]:
    require_worker_token(user)
    job = get_conversion_job(conn, media_id)
    staging_id = str(job.get("staging_id") or "") if job else ""
    if not release_conversion_job(
        conn,
        media_id,
        worker_id=payload.worker_id,
        lease_token=payload.lease_token,
        reason=payload.reason,
    ):
        raise HTTPException(status_code=409, detail="Conversion lease is no longer valid")
    remove_remote_staging_artifacts(settings.remote_processing_dir, staging_id)
    now = utcnow()
    conn.execute(
        "UPDATE media SET hls_status = 'pending', hls_error = NULL, hls_updated_at = ?, updated_at = ? WHERE id = ?",
        (now, now, media_id),
    )
    conn.commit()
    touch_conversion_worker(conn, payload.worker_id, status="draining")
    return {"status": "queued"}


@app.post("/api/workers/conversions/{media_id}/fail")
def fail_worker_conversion(
    media_id: int,
    payload: WorkerFailureRequest,
    user: User,
    conn: Db,
) -> dict[str, Any]:
    require_worker_token(user)
    job = get_conversion_job(conn, media_id)
    staging_id = str(job.get("staging_id") or "") if job else ""
    state = fail_conversion_job(
        conn,
        media_id,
        worker_id=payload.worker_id,
        lease_token=payload.lease_token,
        error=payload.error,
        retryable=payload.retryable,
        max_attempts=settings.worker_max_attempts,
    )
    if not state:
        raise HTTPException(status_code=409, detail="Conversion lease is no longer valid")
    remove_remote_staging_artifacts(settings.remote_processing_dir, staging_id)
    now = utcnow()
    hls_status = "pending" if state == "queued" else "failed"
    conn.execute(
        "UPDATE media SET hls_status = ?, hls_error = ?, hls_updated_at = ?, updated_at = ? WHERE id = ?",
        (hls_status, None if state == "queued" else payload.error, now, now, media_id),
    )
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    conn.commit()
    with PLAYBACK_CONVERSION_JOB_LOCK:
        PLAYBACK_CONVERSION_JOBS.pop(media_id, None)
        PLAYBACK_CONVERSION_QUEUE_TOKENS.pop(media_id, None)
        PLAYBACK_CONVERSION_QUEUE_PRIORITIES.pop(media_id, None)
    if state == "queued" and row:
        queue_playback_conversion_rows([row], source="scan")
    else:
        playback_conversion_job_update(
            media_id,
            status="error",
            source="remote",
            detail="Remote HLS packaging failed.",
            error=payload.error,
        )
    touch_conversion_worker(
        conn,
        payload.worker_id,
        status="idle" if state == "queued" else "error",
        last_error=None if state == "queued" else payload.error,
    )
    return {"status": state}


@app.post("/api/media/{media_id}/hls/start")
def start_hls(
    media_id: int,
    user: User,
    conn: Db,
    audio_track: int = Query(0, ge=0, le=64),
    start_seconds: int = Query(0, ge=0),
) -> Any:
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    item = media_item_to_dict(row) or {}
    tracks = item.get("audio_tracks") or []
    if tracks and audio_track >= len(tracks):
        raise HTTPException(status_code=400, detail="Audio track not found")
    recoverable_pointer = hls.current_version(media_id) if item.get("hls_status") in {"processing", "validating", "ready"} else None
    version = str(item.get("hls_version") or recoverable_pointer or "")
    if version and hls.package_ready(media_id, version):
        if item.get("hls_status") != "ready" or item.get("hls_version") != version:
            now = utcnow()
            conn.execute(
                "UPDATE media SET hls_status = 'ready', hls_version = ?, hls_error = NULL, hls_updated_at = ?, updated_at = ? WHERE id = ?",
                (version, now, now, media_id),
            )
        reconcile_failed_playback_conversion_job(conn, media_id, version)
        return {
            "media_id": media_id,
            "audio_track": audio_track,
            "start_seconds": 0,
            "optimized": True,
            "status": "ready",
            "ready": True,
            "version": version,
            "manifest": f"{version}/master.m3u8",
        }

    queue_playback_conversion_rows([row], source="playback", conn=conn)
    return JSONResponse(
        status_code=202,
        content={
            "media_id": media_id,
            "audio_track": audio_track,
            "start_seconds": 0,
            "optimized": False,
            "status": "processing",
            "ready": False,
            "manifest": None,
        },
        headers={"Retry-After": "1"},
    )


def _hls_asset_response(media_id: int, version: str, filename: str, conn: sqlite3.Connection) -> Response:
    row = conn.execute("SELECT 1 FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    try:
        target = hls.asset_path(media_id, version, filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.is_file():
        hls.invalidate_readiness(media_id, version)
        raise HTTPException(status_code=404, detail="HLS asset not found")
    if target.suffix == ".m3u8":
        media_type = "application/vnd.apple.mpegurl"
    elif target.suffix == ".m4s":
        media_type = "video/iso.segment"
    elif target.suffix == ".mp4":
        media_type = "video/mp4"
    elif target.suffix == ".vtt":
        media_type = "text/vtt"
    else:
        media_type = "application/octet-stream"
    return FileResponse(
        target,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@app.get("/api/media/{media_id}/hls/{version}/{filename:path}")
def hls_asset(media_id: int, version: str, filename: str, user: User, conn: Db) -> Response:
    return _hls_asset_response(media_id, version, filename, conn)


@app.head("/api/media/{media_id}/hls/{version}/{filename:path}")
def head_hls_asset(media_id: int, version: str, filename: str, user: User, conn: Db) -> Response:
    return _hls_asset_response(media_id, version, filename, conn)


def optimization_audio_track(item: dict[str, Any]) -> int:
    tracks = item.get("audio_tracks") or []
    preferred = 0
    for index, track in enumerate(tracks):
        language = str(track.get("language") or track.get("label") or "").lower()
        if language in {"en", "eng"} or "english" in language:
            preferred = int(track.get("index") if track.get("index") is not None else index)
            break
    return max(0, preferred)


def playback_conversion_audio_tracks(item: dict[str, Any]) -> list[int]:
    tracks = item.get("audio_tracks") if isinstance(item.get("audio_tracks"), list) else []
    if not tracks:
        return [0]
    ordered: list[int] = []

    def add_track(value: Any) -> None:
        try:
            audio_track = max(0, int(value))
        except (TypeError, ValueError):
            return
        if audio_track not in ordered:
            ordered.append(audio_track)

    add_track(optimization_audio_track(item))
    for index, track in enumerate(tracks):
        add_track(track.get("index") if isinstance(track, dict) and track.get("index") is not None else index)
    return ordered or [0]


def hls_track_metadata(
    plan: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    hls_plan = plan.get("hls") if isinstance(plan.get("hls"), dict) else {}
    audio_tracks = [
        {
            "index": track.get("index"),
            "stream_index": track.get("source_index"),
            "codec": track.get("codec"),
            "language": track.get("language"),
            "title": track.get("title"),
            "channels": track.get("channels"),
            "channel_layout": track.get("channel_layout"),
            "default": track.get("default"),
            "label": " · ".join(
                part
                for part in [
                    str(track.get("title") or "").strip(),
                    str(track.get("language") or "").upper() if track.get("language") != "und" else "",
                    str(track.get("codec") or "").upper(),
                    f"{track.get('channels')}ch" if track.get("channels") else "",
                ]
                if part
            ),
        }
        for track in hls_plan.get("audio", [])
        if isinstance(track, dict)
    ]
    subtitle_tracks = [
        {
            "index": track.get("index"),
            "stream_index": track.get("source_index"),
            "codec": track.get("codec"),
            "kind": track.get("kind"),
            "language": track.get("language"),
            "title": track.get("title"),
            "default": track.get("default"),
            "forced": track.get("forced"),
            "hearing_impaired": track.get("hearing_impaired"),
        }
        for track in hls_plan.get("subtitles", [])
        if isinstance(track, dict) and not track.get("sidecar")
    ]
    video = hls_plan.get("video") if isinstance(hls_plan.get("video"), dict) else {}
    return audio_tracks, subtitle_tracks, video


def playback_conversion_ready(row: sqlite3.Row | dict[str, Any]) -> bool:
    item = media_item_to_dict(row) or {}
    media_id = int(item["id"])
    recoverable_pointer = hls.current_version(media_id) if item.get("hls_status") in {"processing", "validating", "ready"} else None
    version = str(item.get("hls_version") or recoverable_pointer or "")
    return bool(version and hls.package_ready(media_id, version))


def mark_media_playback_optimization_complete(
    media_id: int,
    audio_track: int | list[int],
    expected_duration_seconds: float | None,
    conn: sqlite3.Connection | None = None,
) -> None:
    version = hls.current_version(media_id)
    if not version or not hls.package_ready(media_id, version):
        return
    values = (utcnow(), version, utcnow(), utcnow(), media_id)
    if conn is not None:
        conn.execute(
            """
            UPDATE media
               SET playback_optimized_at = ?,
                   hls_status = 'ready',
                   hls_version = ?,
                   hls_error = NULL,
                   hls_updated_at = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            values,
        )
        conn.commit()
        return
    with connect(settings.db_path) as live_conn:
        live_conn.execute(
            """
            UPDATE media
               SET playback_optimized_at = ?,
                   hls_status = 'ready',
                   hls_version = ?,
                   hls_error = NULL,
                   hls_updated_at = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            values,
        )
        live_conn.commit()


def _hls_subtitle_sources(media_id: int) -> list[dict[str, Any]]:
    try:
        with connect(settings.db_path) as conn:
            rows = conn.execute(
                "SELECT path, language, label, format FROM subtitles WHERE media_id = ? ORDER BY language, id",
                (media_id,),
            ).fetchall()
    except sqlite3.Error:
        return []
    return [row_to_dict(row) for row in rows]


def _persist_hls_state(media_id: int, **updates: Any) -> None:
    allowed = {
        "hls_status",
        "hls_version",
        "hls_error",
        "hls_updated_at",
        "media_probe",
        "processing_plan",
        "audio_tracks",
        "subtitle_tracks",
        "duration_seconds",
        "width",
        "height",
        "playback_optimized_at",
    }
    values = {key: value for key, value in updates.items() if key in allowed}
    if not values:
        return
    for field in ["media_probe", "processing_plan", "audio_tracks", "subtitle_tracks"]:
        if field in values:
            values[field] = encode_media_value(field, values[field])
    assignments = [f"{field} = ?" for field in values]
    try:
        with connect(settings.db_path) as conn:
            conn.execute(
                f"UPDATE media SET {', '.join(assignments)}, updated_at = ? WHERE id = ?",
                [*values.values(), utcnow(), media_id],
            )
            conn.commit()
    except sqlite3.Error:
        return


def optimize_playback_row(row: sqlite3.Row) -> None:
    item = media_item_to_dict(row) or {}
    media_id = int(row["id"])
    title = playback_conversion_title(item)
    show_title = item.get("show_title")
    source = Path(str(row["path"]))
    try:
        playback_conversion_job_update(
            media_id,
            status="running",
            title=title,
            show_title=show_title,
            detail="Probing media and planning the HLS package.",
            current=0,
            total=1,
            track_current=None,
            track_total=None,
            percent=0.0,
            overall_percent=0.0,
            stage="probing",
            seconds=None,
            eta_seconds=None,
            estimated_completion_at=None,
            audio_tracks=playback_conversion_audio_tracks(item),
            error="",
        )
        _persist_hls_state(media_id, hls_status="probing", hls_error=None, hls_updated_at=utcnow())
        source_probe = item.get("media_probe") if isinstance(item.get("media_probe"), dict) else None
        if not source_probe:
            source_probe = hls.probe_source(source, media_id=media_id)
        subtitle_sources = _hls_subtitle_sources(media_id)
        plan = hls.build_plan(source, source_probe, subtitle_sources=subtitle_sources)
        hls_plan = plan["hls"]
        audio_tracks = [
            {
                "index": track.get("index"),
                "stream_index": track.get("source_index"),
                "codec": track.get("codec"),
                "language": track.get("language"),
                "title": track.get("title"),
                "channels": track.get("channels"),
                "channel_layout": track.get("channel_layout"),
                "default": track.get("default"),
                "label": " · ".join(
                    part
                    for part in [
                        str(track.get("title") or "").strip(),
                        str(track.get("language") or "").upper() if track.get("language") != "und" else "",
                        str(track.get("codec") or "").upper(),
                        f"{track.get('channels')}ch" if track.get("channels") else "",
                    ]
                    if part
                ),
            }
            for track in hls_plan.get("audio", [])
        ]
        subtitle_tracks = [
            {
                "index": track.get("index"),
                "stream_index": track.get("source_index"),
                "codec": track.get("codec"),
                "kind": track.get("kind"),
                "language": track.get("language"),
                "title": track.get("title"),
                "default": track.get("default"),
                "forced": track.get("forced"),
                "hearing_impaired": track.get("hearing_impaired"),
            }
            for track in hls_plan.get("subtitles", [])
            if not track.get("sidecar")
        ]
        video = hls_plan.get("video") or {}
        _persist_hls_state(
            media_id,
            hls_status="processing",
            hls_error=None,
            hls_updated_at=utcnow(),
            media_probe=source_probe,
            processing_plan=plan,
            audio_tracks=audio_tracks,
            subtitle_tracks=subtitle_tracks,
            duration_seconds=plan["source"].get("duration_seconds"),
            width=video.get("width"),
            height=video.get("height"),
        )

        active_stage: tuple[str, int] | None = None
        stage_started_at = 0.0
        pressure_updated_at = 0.0

        def report(
            stage: str,
            current: int,
            total: int,
            seconds: float | None = None,
            expected_duration: float | None = None,
        ) -> None:
            nonlocal active_stage, stage_started_at, pressure_updated_at
            partial = seconds is not None and expected_duration is not None and expected_duration > 0
            overall_percent = 100.0 if total <= 0 else max(0.0, min(100.0, current / total * 100))
            track_current: int | None = None
            track_total: int | None = None
            eta_seconds: float | None = None
            if partial:
                stage_key = (stage, current)
                now = time.monotonic()
                if active_stage != stage_key:
                    active_stage = stage_key
                    stage_started_at = now
                stage_fraction = max(0.0, min(1.0, float(seconds) / float(expected_duration)))
                percent = stage_fraction * 100.0
                overall_percent = (
                    max(0.0, min(100.0, (current + stage_fraction) / total * 100.0))
                    if total > 0
                    else percent
                )
                track_current = min(total, current + 1) if total > 0 else current + 1
                track_total = total if total > 0 else 1
                eta_seconds = playback_conversion_eta_seconds(
                    track_started_at=stage_started_at,
                    now=now,
                    expected_duration_seconds=expected_duration,
                    converted_seconds=seconds,
                    track_number=1,
                    track_total=1,
                )
                stage_label = {
                    "video": "Encoding video rendition.",
                    "audio": "Encoding audio rendition.",
                }.get(stage, "Encoding HLS rendition.")
                eta_label = playback_conversion_eta_label(eta_seconds)
                detail = f"{stage_label} Step {track_current}/{track_total} · {percent:.0f}%"
                if eta_label:
                    detail += f" · ETA {eta_label}"
            else:
                active_stage = None
                stage_started_at = 0.0
                percent = overall_percent
                detail = {
                    "processing": "Building HLS package.",
                    "video": "Video rendition packaged.",
                    "audio": "Audio rendition packaged.",
                    "subtitles": "Subtitle rendition packaged.",
                    "thumbnail": "Thumbnail generated.",
                    "ready": "Validating and publishing HLS package.",
                }.get(stage, "Building HLS package.")
                detail = f"{detail} {current}/{total}"
            playback_conversion_job_update(
                media_id,
                status="running",
                stage=stage,
                detail=detail,
                current=current,
                total=total,
                track_current=track_current,
                track_total=track_total,
                percent=percent,
                overall_percent=overall_percent,
                seconds=seconds,
                eta_seconds=eta_seconds,
                estimated_completion_at=playback_conversion_estimated_completion_at(eta_seconds),
                error="",
            )
            if time.monotonic() - pressure_updated_at >= 5:
                pressure_updated_at = time.monotonic()
                try:
                    with connect(settings.db_path) as progress_conn:
                        progress_conn.execute(
                            "UPDATE playback_conversion_jobs SET progress = ?, updated_at = ? "
                            "WHERE media_id = ? AND status = 'running' AND worker_kind = 'local'",
                            (json.dumps({"stage": stage, "percent": overall_percent}), utcnow(), media_id),
                        )
                        progress_conn.commit()
                except sqlite3.Error:
                    pass

        result = hls.package(
            media_id,
            source,
            probe=source_probe,
            plan=plan,
            subtitle_sources=subtitle_sources,
            progress=report,
        )
        version = str(result["version"])
        now = utcnow()
        _persist_hls_state(
            media_id,
            hls_status="ready",
            hls_version=version,
            hls_error=None,
            hls_updated_at=now,
            playback_optimized_at=now,
            processing_plan=plan,
        )
        playback_conversion_job_update(
            media_id,
            status="ready",
            detail="HLS playback is ready.",
            current=1,
            total=1,
            track_current=None,
            track_total=None,
            percent=100.0,
            seconds=plan["source"].get("duration_seconds"),
            eta_seconds=0.0,
            estimated_completion_at=now,
            error="",
            version=version,
            manifest=f"{version}/master.m3u8",
            warnings=plan.get("warnings") or [],
        )
        emit_backend_event(
            "playback_conversion",
            "HLS package published",
            detail=f"{title}: {version}",
            media_id=media_id,
            show_title=show_title,
            data={"version": version, "warnings": plan.get("warnings") or []},
        )
    except Exception as exc:  # noqa: BLE001
        if hls.cancellation_requested(media_id):
            playback_conversion_job_update(
                media_id,
                status="yielding",
                detail="Yielding to an on-demand playback request.",
                error="",
                percent=None,
                eta_seconds=None,
                estimated_completion_at=None,
            )
            raise
        _persist_hls_state(media_id, hls_status="failed", hls_error=str(exc), hls_updated_at=utcnow())
        playback_conversion_job_update(
            media_id,
            status="error",
            detail="HLS packaging failed.",
            error=str(exc),
            current=None,
            total=1,
            percent=None,
            eta_seconds=None,
            estimated_completion_at=None,
        )
        emit_backend_event(
            "playback_conversion",
            "HLS packaging failed",
            level="error",
            detail=f"{title}: {exc}",
            media_id=media_id,
            show_title=show_title,
        )
        raise


def optimize_playback_rows(rows: list[sqlite3.Row]) -> None:
    if not rows:
        return
    workers = max(1, min(int(settings.playback_conversion_workers or 1), len(rows)))
    if workers == 1:
        for row in rows:
            try:
                optimize_playback_row(row)
            except Exception:
                continue
        return
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="home-tv-convert") as executor:
        futures = [executor.submit(optimize_playback_row, row) for row in rows]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception:
                continue


@app.post("/api/media/{media_id}/optimize-playback")
def optimize_media_playback(media_id: int, user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    item = media_item_to_dict(row) or {}
    if not item.get("media_probe") or item.get("duration_seconds") is None:
        updates = probe_media(Path(item["path"]))
        if updates:
            item.update(updates)
            reason = playback_optimization_reason(item)
            conn.execute(
                """
                UPDATE media
                   SET duration_seconds = COALESCE(?, duration_seconds),
                       width = COALESCE(?, width),
                       height = COALESCE(?, height),
                       audio_tracks = COALESCE(?, audio_tracks),
                       subtitle_tracks = COALESCE(?, subtitle_tracks),
                       media_probe = COALESCE(?, media_probe),
                       source_fingerprint = COALESCE(?, source_fingerprint),
                       hls_status = 'pending',
                       hls_error = NULL,
                       playback_optimization_candidate = ?,
                       playback_optimization_reason = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (
                    updates.get("duration_seconds"),
                    updates.get("width"),
                    updates.get("height"),
                    encode_media_value("audio_tracks", updates.get("audio_tracks")) if "audio_tracks" in updates else None,
                    encode_media_value("subtitle_tracks", updates.get("subtitle_tracks")) if "subtitle_tracks" in updates else None,
                    encode_media_value("media_probe", updates.get("media_probe")) if "media_probe" in updates else None,
                    updates.get("source_fingerprint"),
                    1 if reason else 0,
                    reason,
                    utcnow(),
                    media_id,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
            item = media_item_to_dict(row) or {}
    reason = playback_optimization_reason(item)
    reason = reason or "HLS packaging is required for playback"
    audio_tracks = playback_conversion_audio_tracks(item)
    if playback_conversion_ready(row):
        mark_media_playback_optimization_complete(media_id, audio_tracks, item.get("duration_seconds"), conn)
        playback_conversion_job_update(
            media_id,
            status="ready",
            title=playback_conversion_title(item),
            show_title=item.get("show_title"),
            detail="Browser-safe playback is ready.",
            current=len(audio_tracks),
            total=len(audio_tracks),
            track_current=len(audio_tracks),
            track_total=len(audio_tracks),
            percent=100.0,
            seconds=item.get("duration_seconds"),
            eta_seconds=0.0,
            estimated_completion_at=utcnow(),
            audio_tracks=audio_tracks,
            error="",
        )
        status = "ready"
    else:
        queue_playback_conversion_rows([row], source="manual", conn=conn)
        status = "queued"
    return {
        "status": status,
        "media_id": media_id,
        "reason": reason,
        "audio_tracks": len(audio_tracks),
        "manifest": (
            f"{hls.current_version(media_id)}/master.m3u8" if hls.current_version(media_id) else None
        ),
    }


@app.get("/api/media/{media_id}/playback-conversion")
def get_media_playback_conversion(media_id: int, user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    item = media_item_to_dict(row) or {}
    apply_playback_conversion_state(item)
    conversion = item.get("playback_conversion") or {
        "status": "none",
        "label": "No conversion",
        "detail": "",
        "current": None,
        "total": None,
        "track_current": None,
        "track_total": None,
        "percent": None,
        "overall_percent": None,
        "stage": None,
        "seconds": None,
        "eta_seconds": None,
        "estimated_completion_at": None,
        "audio_tracks": [],
        "updated_at": None,
        "error": "",
    }
    conversion["media_id"] = media_id
    return conversion


@app.post("/api/series/{show_title:path}/optimize-playback")
def optimize_series_playback(show_title: str, user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    rows = conn.execute(
        """
        SELECT *
          FROM media
         WHERE kind = 'tv'
           AND show_title = ?
           AND duplicate_of_id IS NULL
           AND playback_optimization_candidate = 1
         ORDER BY season_number, episode_number, title
        """,
        (show_title,),
    ).fetchall()
    if rows:
        queue_playback_conversion_rows(rows, source="manual_series", show_title=show_title, conn=conn)
    return {"status": "queued", "show_title": show_title, "total": len(rows)}


@app.post("/api/downloads")
def post_download(
    payload: DownloadRequest,
    background: BackgroundTasks,
    user: User,
    conn: Db,
    ) -> Any:
    require_admin(user)
    if not settings.enable_direct_downloads:
        raise HTTPException(status_code=403, detail="Direct imports are disabled")
    try:
        download_id = create_download(conn, int(user["id"]), payload.url, payload.target, payload.filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    create_notification(
        conn,
        int(user["id"]),
        "download_queued",
        "Import queued",
        payload.filename or payload.url,
        {"download_id": download_id, "target": payload.target},
    )
    conn.commit()
    background.add_task(run_download, settings.db_path, settings, download_id)
    return {"id": download_id, "status": "queued"}


@app.get("/api/downloads")
def list_downloads(user: User, conn: Db) -> dict[str, Any]:
    require_admin(user)
    rows = conn.execute("SELECT * FROM downloads ORDER BY created_at DESC LIMIT 100").fetchall()
    return {"items": rows_to_dicts(rows)}


def mcp_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": "list_lists",
            "description": "List the authenticated user's Home TV lists with item previews.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "preview_limit": {"type": "integer", "minimum": 0, "maximum": 50, "default": 6},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "get_list",
            "description": "Read one of the authenticated user's lists.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "list_id": {"type": "integer", "minimum": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200},
                },
                "required": ["list_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "create_list",
            "description": "Create a custom Home TV list.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 80},
                    "kind": {"type": "string", "enum": sorted(USER_LIST_KINDS), "default": "custom"},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        },
        {
            "name": "delete_list",
            "description": "Delete one of the authenticated user's non-default lists.",
            "inputSchema": {
                "type": "object",
                "properties": {"list_id": {"type": "integer", "minimum": 1}},
                "required": ["list_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "add_list_item",
            "description": "Add a media item or series to a list.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "list_id": {"type": "integer", "minimum": 1},
                    "item_type": {"type": "string", "enum": ["media", "series"], "default": "media"},
                    "media_id": {"type": "integer", "minimum": 1},
                    "show_title": {"type": "string", "minLength": 1, "maxLength": 240},
                },
                "required": ["list_id", "item_type"],
                "additionalProperties": False,
            },
        },
        {
            "name": "remove_list_item",
            "description": "Remove an item from a list.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "list_id": {"type": "integer", "minimum": 1},
                    "item_id": {"type": "integer", "minimum": 1},
                },
                "required": ["list_id", "item_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "set_media_preference",
            "description": "Set or clear the authenticated user's movie score and seen flag.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "media_id": {"type": "integer", "minimum": 1},
                    "rating": {"type": ["integer", "null"], "minimum": 1, "maximum": 10},
                    "seen": {"type": "boolean"},
                },
                "required": ["media_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "ai_recommend_movie",
            "description": "Ask the configured AI model for a movie recommendation from the library.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "list_id": {"type": "integer", "minimum": 1},
                    "guidance": {"type": "string", "maxLength": 1000},
                    "exclude_media_ids": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "maxItems": 50,
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "list_movie_requests",
            "description": "Admin-only: list movie requests.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": sorted(MOVIE_REQUEST_STATUSES)},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 250, "default": 100},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "update_movie_request",
            "description": "Admin-only: mark a movie request as pending, in progress, or added.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "integer", "minimum": 1},
                    "status": {"type": "string", "enum": sorted(MOVIE_REQUEST_STATUSES)},
                    "force": {"type": "boolean", "default": False},
                },
                "required": ["request_id", "status"],
                "additionalProperties": False,
            },
        },
    ]


def mcp_error(request_id: Any, code: int, message: str, data: Any | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def mcp_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def mcp_http_error(exc: HTTPException) -> dict[str, Any]:
    return {"status": exc.status_code, "detail": exc.detail}


def mcp_arg_int(
    arguments: dict[str, Any],
    name: str,
    default: int | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    value = arguments.get(name, default)
    if value is None:
        raise ValueError(f"{name} is required")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None
    if minimum is not None and number < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    if maximum is not None and number > maximum:
        raise ValueError(f"{name} must be at most {maximum}")
    return number


def mcp_arg_str(arguments: dict[str, Any], name: str, default: str | None = None) -> str:
    value = arguments.get(name, default)
    if value is None:
        raise ValueError(f"{name} is required")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{name} is required")
    return text


def mcp_arg_bool(arguments: dict[str, Any], name: str, default: bool = False) -> bool:
    value = arguments.get(name, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def mcp_tool_response(payload: Any) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, indent=2, sort_keys=True, default=str),
            }
        ],
        "structuredContent": payload,
    }


async def call_mcp_tool(name: str, arguments: dict[str, Any], user: dict[str, Any], conn: sqlite3.Connection) -> Any:
    if name == "list_lists":
        preview_limit = mcp_arg_int(arguments, "preview_limit", default=6, minimum=0, maximum=50)
        return {"items": user_lists_with_items(conn, int(user["id"]), preview_limit)}
    if name == "get_list":
        list_id = mcp_arg_int(arguments, "list_id", minimum=1)
        limit = mcp_arg_int(arguments, "limit", default=200, minimum=1, maximum=500)
        return get_list(list_id, user, conn, limit=limit)
    if name == "create_list":
        payload = UserListRequest(name=mcp_arg_str(arguments, "name"), kind=str(arguments.get("kind") or "custom"))
        return create_list(payload, user, conn)
    if name == "delete_list":
        list_id = mcp_arg_int(arguments, "list_id", minimum=1)
        return delete_list(list_id, user, conn)
    if name == "add_list_item":
        list_id = mcp_arg_int(arguments, "list_id", minimum=1)
        item_type = mcp_arg_str(arguments, "item_type", default="media").lower()
        if item_type not in {"media", "series"}:
            raise ValueError("item_type must be media or series")
        payload = UserListItemRequest(
            item_type=item_type,
            media_id=mcp_arg_int(arguments, "media_id", minimum=1) if item_type == "media" else None,
            show_title=mcp_arg_str(arguments, "show_title") if item_type == "series" else None,
        )
        return add_list_item(list_id, payload, user, conn)
    if name == "remove_list_item":
        list_id = mcp_arg_int(arguments, "list_id", minimum=1)
        item_id = mcp_arg_int(arguments, "item_id", minimum=1)
        return remove_list_item(list_id, item_id, user, conn)
    if name == "set_media_preference":
        media_id = mcp_arg_int(arguments, "media_id", minimum=1)
        fields: dict[str, Any] = {}
        if "rating" in arguments:
            fields["rating"] = arguments.get("rating")
        if "seen" in arguments:
            fields["seen"] = mcp_arg_bool(arguments, "seen")
        return update_media_preference_value(conn, int(user["id"]), media_id, MediaPreferenceRequest(**fields))
    if name == "ai_recommend_movie":
        exclude_ids = arguments.get("exclude_media_ids") or []
        if not isinstance(exclude_ids, list):
            raise ValueError("exclude_media_ids must be an array")
        return await build_ai_recommendation(
            conn,
            user,
            AiRecommendationRequest(
                list_id=int(arguments["list_id"]) if arguments.get("list_id") is not None else None,
                guidance=str(arguments["guidance"]) if arguments.get("guidance") is not None else None,
                exclude_media_ids=[int(media_id) for media_id in exclude_ids],
            ),
        )
    if name == "list_movie_requests":
        require_admin(user)
        status = arguments.get("status")
        limit = mcp_arg_int(arguments, "limit", default=100, minimum=1, maximum=250)
        return list_movie_requests(user, conn, status=str(status) if status is not None else None, limit=limit)
    if name == "update_movie_request":
        require_admin(user)
        request_id = mcp_arg_int(arguments, "request_id", minimum=1)
        status = mcp_arg_str(arguments, "status")
        force = mcp_arg_bool(arguments, "force")
        return {
            "status": "ok",
            "request": update_movie_request_status_value(conn, request_id, status, user, force),
        }
    raise ValueError(f"Unknown tool: {name}")


async def handle_mcp_message(
    message: Any,
    user: dict[str, Any],
    conn: sqlite3.Connection,
) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return mcp_error(None, -32600, "Invalid JSON-RPC request")
    request_id = message.get("id")
    has_id = "id" in message
    method = message.get("method")
    if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return mcp_error(request_id, -32600, "Invalid JSON-RPC request") if has_id else None
    params = message.get("params") or {}
    if params and not isinstance(params, dict):
        return mcp_error(request_id, -32602, "Invalid params") if has_id else None
    try:
        if method == "initialize":
            return mcp_result(
                request_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "home-tv", "version": app.version},
                    "instructions": "Use tools/call with a Home TV bearer token. Movie request tools require an admin user.",
                },
            )
        if method in {"notifications/initialized", "initialized"}:
            return mcp_result(request_id, {}) if has_id else None
        if method == "ping":
            return mcp_result(request_id, {})
        if method == "tools/list":
            return mcp_result(request_id, {"tools": mcp_tools()})
        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(tool_name, str) or not tool_name.strip():
                raise ValueError("name is required")
            if not isinstance(arguments, dict):
                raise ValueError("arguments must be an object")
            return mcp_result(request_id, mcp_tool_response(await call_mcp_tool(tool_name, arguments, user, conn)))
        return mcp_error(request_id, -32601, f"Method not found: {method}") if has_id else None
    except HTTPException as exc:
        return mcp_error(request_id, -32000, format_api_detail_for_mcp(exc.detail), mcp_http_error(exc)) if has_id else None
    except ValidationError as exc:
        return mcp_error(request_id, -32602, str(exc)) if has_id else None
    except ValueError as exc:
        return mcp_error(request_id, -32602, str(exc)) if has_id else None


def format_api_detail_for_mcp(detail: Any) -> str:
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        for key in ("message", "detail", "error"):
            value = detail.get(key)
            if isinstance(value, str):
                return value
    return "Request failed"


@app.get("/mcp")
def mcp_info(user: User) -> dict[str, Any]:
    return {
        "status": "ok",
        "transport": "streamable-http",
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "user": public_user(user),
    }


@app.post("/mcp")
async def mcp_endpoint(request: Request, user: User, conn: Db) -> Response:
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(mcp_error(None, -32700, "Parse error"), status_code=400)
    if isinstance(body, list):
        if not body:
            return JSONResponse(mcp_error(None, -32600, "Invalid request batch"), status_code=400)
        responses = []
        for item in body:
            response = await handle_mcp_message(item, user, conn)
            if response is not None:
                responses.append(response)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(responses)
    response = await handle_mcp_message(body, user, conn)
    if response is None:
        return Response(status_code=202)
    return JSONResponse(response)


@app.get("/{full_path:path}", response_class=HTMLResponse)
def app_route_fallback(full_path: str) -> HTMLResponse:
    if full_path.startswith(("api/", "assets/")):
        raise HTTPException(status_code=404, detail="Not found")
    return index()


@app.exception_handler(HTTPException)
def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
