from __future__ import annotations

import sqlite3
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
  role TEXT NOT NULL DEFAULT 'user',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_settings (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  show_activity INTEGER NOT NULL DEFAULT 0,
  show_taste INTEGER NOT NULL DEFAULT 0,
  avatar_path TEXT,
  movie_taste_description TEXT,
  music_taste_description TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_api_tokens (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  token_prefix TEXT NOT NULL,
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
  track INTEGER,
  summary TEXT,
  plex_guid TEXT,
  plex_rating_key INTEGER,
  metadata_source TEXT,
  content_rating TEXT,
  rating REAL,
  audience_rating REAL,
  external_ratings TEXT,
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
"""


MEDIA_COLUMN_DEFINITIONS = {
    "plex_guid": "TEXT",
    "plex_rating_key": "INTEGER",
    "metadata_source": "TEXT",
    "content_rating": "TEXT",
    "rating": "REAL",
    "audience_rating": "REAL",
    "external_ratings": "TEXT",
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
    "label_dirty": "INTEGER NOT NULL DEFAULT 1",
    "label_cleaned_at": "TEXT",
    "duplicate_of_id": "INTEGER REFERENCES media(id) ON DELETE SET NULL",
}

USER_SETTINGS_COLUMN_DEFINITIONS = {
    "show_taste": "INTEGER NOT NULL DEFAULT 0",
    "avatar_path": "TEXT",
    "movie_taste_description": "TEXT",
    "music_taste_description": "TEXT",
}

USER_MEDIA_PROGRESS_COLUMN_DEFINITIONS = {
    "user_rating": "INTEGER",
    "seen_at": "TEXT",
}

USER_LIST_COLUMN_DEFINITIONS = {
    "is_temporary": "INTEGER NOT NULL DEFAULT 0",
}


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(settings: Settings) -> None:
    settings.ensure_dirs()
    with connect(settings.db_path) as conn:
        conn.executescript(SCHEMA)
        ensure_media_columns(conn)
        ensure_user_settings_columns(conn)
        ensure_user_media_progress_columns(conn)
        ensure_user_list_columns(conn)


def ensure_media_columns(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(media)").fetchall()}
    for column, definition in MEDIA_COLUMN_DEFINITIONS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE media ADD COLUMN {column} {definition}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_show_title ON media(show_title)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_plex_guid ON media(plex_guid)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_duplicate_of ON media(duplicate_of_id)")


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
