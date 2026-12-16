from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from .config import Settings
from .database import ensure_album_for_media, reconcile_music_albums

VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mkv", ".mov", ".avi", ".webm", ".ts", ".m2ts", ".mts"}
AUDIO_EXTENSIONS = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav"}
SUBTITLE_EXTENSIONS = {".srt", ".vtt", ".ass", ".ssa"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
MOVIE_LIKE_KINDS = {"movie", "video"}
COVER_FILENAMES = {
    "cover",
    "folder",
    "front",
    "album",
    "albumart",
    "album art",
}
MEDIA_LIST_FIELDS = {"genres", "tags", "collections", "countries", "directors", "writers", "actors"}
MEDIA_JSON_LIST_FIELDS = {"external_ratings", "audio_tracks", "subtitle_tracks"}
MEDIA_JSON_OBJECT_FIELDS = {"media_probe", "processing_plan"}
MEDIA_JSON_FIELDS = MEDIA_JSON_LIST_FIELDS | MEDIA_JSON_OBJECT_FIELDS
TV_IDENTITY_FIELDS = {
    "show_title",
    "season_number",
    "episode_number",
    "episode_title",
    "parent_title",
    "grandparent_title",
}
MEDIA_REQUIRED_COLUMNS = ["title", "sort_title", "kind", "library", "container", "mime_type", "size_bytes"]
MEDIA_OPTIONAL_COLUMNS = [
    "year",
    "duration_seconds",
    "width",
    "height",
    "artist",
    "album",
    "album_id",
    "track",
    "summary",
    "plex_guid",
    "plex_rating_key",
    "metadata_source",
    "classification_source",
    "classification_rule_key",
    "content_rating",
    "rating",
    "audience_rating",
    "external_ratings",
    "audio_tracks",
    "subtitle_tracks",
    "media_probe",
    "processing_plan",
    "source_fingerprint",
    "scan_fingerprint",
    "hls_status",
    "hls_version",
    "hls_error",
    "hls_updated_at",
    "playback_optimization_candidate",
    "playback_optimization_reason",
    "playback_optimized_at",
    "originally_available_at",
    "tagline",
    "studio",
    "genres",
    "tags",
    "collections",
    "countries",
    "directors",
    "writers",
    "actors",
    "show_title",
    "season_number",
    "episode_number",
    "episode_title",
    "parent_title",
    "grandparent_title",
    "art_path",
    "art_source",
    "label_dirty",
    "label_cleaned_at",
]
ScanProgressCallback = Callable[[str, str | None, int | None, int | None], None]
MEDIA_LABEL_COLUMNS = {
    "title",
    "sort_title",
    "year",
    "artist",
    "album",
    "track",
    "show_title",
    "season_number",
    "episode_number",
    "episode_title",
    "parent_title",
    "grandparent_title",
}
MUSIC_RELEASE_NOISE_RE = re.compile(
    r"\b("
    r"discograph(?:y|ies)|dyscograph(?:y|ies)|flac|mp3|m4a|aac|ogg|opus|wav|lossless|"
    r"logs?|scans?|cue|eac|covers?|booklets?|wallpapers?|comics?|"
    r"mfsl|ultradisc|remaster(?:ed)?|deluxe|expanded|anniversary|"
    r"editions?|vinyl|sacd|cd|24bit|16bit|"
    r"rutracker|torrent|webrip|web-dl|bluray|x264|x265|h264|h265"
    r")\b",
    flags=re.I,
)
MUSIC_TECHNICAL_NOISE_RE = re.compile(
    r"\b("
    r"flac|mp3|m4a|aac|ogg|opus|wav|lossless|hi[-\s]?res|"
    r"pmedia|qobuz|tidal|deezer|bandcamp|beatport|rutracker|torrent|"
    r"web(?:rip|[-\s]?dl)?|bluray|x264|x265|h264|h265|"
    r"\d{1,3}\s*[-\s]?bit(?:\s*[-\s]?\d+(?:[.\s]\d+)?\s*khz)?|"
    r"\d+(?:[.\s]\d+)?\s*khz|\d{3,4}\s*kbps"
    r")\b",
    flags=re.I,
)
MUSIC_TRAILING_TECHNICAL_SUFFIX_RE = re.compile(
    r"\s*(?:[-–|]\s*)?("
    r"flac|mp3|m4a|aac|ogg|opus|wav|lossless|hi[-\s]?res|"
    r"pmedia|qobuz|tidal|deezer|bandcamp|beatport|rutracker|torrent|"
    r"\d{1,3}\s*[-\s]?bit(?:\s*[-\s]?\d+(?:[.\s]\d+)?\s*khz)?|"
    r"\d+(?:[.\s]\d+)?\s*khz|\d{3,4}\s*kbps"
    r")\s*$",
    flags=re.I,
)
MUSIC_TRAILING_DECORATION_RE = re.compile(r"[\s\-–_]*(?:[★☆⭐✭✮✯✰]+|️)+\s*$")
TRAILING_UPLOADER_RE = re.compile(r"\s+\b[a-z][a-z0-9]*\d{2,}[a-z0-9]*\b\s*$", flags=re.I)
PLAYBACK_TRANSCODE_AUDIO_CODECS = {
    "ac3",
    "eac3",
    "dts",
    "dca",
    "truehd",
    "mlp",
    "flac",
    "pcm_s16le",
    "pcm_s24le",
    "pcm_f32le",
}
PLAYBACK_OPTIMIZATION_CONTAINERS = {
    "avi",
    "flv",
    "m2ts",
    "mkv",
    "mov",
    "mpeg",
    "mpg",
    "ogv",
    "ts",
    "webm",
    "wmv",
}
TITLE_SMALL_WORDS = {
    "a",
    "an",
    "and",
    "as",
    "at",
    "but",
    "by",
    "for",
    "from",
    "in",
    "nor",
    "of",
    "on",
    "or",
    "the",
    "to",
    "with",
}
MUSIC_CATEGORY_FOLDERS = {
    "album",
    "albums",
    "ep",
    "eps",
    "single",
    "singles",
    "soundtrack",
    "soundtracks",
}
DOWNLOAD_CATEGORY_DIRS = {
    "movies",
    "films",
    "series",
    "tv",
    "tv-shows",
    "anime",
    "filmweb-backlog",
    "music",
    "_nvme",
}
DOWNLOAD_MOVIE_CATEGORY_DIRS = {"movies", "films", "filmweb-backlog"}
IGNORED_DIRECTORY_NAMES = {
    "#recycle",
    "@eaDir",
    ".migration-import-overlaps",
    ".remote-processing",
    ".Trash",
    ".Trashes",
}
MUSIC_LIBRARY_ROOTS = {
    "data",
    "downloads",
    "music",
    "movies",
    "tv",
    "plex",
    "series",
    "filmweb-backlog",
    "films",
    "tv-shows",
    "anime",
    "_nvme",
}
MUSIC_DISC_FOLDER_RE = re.compile(r"^(?:cd|disc|disk)\s*[-_ ]?\s*0*\d{1,2}(?:\s*(?:[\[(].*[\])]|\b.*))?$", flags=re.I)
VIDEO_RELEASE_MARKER_RE = re.compile(
    r"\b(?:1080p?|720p?|2160p?|4k|uhd|bluray|blu[-_. ]?ray|web[-_. ]?dl|webrip|hdtv|hdrip|dvdrip|"
    r"x264|x265|h\.?264|h\.?265|hevc|remux|amzn|nf|ddp|aac|dts)\b",
    flags=re.I,
)
RELEASE_SOURCE_PREFIX_RE = re.compile(
    r"^\s*(?:www\.)?[A-Za-z0-9][A-Za-z0-9.-]*\.(?:com|org|net|tv|to|cc|io|me|info|biz|co|ws)"
    r"\s*(?:[-–—:]+|\s{2,})\s*",
    flags=re.I,
)
GROUPED_EPISODE_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])(?P<episode>\d{2,3})(?![A-Za-z0-9])")
GROUPED_EPISODE_SPECIAL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<marker>OP|ED)(?P<index>\d{0,2})(?![A-Za-z0-9])",
    flags=re.I,
)
GROUPED_EPISODE_SEASON_RE = re.compile(r"\bseason[\s._-]*0*(?P<season>\d{1,3})(?!\d)", flags=re.I)
GROUPED_EPISODE_MULTI_SEASON_RE = re.compile(
    r"\bseasons?[\s._-]*\d{1,3}\s*(?:&|and|through|to|-)\s*\d{1,3}\b",
    flags=re.I,
)
GROUPED_EPISODE_HASH_RE = re.compile(r"^[A-Fa-f0-9]{8,}$")
GROUPED_EPISODE_RELEASE_NOISE_RE = re.compile(
    r"(?:\d{3,4}\s*x\s*\d{3,4}|1080p?|720p?|2160p?|4k|uhd|bluray|blu[-_. ]?ray|"
    r"web[-_. ]?dl|webrip|hdtv|hdrip|dvdrip|x264|x265|h\.?264|h\.?265|hevc|remux|"
    r"flac|aac|ac-?3|e-?ac-?3|dts|truehd|atmos|"
    r"dual\s+audio|multi(?:ple)?\s+audio|10\s*bit|hi10p)",
    flags=re.I,
)
GROUPED_EPISODE_MIN_COUNT = 3
GROUPED_EPISODE_MIN_DENSITY = 0.6


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def supported_media(path: Path, root: Path | None = None) -> bool:
    return (
        not ignored_media_path(path, root=root)
        and path.suffix.lower() in VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
        and not auxiliary_media_path(path)
    )


def ignored_media_path(path: Path, root: Path | None = None) -> bool:
    if path.name.startswith(".") or any(
        part.startswith("._") or part in IGNORED_DIRECTORY_NAMES for part in path.parts
    ):
        return True
    if root is not None:
        try:
            relative = path.relative_to(root)
        except ValueError:
            return False
        if any(part.startswith(".") or part in IGNORED_DIRECTORY_NAMES for part in relative.parts):
            return True
    return False


def auxiliary_media_path(path: Path) -> bool:
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        return False
    normalized_parts = [re.sub(r"[\s._-]+", " ", part).strip().lower() for part in path.parts]
    stem = re.sub(r"[\s._-]+", " ", path.stem).strip().lower()
    if stem in {"sample", "trailer", "extras", "featurette", "featurettes", "ciekawe filmy seriale"}:
        return True
    if re.search(r"\b(sample|trailer|theatrical trailer|featurette|behind the scenes|deleted scenes)\b", stem):
        return True
    if re.search(r"\b(ncop|nced|creditless opening|creditless ending|clean opening|clean ending)\b", stem):
        return True
    if any(part in {"samples", "sample", "trailers", "trailer", "extras", "featurettes", "featurette"} for part in normalized_parts):
        return True
    try:
        if path.stat().st_size < 25 * 1024 * 1024:
            return True
    except OSError:
        pass
    return False


def media_kind_for_path(path: Path, default_kind: str = "movie", downloads_dir: Path | None = None) -> str:
    suffix = path.suffix.lower()
    if suffix in AUDIO_EXTENSIONS:
        return "music"
    if default_kind == "tv":
        return "tv"
    if default_kind == "download":
        if downloads_dir is not None:
            try:
                relative = path.relative_to(downloads_dir)
            except ValueError:
                relative = None
            if relative and len(relative.parts) >= 2 and relative.parts[0].lower() in DOWNLOAD_MOVIE_CATEGORY_DIRS:
                return "movie"
        return "video"
    return "movie"


def clean_title(raw: str) -> tuple[str, int | None]:
    name = re.sub(r"[._]+", " ", raw)
    name = re.sub(r"\s+", " ", name).strip()
    year_match = re.search(r"\b(19\d{2}|20\d{2})\b", name)
    year = int(year_match.group(1)) if year_match else None
    if year_match:
        name = name[: year_match.start()]
    name = re.sub(r"\b(1080p|720p|2160p|4k|bluray|webrip|web-dl|x264|x265|h264|h265)\b", "", name, flags=re.I)
    name = clean_title_punctuation(name)
    return (name or raw, year)


def clean_video_release_annotations(raw: str) -> str:
    """Remove explicit technical annotations without interpreting title years."""
    technical = False

    def remove_technical(match: re.Match[str]) -> str:
        nonlocal technical
        if VIDEO_RELEASE_MARKER_RE.search(match[0]):
            technical = True
            return ""
        return match[0]

    title = re.sub(r"\[[^\[\]]*\]|\([^()]*\)", remove_technical, raw)
    if technical:
        # Fansub group names are unambiguous here; arbitrary leading brackets
        # can be part of an official title such as [REC] and must survive.
        title = re.sub(r"^\s*\[[A-Za-z0-9_.-]*subs\]\s*", "", title, flags=re.I)
    return clean_title_punctuation(title) or raw


def clean_video_release_title(raw: str) -> tuple[str, int | None]:
    return clean_title(clean_video_release_annotations(RELEASE_SOURCE_PREFIX_RE.sub("", raw)))


def generic_video_folder_name(value: str | None) -> bool:
    if not value:
        return True
    text = re.sub(r"[\s._-]+", " ", value).strip().lower()
    return text in {
        "data",
        "downloads",
        "download",
        "movies",
        "movie",
        "films",
        "film",
        "tv",
        "tv shows",
        "series",
        "anime",
        "music",
        "filmweb backlog",
        "nvme",
        "video",
        "videos",
    } or bool(re.fullmatch(r"season\s*\d{1,3}", text))


def video_title_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def video_stem_looks_like_release_stub(raw: str, title: str, year: int | None, parent_title: str) -> bool:
    if year or not VIDEO_RELEASE_MARKER_RE.search(raw):
        return False
    title_key = video_title_key(title)
    parent_key = video_title_key(parent_title)
    if title_key and title_key == parent_key:
        return True
    scene_name = re.match(r"^(?P<group>[A-Za-z0-9]{1,8})[-_](?P<title>.+)$", title)
    if not scene_name or scene_name.group("group").lower() in TITLE_SMALL_WORDS:
        return False
    scene_title_key = video_title_key(VIDEO_RELEASE_MARKER_RE.sub("", scene_name.group("title")))
    return bool(scene_title_key and parent_key and SequenceMatcher(None, scene_title_key, parent_key).ratio() >= 0.85)


def infer_video_title_from_path(path: Path, title: str, year: int | None) -> tuple[str, int | None]:
    parent_raw = path.parent.name
    if generic_video_folder_name(parent_raw):
        return title, year
    parent_title, parent_year = clean_video_release_title(parent_raw)
    if generic_video_folder_name(parent_title):
        return title, year
    parent_has_release_signal = bool(parent_year or VIDEO_RELEASE_MARKER_RE.search(parent_raw) or RELEASE_SOURCE_PREFIX_RE.search(parent_raw))
    if not parent_has_release_signal:
        return title, year
    if video_stem_looks_like_release_stub(path.stem, title, year, parent_title):
        return parent_title, parent_year or year
    return title, year


def collapse_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip(" -_")


def clean_title_punctuation(value: str) -> str:
    text = re.sub(r"\s+", " ", value).strip(" -_.")
    text = re.sub(r"[\s._-]*[\[({]+$", "", text)
    text = re.sub(r"^[\])}]+[\s._-]*", "", text)
    return text.strip(" -_.")


def display_title_case(value: str) -> str:
    words = re.split(r"(\s+)", collapse_whitespace(value))
    cased: list[str] = []
    word_index = 0
    for token in words:
        if not token or token.isspace():
            cased.append(token)
            continue
        lower = token.lower()
        if lower in TITLE_SMALL_WORDS and word_index > 0:
            cased.append(lower)
        elif token.isupper() and 1 < len(token) <= 4:
            cased.append(token)
        else:
            cased.append(token[:1].upper() + token[1:].lower())
        word_index += 1
    return "".join(cased).strip()


def canonical_show_title(value: str | None) -> str | None:
    if not value:
        return None
    title, _ = clean_title(str(value))
    title = clean_title_punctuation(title)
    if not title:
        return None
    return display_title_case(title)


def normalized_folder_key(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", " ", str(value).lower()).strip()


def is_music_category_folder(value: str | None) -> bool:
    return normalized_folder_key(value) in MUSIC_CATEGORY_FOLDERS


def is_music_library_root(value: str | None) -> bool:
    return normalized_folder_key(value) in MUSIC_LIBRARY_ROOTS


def music_release_date_match(value: str | None) -> re.Match[str] | None:
    if not value:
        return None
    return re.match(r"^(19\d{2}|20\d{2})(?:[\s._-]+(?:\d{1,2}|xx)){0,2}\s*[-–]\s*(.+)$", str(value), flags=re.I)


def looks_like_release_date_only(value: str | None) -> bool:
    if not value:
        return False
    return bool(re.fullmatch(r"(19\d{2}|20\d{2})(?:[\s._-]+(?:\d{1,2}|xx)){0,2}", str(value).strip(), flags=re.I))


def is_music_disc_folder(value: str | None) -> bool:
    if not value:
        return False
    return bool(MUSIC_DISC_FOLDER_RE.fullmatch(collapse_whitespace(re.sub(r"[._]+", " ", str(value)))))


def music_disc_number_from_path(path: str | None) -> int | None:
    if not path:
        return None
    for part in reversed(Path(path).parts[:-1]):
        if not is_music_disc_folder(part):
            continue
        match = re.search(r"(?:cd|disc|disk)\s*[-_ ]?\s*0*(\d{1,2})", part, flags=re.I)
        if match:
            return int(match.group(1))
    return None


def music_track_order(item: dict[str, Any]) -> tuple[Any, ...]:
    try:
        track = int(item.get("track") or 9999)
    except (TypeError, ValueError):
        track = 9999
    return (
        music_disc_number_from_path(item.get("path")) or 1,
        track,
        normalize_sort_title(str(item.get("title") or "")),
        str(item.get("path") or "").lower(),
    )


def has_music_release_noise(value: str | None) -> bool:
    return bool(value and (MUSIC_RELEASE_NOISE_RE.search(value) or has_music_technical_noise(value)))


def has_music_technical_noise(value: str | None) -> bool:
    return bool(value and MUSIC_TECHNICAL_NOISE_RE.search(value))


def strip_noisy_brackets(value: str, *, technical_only: bool = False) -> str:
    def replace(match: re.Match[str]) -> str:
        content = match.group(1)
        is_noise = has_music_technical_noise(content) if technical_only else has_music_release_noise(content)
        return " " if is_noise else match.group(0)

    return re.sub(r"[\[(]([^\])]+)[\])]", replace, value)


def strip_music_release_suffixes(value: str) -> str:
    cleaned = value
    while True:
        next_value = MUSIC_TRAILING_DECORATION_RE.sub("", cleaned)
        next_value = MUSIC_TRAILING_TECHNICAL_SUFFIX_RE.sub("", next_value)
        next_value = collapse_whitespace(next_value)
        if next_value == cleaned:
            return cleaned
        cleaned = next_value


def strip_trailing_music_years(value: str) -> tuple[str, int | None]:
    text = value
    year = None
    while True:
        match = re.search(r"\s*[\[(]\s*(19\d{2}|20\d{2})\s*[\])]\s*$", text)
        if not match:
            return collapse_whitespace(text), year
        year = int(match.group(1))
        text = text[: match.start()]


def clean_music_release_text(value: str | None, *, strip_discography: bool = True) -> str | None:
    if not value:
        return None
    original = str(value)
    noisy = has_music_release_noise(original)
    cleaned = re.sub(r"[._]+", " ", original)
    cleaned = strip_noisy_brackets(cleaned)
    if strip_discography:
        cleaned = re.sub(r"\b(?:discograph|dyscograph)(?:y|ies)\b\s*(?:\d{4}\s*[-–]\s*\d{4})?", " ", cleaned, flags=re.I)
    if noisy:
        cleaned = TRAILING_UPLOADER_RE.sub("", cleaned)
    cleaned = strip_music_release_suffixes(cleaned)
    cleaned = collapse_whitespace(cleaned)
    return cleaned or None


def restore_music_initialisms(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        letters = re.split(r"\s+", match.group(1).strip())
        return ".".join(letter.upper() for letter in letters) + "."

    return re.sub(r"\b([A-Za-z](?!')(?:\s+[A-Za-z](?!')){1,})\b", replace, value)


def clean_music_folder_title(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = re.sub(r"[._]+", " ", str(value))
    if has_music_release_noise(cleaned):
        cleaned = TRAILING_UPLOADER_RE.sub("", cleaned)
    cleaned = strip_noisy_brackets(cleaned, technical_only=True)
    cleaned = strip_music_release_suffixes(cleaned)
    cleaned = collapse_whitespace(cleaned)
    if not music_release_date_match(cleaned) and " - " in cleaned:
        left, right = cleaned.split(" - ", 1)
        if sanitize_music_artist(left):
            right_album, _ = sanitize_music_album(right)
            if right_album:
                cleaned = right_album
    return restore_music_initialisms(cleaned) if cleaned else None


def sanitize_music_artist(value: str | None) -> str | None:
    if not value:
        return None
    text = collapse_whitespace(re.sub(r"[._]+", " ", str(value)))
    if is_music_category_folder(text) or is_music_library_root(text) or looks_like_release_date_only(text) or is_music_disc_folder(text):
        return None
    if " - " in text:
        left, right = text.split(" - ", 1)
        if has_music_release_noise(right):
            text = left
    return clean_music_release_text(text) or None


def sanitize_music_album(value: str | None) -> tuple[str | None, int | None]:
    if is_music_disc_folder(value) or is_music_category_folder(value) or is_music_library_root(value):
        return None, None
    text = clean_music_release_text(value)
    if not text:
        return None, None
    year = None
    match = music_release_date_match(text)
    if match:
        year = int(match.group(1))
        text = collapse_whitespace(match.group(2))
    text, trailing_year = strip_trailing_music_years(text)
    year = year or trailing_year
    text = restore_music_initialisms(text)
    return text or None, year


def music_metadata_from_path(path: str | Path | None) -> dict[str, Any]:
    if not path:
        return {}
    parts = list(Path(path).parts)
    if len(parts) < 3:
        return {}
    parent = parts[-2]
    album_folder = parent
    artist_index = len(parts) - 3
    disc_title = None
    if is_music_disc_folder(parent) and len(parts) >= 4:
        disc_title = parent
        album_folder = parts[-3]
        artist_index = len(parts) - 4
    artist_folder = parts[artist_index] if artist_index >= 0 else None
    category = None
    if is_music_category_folder(artist_folder) and artist_index - 1 >= 0:
        category = artist_folder
        artist_folder = parts[artist_index - 1]
    elif is_music_library_root(artist_folder):
        artist_folder = None

    artist = sanitize_music_artist(artist_folder)
    album, year = sanitize_music_album(album_folder)
    if not album and normalized_folder_key(album_folder) in {"soundtrack", "soundtracks"}:
        album = display_title_case(str(album_folder))
        if artist_folder:
            clean_artist, artist_year = clean_title(str(artist_folder))
            artist = canonical_show_title(clean_artist) or artist
            year = year or artist_year
    if not artist and album_folder and " - " in album_folder:
        candidate_artist, candidate_album = album_folder.split(" - ", 1)
        artist = sanitize_music_artist(candidate_artist)
        album, candidate_year = sanitize_music_album(candidate_album)
        year = year or candidate_year

    folder_title = clean_music_folder_title(album_folder)
    if folder_title and is_music_disc_folder(folder_title):
        folder_title = None
    return {
        "artist": artist,
        "album": album,
        "year": year,
        "folder_title": folder_title,
        "category": category,
        "disc_title": disc_title,
    }


def bad_music_artist(value: str | None) -> bool:
    return (
        not value
        or is_music_category_folder(value)
        or is_music_library_root(value)
        or is_music_disc_folder(value)
        or looks_like_release_date_only(value)
        or bool(value and has_music_release_noise(value))
    )


def bad_music_album(value: str | None) -> bool:
    return (
        not value
        or is_music_category_folder(value)
        or is_music_library_root(value)
        or is_music_disc_folder(value)
        or looks_like_release_date_only(value)
    )


def clear_media_field(item: dict[str, Any], field: str) -> None:
    clear_fields = set(item.get("_clear_fields") or [])
    clear_fields.add(field)
    item["_clear_fields"] = sorted(clear_fields)
    item[field] = None


def repair_music_metadata_from_path(item: dict[str, Any]) -> dict[str, Any]:
    path_meta = music_metadata_from_path(item.get("path"))
    if path_meta.get("artist") and bad_music_artist(item.get("artist")):
        item["artist"] = path_meta["artist"]
    if path_meta.get("album") and bad_music_album(item.get("album")):
        item["album"] = path_meta["album"]
    if path_meta.get("year") and not item.get("year"):
        item["year"] = path_meta["year"]
    folder_title = path_meta.get("folder_title")
    if folder_title and folder_title != item.get("album"):
        item["parent_title"] = folder_title
    elif item.get("parent_title"):
        clear_media_field(item, "parent_title")
    if path_meta.get("artist"):
        item["grandparent_title"] = path_meta["artist"]
    return item


def sanitize_music_title(value: str | None) -> str | None:
    if not value:
        return None
    text = re.sub(r"^\s*\d{1,3}\s*[/.-]?\s*[-_.]\s*", "", str(value))
    title, _ = clean_title(text)
    return clean_music_release_text(title, strip_discography=False) or collapse_whitespace(str(value)) or None


def music_sort_title(item: dict[str, Any]) -> str:
    track = item.get("track")
    try:
        track_text = f"{int(track):03d}" if track is not None else ""
    except (TypeError, ValueError):
        track_text = ""
    return normalize_sort_title(
        " ".join(
            part
            for part in [
                item.get("artist") or "",
                item.get("album") or "",
                track_text,
                item.get("title") or "",
            ]
            if part
        )
    )


def sanitize_media_item(item: dict[str, Any]) -> dict[str, Any]:
    if item.get("kind") != "music":
        return item
    title = sanitize_music_title(item.get("title"))
    if title:
        item["title"] = title
    artist = sanitize_music_artist(item.get("artist"))
    if artist:
        item["artist"] = artist
    album, album_year = sanitize_music_album(item.get("album"))
    if album:
        item["album"] = album
    if album_year and not item.get("year"):
        item["year"] = album_year
    parent_title, parent_year = sanitize_music_album(item.get("parent_title"))
    if parent_title:
        item["parent_title"] = parent_title
    if parent_year and not item.get("year"):
        item["year"] = parent_year
    grandparent_title = sanitize_music_artist(item.get("grandparent_title"))
    if grandparent_title:
        item["grandparent_title"] = grandparent_title
    item = repair_music_metadata_from_path(item)
    item["sort_title"] = music_sort_title(item)
    return item


def parse_episode_filename(raw: str) -> dict[str, Any] | None:
    name = re.sub(r"[._]+", " ", raw)
    name = re.sub(r"\s+", " ", name).strip()
    patterns = [
        r"^(?P<show>.+?)\s+S(?P<season>\d{1,2})E(?P<episode>\d{1,3})(?:\s+(?P<title>.*))?$",
        r"^(?P<show>.+?)\s+(?P<season>\d{1,2})x(?P<episode>\d{1,3})(?:\s+(?P<title>.*))?$",
        r"^(?P<show>.+?)\s+Season\s*(?P<season>\d{1,2})\s+Episode\s*(?P<episode>\d{1,3})(?:\s+(?P<title>.*))?$",
    ]
    for pattern in patterns:
        match = re.match(pattern, name, flags=re.I)
        if not match:
            continue
        show_title = canonical_show_title(match.group("show"))
        episode_title = clean_episode_title(match.group("title") or "")
        return {
            "show_title": show_title,
            "season_number": int(match.group("season")),
            "episode_number": int(match.group("episode")),
            "episode_title": episode_title,
        }
    return None


def grouped_episode_show_title(raw: str) -> str | None:
    text = collapse_whitespace(re.sub(r"[._]+", " ", raw))
    while True:
        leading_group = re.match(r"^\s*\[[^\]]+\]\s*(?P<rest>.+)$", text)
        if not leading_group or not re.search(r"[A-Za-z]", leading_group.group("rest")):
            break
        text = collapse_whitespace(leading_group.group("rest"))
    while True:
        trailing_group = re.search(r"\s*[\[(](?P<content>[^\])]+)[\])]\s*$", text)
        if not trailing_group:
            break
        content = trailing_group.group("content")
        if not GROUPED_EPISODE_RELEASE_NOISE_RE.search(content):
            break
        text = collapse_whitespace(text[: trailing_group.start()])
    return canonical_show_title(text)


def parse_folder_episode(path: Path) -> dict[str, Any] | None:
    """Read Polish episode markers with the show identity supplied by a folder."""
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        return None
    match = re.fullmatch(
        r"(?:\d{1,4}\s*[-–—]\s*)?odc(?:inek)?\.?\s*(?P<episode>\d{1,3})"
        r"\s*[-–—]\s*(?P<title>.+)",
        path.stem, flags=re.I,
    )
    if not match or int(match.group("episode")) < 1:
        return None
    parent = path.parent
    season = re.fullmatch(r"(?:season|sezon|s)\s*(\d{1,2})", parent.name, flags=re.I)
    show_folder = parent.parent if season else parent
    if show_folder.name.lower() in ({"movies", "tv", "downloads", "videos", "seriale", "filmy"} | DOWNLOAD_CATEGORY_DIRS):
        return None
    show_title = grouped_episode_show_title(show_folder.name)
    if not show_title:
        return None
    return {
        "show_title": show_title,
        "season_number": int(season.group(1)) if season else 1,
        "episode_number": int(match.group("episode")),
        "episode_title": clean_episode_title(match.group("title")),
        "classification_source": "filename-folder-episode",
    }


def grouped_episode_key(path: Path, show_title: str) -> tuple[str, str]:
    return str(path.parent), normalized_folder_key(show_title)


def grouped_episode_season_number(path: Path) -> int | None:
    for parent in path.parents:
        name = collapse_whitespace(re.sub(r"[._]+", " ", parent.name))
        if not name or GROUPED_EPISODE_MULTI_SEASON_RE.search(name):
            continue
        match = GROUPED_EPISODE_SEASON_RE.search(name)
        if match:
            season = int(match.group("season"))
            return season if season > 0 else None
    return None


def grouped_episode_ancestor_matches(path: Path, show_title: str, season_number: int | None) -> bool:
    show_key = normalized_folder_key(show_title)
    if not show_key:
        return False
    for parent in path.parents:
        parent_title = grouped_episode_show_title(parent.name)
        parent_key = normalized_folder_key(parent_title)
        if parent_key == show_key:
            return True
        # A season marker is strong evidence that this is a release folder, so
        # allow the clean show name to sit inside a longer batch-release label.
        if season_number is not None and f" {show_key} " in f" {parent_key} ":
            return True
    return False


def grouped_episode_title(raw: str) -> str | None:
    text = collapse_whitespace(raw).lstrip("-_").strip()
    while text:
        trailing_group = re.search(r"\s*[\[(](?P<content>[^\])]+)[\])]\s*$", text)
        if not trailing_group:
            break
        content = collapse_whitespace(trailing_group.group("content"))
        if not (GROUPED_EPISODE_RELEASE_NOISE_RE.search(content) or GROUPED_EPISODE_HASH_RE.fullmatch(content)):
            break
        text = collapse_whitespace(text[: trailing_group.start()])
    if not text or GROUPED_EPISODE_RELEASE_NOISE_RE.fullmatch(text):
        return None
    return clean_episode_title(text)


def bare_numbered_episode_candidate(path: Path) -> dict[str, Any] | None:
    if path.suffix.lower() not in VIDEO_EXTENSIONS or parse_episode_filename(path.stem):
        return None
    season_number = grouped_episode_season_number(path)
    name = collapse_whitespace(re.sub(r"[._]+", " ", path.stem))
    for match in reversed(list(GROUPED_EPISODE_NUMBER_RE.finditer(name))):
        episode_number = int(match.group("episode"))
        if not 1 <= episode_number <= 999:
            continue
        show_title = grouped_episode_show_title(name[: match.start()])
        if show_title and grouped_episode_ancestor_matches(path, show_title, season_number):
            return {
                "show_title": show_title,
                "season_number": season_number or 1,
                "episode_number": episode_number,
                "episode_title": grouped_episode_title(name[match.end() :]),
            }
    return None


def grouped_episode_special_candidate(path: Path) -> dict[str, Any] | None:
    if path.suffix.lower() not in VIDEO_EXTENSIONS or parse_episode_filename(path.stem):
        return None
    name = collapse_whitespace(re.sub(r"[._]+", " ", path.stem))
    for match in GROUPED_EPISODE_SPECIAL_RE.finditer(name):
        prefix = re.sub(r"\bTV\s*$", "", name[: match.start()], flags=re.I).strip()
        show_title = grouped_episode_show_title(prefix)
        if not show_title or not grouped_episode_ancestor_matches(path, show_title, grouped_episode_season_number(path)):
            continue
        explicit_index = int(match.group("index")) if match.group("index") else None
        return {
            "show_title": show_title,
            "marker": match.group("marker").upper(),
            "explicit_index": explicit_index,
        }
    return None


def infer_grouped_episode_hints(paths: list[Path]) -> dict[str, dict[str, Any]]:
    numbered_groups: dict[tuple[str, str], list[tuple[Path, dict[str, Any]]]] = {}
    special_groups: dict[tuple[str, str], list[tuple[Path, dict[str, Any]]]] = {}
    for path in paths:
        numbered = bare_numbered_episode_candidate(path)
        if numbered:
            numbered_groups.setdefault(grouped_episode_key(path, numbered["show_title"]), []).append((path, numbered))
            continue
        special = grouped_episode_special_candidate(path)
        if special:
            special_groups.setdefault(grouped_episode_key(path, special["show_title"]), []).append((path, special))

    accepted_groups: list[list[tuple[Path, dict[str, Any]]]] = []
    for key, entries in numbered_groups.items():
        episode_numbers = sorted({int(item["episode_number"]) for _, item in entries})
        explicit_season = any(grouped_episode_season_number(path) is not None for path, _ in entries)
        if len(episode_numbers) < GROUPED_EPISODE_MIN_COUNT:
            continue
        if not explicit_season and episode_numbers[0] > GROUPED_EPISODE_MIN_COUNT:
            continue
        span = episode_numbers[-1] - episode_numbers[0] + 1
        if span <= 0 or len(episode_numbers) / span < GROUPED_EPISODE_MIN_DENSITY:
            continue
        accepted_groups.append(entries)

    # Some anime releases number episodes continuously across seasons. Work
    # out the offset from the preceding season when both seasons are present,
    # while leaving conventional per-season numbering untouched.
    episodes_by_show_season: dict[tuple[str, int], set[int]] = {}
    for entries in accepted_groups:
        for _, episode in entries:
            show_key = normalized_folder_key(episode["show_title"])
            season = int(episode["season_number"])
            episodes_by_show_season.setdefault((show_key, season), set()).add(int(episode["episode_number"]))
    offsets: dict[tuple[str, int], int] = {}
    show_keys = {show_key for show_key, _ in episodes_by_show_season}
    for show_key in show_keys:
        global_end = 0
        seasons = sorted(season for candidate_show, season in episodes_by_show_season if candidate_show == show_key)
        for season in seasons:
            episode_numbers = sorted(episodes_by_show_season[(show_key, season)])
            offset = global_end if global_end and episode_numbers[0] == global_end + 1 else 0
            offsets[(show_key, season)] = offset
            global_end = max(episode_numbers) if offset else global_end + max(episode_numbers)

    hints: dict[str, dict[str, Any]] = {}
    for entries in accepted_groups:
        for path, episode in entries:
            hint = dict(episode)
            show_key = normalized_folder_key(hint["show_title"])
            season = int(hint["season_number"])
            hint["episode_number"] = int(hint["episode_number"]) - offsets.get((show_key, season), 0)
            hints[str(path)] = hint

    # Extras may live in an NC OP & ED subfolder beneath the release. Require
    # matching regular episodes in that release, not just an OP/ED filename.
    episode_keys = {grouped_episode_key(path, hint["show_title"]) for path in paths if (hint := hints.get(str(path)))}
    episode_keys.update(
        grouped_episode_key(path, episode["show_title"])
        for path in paths
        if path.suffix.lower() in VIDEO_EXTENSIONS and (episode := parse_episode_filename(path.stem))
    )
    specials_by_show: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    for entries in special_groups.values():
        for path, special in entries:
            show_key = normalized_folder_key(special["show_title"])
            if any((str(parent), show_key) in episode_keys for parent in path.parents):
                specials_by_show.setdefault(show_key, []).append((path, special))
    for entries in specials_by_show.values():
        specials = sorted(
            entries,
            key=lambda entry: (
                grouped_episode_season_number(entry[0]) or 1,
                0 if entry[1]["marker"] == "OP" else 1,
                entry[1]["explicit_index"] or 0,
                str(entry[0]).lower(),
            ),
        )
        for special_number, (path, special) in enumerate(specials, start=1):
            label = "Opening" if special["marker"] == "OP" else "Ending"
            if special["explicit_index"] is not None:
                label = f"{label} {special['explicit_index']}"
            source_season = grouped_episode_season_number(path)
            if source_season is not None:
                label = f"Season {source_season} {label}"
            hints[str(path)] = {
                "show_title": special["show_title"],
                "season_number": 0,
                "episode_number": special_number,
                "episode_title": label,
                "classification_source": "filename-special",
            }
    return hints


def clean_episode_title(raw: str) -> str | None:
    if not raw:
        return None
    title, _ = clean_title(raw)
    if not title:
        return None
    if re.fullmatch(r"(1080p|720p|2160p|4k|bluray|webrip|web-dl|x264|x265|h264|h265)", title, flags=re.I):
        return None
    return title


def parse_media_file(
    path: Path,
    library: str,
    default_kind: str,
    episode_hint: dict[str, Any] | None = None,
    downloads_dir: Path | None = None,
) -> dict[str, Any]:
    title, year = clean_title(path.stem)
    kind = media_kind_for_path(path, default_kind, downloads_dir=downloads_dir)
    episode = parse_episode_filename(path.stem) if path.suffix.lower() in VIDEO_EXTENSIONS else None
    episode = episode or parse_folder_episode(path) or episode_hint
    if episode:
        kind = "tv"
        title = episode["episode_title"] or f"S{episode['season_number']:02d}E{episode['episode_number']:02d}"
    elif kind in {"movie", "video"}:
        title, year = infer_video_title_from_path(path, title, year)
    artist = album = None
    track = None
    if kind == "music":
        path_meta = music_metadata_from_path(path)
        artist = path_meta.get("artist")
        album = path_meta.get("album")
        track_match = re.match(r"^\s*(\d{1,3})[\s.\-_]+(.+)$", path.stem)
        if track_match:
            track = int(track_match.group(1))
            title, _ = clean_title(track_match.group(2))
        title = sanitize_music_title(title) or title
        year = year or path_meta.get("year")
    mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    try:
        size_bytes = path.stat().st_size
    except OSError:
        size_bytes = 0
    sort_title = music_sort_title({"title": title, "artist": artist, "album": album, "track": track}) if kind == "music" else normalize_sort_title(title)
    if episode:
        sort_title = normalize_sort_title(
            f"{episode['show_title']} {episode['season_number']:02d} {episode['episode_number']:03d} {title}"
        )
    item = {
        "path": str(path),
        "title": title,
        "sort_title": sort_title,
        "kind": kind,
        "library": library,
        "container": path.suffix.lower().lstrip("."),
        "mime_type": mime_type,
        "size_bytes": size_bytes,
        "year": year,
        "duration_seconds": None,
        "width": None,
        "height": None,
        "artist": artist,
        "album": album,
        "track": track,
        "summary": None,
        "source": "scan",
    }
    if kind == "music":
        folder_title = path_meta.get("folder_title") if "path_meta" in locals() else None
        if folder_title and folder_title != album:
            item["parent_title"] = folder_title
        if artist:
            item["grandparent_title"] = artist
    if episode:
        item.update(episode)
    return apply_playback_optimization_fields(item)


def normalize_sort_title(title: str) -> str:
    lowered = title.strip().lower()
    return re.sub(r"^(the|a|an)\s+", "", lowered)


def normalized_media_identity_title(value: str | None) -> str:
    """Return a punctuation- and accent-insensitive title identity.

    Display titles deliberately preserve punctuation. Catalog identity must not:
    ``L.A. Confidential`` and ``L A Confidential`` are the same movie, and a
    mount move must not create a second logical card merely because one scan
    obtained a slightly different spelling from its metadata provider.
    """
    normalized = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(character for character in normalized if character.isalnum())


def media_part_number(path: str | None) -> int | None:
    if not path:
        return None
    stem = Path(path).stem
    match = re.search(r"(?:^|[\s._-])(?:cd|disc|disk|part|pt)\s*0*([1-9]\d?)(?:$|[\s._-])", stem, flags=re.I)
    return int(match.group(1)) if match else None


def audio_track_label(track: dict[str, Any]) -> str:
    parts: list[str] = []
    title = str(track.get("title") or "").strip()
    language = str(track.get("language") or "").strip()
    codec = str(track.get("codec") or "").strip()
    channels = track.get("channels")
    if title:
        parts.append(title)
    if language and language.lower() not in {"und", "unknown"}:
        parts.append(language.upper() if len(language) <= 3 else language)
    if codec:
        parts.append(codec.upper())
    if channels:
        try:
            channel_count = int(channels)
        except (TypeError, ValueError):
            channel_count = None
        if channel_count:
            parts.append(f"{channel_count}ch")
    return " · ".join(parts) or f"Audio {int(track.get('index') or 0) + 1}"


def audio_tracks_from_probe_streams(streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tracks: list[dict[str, Any]] = []
    for stream in streams:
        if stream.get("codec_type") != "audio":
            continue
        tags = stream.get("tags") if isinstance(stream.get("tags"), dict) else {}
        disposition = stream.get("disposition") if isinstance(stream.get("disposition"), dict) else {}
        track = {
            "index": len(tracks),
            "stream_index": stream.get("index"),
            "codec": stream.get("codec_name"),
            "language": tags.get("language") or tags.get("LANGUAGE") or "und",
            "title": tags.get("title") or tags.get("TITLE"),
            "channels": stream.get("channels"),
            "channel_layout": stream.get("channel_layout"),
            "default": bool(disposition.get("default")),
        }
        track["label"] = audio_track_label(track)
        tracks.append({key: value for key, value in track.items() if value not in {None, ""}})
    return tracks


def subtitle_tracks_from_probe_streams(streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    text_codecs = {"ass", "mov_text", "ssa", "subrip", "text", "webvtt"}
    image_codecs = {"dvb_subtitle", "dvd_subtitle", "hdmv_pgs_subtitle", "pgssub", "xsub"}
    tracks: list[dict[str, Any]] = []
    for stream in streams:
        if stream.get("codec_type") != "subtitle":
            continue
        tags = stream.get("tags") if isinstance(stream.get("tags"), dict) else {}
        disposition = stream.get("disposition") if isinstance(stream.get("disposition"), dict) else {}
        codec = str(stream.get("codec_name") or "unknown").lower()
        kind = "text" if codec in text_codecs else "image" if codec in image_codecs else "unsupported"
        title = tags.get("title") or tags.get("TITLE")
        language = tags.get("language") or tags.get("LANGUAGE") or "und"
        track = {
            "index": len(tracks),
            "stream_index": stream.get("index"),
            "codec": codec,
            "kind": kind,
            "language": language,
            "title": title,
            "default": bool(disposition.get("default")),
            "forced": bool(disposition.get("forced")),
            "hearing_impaired": bool(disposition.get("hearing_impaired")),
        }
        label_parts = [
            str(title or "").strip(),
            str(language).upper() if language and str(language).lower() != "und" else "",
            codec.upper() if codec else "",
            "Forced" if track["forced"] else "",
        ]
        track["label"] = " · ".join(part for part in label_parts if part) or f"Subtitle {len(tracks) + 1}"
        tracks.append({key: value for key, value in track.items() if value not in {None, ""}})
    return tracks


def playback_optimization_reason(item: dict[str, Any]) -> str | None:
    if item.get("kind") == "music":
        return None
    tracks = item.get("audio_tracks") if isinstance(item.get("audio_tracks"), list) else []
    for track in tracks:
        codec = str(track.get("codec") or "").strip().lower()
        if codec in PLAYBACK_TRANSCODE_AUDIO_CODECS:
            label = str(track.get("label") or codec.upper()).strip()
            return f"Audio track {label} needs browser-safe transcoding"
    container = str(item.get("container") or "").strip().lower()
    if container in PLAYBACK_OPTIMIZATION_CONTAINERS:
        return f"{container.upper()} container may need browser-safe playback cache"
    return None


def apply_playback_optimization_fields(item: dict[str, Any]) -> dict[str, Any]:
    reason = playback_optimization_reason(item)
    item["playback_optimization_candidate"] = 1 if reason else 0
    item["playback_optimization_reason"] = reason
    if not reason:
        item["playback_optimized_at"] = None
        clear_fields = set(item.get("_clear_fields") or [])
        clear_fields.update({"playback_optimization_reason", "playback_optimized_at"})
        item["_clear_fields"] = clear_fields
    return item


def safe_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def path_is_relative_to(path: Path, root: Path | None) -> bool:
    if root is None:
        return False
    try:
        path.expanduser().resolve(strict=False).relative_to(root.expanduser().resolve(strict=False))
    except (OSError, ValueError):
        return False
    return True


def library_name_is_movie_like(value: str | None) -> bool:
    normalized = normalized_folder_key(value)
    return any(token in normalized.split() for token in {"movie", "movies", "film", "films", "cinema"})


def row_path_is_in_movie_root(path: Path, settings: Settings | None) -> bool:
    return bool(settings and path_is_relative_to(path, settings.movies_dir))


def year_like(value: int | None) -> bool:
    return value is not None and 1900 <= value <= 2100


def plex_episode_should_be_movie(row: sqlite3.Row, path: Path, settings: Settings) -> bool:
    if parse_episode_filename(path.stem):
        return False
    in_movie_root = row_path_is_in_movie_root(path, settings)
    movie_library = library_name_is_movie_like(row["library_name"])
    season = safe_int(row["parent_index"])
    episode = safe_int(row["item_index"])
    metadata_year = safe_int(row["year"])
    path_year = clean_title(path.stem)[1]
    year_index = (
        year_like(season)
        and season == episode
        and (metadata_year in {None, season} or path_year == season)
    )
    return (in_movie_root or movie_library) and (year_index or path_year is not None)


def tv_item_should_be_movie(item: dict[str, Any], settings: Settings | None) -> bool:
    if item.get("kind") != "tv":
        return False
    path = Path(str(item.get("path") or ""))
    if parse_episode_filename(path.stem):
        return False
    in_movie_root = row_path_is_in_movie_root(path, settings)
    movie_library = library_name_is_movie_like(item.get("library"))
    season = safe_int(item.get("season_number"))
    episode = safe_int(item.get("episode_number"))
    item_year = safe_int(item.get("year"))
    path_year = clean_title(path.stem)[1]
    year_index = (
        year_like(season)
        and season == episode
        and (item_year in {None, season} or path_year == season)
    )
    plex_sourced = item.get("source") == "plex" or item.get("metadata_source") == "plex"
    return plex_sourced and (in_movie_root or movie_library) and (year_index or path_year is not None)


def clear_tv_identity(item: dict[str, Any]) -> dict[str, Any]:
    clear_fields = set(item.get("_clear_fields") or [])
    clear_fields.update(TV_IDENTITY_FIELDS)
    item["_clear_fields"] = sorted(clear_fields)
    for field in TV_IDENTITY_FIELDS:
        item[field] = None
    return item


def media_duplicate_key(item: dict[str, Any]) -> tuple[Any, ...]:
    kind = item.get("kind")
    if kind == "tv":
        show_title = str(item.get("show_title") or "").strip().casefold()
        season_number = item.get("season_number")
        episode_number = item.get("episode_number")
        if show_title and season_number is not None and episode_number is not None:
            return ("tv-episode", show_title, int(season_number), int(episode_number))
        return ("media", item.get("id"))
    if kind not in MOVIE_LIKE_KINDS:
        return ("media", item.get("id"))
    title = normalized_media_identity_title(str(item.get("sort_title") or item.get("title") or ""))
    year = item.get("year")
    if title and year:
        return ("title-year", title, int(year))
    plex_rating_key = item.get("plex_rating_key")
    if plex_rating_key:
        return ("plex", str(plex_rating_key))
    return ("media", item.get("id"))


def media_preference(item: dict[str, Any]) -> tuple[Any, ...]:
    part_number = media_part_number(item.get("path"))
    path = str(item.get("path") or "")
    path_rank = 0 if path and Path(path).is_file() else 1
    ready_rank = 0 if item.get("hls_status") == "ready" and item.get("hls_version") else 1
    library_rank = {"Movies": 0, "TV": 1, "Downloads": 2}.get(str(item.get("library") or ""), 3)
    source_rank = 0 if item.get("source") == "plex" else 1
    size = int(item.get("size_bytes") or 0)
    try:
        item_id = int(item.get("id") or 0)
    except (TypeError, ValueError):
        item_id = 0
    return (
        part_number if part_number is not None else 0,
        path_rank,
        ready_rank,
        library_rank,
        source_rank,
        -size,
        path.count("/"),
        path.lower(),
        item_id,
    )


DUPLICATE_SHARED_METADATA_FIELDS = (
    "summary",
    "content_rating",
    "rating",
    "audience_rating",
    "external_ratings",
    "originally_available_at",
    "tagline",
    "studio",
    "genres",
    "tags",
    "collections",
    "countries",
    "directors",
    "writers",
    "actors",
    "plex_guid",
    "plex_rating_key",
)


def duplicate_metadata_value_present(value: Any) -> bool:
    return value is not None and value != "" and value != [] and value != {}


def duplicate_metadata_preference(item: dict[str, Any]) -> tuple[Any, ...]:
    metadata_rank = {"plex": 0, "tmdb": 1}.get(str(item.get("metadata_source") or "").lower(), 2)
    art_source = str(item.get("art_source") or "").strip().lower()
    art_path = str(item.get("art_path") or "").strip()
    generated_art = art_source == "generated" or (not art_source and "-thumb." in Path(art_path).name.lower())
    proper_art_rank = 0 if art_path and Path(art_path).is_file() and not generated_art else 1
    curated_rank = 0 if item.get("label_cleaned_at") else 1
    populated = sum(1 for field in DUPLICATE_SHARED_METADATA_FIELDS if duplicate_metadata_value_present(item.get(field)))
    return (metadata_rank, proper_art_rank, curated_rank, -populated, int(item.get("id") or 0))


def propagate_duplicate_metadata(
    conn: sqlite3.Connection,
    keeper: dict[str, Any],
    group: list[dict[str, Any]],
) -> None:
    """Keep playback identity while inheriting the group's best presentation."""
    now = utcnow()
    changes: dict[str, Any] = {}
    identity_donor = min(group, key=duplicate_metadata_preference)
    if duplicate_metadata_preference(identity_donor) < duplicate_metadata_preference(keeper):
        for field in ("title", "sort_title", "year", "metadata_source", "label_dirty", "label_cleaned_at"):
            value = identity_donor.get(field)
            if value not in {None, ""} and value != keeper.get(field):
                changes[field] = value

    next_keeper = {**keeper, **changes}
    for field in DUPLICATE_SHARED_METADATA_FIELDS:
        if duplicate_metadata_value_present(next_keeper.get(field)):
            continue
        donor = next(
            (
                item
                for item in sorted(group, key=duplicate_metadata_preference)
                if duplicate_metadata_value_present(item.get(field))
            ),
            None,
        )
        if donor:
            changes[field] = donor[field]
            next_keeper[field] = donor[field]

    keeper_art_path = str(next_keeper.get("art_path") or "")
    keeper_art_source = str(next_keeper.get("art_source") or "").strip().lower()
    keeper_art_generated = keeper_art_source == "generated" or (
        not keeper_art_source and "-thumb." in Path(keeper_art_path).name.lower()
    )
    art_donor = next(
        (
            item
            for item in sorted(group, key=duplicate_metadata_preference)
            if item.get("art_path")
            and Path(str(item["art_path"])).is_file()
            and str(item.get("art_source") or "").strip().lower() != "generated"
            and "-thumb." not in Path(str(item["art_path"])).name.lower()
        ),
        None,
    )
    if art_donor and (not keeper_art_path or not Path(keeper_art_path).is_file() or keeper_art_generated):
        changes["art_path"] = art_donor["art_path"]
        changes["art_source"] = art_donor.get("art_source") or "propagated"

    if not changes:
        return
    assignments = [f"{field} = ?" for field in changes]
    values = [
        encode_media_value(field, value) if field in MEDIA_LIST_FIELDS | MEDIA_JSON_FIELDS else value
        for field, value in changes.items()
    ]
    conn.execute(
        f"UPDATE media SET {', '.join(assignments)}, updated_at = ? WHERE id = ?",
        (*values, now, int(keeper["id"])),
    )


def dedupe_media_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    best: dict[tuple[Any, ...], dict[str, Any]] = {}
    order: list[tuple[Any, ...]] = []
    for item in items:
        key = media_duplicate_key(item)
        if key not in best:
            best[key] = item
            order.append(key)
            continue
        if media_preference(item) < media_preference(best[key]):
            best[key] = item
    return [best[key] for key in order]


def _identical_media_file_keys(item: dict[str, Any]) -> list[tuple[Any, ...]]:
    """Return strong file-identity keys for duplicate copies of the same media file."""
    size = int(item.get("size_bytes") or 0)
    if size < 50 * 1024 * 1024:
        return []
    kind = str(item.get("kind") or "")
    kind_bucket = "tv" if kind == "tv" else ("movie" if kind in MOVIE_LIKE_KINDS else "")
    if not kind_bucket:
        return []
    keys: list[tuple[Any, ...]] = []
    raw_path = str(item.get("path") or "")
    if raw_path:
        keys.append(("file-name-size", kind_bucket, Path(raw_path).name.casefold(), size))
    fingerprint = str(item.get("source_fingerprint") or "").strip()
    if fingerprint and ":" in fingerprint:
        try:
            fp_size, fp_time = (int(part) for part in fingerprint.split(":", 1))
            if fp_size == size:
                keys.append(("source-fingerprint", kind_bucket, fp_size, fp_time // 100))
        except ValueError:
            pass
    return keys


def mark_duplicate_media(conn: sqlite3.Connection) -> int:
    rows = conn.execute("SELECT * FROM media WHERE kind IN ('movie', 'video', 'tv')").fetchall()
    items = media_rows_to_dicts(rows)
    if not items:
        return 0
    parent = list(range(len(items)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first: int, second: int) -> None:
        root_first, root_second = find(first), find(second)
        if root_first != root_second:
            parent[root_second] = root_first

    key_owners: dict[tuple[Any, ...], int] = {}
    for index, item in enumerate(items):
        keys = [media_duplicate_key(item), *_identical_media_file_keys(item)]
        for key in keys:
            owner = key_owners.get(key)
            if owner is None:
                key_owners[key] = index
            else:
                union(owner, index)

    groups: dict[int, list[dict[str, Any]]] = {}
    for index, item in enumerate(items):
        groups.setdefault(find(index), []).append(item)

    desired_duplicates: dict[int, int] = {}
    marked = 0
    for group in groups.values():
        if len(group) < 2:
            continue
        keeper = min(group, key=media_preference)
        keeper_id = int(keeper["id"])
        propagate_duplicate_metadata(conn, keeper, group)
        for item in group:
            media_id = int(item["id"])
            if media_id == keeper_id:
                continue
            desired_duplicates[media_id] = keeper_id
            marked += 1
    for row in rows:
        desired = desired_duplicates.get(int(row["id"]))
        if row["duplicate_of_id"] != desired:
            conn.execute("UPDATE media SET duplicate_of_id = ?, updated_at = ? WHERE id = ?", (desired, utcnow(), row["id"]))
    # A hidden alternate must not consume conversion capacity. Ready packages
    # remain durable in case that exact file later becomes canonical again.
    conn.execute(
        """
        DELETE FROM playback_conversion_jobs
         WHERE status IN ('queued', 'error')
           AND media_id IN (SELECT id FROM media WHERE duplicate_of_id IS NOT NULL)
        """
    )
    conn.execute(
        """
        UPDATE playback_conversion_jobs
           SET cancel_requested = 1, updated_at = ?
         WHERE status = 'running'
           AND cancel_requested != 1
           AND media_id IN (SELECT id FROM media WHERE duplicate_of_id IS NOT NULL)
        """,
        (utcnow(),),
    )
    return marked


def probe_media(path: Path) -> dict[str, Any]:
    if not shutil.which("ffprobe"):
        return {}
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {}
    result: dict[str, Any] = {"media_probe": data, "hls_status": "pending", "hls_error": None}
    try:
        stat = path.stat()
        result["source_fingerprint"] = f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        pass
    fmt = data.get("format") or {}
    if fmt.get("duration"):
        try:
            result["duration_seconds"] = float(fmt["duration"])
        except (TypeError, ValueError):
            pass
    tags = fmt.get("tags") or {}
    if tags.get("title"):
        title = str(tags["title"])
        if path.suffix.lower() in VIDEO_EXTENSIONS:
            title = clean_video_release_annotations(title)
        result["title"] = title
        result["sort_title"] = normalize_sort_title(title)
    if tags.get("artist"):
        result["artist"] = tags["artist"]
    if tags.get("album"):
        result["album"] = tags["album"]
    if tags.get("track"):
        try:
            result["track"] = int(str(tags["track"]).split("/")[0])
        except ValueError:
            pass
    streams = data.get("streams", [])
    if isinstance(streams, list):
        normalized_streams = [stream for stream in streams if isinstance(stream, dict)]
        result["audio_tracks"] = audio_tracks_from_probe_streams(normalized_streams)
        result["subtitle_tracks"] = subtitle_tracks_from_probe_streams(normalized_streams)
    else:
        streams = []
    for stream in streams:
        if stream.get("codec_type") == "video":
            result["width"] = stream.get("width")
            result["height"] = stream.get("height")
            break
    return result


def encode_media_value(column: str, value: Any) -> Any:
    if column in MEDIA_JSON_FIELDS:
        if value is None or value == "":
            return None
        try:
            return json.dumps(value)
        except (TypeError, ValueError):
            return None
    if column not in MEDIA_LIST_FIELDS:
        return value
    if value is None:
        return None
    if isinstance(value, str):
        parts = [part.strip() for part in value.split("|") if part.strip()]
        return json.dumps(parts) if parts else None
    if isinstance(value, (list, tuple, set)):
        parts = [str(part).strip() for part in value if str(part).strip()]
        return json.dumps(parts) if parts else None
    return None


def decode_media_value(column: str, value: Any) -> Any:
    if column in MEDIA_JSON_OBJECT_FIELDS:
        if value is None or value == "":
            return {}
        if isinstance(value, dict):
            return value
        if not isinstance(value, str):
            return {}
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if column in MEDIA_JSON_LIST_FIELDS:
        if value is None or value == "":
            return []
        if isinstance(value, (list, dict)):
            return value
        if not isinstance(value, str):
            return []
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    if column not in MEDIA_LIST_FIELDS:
        return value
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        parsed = [part.strip() for part in value.split("|") if part.strip()]
    if not isinstance(parsed, list):
        return []
    return [str(part).strip() for part in parsed if str(part).strip()]


def media_item_to_dict(item: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    if isinstance(item, sqlite3.Row):
        data = {key: item[key] for key in item.keys()}
    else:
        data = dict(item)
    for field in MEDIA_LIST_FIELDS | MEDIA_JSON_FIELDS:
        if field in data:
            data[field] = decode_media_value(field, data[field])
    return data


def media_rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [media_item_to_dict(row) or {} for row in rows]


def source_fingerprints_match(first: Any, second: Any) -> bool:
    """Compare size/mtime identities at SMB's 100 ns timestamp precision.

    Existing catalogs retain native nanoseconds. SMB truncates the last two
    digits, so changing mounts must not invalidate a published conversion.
    Compare timestamp buckets, not a sliding tolerance that could accumulate.
    """
    if not first or not second:
        return False
    if str(first) == str(second):
        return True
    try:
        first_size, first_time = (int(part) for part in str(first).split(":"))
        second_size, second_time = (int(part) for part in str(second).split(":"))
    except (TypeError, ValueError):
        return False
    return first_size == second_size and first_time // 100 == second_time // 100


def upsert_media(conn: sqlite3.Connection, item: dict[str, Any]) -> int:
    now = utcnow()
    payload = sanitize_media_item(dict(item))
    existing = conn.execute("SELECT * FROM media WHERE path = ?", (payload["path"],)).fetchone()
    fingerprint = str(payload.get("source_fingerprint") or payload.get("scan_fingerprint") or "").strip()
    if not existing and fingerprint:
        moved_candidates = conn.execute(
            """
            SELECT *
              FROM media
             WHERE size_bytes = ?
               AND kind = ?
               AND path != ?
            """,
            (int(payload.get("size_bytes") or 0), payload.get("kind"), payload["path"]),
        ).fetchall()
        missing_candidates = [
            row for row in moved_candidates
            if source_fingerprints_match(row["source_fingerprint"] or row["scan_fingerprint"], fingerprint)
            and not Path(str(row["path"])).exists()
        ]
        if len(missing_candidates) == 1:
            moved = missing_candidates[0]
            conn.execute(
                "UPDATE media SET path = ?, library = ?, updated_at = ?, last_seen_at = ? WHERE id = ?",
                (payload["path"], payload["library"], now, now, int(moved["id"])),
            )
            existing = conn.execute("SELECT * FROM media WHERE id = ?", (int(moved["id"]),)).fetchone()
    hls_status_provided = "hls_status" in payload
    apply_playback_optimization_fields(payload)
    clear_fields = set(payload.get("_clear_fields") or [])
    if existing:
        if payload.get("source_fingerprint"):
            unchanged_source = source_fingerprints_match(existing["source_fingerprint"], payload["source_fingerprint"])
            if unchanged_source:
                for field in ["hls_status", "hls_version", "hls_error", "hls_updated_at", "processing_plan"]:
                    payload.pop(field, None)
                # Probing browser-safe audio can remove the optimization reason;
                # it does not undo a completed HLS package for the same source.
                payload.pop("playback_optimized_at", None)
                clear_fields.discard("playback_optimized_at")
            else:
                payload["hls_status"] = "pending"
                payload["hls_version"] = None
                payload["hls_error"] = None
                payload["hls_updated_at"] = None
                payload["processing_plan"] = None
                payload["playback_optimized_at"] = None
                clear_fields.update(
                    {
                        "hls_version",
                        "hls_error",
                        "hls_updated_at",
                        "processing_plan",
                        "playback_optimized_at",
                    }
                )
        elif not hls_status_provided:
            # A scan with probing disabled has no evidence that the source or
            # its published package changed. Preserve the durable HLS state.
            for field in ["hls_status", "hls_version", "hls_error", "hls_updated_at", "processing_plan"]:
                payload.pop(field, None)
    else:
        payload.setdefault("hls_status", "pending")
    payload.setdefault("summary", None)
    payload.setdefault("label_dirty", 1)
    payload.setdefault("label_cleaned_at", None)
    if payload.get("kind") == "music" and payload.get("album"):
        if existing and "album_id" in existing.keys() and existing["album_id"]:
            album_id = int(existing["album_id"])
            album_row = conn.execute("SELECT title, artist, year FROM albums WHERE id = ?", (album_id,)).fetchone()
            if album_row:
                payload["album_id"] = album_id
                payload["album"] = album_row["title"] or payload.get("album")
                payload["artist"] = album_row["artist"] or payload.get("artist")
                payload["year"] = album_row["year"] or payload.get("year")
            else:
                album_id = ensure_album_for_media(conn, payload, now)
                if album_id:
                    payload["album_id"] = album_id
        else:
            album_id = ensure_album_for_media(conn, payload, now)
            if album_id:
                payload["album_id"] = album_id
        payload["sort_title"] = music_sort_title(payload)
    for column in MEDIA_LIST_FIELDS | MEDIA_JSON_FIELDS:
        if column in payload:
            payload[column] = encode_media_value(column, payload[column])
    if existing:
        media_id = int(existing["id"])
        source = payload.get("source", "scan")
        preserve_plex_identity = source == "scan" and (
            existing["source"] == "plex" or existing["metadata_source"] == "plex"
        )
        # A non-null cleanup timestamp is a durable curation marker. A label
        # can be queued for another AI pass without giving a later filesystem
        # scan permission to replace the last accepted metadata with a release
        # filename again.
        preserve_clean_labels = source == "scan" and (
            int(existing["label_dirty"] or 0) == 0 or bool(existing["label_cleaned_at"])
            or existing["classification_source"] == "ai-classification"
        )
        assignments: list[str] = []
        values: list[Any] = []
        for column in MEDIA_REQUIRED_COLUMNS:
            if source == "scan" and existing["classification_source"] == "ai-classification" and column == "kind":
                continue
            if preserve_plex_identity and column in {"title", "sort_title", "kind", "library"}:
                continue
            if preserve_clean_labels and column in MEDIA_LABEL_COLUMNS:
                continue
            assignments.append(f"{column} = ?")
            values.append(payload[column])
        for column in MEDIA_OPTIONAL_COLUMNS:
            if preserve_clean_labels and column in MEDIA_LABEL_COLUMNS:
                continue
            if column in {"label_dirty", "label_cleaned_at"}:
                continue
            if column in clear_fields:
                assignments.append(f"{column} = ?")
            else:
                assignments.append(f"{column} = COALESCE(?, {column})")
            values.append(payload.get(column))
        if source != "scan" or not preserve_clean_labels:
            assignments.extend(["label_dirty = ?", "label_cleaned_at = ?"])
            values.extend([int(payload.get("label_dirty", 1) or 0), payload.get("label_cleaned_at")])
        assignments.append("source = CASE WHEN source = 'plex' AND ? = 'scan' THEN source ELSE ? END")
        values.extend([source, source])
        assignments.extend(["updated_at = ?", "last_seen_at = ?"])
        values.extend([now, now, media_id])
        conn.execute(
            f"UPDATE media SET {', '.join(assignments)} WHERE id = ?",
            values,
        )
        return media_id
    columns = ["path", *MEDIA_REQUIRED_COLUMNS, *MEDIA_OPTIONAL_COLUMNS, "source", "added_at", "updated_at", "last_seen_at"]
    values = [
        payload.get(column)
        for column in columns
        if column not in {"source", "added_at", "updated_at", "last_seen_at"}
    ]
    values.extend([payload.get("source", "scan"), now, now, now])
    placeholders = ", ".join("?" for _ in columns)
    cur = conn.execute(
        f"INSERT INTO media ({', '.join(columns)}) VALUES ({placeholders})",
        values,
    )
    return int(cur.lastrowid)


def repair_catalog_metadata(
    conn: sqlite3.Connection, settings: Settings | None = None, media_ids: set[int] | None = None,
) -> int:
    if media_ids is not None and not media_ids:
        return 0
    rows = conn.execute("SELECT * FROM media WHERE kind IN ('music', 'movie', 'video', 'tv')").fetchall()
    grouped_episode_hints = infer_grouped_episode_hints(
        [
            Path(str(row["path"]))
            for row in rows
            if row["kind"] in MOVIE_LIKE_KINDS | {"tv"}
            and row["source"] != "plex"
            and row["metadata_source"] != "plex"
        ]
    )
    repaired = 0
    columns = [
        "title",
        "sort_title",
        "kind",
        "library",
        "year",
        "artist",
        "album",
        "parent_title",
        "grandparent_title",
        "show_title",
        "season_number",
        "episode_number",
        "episode_title",
        "classification_source",
    ]
    now = utcnow()
    for row in rows:
        if media_ids is not None and int(row["id"]) not in media_ids:
            continue
        item = media_item_to_dict(row) or {}
        path = Path(str(item.get("path") or ""))
        episode_hint = (
            (parse_episode_filename(path.stem) or parse_folder_episode(path))
            if item.get("kind") in MOVIE_LIKE_KINDS
            and item.get("source") != "plex"
            and item.get("metadata_source") != "plex"
            and path.suffix.lower() in VIDEO_EXTENSIONS
            else None
        ) or (grouped_episode_hints.get(str(path)) if item.get("kind") in MOVIE_LIKE_KINDS else None)
        if int(item.get("label_dirty") or 0) == 0 and not episode_hint:
            continue
        next_item = dict(item)
        if next_item.get("kind") == "music":
            next_item = sanitize_media_item(next_item)
        elif (
            next_item.get("kind") in MOVIE_LIKE_KINDS
            and next_item.get("source") != "plex"
            and next_item.get("metadata_source") != "plex"
        ):
            episode = episode_hint
            if episode:
                show_title = episode["show_title"]
                season = int(episode["season_number"])
                episode_number = int(episode["episode_number"])
                clean_label = int(next_item.get("label_dirty") or 0) == 0
                episode_title = (
                    next_item.get("episode_title") or next_item.get("title")
                    if clean_label
                    else episode.get("episode_title")
                )
                title = episode_title or f"S{season:02d}E{episode_number:02d}"
                next_item.update(
                    {
                        "kind": "tv",
                        "title": title,
                        "sort_title": normalize_sort_title(
                            f"{show_title} {season:02d} {episode_number:03d} {title}"
                        ),
                        "show_title": show_title,
                        "season_number": season,
                        "episode_number": episode_number,
                        "episode_title": episode_title,
                    }
                )
                if episode.get("classification_source"):
                    next_item["classification_source"] = episode["classification_source"]
            elif not next_item.get("label_cleaned_at"):
                title = clean_video_release_annotations(str(next_item.get("title") or ""))
                if title != next_item.get("title"):
                    next_item["title"] = title
                    next_item["sort_title"] = normalize_sort_title(title)
            if (
                next_item.get("kind") == "video"
                and settings is not None
                and path_is_relative_to(path, settings.downloads_dir)
            ):
                rel = path.relative_to(settings.downloads_dir)
                if len(rel.parts) >= 2 and rel.parts[0].lower() in DOWNLOAD_MOVIE_CATEGORY_DIRS:
                    next_item["kind"] = "movie"
        elif next_item.get("kind") == "tv":
            if tv_item_should_be_movie(next_item, settings):
                movie_title = next_item.get("episode_title") or next_item.get("title") or Path(str(next_item.get("path") or "")).stem
                movie_year = (
                    safe_int(next_item.get("year"))
                    or clean_title(Path(str(next_item.get("path") or "")).stem)[1]
                    or safe_int(next_item.get("season_number"))
                )
                next_item["kind"] = "movie"
                next_item["title"] = movie_title
                next_item["sort_title"] = normalize_sort_title(str(movie_title))
                next_item["year"] = movie_year
                if row_path_is_in_movie_root(Path(str(next_item.get("path") or "")), settings):
                    next_item["library"] = "Movies"
                next_item = clear_tv_identity(next_item)
            else:
                show_title = canonical_show_title(next_item.get("show_title"))
                if show_title:
                    next_item["show_title"] = show_title
                    title = next_item.get("episode_title") or next_item.get("title") or ""
                    season = next_item.get("season_number")
                    episode = next_item.get("episode_number")
                    if season is not None and episode is not None:
                        next_item["sort_title"] = normalize_sort_title(f"{show_title} {int(season):02d} {int(episode):03d} {title}")
        updates: list[str] = []
        values: list[Any] = []
        for column in columns:
            if next_item.get(column) == item.get(column):
                continue
            updates.append(f"{column} = ?")
            values.append(next_item.get(column))
        if not updates:
            continue
        updates.append("updated_at = ?")
        values.extend([now, item["id"]])
        conn.execute(f"UPDATE media SET {', '.join(updates)} WHERE id = ?", values)
        repaired += 1
    return repaired


def detect_subtitle_language(path: Path) -> str:
    parts = path.stem.lower().split(".")
    for part in reversed(parts):
        if re.fullmatch(r"[a-z]{2,3}(-[a-z]{2})?", part):
            return part
    return "und"


def upsert_subtitle(
    conn: sqlite3.Connection, media_id: int, path: Path, source: str = "local", language: str | None = None
) -> int:
    lang = language or detect_subtitle_language(path)
    label = f"{lang.upper()} - {source}" if lang != "und" else source.title()
    conn.execute(
        """
        INSERT INTO subtitles (media_id, path, language, label, format, source, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(media_id, path) DO UPDATE SET
          language = excluded.language,
          label = excluded.label,
          format = excluded.format,
          source = excluded.source
        """,
        (media_id, str(path), lang, label, path.suffix.lower().lstrip("."), source, utcnow()),
    )
    row = conn.execute("SELECT id FROM subtitles WHERE media_id = ? AND path = ?", (media_id, str(path))).fetchone()
    return int(row["id"])


def discover_subtitles(
    conn: sqlite3.Connection, media_id: int, media_path: Path, settings: Settings,
    directory_entries: dict[Path, list[Path]] | None = None,
    known_paths: set[str] | None = None,
) -> int:
    count = 0
    candidates: list[Path] = []
    if directory_entries is not None and media_path.parent in directory_entries:
        candidates.extend(
            path for path in directory_entries[media_path.parent]
            if path.name.startswith(media_path.stem) and path.suffix.lower() in SUBTITLE_EXTENSIONS
        )
    elif media_path.parent.exists():
        for candidate in media_path.parent.glob(f"{media_path.stem}*"):
            if candidate.suffix.lower() in SUBTITLE_EXTENSIONS:
                candidates.append(candidate)
    for root in [settings.subtitles_dir / str(media_id), settings.managed_subtitles_dir / str(media_id)]:
        if root.exists():
            candidates.extend(path for path in root.iterdir() if path.suffix.lower() in SUBTITLE_EXTENSIONS)
    for candidate in candidates:
        if known_paths is not None and str(candidate) in known_paths:
            count += 1
        elif candidate.exists():
            upsert_subtitle(conn, media_id, candidate)
            if known_paths is not None:
                known_paths.add(str(candidate))
            count += 1
    return count


class MediaScanner:
    def __init__(self, settings: Settings):
        self.settings = settings

    def scan(
        self,
        conn: sqlite3.Connection,
        progress: ScanProgressCallback | None = None,
        commit: bool = True,
        full: bool = False,
    ) -> dict[str, int]:
        def report(step: str, detail: str | None = None, current: int | None = None, total: int | None = None) -> None:
            if progress:
                progress(step, detail, current, total)

        scanned = 0
        processed = 0
        unchanged = 0
        errors = 0
        changed_ids: set[int] = set()
        subtitles = 0
        report("pruning", "Removing ignored catalog entries")
        pruned = prune_ignored_media(conn, settings=self.settings, progress=progress)
        cached_media = {str(row["path"]): row for row in conn.execute("SELECT * FROM media")}
        known_subtitles: dict[int, set[str]] = {}
        for row in conn.execute("SELECT media_id, path FROM subtitles"):
            known_subtitles.setdefault(int(row["media_id"]), set()).add(str(row["path"]))
        directory_entries: dict[Path, list[Path]] = {}
        media_paths: list[tuple[str, str, Path]] = []
        seen_paths: set[str] = set()
        healthy_roots: list[Path] = []
        report("discovering", "Finding media files")
        for library, default_kind, root in self.settings.libraries:
            if not root.exists():
                continue
            report("discovering", f"Reading {library}")
            walk_errors = 0
            root_saw_entries = False

            def on_walk_error(_exc: OSError) -> None:
                nonlocal walk_errors
                walk_errors += 1

            for dirpath, dirnames, filenames in os.walk(root, onerror=on_walk_error):
                dirnames[:] = [
                    name
                    for name in dirnames
                    if not name.startswith(".") and name not in IGNORED_DIRECTORY_NAMES
                ]
                if dirnames or filenames:
                    root_saw_entries = True
                directory_entries[Path(dirpath)] = [Path(dirpath) / name for name in filenames]
                for filename in filenames:
                    path = Path(dirpath) / filename
                    if not supported_media(path, root=root):
                        continue
                    seen_paths.add(str(path))
                    media_paths.append((library, default_kind, path))
            if walk_errors == 0 and root_saw_entries:
                healthy_roots.append(root)
        episode_hints = infer_grouped_episode_hints([path for _, _, path in media_paths])
        total = len(media_paths)
        report("checking", "Checking for new or changed media", 0, total)
        for index, (library, default_kind, path) in enumerate(media_paths, start=1):
            try:
                stat = path.stat()
            except OSError:
                errors += 1
                continue
            fingerprint = f"{stat.st_size}:{stat.st_mtime_ns}"
            existing = cached_media.get(str(path))
            cached_fingerprint = None
            if existing:
                # Probe results are reusable immediately after upgrading; a
                # stat-only scan must never masquerade as a successful probe.
                if self.settings.probe_on_scan:
                    if existing["media_probe"] and existing["scan_fingerprint"] != "":
                        cached_fingerprint = existing["source_fingerprint"]
                else:
                    cached_fingerprint = existing["scan_fingerprint"] or existing["source_fingerprint"]
            if not full and existing and source_fingerprints_match(cached_fingerprint, fingerprint):
                media_id = int(existing["id"])
                # Newly understood episode names can be repaired from cached
                # metadata, without reopening their media or resetting HLS.
                if existing["kind"] in MOVIE_LIKE_KINDS and (
                    parse_episode_filename(path.stem) or parse_folder_episode(path) or episode_hints.get(str(path))
                ):
                    changed_ids.add(media_id)
                elif existing["kind"] == "video" and path_is_relative_to(path, self.settings.downloads_dir):
                    rel = path.relative_to(self.settings.downloads_dir)
                    if len(rel.parts) >= 2 and rel.parts[0].lower() in DOWNLOAD_MOVIE_CATEGORY_DIRS:
                        changed_ids.add(media_id)
                subtitles += discover_subtitles(
                    conn, media_id, path, self.settings, directory_entries,
                    known_subtitles.setdefault(media_id, set()),
                )
                unchanged += 1
                scanned += 1
                if index == total or index % 100 == 0:
                    report("checking", "Reusing unchanged media", index, total)
                continue
            report("cataloging", f"{library}: {path.name}", index, total)
            item = parse_media_file(
                path,
                library,
                default_kind,
                episode_hint=episode_hints.get(str(path)),
                downloads_dir=self.settings.downloads_dir,
            )
            item["scan_fingerprint"] = fingerprint
            if self.settings.probe_on_scan:
                probe = probe_media(path)
                item.update(probe)
                if not probe.get("media_probe"):
                    # Empty means the latest probe failed; NULL means a
                    # pre-cache catalog whose successful probe can be reused.
                    item["scan_fingerprint"] = ""
                    errors += 1
            processed += 1
            duration = item.get("duration_seconds")
            if item["kind"] != "music" and duration is not None and float(duration) < 60:
                removed = conn.execute("DELETE FROM media WHERE path = ?", (str(path),)).rowcount
                pruned += max(0, int(removed or 0))
                continue
            media_id = upsert_media(conn, item)
            changed_ids.add(media_id)
            if item["kind"] == "music":
                current = conn.execute("SELECT art_path FROM media WHERE id = ?", (media_id,)).fetchone()
                if current and current["art_path"]:
                    art_path = None
                else:
                    art_path = discover_music_art(media_id, path, self.settings)
                if art_path:
                    conn.execute(
                        "UPDATE media SET art_path = COALESCE(art_path, ?), art_source = COALESCE(art_source, ?), updated_at = ? WHERE id = ?",
                        (art_path, "local", utcnow(), media_id),
                    )
            subtitles += discover_subtitles(
                conn, media_id, path, self.settings, directory_entries,
                known_subtitles.setdefault(media_id, set()),
            )
            scanned += 1
        if healthy_roots:
            report("pruning", "Removing missing media entries")
            pruned += prune_missing_media(conn, healthy_roots, seen_paths)
        report("repairing", "Repairing catalog metadata")
        scope = None if full else changed_ids
        repairs = repair_catalog_metadata(conn, self.settings, media_ids=scope)
        from .classification import classify_downloads

        classification = classify_downloads(conn, self.settings, progress=progress, media_ids=scope)
        report("albums", "Reconciling album groups")
        album_repairs = reconcile_music_albums(conn) if full or changed_ids else 0
        report("episodes", "Looking up episode names")
        episode_titles = enrich_tv_episode_metadata(conn, self.settings, media_ids=scope)
        report("artwork", "Propagating album artwork")
        if full or changed_ids:
            propagate_music_album_art(conn)
        report("deduplicating", "Finding duplicate movies")
        duplicates = (
            mark_duplicate_media(conn) if full or changed_ids or pruned else
            int(conn.execute("SELECT COUNT(*) FROM media WHERE duplicate_of_id IS NOT NULL").fetchone()[0])
        )
        if commit:
            conn.commit()
        report("cataloged", "Catalog scan complete", total, total)
        return {
            "media": scanned,
            "processed": processed,
            "unchanged": unchanged,
            "errors": errors,
            "subtitles": subtitles,
            "pruned": pruned,
            "repairs": repairs,
            "album_repairs": album_repairs,
            "episode_titles": episode_titles,
            "duplicates": duplicates,
            **classification,
        }


def prune_ignored_media(
    conn: sqlite3.Connection,
    settings: Settings | None = None,
    progress: ScanProgressCallback | None = None,
) -> int:
    rows = conn.execute("SELECT id, path FROM media").fetchall()
    roots = [root for _, _, root in settings.libraries] if settings else []
    pruned = 0
    for index, row in enumerate(rows, start=1):
        if progress and (index == 1 or index % 25 == 0 or index == len(rows)):
            progress("pruning", "Checking existing catalog entries", index, len(rows))
        path = Path(row["path"])
        matched_root = next((root for root in roots if path_is_relative_to(path, root)), None)
        if ignored_media_path(path, root=matched_root) or auxiliary_media_path(path):
            conn.execute("DELETE FROM media WHERE id = ?", (row["id"],))
            pruned += 1
    return pruned


def prune_missing_media(
    conn: sqlite3.Connection,
    healthy_roots: list[Path],
    seen_paths: set[str],
) -> int:
    """Delete catalog rows whose files vanished from a healthy, non-empty library root."""
    if not healthy_roots:
        return 0
    rows = conn.execute("SELECT id, path FROM media").fetchall()
    pruned = 0
    for row in rows:
        raw_path = str(row["path"])
        if raw_path in seen_paths:
            continue
        path = Path(raw_path)
        if not any(path_is_relative_to(path, root) for root in healthy_roots):
            continue
        try:
            if path.exists():
                continue
        except OSError:
            continue
        conn.execute("DELETE FROM media WHERE id = ?", (row["id"],))
        pruned += 1
    return pruned


def find_plex_database(settings: Settings) -> Path | None:
    if settings.plex_db_path:
        explicit = Path(settings.plex_db_path)
        if explicit.exists():
            return explicit
    roots = [
        settings.plex_config_dir,
        settings.plex_config_dir / "Library/Application Support/Plex Media Server",
    ]
    for root in roots:
        if not root.exists():
            continue
        matches = list(root.glob("**/com.plexapp.plugins.library.db"))
        if matches:
            return matches[0]
    return None


def find_plex_metadata_root(settings: Settings) -> Path | None:
    roots = [
        settings.plex_config_dir / "Library/Application Support/Plex Media Server/Metadata",
        settings.plex_config_dir / "Metadata",
    ]
    for root in roots:
        if root.exists():
            return root
    return None


def find_plex_bundle(settings: Settings, item_hash: str | None) -> Path | None:
    if not item_hash or len(item_hash) < 2:
        return None
    root = find_plex_metadata_root(settings)
    if not root:
        return None
    for match in root.glob(f"*/{item_hash[0]}/{item_hash[1:]}.bundle"):
        if match.is_dir():
            return match
    return None


def plex_timestamp_to_date(value: Any) -> str | None:
    if value in {None, ""}:
        return None
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return str(value)
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)).date().isoformat()


def split_plex_tags(*values: Any) -> list[str]:
    for value in values:
        if not value:
            continue
        if isinstance(value, str):
            parts = [part.strip() for part in value.split("|") if part.strip()]
            if parts:
                return parts
    return []


def rating_percent(value: Any) -> int | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 10:
        number *= 10
    return max(0, min(100, round(number)))


def parse_rating_value(value: str | None) -> int | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("%"):
        try:
            return max(0, min(100, round(float(text.rstrip("%")))))
        except ValueError:
            return None
    match = re.match(r"^(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)$", text)
    if match:
        try:
            numerator = float(match.group(1))
            denominator = float(match.group(2))
        except ValueError:
            return None
        if denominator > 0:
            return max(0, min(100, round((numerator / denominator) * 100)))
    return None


def plex_external_ratings(row: sqlite3.Row) -> list[dict[str, Any]]:
    ratings: list[dict[str, Any]] = []
    critic = rating_percent(row["rating"])
    if critic is not None:
        ratings.append({"source": "Plex critic", "kind": "critic", "value": f"{critic}%", "percent": critic})
    audience = rating_percent(row["audience_rating"])
    if audience is not None:
        ratings.append({"source": "Plex audience", "kind": "audience", "value": f"{audience}%", "percent": audience})
    return ratings


def fetch_omdb_ratings(settings: Settings, title: str | None, year: Any) -> list[dict[str, Any]]:
    if not settings.omdb_api_key or not title:
        return []
    params: dict[str, Any] = {"apikey": settings.omdb_api_key, "t": title, "plot": "short", "r": "json"}
    if year:
        params["y"] = year
    try:
        response = httpx.get(settings.omdb_base_url, params=params, timeout=8)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return []
    if data.get("Response") == "False":
        return []
    ratings = []
    for rating in data.get("Ratings") or []:
        source = str(rating.get("Source") or "").strip()
        value = str(rating.get("Value") or "").strip()
        percent = parse_rating_value(value)
        if not source or not value:
            continue
        kind = "critic" if "tomato" in source.lower() or "metacritic" in source.lower() else "audience"
        ratings.append({"source": source, "kind": kind, "value": value, "percent": percent})
    return ratings


def clean_html_summary(value: str | None) -> str | None:
    if not value:
        return None
    text = re.sub(r"<[^>]+>", " ", value)
    text = collapse_whitespace(text)
    return text or None


def tvmaze_show_match_key(value: str | None) -> str:
    return normalized_folder_key(canonical_show_title(value) or value)


def fetch_tvmaze_episodes(settings: Settings, show_title: str) -> dict[tuple[int, int], dict[str, Any]]:
    if not settings.tvmaze_enabled or not show_title:
        return {}
    base_url = settings.tvmaze_base_url.rstrip("/")
    try:
        search_response = httpx.get(
            f"{base_url}/search/shows",
            params={"q": show_title},
            timeout=8,
            follow_redirects=True,
        )
        search_response.raise_for_status()
        search_results = search_response.json()
    except (httpx.HTTPError, ValueError):
        return {}
    if not isinstance(search_results, list) or not search_results:
        return {}
    expected_key = tvmaze_show_match_key(show_title)
    selected_show = None
    for result in search_results:
        show = result.get("show") if isinstance(result, dict) else None
        if isinstance(show, dict) and tvmaze_show_match_key(show.get("name")) == expected_key:
            selected_show = show
            break
    if selected_show is None:
        first = search_results[0]
        selected_show = first.get("show") if isinstance(first, dict) else None
    show_id = selected_show.get("id") if isinstance(selected_show, dict) else None
    if not show_id:
        return {}
    try:
        episodes_response = httpx.get(
            f"{base_url}/shows/{show_id}/episodes",
            params={"specials": "1"},
            timeout=12,
            follow_redirects=True,
        )
        episodes_response.raise_for_status()
        episodes = episodes_response.json()
    except (httpx.HTTPError, ValueError):
        return {}
    if not isinstance(episodes, list):
        return {}
    keyed: dict[tuple[int, int], dict[str, Any]] = {}
    for episode in episodes:
        if not isinstance(episode, dict):
            continue
        season = safe_int(episode.get("season"))
        number = safe_int(episode.get("number"))
        name = str(episode.get("name") or "").strip()
        if season is None or number is None or not name:
            continue
        keyed[(season, number)] = episode
    return keyed


def enrich_tv_episode_metadata(
    conn: sqlite3.Connection, settings: Settings, media_ids: set[int] | None = None,
) -> int:
    if not settings.tvmaze_enabled or (media_ids is not None and not media_ids):
        return 0
    rows = conn.execute(
        """
        SELECT *
          FROM media
         WHERE kind = 'tv'
           AND show_title IS NOT NULL
           AND show_title != ''
           AND season_number IS NOT NULL
           AND episode_number IS NOT NULL
           AND COALESCE(source, '') != 'plex'
           AND COALESCE(metadata_source, '') != 'plex'
           AND COALESCE(classification_source, '') NOT IN ('filename-special', 'filename-folder-episode')
        """
    ).fetchall()
    by_show: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        if media_ids is not None and int(row["id"]) not in media_ids:
            continue
        by_show.setdefault(row["show_title"], []).append(row)
    updated = 0
    now = utcnow()
    for show_title, show_rows in by_show.items():
        episodes = fetch_tvmaze_episodes(settings, show_title)
        if not episodes:
            continue
        for row in show_rows:
            season = safe_int(row["season_number"])
            number = safe_int(row["episode_number"])
            if season is None or number is None:
                continue
            episode = episodes.get((season, number))
            if not episode:
                continue
            episode_title = str(episode.get("name") or "").strip()
            if not episode_title:
                continue
            airdate = str(episode.get("airdate") or "").strip() or None
            year = safe_int(airdate[:4]) if airdate else None
            summary = clean_html_summary(episode.get("summary"))
            sort_title = normalize_sort_title(f"{show_title} {season:02d} {number:03d} {episode_title}")
            desired: dict[str, Any] = {
                "title": episode_title,
                "sort_title": sort_title,
                "episode_title": episode_title,
                "metadata_source": "tvmaze",
            }
            if summary and not row["summary"]:
                desired["summary"] = summary
            if airdate and not row["originally_available_at"]:
                desired["originally_available_at"] = airdate
            if year and not row["year"]:
                desired["year"] = year
            updates: list[str] = []
            values: list[Any] = []
            for column, value in desired.items():
                if row[column] == value:
                    continue
                updates.append(f"{column} = ?")
                values.append(value)
            if not updates:
                continue
            updates.append("updated_at = ?")
            values.extend([now, row["id"]])
            conn.execute(f"UPDATE media SET {', '.join(updates)} WHERE id = ?", values)
            updated += 1
    return updated


def merged_external_ratings(primary: list[dict[str, Any]], fallback: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rating in [*primary, *fallback]:
        source = str(rating.get("source") or "").strip()
        if not source:
            continue
        key = source.lower()
        if key in seen:
            continue
        seen.add(key)
        merged.append(rating)
    return merged


def image_suffix(source: Path) -> str | None:
    try:
        header = source.read_bytes()[:16]
    except OSError:
        return None
    if header.startswith(b"\xff\xd8"):
        return ".jpg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return ".webp"
    if header.startswith(b"GIF87a") or header.startswith(b"GIF89a"):
        return ".gif"
    return None


def copy_image_art(settings: Settings, media_id: int, source: Path) -> str | None:
    suffix = image_suffix(source)
    if not suffix:
        return None
    destination = settings.art_dir / f"{media_id}{suffix}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    for stale in settings.art_dir.glob(f"{media_id}.*"):
        if stale != destination:
            stale.unlink(missing_ok=True)
    shutil.copyfile(source, destination)
    return str(destination)


def discover_music_sidecar_art(media_path: Path, settings: Settings, media_id: int) -> str | None:
    if not settings.generate_art or not media_path.parent.exists():
        return None
    candidates: list[Path] = []
    for sibling in media_path.parent.iterdir():
        if sibling.suffix.lower() not in IMAGE_EXTENSIONS:
            continue
        stem = re.sub(r"[-_.]+", " ", sibling.stem).strip().lower()
        if stem in COVER_FILENAMES or "cover" in stem or "front" in stem:
            candidates.append(sibling)
    if not candidates:
        candidates = [path for path in media_path.parent.iterdir() if path.suffix.lower() in IMAGE_EXTENSIONS]
    for source in sorted(candidates, key=lambda path: (path.name.lower() not in {"cover.jpg", "folder.jpg"}, path.name.lower())):
        copied = copy_image_art(settings, media_id, source)
        if copied:
            return copied
    return None


def extract_embedded_audio_art(media_path: Path, settings: Settings, media_id: int) -> str | None:
    if not settings.generate_art or not shutil.which("ffmpeg"):
        return None
    destination = settings.art_dir / f"{media_id}.jpg"
    destination.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(media_path),
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-y",
        str(destination),
    ]
    try:
        proc = subprocess.run(cmd, timeout=20, check=False, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        destination.unlink(missing_ok=True)
        return None
    if proc.returncode == 0 and destination.exists() and image_suffix(destination):
        return str(destination)
    destination.unlink(missing_ok=True)
    return None


def discover_music_art(media_id: int, media_path: Path, settings: Settings) -> str | None:
    return discover_music_sidecar_art(media_path, settings, media_id) or extract_embedded_audio_art(
        media_path, settings, media_id
    )


def propagate_music_album_art(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        """
        SELECT m.artist,
               m.album,
               m.art_path,
               COALESCE(NULLIF(m.art_source, ''), 'propagated') AS art_source
          FROM media m
          JOIN (
                SELECT artist, album, MIN(id) AS id
                  FROM media
                 WHERE kind = 'music'
                   AND artist IS NOT NULL
                   AND album IS NOT NULL
                   AND art_path IS NOT NULL
                 GROUP BY artist, album
          ) picked ON picked.id = m.id
        """
    ).fetchall()
    updated = 0
    now = utcnow()
    for row in rows:
        cur = conn.execute(
            """
            UPDATE media
               SET art_path = ?, art_source = ?, updated_at = ?
             WHERE kind = 'music'
               AND artist = ?
               AND album = ?
               AND art_path IS NULL
            """,
            (row["art_path"], row["art_source"], now, row["artist"], row["album"]),
        )
        updated += cur.rowcount
    return updated


def plex_metadata_url_path(bundle: Path, url: str | None) -> Path | None:
    if not url or not url.startswith("metadata://"):
        return None
    parsed = urlparse(url)
    kind = parsed.netloc
    name = unquote(parsed.path.lstrip("/"))
    if not kind or not name:
        return None
    return bundle / "Contents" / "_combined" / kind / name


def plex_bundle_art_candidates(bundle: Path) -> list[Path]:
    candidates: list[Path] = []
    for folder in ["posters", "squareArt", "art"]:
        root = bundle / "Contents" / "_combined" / folder
        if root.exists():
            candidates.extend(path for path in root.iterdir() if path.is_file())
    return candidates


def copy_plex_art(settings: Settings, media_id: int, sources: list[tuple[str | None, str | None]]) -> str | None:
    if not settings.generate_art:
        return None
    seen: set[Path] = set()
    for item_hash, url in sources:
        bundle = find_plex_bundle(settings, item_hash)
        if not bundle:
            continue
        candidates: list[Path] = []
        selected = plex_metadata_url_path(bundle, url)
        if selected:
            candidates.append(selected)
        candidates.extend(plex_bundle_art_candidates(bundle))
        for source in candidates:
            if source in seen or not source.exists():
                continue
            seen.add(source)
            suffix = image_suffix(source)
            if not suffix:
                continue
            destination = settings.art_dir / f"{media_id}{suffix}"
            destination.parent.mkdir(parents=True, exist_ok=True)
            for stale in settings.art_dir.glob(f"{media_id}.*"):
                if stale != destination:
                    stale.unlink(missing_ok=True)
            shutil.copyfile(source, destination)
            return str(destination)
    return None


def plex_art_sources(row: sqlite3.Row, kind: str) -> list[tuple[str | None, str | None]]:
    if kind == "tv":
        return [
            (row["grandparent_hash"], row["thumb_url"]),
            (row["grandparent_hash"], row["grandparent_thumb_url"]),
            (row["grandparent_hash"], row["grandparent_art_url"]),
            (row["parent_hash"], row["parent_thumb_url"]),
            (row["hash"], row["thumb_url"]),
            (row["hash"], row["art_url"]),
        ]
    if kind == "music":
        return [
            (row["parent_hash"], row["parent_thumb_url"]),
            (row["parent_hash"], row["thumb_url"]),
            (row["grandparent_hash"], row["grandparent_thumb_url"]),
            (row["hash"], row["thumb_url"]),
        ]
    return [
        (row["hash"], row["thumb_url"]),
        (row["hash"], row["art_url"]),
    ]


def import_plex(conn: sqlite3.Connection, settings: Settings) -> dict[str, int | str | None]:
    source_db = find_plex_database(settings)
    if not source_db:
        return {"imported": 0, "subtitles": 0, "artwork": 0, "db_path": None}
    settings.ensure_dirs()
    with tempfile.NamedTemporaryFile(prefix="plex-", suffix=".sqlite", dir=settings.data_dir, delete=False) as tmp:
        temp_path = Path(tmp.name)
    try:
        shutil.copyfile(source_db, temp_path)
        plex = sqlite3.connect(temp_path)
        plex.row_factory = sqlite3.Row
        rows = plex.execute(
            """
            SELECT mi.id AS plex_rating_key,
                   mi.guid,
                   mi.hash,
                   mi.title,
                   mi.original_title,
                   mi.title_sort,
                   mi.year,
                   mi.summary,
                   mi.metadata_type,
                   mi."index" AS item_index,
                   mi.duration AS metadata_duration,
                   mi.content_rating,
                   mi.rating,
                   mi.audience_rating,
                   mi.originally_available_at,
                   mi.tagline,
                   mi.studio,
                   mi.tags_genre,
                   mi.tags_collection,
                   mi.tags_director,
                   mi.tags_writer,
                   mi.tags_star,
                   mi.tags_country,
                   mi.user_thumb_url AS thumb_url,
                   mi.user_art_url AS art_url,
                   ls.name AS library_name,
                   mdi.width,
                   mdi.height,
                   mdi.container AS media_container,
                   mdi.duration AS media_duration,
                   parent.title AS parent_title,
                   parent.year AS parent_year,
                   parent."index" AS parent_index,
                   parent.hash AS parent_hash,
                   parent.tags_genre AS parent_tags_genre,
                   parent.tags_collection AS parent_tags_collection,
                   parent.tags_director AS parent_tags_director,
                   parent.tags_writer AS parent_tags_writer,
                   parent.tags_star AS parent_tags_star,
                   parent.tags_country AS parent_tags_country,
                   parent.user_thumb_url AS parent_thumb_url,
                   parent.user_art_url AS parent_art_url,
                   grandparent.title AS grandparent_title,
                   grandparent.year AS grandparent_year,
                   grandparent."index" AS grandparent_index,
                   grandparent.hash AS grandparent_hash,
                   grandparent.tags_genre AS grandparent_tags_genre,
                   grandparent.tags_collection AS grandparent_tags_collection,
                   grandparent.tags_director AS grandparent_tags_director,
                   grandparent.tags_writer AS grandparent_tags_writer,
                   grandparent.tags_star AS grandparent_tags_star,
                   grandparent.tags_country AS grandparent_tags_country,
                   grandparent.user_thumb_url AS grandparent_thumb_url,
                   grandparent.user_art_url AS grandparent_art_url,
                   mp.file AS file_path,
                   mp.size AS file_size,
                   mp.duration AS part_duration
              FROM media_parts mp
              JOIN media_items mdi ON mp.media_item_id = mdi.id
              JOIN metadata_items mi ON mdi.metadata_item_id = mi.id
              LEFT JOIN metadata_items parent ON mi.parent_id = parent.id
              LEFT JOIN metadata_items grandparent ON parent.parent_id = grandparent.id
              LEFT JOIN library_sections ls ON mi.library_section_id = ls.id
             WHERE mp.file IS NOT NULL
            """
        ).fetchall()
    finally:
        try:
            plex.close()
        except UnboundLocalError:
            pass
        temp_path.unlink(missing_ok=True)

    imported = 0
    subtitles = 0
    artwork = 0
    for row in rows:
        path = Path(row["file_path"])
        if not path.exists() or not supported_media(path):
            continue
        metadata_type = row["metadata_type"]
        default_kind = "music" if metadata_type in {8, 9, 10} else "tv" if metadata_type == 4 else "movie"
        item = parse_media_file(path, row["library_name"] or "Plex", default_kind)
        title = row["title"] or row["original_title"] or item["title"]
        if title:
            item["title"] = title
            item["sort_title"] = normalize_sort_title(title)
        kind = item["kind"]
        if metadata_type == 4 and not plex_episode_should_be_movie(row, path, settings):
            kind = "tv"
            show_title = canonical_show_title(row["grandparent_title"] or item.get("show_title"))
            season_number = row["parent_index"] or item.get("season_number")
            episode_number = row["item_index"] or item.get("episode_number")
            item["kind"] = "tv"
            item["show_title"] = show_title
            item["season_number"] = season_number
            item["episode_number"] = episode_number
            item["episode_title"] = title
            item["parent_title"] = row["parent_title"]
            item["grandparent_title"] = row["grandparent_title"]
            if show_title and season_number is not None and episode_number is not None:
                item["sort_title"] = normalize_sort_title(f"{show_title} {int(season_number):02d} {int(episode_number):03d} {title}")
        elif metadata_type == 10:
            kind = "music"
            item["kind"] = "music"
            item["artist"] = row["grandparent_title"] or item.get("artist")
            item["album"] = row["parent_title"] or item.get("album")
            item["track"] = row["item_index"] or item.get("track")
            item["parent_title"] = row["parent_title"]
            item["grandparent_title"] = row["grandparent_title"]
            item["year"] = row["parent_year"] or row["year"] or item["year"]
            item["sort_title"] = normalize_sort_title(
                f"{item.get('artist') or ''} {item.get('album') or ''} {int(item.get('track') or 0):03d} {title}"
            )
        else:
            if metadata_type in {1, 4}:
                item["kind"] = "movie"
                item = clear_tv_identity(item)
            else:
                item["kind"] = item["kind"]
        kind = item["kind"]
        item["year"] = item.get("year") or row["year"] or row["parent_year"] or row["grandparent_year"]
        item["summary"] = row["summary"]
        item["plex_guid"] = row["guid"]
        item["plex_rating_key"] = row["plex_rating_key"]
        item["metadata_source"] = "plex"
        item["content_rating"] = row["content_rating"]
        item["rating"] = row["rating"]
        item["audience_rating"] = row["audience_rating"]
        if item["kind"] in {"movie", "video"}:
            item["external_ratings"] = merged_external_ratings(
                fetch_omdb_ratings(settings, item.get("title"), item.get("year")),
                plex_external_ratings(row),
            )
        item["originally_available_at"] = plex_timestamp_to_date(row["originally_available_at"])
        item["tagline"] = row["tagline"]
        item["studio"] = row["studio"]
        item["genres"] = split_plex_tags(row["tags_genre"], row["grandparent_tags_genre"], row["parent_tags_genre"])
        item["collections"] = split_plex_tags(row["tags_collection"], row["grandparent_tags_collection"], row["parent_tags_collection"])
        item["countries"] = split_plex_tags(row["tags_country"], row["grandparent_tags_country"], row["parent_tags_country"])
        item["directors"] = split_plex_tags(row["tags_director"], row["grandparent_tags_director"], row["parent_tags_director"])
        item["writers"] = split_plex_tags(row["tags_writer"], row["grandparent_tags_writer"], row["parent_tags_writer"])
        item["actors"] = split_plex_tags(row["tags_star"], row["grandparent_tags_star"], row["parent_tags_star"])
        item["source"] = "plex"
        duration = row["media_duration"] or row["metadata_duration"] or row["part_duration"]
        if duration:
            item["duration_seconds"] = float(duration) / 1000.0
        if row["width"]:
            item["width"] = row["width"]
        if row["height"]:
            item["height"] = row["height"]
        if row["media_container"]:
            item["container"] = row["media_container"]
        if row["file_size"]:
            item["size_bytes"] = int(row["file_size"])
        media_id = upsert_media(conn, item)
        art_path = copy_plex_art(settings, media_id, plex_art_sources(row, kind))
        if art_path:
            conn.execute("UPDATE media SET art_path = ?, art_source = ?, updated_at = ? WHERE id = ?", (art_path, "plex", utcnow(), media_id))
            artwork += 1
        subtitles += discover_subtitles(conn, media_id, path, settings)
        imported += 1
    repairs = repair_catalog_metadata(conn, settings)
    album_repairs = reconcile_music_albums(conn)
    artwork += propagate_music_album_art(conn)
    duplicates = mark_duplicate_media(conn)
    conn.commit()
    return {
        "imported": imported,
        "subtitles": subtitles,
        "artwork": artwork,
        "repairs": repairs,
        "album_repairs": album_repairs,
        "duplicates": duplicates,
        "db_path": str(source_db),
    }
