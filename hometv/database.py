from __future__ import annotations

import sqlite3
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .config import Settings


SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  email TEXT,
  email_verified_at TEXT,
  session_version INTEGER NOT NULL DEFAULT 0,
  role TEXT NOT NULL DEFAULT 'user',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_settings (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  show_activity INTEGER NOT NULL DEFAULT 0,
  show_taste INTEGER NOT NULL DEFAULT 0,
  language TEXT NOT NULL DEFAULT 'en',
  avatar_path TEXT,
  movie_taste_description TEXT,
  music_taste_description TEXT,
  email_notifications_enabled INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_invitations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  token_hash TEXT NOT NULL UNIQUE,
  created_by_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT,
  used_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS user_api_tokens (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  token_prefix TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'api',
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_user_api_tokens_user
  ON user_api_tokens(user_id, revoked_at, created_at DESC);

CREATE TABLE IF NOT EXISTS media (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  sort_title TEXT NOT NULL,
  kind TEXT NOT NULL,
  library TEXT NOT NULL,
  container TEXT NOT NULL,
  mime_type TEXT NOT NULL,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  year INTEGER,
  duration_seconds REAL,
  width INTEGER,
  height INTEGER,
  artist TEXT,
  album TEXT,
  album_id INTEGER REFERENCES albums(id) ON DELETE SET NULL,
  track INTEGER,
  summary TEXT,
  plex_guid TEXT,
  plex_rating_key INTEGER,
  metadata_source TEXT,
  classification_source TEXT,
  classification_rule_key TEXT,
  content_rating TEXT,
  rating REAL,
  audience_rating REAL,
  external_ratings TEXT,
  audio_tracks TEXT,
  subtitle_tracks TEXT,
  media_probe TEXT,
  processing_plan TEXT,
  source_fingerprint TEXT,
  scan_fingerprint TEXT,
  hls_status TEXT NOT NULL DEFAULT 'pending',
  hls_version TEXT,
  hls_error TEXT,
  hls_updated_at TEXT,
  playback_optimization_candidate INTEGER NOT NULL DEFAULT 0,
  playback_optimization_reason TEXT,
  playback_optimized_at TEXT,
  originally_available_at TEXT,
  tagline TEXT,
  studio TEXT,
  genres TEXT,
  tags TEXT,
  collections TEXT,
  countries TEXT,
  directors TEXT,
  writers TEXT,
  actors TEXT,
  show_title TEXT,
  season_number INTEGER,
  episode_number INTEGER,
  episode_title TEXT,
  parent_title TEXT,
  grandparent_title TEXT,
  art_path TEXT,
  art_source TEXT,
  label_dirty INTEGER NOT NULL DEFAULT 1,
  label_cleaned_at TEXT,
  duplicate_of_id INTEGER REFERENCES media(id) ON DELETE SET NULL,
  source TEXT NOT NULL DEFAULT 'scan',
  added_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_media_kind ON media(kind);
CREATE INDEX IF NOT EXISTS idx_media_library ON media(library);
CREATE INDEX IF NOT EXISTS idx_media_sort_title ON media(sort_title);

CREATE TABLE IF NOT EXISTS albums (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_key TEXT NOT NULL UNIQUE,
  artist TEXT,
  title TEXT NOT NULL,
  sort_title TEXT NOT NULL,
  year INTEGER,
  folder_key TEXT NOT NULL DEFAULT '',
  folder_title TEXT,
  art_media_id INTEGER REFERENCES media(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_albums_sort_title ON albums(sort_title);
CREATE INDEX IF NOT EXISTS idx_albums_artist ON albums(artist);

CREATE TABLE IF NOT EXISTS subtitles (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  path TEXT NOT NULL,
  language TEXT NOT NULL DEFAULT 'und',
  label TEXT NOT NULL,
  format TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'local',
  created_at TEXT NOT NULL,
  UNIQUE(media_id, path)
);

CREATE TABLE IF NOT EXISTS downloads (
  id TEXT PRIMARY KEY,
  user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  url TEXT NOT NULL,
  target TEXT NOT NULL,
  filename TEXT NOT NULL,
  status TEXT NOT NULL,
  bytes_total INTEGER,
  bytes_downloaded INTEGER NOT NULL DEFAULT 0,
  output_path TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS playback_conversion_jobs (
  media_id INTEGER PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'queued',
  priority INTEGER NOT NULL DEFAULT 20,
  source TEXT NOT NULL DEFAULT 'scan',
  worker_kind TEXT,
  worker_id TEXT,
  lease_token_hash TEXT,
  lease_expires_at TEXT,
  staging_id TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  progress TEXT,
  error TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  started_at TEXT,
  completed_at TEXT,
  finalizing_at TEXT,
  finalize_expires_at TEXT,
  CHECK (status IN ('queued', 'running', 'ready', 'error'))
);

CREATE INDEX IF NOT EXISTS idx_playback_conversion_jobs_claim
  ON playback_conversion_jobs(status, priority, created_at, media_id);

CREATE INDEX IF NOT EXISTS idx_playback_conversion_jobs_lease
  ON playback_conversion_jobs(status, lease_expires_at);

CREATE TABLE IF NOT EXISTS publication_queue (
  media_id INTEGER PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
  staging_id TEXT NOT NULL UNIQUE,
  original_worker_id TEXT NOT NULL,
  original_token_hash TEXT NOT NULL,
  payload TEXT NOT NULL,
  output_bytes INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'queued',
  attempts INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  retry_at REAL NOT NULL DEFAULT 0,
  queued_at TEXT NOT NULL,
  started_at TEXT,
  completed_at TEXT,
  copy_seconds REAL,
  publish_seconds REAL
);

CREATE TABLE IF NOT EXISTS publication_reservations (
  media_id INTEGER PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
  staging_id TEXT NOT NULL UNIQUE,
  reserved_bytes INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_publication_queue_dispatch
  ON publication_queue(state, retry_at, queued_at);

CREATE TABLE IF NOT EXISTS conversion_worker_drains (
  worker_id TEXT PRIMARY KEY,
  reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversion_workers (
  worker_id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  protocol_version TEXT NOT NULL,
  app_version TEXT NOT NULL,
  ffmpeg_version TEXT,
  ffprobe_version TEXT,
  path_prefixes TEXT NOT NULL,
  concurrency INTEGER NOT NULL DEFAULT 1,
  ffmpeg_threads INTEGER NOT NULL DEFAULT 1,
  video_encoder TEXT NOT NULL DEFAULT 'libx264',
  hardware_decode TEXT NOT NULL DEFAULT 'cpu',
  status TEXT NOT NULL DEFAULT 'idle',
  active_jobs INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  CHECK (status IN ('idle', 'working', 'draining', 'offline', 'error'))
);

CREATE INDEX IF NOT EXISTS idx_conversion_workers_seen
  ON conversion_workers(last_seen_at DESC);

CREATE TABLE IF NOT EXISTS user_media_progress (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  position_seconds REAL NOT NULL DEFAULT 0,
  duration_seconds REAL,
  completed INTEGER NOT NULL DEFAULT 0,
  user_rating INTEGER,
  seen_at TEXT,
  play_count INTEGER NOT NULL DEFAULT 0,
  first_started_at TEXT NOT NULL,
  last_watched_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (user_id, media_id)
);

CREATE INDEX IF NOT EXISTS idx_user_media_progress_user_recent
  ON user_media_progress(user_id, last_watched_at DESC);

CREATE TABLE IF NOT EXISTS user_watch_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  event TEXT NOT NULL,
  position_seconds REAL,
  duration_seconds REAL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_watch_events_user_recent
  ON user_watch_events(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS user_notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  event_type TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT,
  metadata TEXT,
  read_at TEXT,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_notifications_user_recent
  ON user_notifications(user_id, read_at, created_at DESC);

CREATE TABLE IF NOT EXISTS account_action_tokens (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  purpose TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  email TEXT,
  expires_at TEXT NOT NULL,
  used_at TEXT,
  created_at TEXT NOT NULL,
  CHECK (purpose IN ('verify_email', 'password_reset'))
);

CREATE INDEX IF NOT EXISTS idx_account_action_tokens_user
  ON account_action_tokens(user_id, purpose, created_at DESC);

CREATE TABLE IF NOT EXISTS auth_request_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_type TEXT NOT NULL,
  identifier_hash TEXT NOT NULL,
  source_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_auth_request_log_recent
  ON auth_request_log(request_type, created_at);

CREATE TABLE IF NOT EXISTS email_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  kind TEXT NOT NULL,
  recipient TEXT NOT NULL,
  subject TEXT NOT NULL,
  text_body TEXT NOT NULL,
  html_body TEXT,
  dedupe_key TEXT UNIQUE,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  provider_id TEXT,
  last_error TEXT,
  locked_at TEXT,
  sent_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK (status IN ('pending', 'sending', 'sent', 'failed'))
);

CREATE INDEX IF NOT EXISTS idx_email_outbox_delivery
  ON email_outbox(status, next_attempt_at, created_at);

CREATE TABLE IF NOT EXISTS user_feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  message TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  handled_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  handled_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK (status IN ('open', 'seen', 'handled'))
);

CREATE INDEX IF NOT EXISTS idx_user_feedback_status
  ON user_feedback(status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_user_feedback_user
  ON user_feedback(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS user_playback_state (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  position_seconds REAL NOT NULL DEFAULT 0,
  duration_seconds REAL,
  status TEXT NOT NULL DEFAULT 'active',
  started_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_playback_state_updated
  ON user_playback_state(updated_at DESC);

CREATE TABLE IF NOT EXISTS user_lists (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'custom',
  is_temporary INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(user_id, name)
);

CREATE INDEX IF NOT EXISTS idx_user_lists_user
  ON user_lists(user_id, kind, name);

CREATE TABLE IF NOT EXISTS user_list_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  list_id INTEGER NOT NULL REFERENCES user_lists(id) ON DELETE CASCADE,
  item_type TEXT NOT NULL,
  media_id INTEGER REFERENCES media(id) ON DELETE CASCADE,
  show_title TEXT,
  created_at TEXT NOT NULL,
  CHECK (
    (item_type = 'media' AND media_id IS NOT NULL AND show_title IS NULL)
    OR (item_type = 'series' AND media_id IS NULL AND show_title IS NOT NULL)
  )
);

CREATE INDEX IF NOT EXISTS idx_user_list_items_list
  ON user_list_items(list_id, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS idx_user_list_items_media_unique
  ON user_list_items(list_id, media_id)
  WHERE item_type = 'media' AND media_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_user_list_items_series_unique
  ON user_list_items(list_id, show_title)
  WHERE item_type = 'series' AND show_title IS NOT NULL;

CREATE TABLE IF NOT EXISTS user_friendships (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_low_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  user_high_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  requester_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  addressee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK (user_low_id < user_high_id),
  CHECK (requester_id != addressee_id),
  CHECK (status IN ('pending', 'accepted', 'declined')),
  UNIQUE(user_low_id, user_high_id)
);

CREATE INDEX IF NOT EXISTS idx_user_friendships_requester
  ON user_friendships(requester_id, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_user_friendships_addressee
  ON user_friendships(addressee_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS user_recommendations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  from_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  to_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  item_type TEXT NOT NULL,
  media_id INTEGER REFERENCES media(id) ON DELETE CASCADE,
  show_title TEXT,
  message TEXT,
  status TEXT NOT NULL DEFAULT 'unread',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK (from_user_id != to_user_id),
  CHECK (status IN ('unread', 'seen', 'dismissed')),
  CHECK (
    (item_type = 'media' AND media_id IS NOT NULL AND show_title IS NULL)
    OR (item_type = 'series' AND media_id IS NULL AND show_title IS NOT NULL)
  )
);

CREATE INDEX IF NOT EXISTS idx_user_recommendations_to
  ON user_recommendations(to_user_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_user_recommendations_from
  ON user_recommendations(from_user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS movie_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  title TEXT NOT NULL,
  normalized_title TEXT NOT NULL,
  year TEXT,
  provider TEXT,
  subtitle TEXT,
  external_url TEXT,
  image_url TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  handled_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  handled_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK (status IN ('pending', 'handled', 'added'))
);

CREATE INDEX IF NOT EXISTS idx_movie_requests_status
  ON movie_requests(status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_movie_requests_user
  ON movie_requests(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS iptv_config (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  enabled INTEGER NOT NULL DEFAULT 0,
  proxy_streams INTEGER NOT NULL DEFAULT 1,
  allow_private_hosts INTEGER NOT NULL DEFAULT 0,
  cache_minutes INTEGER NOT NULL DEFAULT 30,
  updated_at TEXT NOT NULL
);

INSERT OR IGNORE INTO iptv_config (
  id, enabled, proxy_streams, allow_private_hosts, cache_minutes, updated_at
)
VALUES (1, 0, 1, 0, 30, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));

CREATE TABLE IF NOT EXISTS iptv_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  url TEXT NOT NULL UNIQUE,
  preset_id TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_iptv_sources_enabled
  ON iptv_sources(enabled, name COLLATE NOCASE, id);

CREATE TABLE IF NOT EXISTS app_state (
  key TEXT PRIMARY KEY,
  value INTEGER NOT NULL,
  updated_at TEXT NOT NULL
);

INSERT OR IGNORE INTO app_state (key, value, updated_at)
VALUES ('catalog_revision', 1, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));

CREATE TRIGGER IF NOT EXISTS trg_media_catalog_insert
AFTER INSERT ON media
BEGIN
  UPDATE app_state
     SET value = value + 1,
         updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
   WHERE key = 'catalog_revision';
END;

CREATE TRIGGER IF NOT EXISTS trg_media_catalog_update
AFTER UPDATE ON media
BEGIN
  UPDATE app_state
     SET value = value + 1,
         updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
   WHERE key = 'catalog_revision';
END;

CREATE TRIGGER IF NOT EXISTS trg_media_catalog_delete
AFTER DELETE ON media
BEGIN
  UPDATE app_state
     SET value = value + 1,
         updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
   WHERE key = 'catalog_revision';
END;

CREATE TRIGGER IF NOT EXISTS trg_albums_catalog_insert
AFTER INSERT ON albums
BEGIN
  UPDATE app_state
     SET value = value + 1,
         updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
   WHERE key = 'catalog_revision';
END;

CREATE TRIGGER IF NOT EXISTS trg_albums_catalog_update
AFTER UPDATE ON albums
BEGIN
  UPDATE app_state
     SET value = value + 1,
         updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
   WHERE key = 'catalog_revision';
END;

CREATE TRIGGER IF NOT EXISTS trg_albums_catalog_delete
AFTER DELETE ON albums
BEGIN
  UPDATE app_state
     SET value = value + 1,
         updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
   WHERE key = 'catalog_revision';
END;
"""


MEDIA_COLUMN_DEFINITIONS = {
    "album_id": "INTEGER REFERENCES albums(id) ON DELETE SET NULL",
    "plex_guid": "TEXT",
    "plex_rating_key": "INTEGER",
    "metadata_source": "TEXT",
    "classification_source": "TEXT",
    "classification_rule_key": "TEXT",
    "content_rating": "TEXT",
    "rating": "REAL",
    "audience_rating": "REAL",
    "external_ratings": "TEXT",
    "audio_tracks": "TEXT",
    "subtitle_tracks": "TEXT",
    "media_probe": "TEXT",
    "processing_plan": "TEXT",
    "source_fingerprint": "TEXT",
    "scan_fingerprint": "TEXT",
    "hls_status": "TEXT NOT NULL DEFAULT 'pending'",
    "hls_version": "TEXT",
    "hls_error": "TEXT",
    "hls_updated_at": "TEXT",
    "playback_optimization_candidate": "INTEGER NOT NULL DEFAULT 0",
    "playback_optimization_reason": "TEXT",
    "playback_optimized_at": "TEXT",
    "originally_available_at": "TEXT",
    "tagline": "TEXT",
    "studio": "TEXT",
    "genres": "TEXT",
    "tags": "TEXT",
    "collections": "TEXT",
    "countries": "TEXT",
    "directors": "TEXT",
    "writers": "TEXT",
    "actors": "TEXT",
    "show_title": "TEXT",
    "season_number": "INTEGER",
    "episode_number": "INTEGER",
    "episode_title": "TEXT",
    "parent_title": "TEXT",
    "grandparent_title": "TEXT",
    "art_path": "TEXT",
    "art_source": "TEXT",
    "label_dirty": "INTEGER NOT NULL DEFAULT 1",
    "label_cleaned_at": "TEXT",
    "duplicate_of_id": "INTEGER REFERENCES media(id) ON DELETE SET NULL",
}

USER_SETTINGS_COLUMN_DEFINITIONS = {
    "show_taste": "INTEGER NOT NULL DEFAULT 0",
    "language": "TEXT NOT NULL DEFAULT 'en'",
    "avatar_path": "TEXT",
    "movie_taste_description": "TEXT",
    "music_taste_description": "TEXT",
    "email_notifications_enabled": "INTEGER NOT NULL DEFAULT 0",
}

USER_MEDIA_PROGRESS_COLUMN_DEFINITIONS = {
    "user_rating": "INTEGER",
    "seen_at": "TEXT",
}

USER_LIST_COLUMN_DEFINITIONS = {
    "is_temporary": "INTEGER NOT NULL DEFAULT 0",
}

USER_API_TOKEN_COLUMN_DEFINITIONS = {
    "scope": "TEXT NOT NULL DEFAULT 'api'",
}

USER_COLUMN_DEFINITIONS = {
    "email": "TEXT",
    "email_verified_at": "TEXT",
    "session_version": "INTEGER NOT NULL DEFAULT 0",
}

PLAYBACK_CONVERSION_JOB_COLUMN_DEFINITIONS = {
    "finalizing_at": "TEXT",
    "finalize_expires_at": "TEXT",
}


DISC_FOLDER_RE = re.compile(r"^(?:cd|disc|disk)\s*[-_ ]?\s*\d+$", re.I)


def utcnow() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def normalize_album_identity_part(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def album_sort_title(title: str, artist: str | None = None) -> str:
    return normalize_album_identity_part(" ".join(part for part in [artist, title] if part)) or "unknown album"


def album_folder_identity(path_value: Any) -> str:
    path = Path(str(path_value or ""))
    parent = path.parent
    if not parent or str(parent) in {"", "."}:
        return ""
    album_folder = parent.parent if DISC_FOLDER_RE.fullmatch(parent.name.strip()) and parent.parent != parent else parent
    return str(album_folder).strip().lower()


def album_folder_display_key(item: dict[str, Any]) -> str:
    parent_title = str(item.get("parent_title") or "").strip()
    if parent_title:
        return parent_title
    folder = album_folder_identity(item.get("path"))
    return Path(folder).name if folder else ""


def album_source_key(item: dict[str, Any]) -> str | None:
    if str(item.get("kind") or "") != "music":
        return None
    album = str(item.get("album") or "").strip()
    if not album:
        return None
    folder = album_folder_identity(item.get("path"))
    if folder:
        return f"path:{folder}"
    artist = normalize_album_identity_part(item.get("grandparent_title") or item.get("artist"))
    album_key = normalize_album_identity_part(album)
    parent = normalize_album_identity_part(item.get("parent_title") or album_key)
    return f"legacy|artist:{artist}|album:{parent}"


def album_payload_from_media(item: dict[str, Any], now: str | None = None) -> dict[str, Any] | None:
    source_key = album_source_key(item)
    album = str(item.get("album") or "").strip()
    if not source_key or not album:
        return None
    artist = str(item.get("artist") or item.get("grandparent_title") or "").strip() or None
    folder_title = str(item.get("parent_title") or "").strip() or None
    year = item.get("year")
    try:
        year = int(year) if year not in {None, ""} else None
    except (TypeError, ValueError):
        year = None
    timestamp = now or utcnow()
    folder_key = album_folder_display_key(item)
    return {
        "source_key": source_key,
        "artist": artist,
        "title": album,
        "sort_title": album_sort_title(album, artist),
        "year": year,
        "folder_key": folder_key,
        "folder_title": folder_title if folder_title and folder_title != album else None,
        "art_media_id": item.get("id"),
        "created_at": timestamp,
        "updated_at": timestamp,
    }


def ensure_album_for_media(conn: sqlite3.Connection, item: dict[str, Any], now: str | None = None) -> int | None:
    payload = album_payload_from_media(item, now)
    if not payload:
        return None
    existing = conn.execute("SELECT id FROM albums WHERE source_key = ?", (payload["source_key"],)).fetchone()
    if existing:
        album_id = int(existing["id"])
        conn.execute(
            """
            UPDATE albums
               SET artist = COALESCE(NULLIF(artist, ''), ?),
                   sort_title = CASE
                     WHEN title IS NULL OR title = '' THEN COALESCE(?, sort_title)
                     ELSE sort_title
                   END,
                   title = COALESCE(NULLIF(title, ''), ?),
                   year = COALESCE(year, ?),
                   folder_key = COALESCE(NULLIF(folder_key, ''), NULLIF(?, ''), ''),
                   folder_title = COALESCE(folder_title, ?),
                   art_media_id = COALESCE(art_media_id, ?),
                   updated_at = ?
             WHERE id = ?
            """,
            (
                payload["artist"],
                payload["sort_title"],
                payload["title"],
                payload["year"],
                payload["folder_key"],
                payload["folder_title"],
                payload["art_media_id"],
                payload["updated_at"],
                album_id,
            ),
        )
        return album_id
    cur = conn.execute(
        """
        INSERT INTO albums (
          source_key, artist, title, sort_title, year, folder_key, folder_title, art_media_id, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payload["source_key"],
            payload["artist"],
            payload["title"],
            payload["sort_title"],
            payload["year"],
            payload["folder_key"],
            payload["folder_title"],
            payload["art_media_id"],
            payload["created_at"],
            payload["updated_at"],
        ),
    )
    return int(cur.lastrowid)


def album_row_value(album: sqlite3.Row | dict[str, Any], key: str) -> Any:
    if isinstance(album, sqlite3.Row):
        return album[key] if key in album.keys() else None
    return album.get(key)


def album_merge_identity(album: sqlite3.Row | dict[str, Any]) -> tuple[str, str, int] | None:
    artist = normalize_album_identity_part(album_row_value(album, "artist"))
    title = normalize_album_identity_part(album_row_value(album, "title"))
    year_value = album_row_value(album, "year") or album_row_value(album, "merge_year")
    try:
        year = int(year_value)
    except (TypeError, ValueError):
        return None
    if not artist or not title:
        return None
    return (artist, title, year)


def reconcile_music_albums(conn: sqlite3.Connection) -> int:
    """Merge stale split album rows once cleaned labels prove the same identity."""

    rows = conn.execute(
        """
        SELECT a.*,
               COUNT(m.id) AS track_count,
               SUM(CASE WHEN COALESCE(m.label_dirty, 1) = 0 THEN 1 ELSE 0 END) AS clean_track_count,
               COALESCE(a.year, CASE WHEN MIN(m.year) = MAX(m.year) THEN MIN(m.year) END) AS merge_year,
               MIN(CASE WHEN m.art_path IS NOT NULL AND m.art_path != '' THEN m.id END) AS fallback_art_media_id
          FROM albums a
          JOIN media m ON m.album_id = a.id
         WHERE m.kind = 'music'
         GROUP BY a.id
         ORDER BY a.id
        """
    ).fetchall()
    by_identity: dict[tuple[str, str, int], list[sqlite3.Row]] = {}
    for row in rows:
        identity = album_merge_identity(row)
        if identity is None:
            continue
        by_identity.setdefault(identity, []).append(row)

    now = utcnow()
    repairs = 0
    for albums in by_identity.values():
        if len(albums) < 2:
            continue
        canonical = sorted(
            albums,
            key=lambda row: (
                -int(row["clean_track_count"] or 0),
                -int(row["track_count"] or 0),
                0 if row["art_media_id"] else 1,
                int(row["id"]),
            ),
        )[0]
        canonical_id = int(canonical["id"])
        duplicate_ids = [int(row["id"]) for row in albums if int(row["id"]) != canonical_id]
        if not duplicate_ids:
            continue
        canonical_year = canonical["year"] or canonical["merge_year"]
        candidate_art_media_id = canonical["art_media_id"] or canonical["fallback_art_media_id"]
        for row in albums:
            if candidate_art_media_id:
                break
            candidate_art_media_id = row["art_media_id"] or row["fallback_art_media_id"]

        placeholders = ",".join("?" for _ in duplicate_ids)
        conn.execute(f"UPDATE media SET album_id = ?, updated_at = ? WHERE album_id IN ({placeholders})", [canonical_id, now, *duplicate_ids])
        conn.execute(
            """
            UPDATE media
               SET artist = COALESCE(NULLIF(?, ''), artist),
                   album = ?,
                   year = COALESCE(?, year),
                   updated_at = ?
             WHERE album_id = ?
            """,
            (canonical["artist"], canonical["title"], canonical_year, now, canonical_id),
        )
        conn.execute(
            """
            UPDATE albums
               SET artist = ?,
                   title = ?,
                   sort_title = ?,
                   year = ?,
                   art_media_id = COALESCE(?, art_media_id),
                   updated_at = ?
             WHERE id = ?
            """,
            (
                canonical["artist"],
                canonical["title"],
                canonical["sort_title"],
                canonical_year,
                candidate_art_media_id,
                now,
                canonical_id,
            ),
        )
        conn.execute(f"DELETE FROM albums WHERE id IN ({placeholders})", duplicate_ids)
        repairs += len(duplicate_ids)

    orphaned = conn.execute(
        """
        SELECT a.id
          FROM albums a
          LEFT JOIN media m ON m.album_id = a.id
         WHERE m.id IS NULL
        """
    ).fetchall()
    for row in orphaned:
        conn.execute("DELETE FROM albums WHERE id = ?", (row["id"],))
        repairs += 1
    return repairs


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -32000")
    conn.execute("PRAGMA mmap_size = 268435456")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(settings: Settings) -> None:
    settings.ensure_dirs()
    with connect(settings.db_path) as conn:
        conn.executescript(SCHEMA)
        ensure_user_columns(conn)
        ensure_playback_conversion_job_columns(conn)
        ensure_conversion_worker_columns(conn)
        ensure_media_columns(conn)
        ensure_album_schema(conn)
        ensure_catalog_indexes(conn)
        ensure_user_api_token_columns(conn)
        backfill_media_album_ids(conn)
        reconcile_music_albums(conn)
        conn.execute("ANALYZE")
        ensure_user_settings_columns(conn)
        ensure_user_media_progress_columns(conn)
        ensure_user_list_columns(conn)


def ensure_user_columns(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
    for column, definition in USER_COLUMN_DEFINITIONS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique "
        "ON users(lower(email)) WHERE email IS NOT NULL AND email != ''"
    )


def ensure_playback_conversion_job_columns(conn: sqlite3.Connection) -> None:
    existing = {
        row["name"] for row in conn.execute("PRAGMA table_info(playback_conversion_jobs)").fetchall()
    }
    for column, definition in PLAYBACK_CONVERSION_JOB_COLUMN_DEFINITIONS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE playback_conversion_jobs ADD COLUMN {column} {definition}")


def ensure_conversion_worker_columns(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(conversion_workers)")}
    for column, default in (("video_encoder", "libx264"), ("hardware_decode", "cpu")):
        if column not in existing:
            conn.execute(f"ALTER TABLE conversion_workers ADD COLUMN {column} TEXT NOT NULL DEFAULT '{default}'")


def ensure_media_columns(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(media)").fetchall()}
    for column, definition in MEDIA_COLUMN_DEFINITIONS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE media ADD COLUMN {column} {definition}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_show_title ON media(show_title)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_plex_guid ON media(plex_guid)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_duplicate_of ON media(duplicate_of_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_album_id ON media(album_id)")


def ensure_catalog_indexes(conn: sqlite3.Connection) -> None:
    """Install indexes that match the catalog's real filters and sort orders."""

    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_media_movies_title_visible
          ON media(
            sort_title COLLATE NOCASE,
            COALESCE(year, 0),
            title COLLATE NOCASE,
            id
          )
          WHERE duplicate_of_id IS NULL AND kind IN ('movie', 'video');

        CREATE INDEX IF NOT EXISTS idx_media_movies_added_visible
          ON media(added_at DESC, id DESC)
          WHERE duplicate_of_id IS NULL AND kind IN ('movie', 'video');

        CREATE INDEX IF NOT EXISTS idx_media_kind_title_visible
          ON media(
            kind,
            sort_title COLLATE NOCASE,
            COALESCE(year, 0),
            title COLLATE NOCASE,
            id
          )
          WHERE duplicate_of_id IS NULL;

        CREATE INDEX IF NOT EXISTS idx_media_kind_added_visible
          ON media(kind, added_at DESC, id DESC)
          WHERE duplicate_of_id IS NULL;

        CREATE INDEX IF NOT EXISTS idx_media_kind_album_visible
          ON media(kind, album_id)
          WHERE duplicate_of_id IS NULL;

        CREATE INDEX IF NOT EXISTS idx_media_movie_identity_visible
          ON media(lower(sort_title), year)
          WHERE duplicate_of_id IS NULL
            AND kind IN ('movie', 'video')
            AND sort_title IS NOT NULL
            AND sort_title != ''
            AND year IS NOT NULL;

        CREATE INDEX IF NOT EXISTS idx_user_notifications_user_ordered
          ON user_notifications(user_id, created_at DESC, id DESC);

        CREATE INDEX IF NOT EXISTS idx_user_media_progress_user_completed
          ON user_media_progress(user_id, completed, last_watched_at DESC);

        CREATE INDEX IF NOT EXISTS idx_user_media_progress_media
          ON user_media_progress(media_id);

        CREATE INDEX IF NOT EXISTS idx_user_list_items_media
          ON user_list_items(media_id);

        CREATE INDEX IF NOT EXISTS idx_user_list_items_show
          ON user_list_items(show_title);

        CREATE INDEX IF NOT EXISTS idx_user_watch_events_media
          ON user_watch_events(media_id);

        CREATE INDEX IF NOT EXISTS idx_user_recommendations_media
          ON user_recommendations(media_id);
        """
    )
    tv_index_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_media_tv_show_episode_visible'"
    ).fetchone()
    expected_tv_index_sql = (
        "CREATE INDEX idx_media_tv_show_episode_visible "
        "ON media(show_title, season_number, episode_number, sort_title COLLATE NOCASE, id) "
        "WHERE kind = 'tv' AND duplicate_of_id IS NULL AND show_title IS NOT NULL AND show_title != ''"
    )
    current_sql = " ".join(str(tv_index_row["sql"] or "").split()) if tv_index_row else ""
    if current_sql != expected_tv_index_sql:
        conn.execute("DROP INDEX IF EXISTS idx_media_tv_show_episode_visible")
        conn.execute(expected_tv_index_sql)


def ensure_user_api_token_columns(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(user_api_tokens)").fetchall()}
    for column, definition in USER_API_TOKEN_COLUMN_DEFINITIONS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE user_api_tokens ADD COLUMN {column} {definition}")


def catalog_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM app_state WHERE key = 'catalog_revision'").fetchone()
    return int(row["value"] if isinstance(row, sqlite3.Row) else row[0]) if row else 0


def ensure_album_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS albums (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source_key TEXT NOT NULL UNIQUE,
          artist TEXT,
          title TEXT NOT NULL,
          sort_title TEXT NOT NULL,
          year INTEGER,
          folder_key TEXT NOT NULL DEFAULT '',
          folder_title TEXT,
          art_media_id INTEGER REFERENCES media(id) ON DELETE SET NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_albums_sort_title ON albums(sort_title)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_albums_artist ON albums(artist)")


def backfill_media_album_ids(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        """
        SELECT *
          FROM media
         WHERE kind = 'music'
           AND album IS NOT NULL
           AND album != ''
           AND album_id IS NULL
         ORDER BY COALESCE(label_dirty, 1), id
        """
    ).fetchall()
    updated = 0
    timestamp = utcnow()
    for row in rows:
        item = row_to_dict(row) or {}
        album_id = ensure_album_for_media(conn, item, timestamp)
        if not album_id:
            continue
        conn.execute("UPDATE media SET album_id = ? WHERE id = ?", (album_id, item["id"]))
        updated += 1
    return updated


def ensure_user_settings_columns(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(user_settings)").fetchall()}
    for column, definition in USER_SETTINGS_COLUMN_DEFINITIONS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE user_settings ADD COLUMN {column} {definition}")


def ensure_user_media_progress_columns(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(user_media_progress)").fetchall()}
    for column, definition in USER_MEDIA_PROGRESS_COLUMN_DEFINITIONS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE user_media_progress ADD COLUMN {column} {definition}")


def ensure_user_list_columns(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(user_lists)").fetchall()}
    for column, definition in USER_LIST_COLUMN_DEFINITIONS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE user_lists ADD COLUMN {column} {definition}")


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def rows_to_dicts(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [row_to_dict(row) or {} for row in rows]
