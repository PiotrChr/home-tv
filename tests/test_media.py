import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.config import Settings
from hometv.database import SCHEMA, backfill_media_album_ids, init_db, reconcile_music_albums
from hometv.media import (
    MediaScanner,
    clean_title,
    clean_video_release_annotations,
    mark_duplicate_media,
    parse_media_file,
    parse_episode_filename,
    probe_media,
    repair_catalog_metadata,
    source_fingerprints_match,
    upsert_media,
    upsert_subtitle,
)
from hometv.subtitles import rank_subtitle_items, shifted_vtt_body, subtitle_body, srt_to_vtt


def make_sparse_file(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.truncate(size)


def test_clean_title_extracts_year_and_noise() -> None:
    assert clean_title("The.Matrix.1999.1080p.bluray")[0] == "The Matrix"
    assert clean_title("The.Matrix.1999.1080p.bluray")[1] == 1999


@pytest.mark.parametrize(("raw", "expected"), [
    ("[NoobSubs] Psycho-Pass The Movie (720p Blu-ray 8bit AAC)", "Psycho-Pass The Movie"),
    ("2001: A Space Odyssey (1080p Blu-ray)", "2001: A Space Odyssey"),
    ("[REC] Apocalypse (720p Blu-ray)", "[REC] Apocalypse"),
    ("Birdman (The Unexpected Virtue of Ignorance)", "Birdman (The Unexpected Virtue of Ignorance)"),
    ("[NoobSubs] Ambiguous Title", "[NoobSubs] Ambiguous Title"),
])
def test_video_annotations_preserve_title_identity(raw, expected) -> None:
    assert clean_video_release_annotations(raw) == expected


def test_embedded_video_release_title_is_cleaned_and_existing_rows_repaired(monkeypatch) -> None:
    raw = "[NoobSubs] Psycho-Pass The Movie (720p Blu-ray 8bit AAC)"
    payload = {"format": {"tags": {"title": raw}}, "streams": []}
    monkeypatch.setattr("hometv.media.shutil.which", lambda _name: "/usr/bin/ffprobe")
    monkeypatch.setattr("hometv.media.subprocess.run", lambda *args, **kwargs:
                        subprocess.CompletedProcess(args[0], 0, stdout=json.dumps(payload), stderr=""))
    assert probe_media(Path("/downloads/movie.mkv"))["title"] == "Psycho-Pass The Movie"
    assert probe_media(Path("/music/track.flac"))["title"] == raw
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    item = {"path": "/downloads/movie.mkv", "title": raw, "sort_title": raw.lower(),
            "kind": "video", "library": "Downloads", "container": "mkv",
            "mime_type": "video/x-matroska", "size_bytes": 100, "source": "scan",
            "source_fingerprint": "100:100", "hls_status": "ready",
            "hls_version": "v0123456789abcdef"}
    media_id = upsert_media(conn, item)
    assert repair_catalog_metadata(conn) == 1
    assert repair_catalog_metadata(conn) == 0
    upsert_media(conn, {**item, **probe_media(Path(item["path"]))})
    row = conn.execute("SELECT title,sort_title,hls_status,hls_version FROM media WHERE id=?", (media_id,)).fetchone()
    assert tuple(row) == ("Psycho-Pass The Movie", "psycho-pass the movie", "ready", "v0123456789abcdef")
    conn.execute("UPDATE media SET title=?,label_cleaned_at='2026-09-01' WHERE id=?", (raw, media_id))
    assert repair_catalog_metadata(conn) == 0
    conn.close()


def test_parse_media_file_catalogs_episode_names() -> None:
    item = parse_media_file(Path("/downloads/Devs.S01E03.Recruit.1080p.mkv"), "Downloads", "download")
    assert item["kind"] == "tv"
    assert item["show_title"] == "Devs"
    assert item["season_number"] == 1
    assert item["episode_number"] == 3
    assert item["episode_title"] == "Recruit"


@pytest.mark.parametrize("name", [
    "The Sopranos Season 2 Episode 07 - D-Girl",
    "The.Sopranos.Season.02.Episode.007.D-Girl",
    "The_Sopranos_season_2_episode_07_D-Girl",
    "The Sopranos S02E07 D-Girl",
    "The Sopranos 2x07 D-Girl",
])
def test_parse_explicit_episode_formats(name: str) -> None:
    item = parse_media_file(Path(f"/downloads/{name}.avi"), "Downloads", "download")
    assert (item["kind"], item["show_title"], item["season_number"], item["episode_number"], item["title"]) == (
        "tv", "The Sopranos", 2, 7, "D-Girl",
    )


@pytest.mark.parametrize("name", [
    "The Sopranos Season 2 Extras",
    "The Sopranos Season 2 Episode",
    "The Sopranos Season 2 Episode 07th Anniversary",
    "The Sopranos Season 2 Episode 1234",
    "The Sopranos Season 2026 Episode 01",
    "Episode 07 - D-Girl",
])
def test_episode_parser_requires_unambiguous_season_and_episode(name: str) -> None:
    assert parse_episode_filename(name) is None


@pytest.mark.parametrize("curated", [False, True])
def test_repair_spelled_out_episodes_preserves_identity_and_survives_rescan(tmp_path: Path, curated: bool) -> None:
    path = tmp_path / "downloads" / "The Sopranos" / "Season 2" / "The Sopranos Season 2 Episode 07 - D-Girl.avi"
    make_sparse_file(path, 30 * 1024 * 1024)
    settings = Settings(
        data_dir=tmp_path / "data", movies_dir=tmp_path / "movies", tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music", downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles", probe_on_scan=False, tvmaze_enabled=False,
        generate_art=False,
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    item = parse_media_file(path, "Downloads", "download")
    # Reproduce the pre-fix catalog without relying on the current parser.
    for field in ("show_title", "season_number", "episode_number", "episode_title"):
        item.pop(field)
    item.update(kind="video", title="Curated title" if curated else path.stem,
                sort_title=path.stem.lower(), label_dirty=0 if curated else 1,
                hls_status="ready", hls_version="v1234567890abcdef")
    media_id = upsert_media(conn, item)
    conn.commit()

    assert repair_catalog_metadata(conn, settings) == 1
    assert repair_catalog_metadata(conn, settings) == 0
    result = MediaScanner(settings).scan(conn)
    assert result["media"] == 1
    row = conn.execute("SELECT * FROM media").fetchone()
    assert (row["id"], row["kind"], row["show_title"], row["season_number"], row["episode_number"]) == (
        media_id, "tv", "The Sopranos", 2, 7,
    )
    assert row["title"] == ("Curated title" if curated else "D-Girl")
    assert (row["hls_status"], row["hls_version"]) == ("ready", "v1234567890abcdef")


def test_scanner_catalogs_grouped_bare_numbered_anime_episodes_and_specials(
    tmp_path: Path,
    monkeypatch,
) -> None:
    movies = tmp_path / "movies"
    tv = tmp_path / "tv"
    music = tmp_path / "music"
    downloads = tmp_path / "downloads"
    subtitles = tmp_path / "subtitles"
    for directory in [movies, tv, music, downloads, subtitles]:
        directory.mkdir()
    release = downloads / "[Coalgirls]_Serial_Experiments_Lain_(1520x1080_Blu-Ray_FLAC)"
    paths = [
        release / f"[Coalgirls]_Serial_Experiments_Lain_{episode:02d}_(1520x1080_Blu-Ray_FLAC)_[573CDDD6].mkv"
        for episode in range(1, 14)
    ]
    paths.extend(
        [
            release / "[Coalgirls]_Serial_Experiments_Lain_OP_(1520x1080_Blu-Ray_FLAC)_[DF129863].mkv",
            release / "[Coalgirls]_Serial_Experiments_Lain_ED_(1520x1080_Blu-Ray_FLAC)_[BF8449F7].mkv",
        ]
    )
    for path in paths:
        make_sparse_file(path, 30 * 1024 * 1024)

    def fake_probe(path: Path) -> dict:
        stat = path.stat()
        return {
            "source_fingerprint": f"{stat.st_size}:{stat.st_mtime_ns}",
            "hls_status": "pending",
            "hls_error": None,
        }

    monkeypatch.setattr("hometv.media.probe_media", fake_probe)
    settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=movies,
        tv_dir=tv,
        music_dir=music,
        downloads_dir=downloads,
        subtitles_dir=subtitles,
        probe_on_scan=True,
        tvmaze_enabled=False,
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    existing_ids: dict[str, int] = {}
    for path in paths:
        item = parse_media_file(path, "Downloads", "download")
        item.update(fake_probe(path))
        existing_ids[str(path)] = upsert_media(conn, item)
    first_path = str(paths[0])
    conn.execute(
        "UPDATE media SET hls_status = 'ready', hls_version = 'v1234567890abcdef' WHERE path = ?",
        (first_path,),
    )
    conn.commit()

    result = MediaScanner(settings).scan(conn)

    assert result["media"] == 15
    rows = conn.execute("SELECT * FROM media ORDER BY season_number, episode_number").fetchall()
    assert len(rows) == 15
    assert {row["kind"] for row in rows} == {"tv"}
    assert {row["show_title"] for row in rows} == {"Serial Experiments Lain"}
    regular = [row for row in rows if row["season_number"] == 1]
    assert [row["episode_number"] for row in regular] == list(range(1, 14))
    assert [row["title"] for row in regular] == [f"S01E{episode:02d}" for episode in range(1, 14)]
    specials = [row for row in rows if row["season_number"] == 0]
    assert [(row["episode_number"], row["episode_title"]) for row in specials] == [
        (1, "Opening"),
        (2, "Ending"),
    ]
    assert {row["path"]: row["id"] for row in rows} == existing_ids
    converted = conn.execute("SELECT hls_status, hls_version FROM media WHERE path = ?", (first_path,)).fetchone()
    assert converted["hls_status"] == "ready"
    assert converted["hls_version"] == "v1234567890abcdef"


def test_scanner_requires_strong_group_evidence_for_bare_episode_numbers(tmp_path: Path) -> None:
    movies = tmp_path / "movies"
    tv = tmp_path / "tv"
    music = tmp_path / "music"
    downloads = tmp_path / "downloads"
    subtitles = tmp_path / "subtitles"
    for directory in [movies, tv, music, downloads, subtitles]:
        directory.mkdir()
    paths = [
        downloads / "Two Part Story" / f"Two Part Story {episode:02d}.mkv"
        for episode in range(1, 3)
    ]
    paths.extend(
        downloads / "Example Collection" / f"Example {episode:02d}.mkv"
        for episode in range(1, 5)
    )
    paths.append(downloads / "Isolated Film" / "Isolated Film 01.mkv")
    for path in paths:
        make_sparse_file(path, 30 * 1024 * 1024)
    settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=movies,
        tv_dir=tv,
        music_dir=music,
        downloads_dir=downloads,
        subtitles_dir=subtitles,
        probe_on_scan=False,
        tvmaze_enabled=False,
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    result = MediaScanner(settings).scan(conn)

    assert result["media"] == len(paths)
    rows = conn.execute("SELECT kind, show_title, season_number, episode_number FROM media").fetchall()
    assert {row["kind"] for row in rows} == {"video"}
    assert all(row["show_title"] is None for row in rows)
    assert all(row["season_number"] is None for row in rows)
    assert all(row["episode_number"] is None for row in rows)


def test_nested_anime_openings_and_endings_join_existing_series(tmp_path: Path, monkeypatch) -> None:
    from hometv.media import enrich_tv_episode_metadata

    settings = Settings(
        data_dir=tmp_path / "data", downloads_dir=tmp_path / "downloads",
        movies_dir=tmp_path / "movies", tv_dir=tmp_path / "tv", music_dir=tmp_path / "music",
        subtitles_dir=tmp_path / "subtitles", probe_on_scan=False, generate_art=False,
        tvmaze_enabled=False, ai_api_key="",
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    special_ids = []
    original = {}
    for season, folder in [(1, "NC OP & ED"), (2, "NCOP & NCED")]:
        release = settings.downloads_dir / f"[Anime Time] Solo Leveling (Season {season:02d}) [1080p]"
        # These episodes have already been classified, as in the live catalog.
        for number in range(1, 4):
            path = release / f"Solo Leveling - {number:03d} - Episode {number}.mkv"
            make_sparse_file(path, 30 * 1024 * 1024)
            item = parse_media_file(path, "Downloads", "download")
            item.update(kind="tv", show_title="Solo Leveling", season_number=season,
                        episode_number=number, label_dirty=0)
            upsert_media(conn, item)
        for marker in ["OP", "ED"]:
            path = release / folder / f"[Anime Time] Solo Leveling - TV {marker}01 - Song.mkv"
            make_sparse_file(path, 30 * 1024 * 1024)
            item = parse_media_file(path, "Downloads", "download")
            item.update(hls_status="ready", hls_version="v1234567890abcdef")
            media_id = upsert_media(conn, item)
            special_ids.append(media_id)
            original[media_id] = str(path)
    conn.commit()

    assert repair_catalog_metadata(conn, settings) == 4
    assert repair_catalog_metadata(conn, settings) == 0
    MediaScanner(settings).scan(conn)
    rows = [conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone() for media_id in special_ids]
    assert {(row["kind"], row["show_title"], row["season_number"]) for row in rows} == {("tv", "Solo Leveling", 0)}
    assert [row["episode_number"] for row in rows] == [1, 2, 3, 4]
    assert [row["title"] for row in rows] == ["Season 1 Opening 1", "Season 1 Ending 1", "Season 2 Opening 1", "Season 2 Ending 1"]
    assert all(row["classification_source"] == "filename-special" for row in rows)
    assert all((row["path"], row["hls_status"], row["hls_version"]) == (
        original[row["id"]], "ready", "v1234567890abcdef",
    ) for row in rows)
    assert mark_duplicate_media(conn) == 0

    # Our locally numbered extras must not inherit unrelated provider specials.
    monkeypatch.setattr("hometv.media.fetch_tvmaze_episodes", lambda *args: {
        (0, 1): {"name": "Unrelated recap", "season": 0, "number": 1},
    })
    from dataclasses import replace
    enrich_tv_episode_metadata(conn, replace(settings, tvmaze_enabled=True))
    assert conn.execute("SELECT title FROM media WHERE id=?", (special_ids[0],)).fetchone()[0] == "Season 1 Opening 1"


def test_opening_marker_without_matching_series_evidence_stays_video() -> None:
    from hometv.media import infer_grouped_episode_hints

    paths = [
        Path("/downloads/Solo Leveling (Season 01)/NCOP & NCED/Solo Leveling - TV OP1.mkv"),
        Path("/downloads/Other Show/Other Show S01E01.mkv"),
    ]
    assert infer_grouped_episode_hints(paths) == {}


def test_catalog_repair_reclassifies_noisy_multiseason_batches_without_reconversion() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    solo_season_1 = (
        "/downloads/[Anime Time] Solo Leveling (Season 01) + NC OP & ED + OST [MP3]  [BD] "
        "[Tri Audio] [1080p][HEVC 10bit x265][AAC][Multi Sub] [Batch] Ore dake Level Up na Ken"
    )
    solo_season_2 = (
        "/downloads/[Anime Time] Solo Leveling (Season 02) + NC OP & NC ED + OST [MP3] [Tri Audio] "
        "[BD] [1080p][HEVC 10bit x265][AAC][Multi Sub] [Batch] Ore dake Level Up na Ken"
    )
    shangri_batch = (
        "/downloads/[Anime Time] Shangri-La Frontier (Season 1 & 2) [BD] [Dual Audio][1080p]"
        "[HEVC 10bit x265][OPUSS][Eng Sub] [Batch]"
    )
    paths = [
        Path(solo_season_1) / f"[Anime Time] Solo Leveling - {episode:03d} - Episode {episode}.mkv"
        for episode in range(1, 13)
    ]
    paths.extend(
        Path(solo_season_2) / f"Solo Leveling - {episode:03d} - Episode {episode - 12}.mkv"
        for episode in range(13, 26)
    )
    paths.extend(
        Path(shangri_batch) / "Season 1" / f"Shangri-La Frontier - {episode:03d} - Episode {episode}.mkv"
        for episode in range(1, 26)
    )
    paths.extend(
        Path(shangri_batch) / "Season 2" / f"Shangri-La Frontier - {episode:03d} - Episode {episode - 25}.mkv"
        for episode in range(26, 51)
    )

    original: dict[str, tuple[int, str]] = {}
    for index, path in enumerate(paths):
        item = parse_media_file(path, "Downloads", "download")
        assert item["kind"] == "video"
        item["hls_status"] = "ready"
        item["hls_version"] = f"v{index:016x}"
        if index == 4:
            item["title"] = "A Pretty Good Deal"
            item["sort_title"] = "a pretty good deal"
            item["label_dirty"] = 0
        media_id = upsert_media(conn, item)
        original[str(path)] = (media_id, item["hls_version"])
    conn.commit()

    repaired = repair_catalog_metadata(conn)
    rows = conn.execute(
        "SELECT id, path, title, kind, show_title, season_number, episode_number, hls_status, hls_version FROM media"
    ).fetchall()
    by_path = {row["path"]: row for row in rows}

    assert repaired == 75
    assert {row["kind"] for row in rows} == {"tv"}
    assert all((row["id"], row["hls_version"]) == original[row["path"]] for row in rows)
    assert {row["hls_status"] for row in rows} == {"ready"}

    solo_s1 = by_path[str(paths[4])]
    assert (solo_s1["show_title"], solo_s1["season_number"], solo_s1["episode_number"], solo_s1["title"]) == (
        "Solo Leveling",
        1,
        5,
        "A Pretty Good Deal",
    )
    solo_s2 = by_path[str(paths[12])]
    assert (solo_s2["show_title"], solo_s2["season_number"], solo_s2["episode_number"], solo_s2["title"]) == (
        "Solo Leveling",
        2,
        1,
        "Episode 1",
    )
    shangri_s2 = by_path[str(paths[50])]
    assert (shangri_s2["show_title"], shangri_s2["season_number"], shangri_s2["episode_number"], shangri_s2["title"]) == (
        "Shangri-la Frontier",
        2,
        1,
        "Episode 1",
    )
    assert repair_catalog_metadata(conn) == 0


def test_parse_media_file_prefers_release_folder_for_scene_stub() -> None:
    item = parse_media_file(
        Path(
            "/downloads/www.UIndex.org    -    Citizen.Vigilante.2026.1080P.WEB.H264-GOREHOUNDS/"
            "gh-citiyenvigilante-1080.mkv"
        ),
        "Downloads",
        "download",
    )
    assert item["kind"] == "video"
    assert item["title"] == "Citizen Vigilante"
    assert item["year"] == 2026
    assert item["sort_title"] == "citizen vigilante"


def test_upsert_without_probe_preserves_published_hls_state() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    path = Path("/movies/example.mkv")
    media_id = upsert_media(conn, parse_media_file(path, "Movies", "movie"))
    conn.execute(
        """
        UPDATE media
           SET hls_status = 'ready',
               hls_version = 'v0123456789abcdef',
               hls_updated_at = '2026-07-19T12:00:00+00:00',
               playback_optimized_at = '2026-07-19T12:00:00+00:00'
         WHERE id = ?
        """,
        (media_id,),
    )
    conn.commit()

    upsert_media(conn, parse_media_file(path, "Movies", "movie"))
    row = conn.execute(
        "SELECT hls_status, hls_version, hls_updated_at, playback_optimized_at FROM media WHERE id = ?",
        (media_id,),
    ).fetchone()

    assert tuple(row) == (
        "ready",
        "v0123456789abcdef",
        "2026-07-19T12:00:00+00:00",
        "2026-07-19T12:00:00+00:00",
    )
    conn.close()


def test_upsert_changed_fingerprint_invalidates_published_hls_state() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    item = parse_media_file(Path("/movies/example.mkv"), "Movies", "movie")
    item["source_fingerprint"] = "100:1"
    media_id = upsert_media(conn, item)
    conn.execute(
        """
        UPDATE media
           SET hls_status = 'ready',
               hls_version = 'v0123456789abcdef',
               playback_optimized_at = '2026-07-19T12:00:00+00:00'
         WHERE id = ?
        """,
        (media_id,),
    )
    conn.commit()

    changed = dict(item)
    changed["source_fingerprint"] = "101:2"
    upsert_media(conn, changed)
    row = conn.execute(
        "SELECT hls_status, hls_version, playback_optimized_at FROM media WHERE id = ?",
        (media_id,),
    ).fetchone()

    assert tuple(row) == ("pending", None, None)
    conn.close()


@pytest.mark.parametrize("original,current", [
    ("1506014295:1790534322785281601", "1506014295:1790534322785281600"),
    ("1506014295:1790534322785281600", "1506014295:1790534322785281699"),
])
def test_rescan_preserves_conversion_across_smb_timestamp_precision(original, current) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    item = parse_media_file(Path("/downloads/Limitless.mp4"), "Downloads", "download")
    item.update(source_fingerprint=original, hls_status="ready", hls_version="v0123456789abcdef",
                playback_optimized_at="2026-09-27T19:19:03+00:00")
    media_id = upsert_media(conn, item)
    conn.execute("UPDATE media SET playback_optimized_at='2026-09-27T19:19:03+00:00' WHERE id=?", (media_id,))
    conn.execute("INSERT INTO playback_conversion_jobs (media_id,status,created_at,updated_at) VALUES (?, 'ready', 'before', 'before')", (media_id,))
    for fingerprint in (current, original, current):
        upsert_media(conn, {**item, "source_fingerprint": fingerprint, "hls_status": "pending"})
        row = conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        assert (row["hls_status"], row["hls_version"], row["playback_optimized_at"]) == (
            "ready", "v0123456789abcdef", "2026-09-27T19:19:03+00:00")
        assert app_module.playback_conversion_candidate_rows(conn) == []
        assert conn.execute("SELECT status FROM playback_conversion_jobs WHERE media_id=?", (media_id,)).fetchone()[0] == "ready"
    conn.close()


@pytest.mark.parametrize("first,second", [
    ("100:1790534322785281699", "100:1790534322785281700"),
    ("100:1790534322785281600", "101:1790534322785281600"),
    (None, "100:1790534322785281600"),
    ("bad", "100:1790534322785281600"),
])
def test_fingerprint_comparison_rejects_actual_changes_and_unknown_identity(first, second) -> None:
    assert not source_fingerprints_match(first, second)


def test_parse_media_file_uses_release_folder_year_when_title_matches() -> None:
    item = parse_media_file(
        Path("/downloads/Citizen.Vigilante.2026.1080p.WEB.H264-GOREHOUNDS/Citizen.Vigilante.1080p.mkv"),
        "Downloads",
        "download",
    )
    assert item["title"] == "Citizen Vigilante"
    assert item["year"] == 2026


def test_parse_media_file_preserves_movie_title_inside_release_collection() -> None:
    item = parse_media_file(
        Path("/downloads/Christopher.Nolan.Collection.1080p/Inception.1080p.mkv"),
        "Downloads",
        "download",
    )
    assert item["title"] == "Inception"
    assert item["year"] is None
    assert item["sort_title"] == "inception"


def test_parse_media_file_sanitizes_music_release_folders() -> None:
    item = parse_media_file(
        Path(
            "/downloads/Guns N' Roses - Discography 1987-2008 [FLAC] "
            "[LOGS SCANS COMICS WALLPAPERS] vtwin88cube/1991 - Use Your Illusion I/12 - Bad Apples.flac"
        ),
        "Downloads",
        "download",
    )
    assert item["kind"] == "music"
    assert item["title"] == "Bad Apples"
    assert item["artist"] == "Guns N' Roses"
    assert item["album"] == "Use Your Illusion I"
    assert item["year"] == 1991
    assert item["track"] == 12


def test_upsert_media_sanitizes_music_metadata() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    upsert_media(
        conn,
        {
            "path": "/music/song.flac",
            "title": "01 - Breakdown",
            "sort_title": "01 breakdown",
            "kind": "music",
            "library": "Downloads",
            "container": "flac",
            "mime_type": "audio/flac",
            "size_bytes": 100,
            "artist": "Guns N' Roses - Discography 1987-2008 [FLAC] vtwin88cube",
            "album": "1991 - Use Your Illusion II",
            "source": "scan",
        },
    )
    media = conn.execute("SELECT * FROM media").fetchone()
    assert media["title"] == "Breakdown"
    assert media["artist"] == "Guns N' Roses"
    assert media["album"] == "Use Your Illusion II"
    assert media["year"] == 1991


def test_parse_media_file_sanitizes_music_album_edition_noise() -> None:
    item = parse_media_file(
        Path("/downloads/Guns N' Roses/1987 - Appetite For Destruction (1997 MFSL Gold UltraDisc)/01 - Welcome.flac"),
        "Downloads",
        "download",
    )
    assert item["artist"] == "Guns N' Roses"
    assert item["album"] == "Appetite For Destruction"
    assert item["year"] == 1987


def test_parse_media_file_strips_music_quality_source_suffixes() -> None:
    item = parse_media_file(
        Path(
            "/data/music/Tony Bennett & Bill Evans - The Tony Bennett Bill Evans Album "
            "(2023) (2023) [16Bit-44.1kHz] FLAC [PMEDIA] ⭐/01 - Young And Foolish.flac"
        ),
        "Music",
        "music",
    )
    assert item["artist"] == "Tony Bennett & Bill Evans"
    assert item["album"] == "The Tony Bennett Bill Evans Album"
    assert item["year"] == 2023
    assert item["title"] == "Young And Foolish"
    assert "parent_title" not in item


def test_rescan_clears_stale_music_folder_hint_after_cleanup() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    path = (
        "/data/music/Tony Bennett & Bill Evans - The Tony Bennett Bill Evans Album "
        "(2023) (2023) [16Bit-44.1kHz] FLAC [PMEDIA] ⭐/01 - Young And Foolish.flac"
    )
    upsert_media(
        conn,
        {
            "path": path,
            "title": "Young And Foolish",
            "sort_title": "old",
            "kind": "music",
            "library": "Music",
            "container": "flac",
            "mime_type": "audio/flac",
            "size_bytes": 100,
            "artist": "Tony Bennett & Bill Evans",
            "album": "The Tony Bennett Bill Evans Album (2023) (2023) FLAC [PMEDIA] ⭐",
            "parent_title": "Tony Bennett & Bill Evans - The Tony Bennett Bill Evans Album (2023) (2023) [16Bit-44.1kHz] FLAC [PMEDIA] ⭐",
            "source": "scan",
        },
    )
    upsert_media(conn, parse_media_file(Path(path), "Music", "music"))
    repair_catalog_metadata(conn)
    media = conn.execute("SELECT * FROM media").fetchone()
    assert media["album"] == "The Tony Bennett Bill Evans Album"
    assert media["parent_title"] is None


def test_rescan_preserves_ai_cleaned_labels() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    path = "/movies/The.Matrix.1999.1080p.BluRay.x264-PMEDIA.mkv"
    upsert_media(
        conn,
        {
            "path": path,
            "title": "The Matrix",
            "sort_title": "matrix",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 100,
            "year": 1999,
            "label_dirty": 0,
            "label_cleaned_at": "2026-06-18T00:00:00+00:00",
            "source": "scan",
        },
    )
    upsert_media(conn, parse_media_file(Path(path), "Movies", "movie"))
    media = conn.execute("SELECT * FROM media").fetchone()
    assert media["title"] == "The Matrix"
    assert media["sort_title"] == "matrix"
    assert media["label_dirty"] == 0
    assert media["label_cleaned_at"] == "2026-06-18T00:00:00+00:00"


def test_rescan_preserves_curated_labels_queued_for_recheck() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    path = "/movies/Apocalypse.Now.1979.Redux.1080p.BluRay.x265-RARBG.mkv"
    cleaned_at = "2026-06-18T00:00:00+00:00"
    upsert_media(
        conn,
        {
            "path": path,
            "title": "Apocalypse Now: Redux",
            "sort_title": "apocalypse now redux",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 100,
            "year": 1979,
            "label_dirty": 1,
            "label_cleaned_at": cleaned_at,
            "source": "scan",
        },
    )

    upsert_media(conn, parse_media_file(Path(path), "Movies", "movie"))

    media = conn.execute("SELECT * FROM media").fetchone()
    assert media["title"] == "Apocalypse Now: Redux"
    assert media["sort_title"] == "apocalypse now redux"
    assert media["label_dirty"] == 1
    assert media["label_cleaned_at"] == cleaned_at


def test_parse_media_file_uses_album_folder_above_disc_folder() -> None:
    item = parse_media_file(
        Path("/downloads/Guns N' Roses - Discography 1987-2008 [FLAC]/1999 - Live Era '87-'93 (Japan)/CD1/01 - Nightrain.flac"),
        "Downloads",
        "download",
    )
    assert item["artist"] == "Guns N' Roses"
    assert item["album"] == "Live Era '87-'93 (Japan)"
    assert item["year"] == 1999
    assert item["track"] == 1


def test_parse_media_file_uses_artist_above_album_category_folder() -> None:
    item = parse_media_file(
        Path("/data/music/System of a Down - Dyscography/Albums/2001.09.04 - Toxicity (Limited Edition)/CD2 [Bonus Disc]/01 - Prison Song.mp3"),
        "Music",
        "music",
    )
    assert item["artist"] == "System of a Down"
    assert item["album"] == "Toxicity"
    assert item["year"] == 2001
    assert item["parent_title"] == "2001 09 04 - Toxicity (Limited Edition)"


def test_parse_media_file_keeps_music_initialisms_readable() -> None:
    item = parse_media_file(
        Path("/data/music/System of a Down - Dyscography/Singles/2005.08.23 - B.Y.O.B./01 - B.Y.O.B..mp3"),
        "Music",
        "music",
    )
    assert item["album"] == "B.Y.O.B."
    assert item["artist"] == "System of a Down"


def test_parse_media_file_uses_soundtrack_folder_above_disc_folder() -> None:
    item = parse_media_file(
        Path("/data/movies/Peaky Blinders (2013) Season 1-6 S01-S06 + Extras/Soundtrack/CD1/18 - I Love You.flac"),
        "Movies",
        "movie",
    )
    assert item["artist"] == "Peaky Blinders"
    assert item["album"] == "Soundtrack"
    assert item["year"] == 2013


def test_parse_media_file_canonicalizes_show_title_with_year_marker() -> None:
    item = parse_media_file(
        Path("/downloads/The Boys (2019) Season 4 S04/The Boys (2019) - S04E01 - Department of Dirty Tricks.mkv"),
        "Downloads",
        "download",
    )
    assert item["kind"] == "tv"
    assert item["show_title"] == "The Boys"
    assert item["season_number"] == 4
    assert item["episode_number"] == 1


def test_probe_media_extracts_audio_tracks(monkeypatch) -> None:
    payload = {
        "format": {"duration": "120.5"},
        "streams": [
            {"index": 0, "codec_type": "video", "width": 1920, "height": 1080},
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "aac",
                "channels": 2,
                "tags": {"language": "eng", "title": "English"},
                "disposition": {"default": 1},
            },
            {
                "index": 2,
                "codec_type": "audio",
                "codec_name": "ac3",
                "channels": 6,
                "tags": {"language": "pol"},
                "disposition": {"default": 0},
            },
        ],
    }

    monkeypatch.setattr("hometv.media.shutil.which", lambda name: "/usr/bin/ffprobe" if name == "ffprobe" else None)
    monkeypatch.setattr(
        "hometv.media.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout=json.dumps(payload), stderr=""),
    )

    result = probe_media(Path("/movies/example.mkv"))

    assert result["duration_seconds"] == 120.5
    assert result["width"] == 1920
    assert result["height"] == 1080
    assert result["audio_tracks"] == [
        {
            "index": 0,
            "stream_index": 1,
            "codec": "aac",
            "language": "eng",
            "title": "English",
            "channels": 2,
            "default": True,
            "label": "English · ENG · AAC · 2ch",
        },
        {
            "index": 1,
            "stream_index": 2,
            "codec": "ac3",
            "language": "pol",
            "channels": 6,
            "default": False,
            "label": "POL · AC3 · 6ch",
        },
    ]


def test_parse_media_file_keeps_director_movie_folder_as_movie() -> None:
    item = parse_media_file(
        Path("/data/movies/Werner Herzog/Aguirre The Wrath Of God 1972.mkv"),
        "Movies",
        "movie",
    )
    assert item["kind"] == "movie"
    assert item.get("show_title") is None
    assert item.get("season_number") is None
    assert item["title"] == "Aguirre The Wrath Of God"
    assert item["year"] == 1972
    assert item["playback_optimization_candidate"] == 1
    assert "MKV" in item["playback_optimization_reason"]


def test_parse_media_file_canonicalizes_small_words_in_show_title() -> None:
    item = parse_media_file(Path("/downloads/Game.Of.Thrones.S04E06.The.Laws.of.Gods.and.Men.mkv"), "Downloads", "download")
    assert item["show_title"] == "Game of Thrones"


def test_srt_to_vtt_converts_timestamps() -> None:
    assert "00:00:01.000 --> 00:00:02.000" in srt_to_vtt(
        "1\n00:00:01,000 --> 00:00:02,000\nHello\n"
    )


def test_subtitle_body_decodes_polish_cp1250(tmp_path: Path) -> None:
    subtitle = tmp_path / "movie.pl.srt"
    subtitle.write_bytes(
        "1\n00:00:01,000 --> 00:00:02,000\nZawsze będę twoją matką.\n".encode("cp1250")
    )
    body, media_type = subtitle_body(subtitle)
    assert media_type == "text/vtt; charset=utf-8"
    assert "Zawsze będę twoją matką." in body
    assert "�" not in body


def test_shifted_vtt_body_rebases_cues_for_hls_start_offset() -> None:
    body = shifted_vtt_body(
        "WEBVTT\n\n"
        "00:00:04.000 --> 00:00:06.000\nExpired cue\n\n"
        "00:00:07.500 --> 00:00:10.000\nOverlapping cue\n\n"
        "00:00:12.000 --> 00:00:14.250 line:90%\nLater cue\n",
        offset_seconds=8,
    )

    assert "Expired cue" not in body
    assert "00:00:00.000 --> 00:00:02.000" in body
    assert "Overlapping cue" in body
    assert "00:00:04.000 --> 00:00:06.250 line:90%" in body
    assert "Later cue" in body


def test_subtitle_body_rebases_srt_cues_for_hls_start_offset(tmp_path: Path) -> None:
    subtitle = tmp_path / "movie.en.srt"
    subtitle.write_text("1\n00:00:10,000 --> 00:00:12,500\nAfter seek\n", encoding="utf-8")

    body, media_type = subtitle_body(subtitle, offset_seconds=8)

    assert media_type == "text/vtt; charset=utf-8"
    assert "00:00:02.000 --> 00:00:04.500" in body
    assert "After seek" in body


def test_subtitle_ranking_marks_best_release_match() -> None:
    context = {
        "kind": "tv",
        "title": "S09E04 A Ricker Runs Through It",
        "show_title": "Rick and Morty",
        "season_number": 9,
        "episode_number": 4,
        "width": 1920,
        "path": "/tv/Rick.and.Morty.S09E04.A.Ricker.Runs.Through.It.1080p.AMZN.WEB-DL.DDP5.1.H.264.mkv",
    }
    items = [
        {"provider": "subdl", "release": "Rick.and.Morty.S09E04.WEB", "downloads": None, "from_trusted": None},
        {
            "provider": "opensubtitles",
            "release": "Rick.and.Morty.S09E04.A.Ricker.Runs.Through.It.1080p.AMZN.WEB-DL.DDP5.1.H.264-E.N.D",
            "downloads": 1200,
            "from_trusted": True,
        },
    ]

    ranked = rank_subtitle_items(context, items)

    assert ranked[0]["provider"] == "opensubtitles"
    assert ranked[0]["best_match"] is True
    assert ranked[0]["match_score"] > ranked[1]["match_score"]
    assert any("S09E04" in reason for reason in ranked[0]["match_reasons"])


def test_upsert_subtitle_returns_saved_row_id(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/example.mkv",
            "title": "Example",
            "sort_title": "example",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 1024,
            "source": "scan",
        },
    )
    subtitle = tmp_path / "example.en.srt"
    subtitle.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")

    subtitle_id = upsert_subtitle(conn, media_id, subtitle, source="opensubtitles", language="en")

    row = conn.execute("SELECT * FROM subtitles WHERE id = ?", (subtitle_id,)).fetchone()
    assert row["media_id"] == media_id
    assert row["label"] == "EN - opensubtitles"


def test_scanner_catalogs_media_and_sidecar_subtitle(tmp_path: Path) -> None:
    movies = tmp_path / "movies"
    tv = tmp_path / "tv"
    music = tmp_path / "music"
    downloads = tmp_path / "downloads"
    subtitles = tmp_path / "subtitles"
    for path in [movies, tv, music, downloads, subtitles]:
        path.mkdir()
    make_sparse_file(movies / "Example.Movie.2020.mp4", 30 * 1024 * 1024)
    (movies / "._Example.Movie.2020.mp4").write_bytes(b"fake")
    (movies / "Example.Movie.2020.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8"
    )
    settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=movies,
        tv_dir=tv,
        music_dir=music,
        downloads_dir=downloads,
        subtitles_dir=subtitles,
        probe_on_scan=False,
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    progress_steps: list[str] = []
    result = MediaScanner(settings).scan(
        conn,
        progress=lambda step, _detail, _current, _total: progress_steps.append(step),
    )
    assert result["media"] == 1
    assert result["subtitles"] == 1
    assert "discovering" in progress_steps
    assert "cataloging" in progress_steps
    assert progress_steps[-1] == "cataloged"
    media = conn.execute("SELECT * FROM media").fetchone()
    assert media["title"] == "Example Movie"
    assert media["year"] == 2020


def test_scanner_can_defer_catalog_commit(tmp_path: Path) -> None:
    movies = tmp_path / "movies"
    tv = tmp_path / "tv"
    music = tmp_path / "music"
    downloads = tmp_path / "downloads"
    subtitles = tmp_path / "subtitles"
    for path in [movies, tv, music, downloads, subtitles]:
        path.mkdir()
    make_sparse_file(movies / "Deferred.Movie.2024.mp4", 30 * 1024 * 1024)
    settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=movies,
        tv_dir=tv,
        music_dir=music,
        downloads_dir=downloads,
        subtitles_dir=subtitles,
        probe_on_scan=False,
    )
    init_db(settings)
    writer = sqlite3.connect(settings.db_path)
    writer.row_factory = sqlite3.Row
    try:
        result = MediaScanner(settings).scan(writer, commit=False)
        assert result["media"] == 1
        assert writer.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 1

        reader = sqlite3.connect(settings.db_path)
        try:
            assert reader.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 0
        finally:
            reader.close()

        writer.commit()
        reader = sqlite3.connect(settings.db_path)
        try:
            assert reader.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 1
        finally:
            reader.close()
    finally:
        writer.close()


def test_scanner_scrapes_episode_names_from_tvmaze(tmp_path: Path, monkeypatch) -> None:
    tv = tmp_path / "tv"
    movies = tmp_path / "movies"
    music = tmp_path / "music"
    downloads = tmp_path / "downloads"
    subtitles = tmp_path / "subtitles"
    for path in [movies, tv, music, downloads, subtitles]:
        path.mkdir()
    make_sparse_file(tv / "Devs.S01E03.Release.Name.1080p.mkv", 30 * 1024 * 1024)

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return self.payload

    def fake_get(url, **kwargs):
        if url.endswith("/search/shows"):
            return FakeResponse([{"score": 1.0, "show": {"id": 42, "name": "Devs"}}])
        if url.endswith("/shows/42/episodes"):
            return FakeResponse(
                [
                    {
                        "season": 1,
                        "number": 3,
                        "name": "The Episode",
                        "summary": "<p>A cleaner title.</p>",
                        "airdate": "2020-03-12",
                    }
                ]
            )
        raise AssertionError(url)

    monkeypatch.setattr("hometv.media.httpx.get", fake_get)
    settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=movies,
        tv_dir=tv,
        music_dir=music,
        downloads_dir=downloads,
        subtitles_dir=subtitles,
        probe_on_scan=False,
        tvmaze_enabled=True,
        tvmaze_base_url="https://api.tvmaze.test",
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    result = MediaScanner(settings).scan(conn)
    assert result["episode_titles"] == 1
    media = conn.execute("SELECT * FROM media").fetchone()
    assert media["title"] == "The Episode"
    assert media["episode_title"] == "The Episode"
    assert media["summary"] == "A cleaner title."
    assert media["year"] == 2020
    assert media["metadata_source"] == "tvmaze"


def test_scanner_prunes_auxiliary_samples_and_trailers(tmp_path: Path) -> None:
    movies = tmp_path / "movies"
    tv = tmp_path / "tv"
    music = tmp_path / "music"
    downloads = tmp_path / "downloads"
    subtitles = tmp_path / "subtitles"
    for path in [movies, tv, music, downloads, subtitles]:
        path.mkdir()
    make_sparse_file(movies / "The.Tribe.2014.mkv", 30 * 1024 * 1024)
    make_sparse_file(movies / "The.Tribe.2014.TRAILER-Theatrical.Trailer.mov", 30 * 1024 * 1024)
    make_sparse_file(movies / "sample.mkv", 30 * 1024 * 1024)
    make_sparse_file(movies / "Samurai Champloo - NCOP - Battlecry.mkv", 30 * 1024 * 1024)
    promo = downloads / "[XTORRENTY.ORG] TV release" / "ciekawe_filmy_seriale.mkv"
    make_sparse_file(promo, 30 * 1024 * 1024)
    (movies / "tiny-release-logo.mp4").write_bytes(b"tiny")
    settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=movies,
        tv_dir=tv,
        music_dir=music,
        downloads_dir=downloads,
        subtitles_dir=subtitles,
        probe_on_scan=False,
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    promo_id = upsert_media(conn, parse_media_file(promo, "Downloads", "download"))
    conn.execute("INSERT INTO playback_conversion_jobs (media_id,status,created_at,updated_at) VALUES (?, 'queued', 'before', 'before')", (promo_id,))
    result = MediaScanner(settings).scan(conn)
    assert result["media"] == 1
    media = conn.execute("SELECT title FROM media").fetchall()
    assert [row["title"] for row in media] == ["The Tribe"]
    assert conn.execute("SELECT count(*) FROM playback_conversion_jobs").fetchone()[0] == 0
    assert promo.exists()


def test_scanner_prunes_sub_minute_video_promos_after_probe(tmp_path: Path, monkeypatch) -> None:
    movies = tmp_path / "movies"
    tv = tmp_path / "tv"
    music = tmp_path / "music"
    downloads = tmp_path / "downloads"
    subtitles = tmp_path / "subtitles"
    for directory in [movies, tv, music, downloads, subtitles]:
        directory.mkdir()
    movie = movies / "Arrival.2016.mkv"
    promo = downloads / "release-group-message.mkv"
    make_sparse_file(movie, 30 * 1024 * 1024)
    make_sparse_file(promo, 30 * 1024 * 1024)

    def fake_probe(path: Path) -> dict:
        stat = path.stat()
        return {
            "duration_seconds": 30.0 if path == promo else 7_000.0,
            "source_fingerprint": f"{stat.st_size}:{stat.st_mtime_ns}",
            "hls_status": "pending",
            "hls_error": None,
        }

    monkeypatch.setattr("hometv.media.probe_media", fake_probe)
    settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=movies,
        tv_dir=tv,
        music_dir=music,
        downloads_dir=downloads,
        subtitles_dir=subtitles,
        probe_on_scan=True,
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    upsert_media(
        conn,
        {
            **parse_media_file(promo, "Downloads", "download"),
            **fake_probe(promo),
        },
    )

    result = MediaScanner(settings).scan(conn)

    assert result["media"] == 1
    assert result["pruned"] == 1
    assert [row["title"] for row in conn.execute("SELECT title FROM media")] == ["Arrival"]


def test_mark_duplicate_media_flags_movie_card_duplicates() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    keep_id = upsert_media(
        conn,
        {
            "path": "/data/movies/Fitzcarraldo/Fitzcarraldo (1982) CD1.avi",
            "title": "Fitzcarraldo",
            "sort_title": "fitzcarraldo",
            "kind": "movie",
            "library": "Movies",
            "container": "avi",
            "mime_type": "video/x-msvideo",
            "size_bytes": 736942080,
            "year": 1982,
            "plex_rating_key": 94,
            "source": "plex",
        },
    )
    for path, size in [
        ("/data/movies/Fitzcarraldo/Fitzcarraldo (1982) CD2.avi", 733112320),
        ("/data/movies/Werner Herzog/Fitzcarraldo/Fitzcarraldo (1982) CD1.avi", 736942080),
        ("/data/movies/Werner Herzog/Fitzcarraldo/Fitzcarraldo (1982) CD2.avi", 733112320),
    ]:
        upsert_media(
            conn,
            {
                "path": path,
                "title": "Fitzcarraldo",
                "sort_title": "fitzcarraldo",
                "kind": "movie",
                "library": "Movies",
                "container": "avi",
                "mime_type": "video/x-msvideo",
                "size_bytes": size,
                "year": 1982,
                "plex_rating_key": 94,
                "source": "plex",
            },
        )
    marked = mark_duplicate_media(conn)
    assert marked == 3
    visible = conn.execute("SELECT id FROM media WHERE duplicate_of_id IS NULL").fetchall()
    hidden = conn.execute("SELECT duplicate_of_id FROM media WHERE duplicate_of_id IS NOT NULL").fetchall()
    assert [row["id"] for row in visible] == [keep_id]
    assert {row["duplicate_of_id"] for row in hidden} == {keep_id}


def test_mark_duplicate_media_prefers_playable_copy_and_inherits_proper_metadata(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    ready_path = tmp_path / "L.A.Confidential.generated.mkv"
    metadata_path = tmp_path / "L.A.Confidential.proper.mkv"
    generated_art = tmp_path / "ready-thumb.jpg"
    proper_art = tmp_path / "proper.jpg"
    for path in (ready_path, metadata_path, generated_art, proper_art):
        path.write_bytes(b"test")

    ready_id = upsert_media(
        conn,
        {
            "path": str(ready_path),
            "title": "L A Confidential",
            "sort_title": "l a confidential",
            "kind": "video",
            "library": "Downloads",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 100,
            "year": 1997,
            "art_path": str(generated_art),
            "art_source": "generated",
            "hls_status": "ready",
            "hls_version": "v1234567890abcdef",
            "source": "scan",
        },
    )
    pending_id = upsert_media(
        conn,
        {
            "path": str(metadata_path),
            "title": "L.A. Confidential",
            "sort_title": "l.a. confidential",
            "kind": "video",
            "library": "Downloads",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 1_000,
            "year": 1997,
            "summary": "Authoritative synopsis",
            "metadata_source": "tmdb",
            "art_path": str(proper_art),
            "art_source": "remote",
            "hls_status": "pending",
            "source": "scan",
        },
    )

    assert mark_duplicate_media(conn) == 1
    keeper = conn.execute("SELECT * FROM media WHERE id = ?", (ready_id,)).fetchone()
    duplicate = conn.execute("SELECT duplicate_of_id FROM media WHERE id = ?", (pending_id,)).fetchone()
    assert keeper["duplicate_of_id"] is None
    assert keeper["title"] == "L.A. Confidential"
    assert keeper["summary"] == "Authoritative synopsis"
    assert keeper["metadata_source"] == "tmdb"
    assert keeper["art_path"] == str(proper_art)
    assert keeper["art_source"] == "remote"
    assert keeper["hls_status"] == "ready"
    assert duplicate["duplicate_of_id"] == ready_id


@pytest.mark.parametrize("smb_precision", [False, True])
def test_upsert_media_reuses_identity_and_hls_when_fingerprinted_file_moves(tmp_path: Path, smb_precision: bool) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    old_path = tmp_path / "old-mount" / "Arrival.2016.mkv"
    new_path = tmp_path / "new-mount" / "Arrival.2016.mkv"
    old_path.parent.mkdir()
    new_path.parent.mkdir()
    old_path.write_bytes(b"same movie bytes")
    stat = old_path.stat()
    fingerprint = f"{stat.st_size}:{stat.st_mtime_ns}"
    base = {
        "title": "Arrival",
        "sort_title": "arrival",
        "kind": "movie",
        "library": "Movies",
        "container": "mkv",
        "mime_type": "video/x-matroska",
        "size_bytes": stat.st_size,
        "year": 2016,
        "source_fingerprint": fingerprint,
        "source": "scan",
    }
    original_id = upsert_media(
        conn,
        {
            **base,
            "path": str(old_path),
            "hls_status": "ready",
            "hls_version": "v1234567890abcdef",
        },
    )
    old_path.rename(new_path)

    moved_fingerprint = f"{stat.st_size}:{stat.st_mtime_ns // 100 * 100}" if smb_precision else fingerprint
    moved_id = upsert_media(conn, {**base, "path": str(new_path), "source_fingerprint": moved_fingerprint})

    assert moved_id == original_id
    assert conn.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 1
    moved = conn.execute("SELECT path, hls_status, hls_version FROM media WHERE id = ?", (moved_id,)).fetchone()
    assert moved["path"] == str(new_path)
    assert (moved["hls_status"], moved["hls_version"]) == ("ready", "v1234567890abcdef")


def test_staged_publish_rebinds_moved_file_before_pruning() -> None:
    live = sqlite3.connect(":memory:")
    stage = sqlite3.connect(":memory:")
    for conn in (live, stage):
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        media_id = upsert_media(
            conn,
            {
                "path": "/old-mount/Arrival.2016.mkv",
                "title": "Arrival",
                "sort_title": "arrival",
                "kind": "movie",
                "library": "Movies",
                "container": "mkv",
                "mime_type": "video/x-matroska",
                "size_bytes": 123,
                "year": 2016,
                "source_fingerprint": "123:456",
                "hls_status": "ready",
                "hls_version": "v1234567890abcdef",
                "source": "scan",
            },
        )
    stage.execute(
        "UPDATE media SET path = '/new-mount/Arrival.2016.mkv' WHERE id = ?",
        (media_id,),
    )
    media_rows = stage.execute("SELECT * FROM media").fetchall()

    rebound = app_module.rebind_moved_stage_media(
        live,
        media_rows,
        {"/old-mount/Arrival.2016.mkv"},
    )

    assert rebound == {"/old-mount/Arrival.2016.mkv"}
    row = live.execute("SELECT id, path, hls_status, hls_version FROM media").fetchone()
    assert row["id"] == media_id
    assert row["path"] == "/new-mount/Arrival.2016.mkv"
    assert (row["hls_status"], row["hls_version"]) == ("ready", "v1234567890abcdef")


def test_mark_duplicate_media_flags_duplicate_tv_episodes() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    keep_id = upsert_media(
        conn,
        {
            "path": "/data/tv/1670/Season 03/1670.S03E01.h264.mkv",
            "title": "Matura Sarmacka",
            "sort_title": "matura sarmacka",
            "kind": "tv",
            "library": "TV",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 1_700_000_000,
            "show_title": "1670",
            "season_number": 3,
            "episode_number": 1,
            "source": "filesystem",
        },
    )
    duplicate_id = upsert_media(
        conn,
        {
            "path": "/downloads/1670/S03/1670.S03E01.h265.mkv",
            "title": "Matura Sarmacka",
            "sort_title": "matura sarmacka",
            "kind": "tv",
            "library": "Downloads",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 800_000_000,
            "show_title": "1670",
            "season_number": 3,
            "episode_number": 1,
            "source": "filesystem",
        },
    )

    assert mark_duplicate_media(conn) == 1
    assert conn.execute(
        "SELECT duplicate_of_id FROM media WHERE id = ?", (duplicate_id,)
    ).fetchone()["duplicate_of_id"] == keep_id


def test_scan_upsert_preserves_plex_identity() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    path = "/data/movies/raw.filename.2020.mkv"
    upsert_media(
        conn,
        {
            "path": path,
            "title": "Plex Title",
            "sort_title": "plex title",
            "kind": "movie",
            "library": "Plex Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 100,
            "metadata_source": "plex",
            "source": "plex",
        },
    )
    upsert_media(
        conn,
        {
            "path": path,
            "title": "Raw Filename",
            "sort_title": "raw filename",
            "kind": "video",
            "library": "Downloads",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 120,
            "source": "scan",
        },
    )
    media = conn.execute("SELECT * FROM media WHERE path = ?", (path,)).fetchone()
    assert media["title"] == "Plex Title"
    assert media["kind"] == "movie"
    assert media["library"] == "Plex Movies"
    assert media["size_bytes"] == 120
    assert media["source"] == "plex"


def test_repair_catalog_metadata_reclassifies_plex_movie_root_episode_group() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    path = "/data/movies/Werner Herzog/Aguirre The Wrath Of God 1972.mkv"
    upsert_media(
        conn,
        {
            "path": path,
            "title": "Aguirre The Wrath Of God",
            "sort_title": "aguirre the wrath of god",
            "kind": "tv",
            "library": "TV Shows",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 100,
            "year": 1972,
            "show_title": "Werner Herzog",
            "season_number": 1972,
            "episode_number": 1972,
            "episode_title": "Aguirre The Wrath Of God",
            "metadata_source": "plex",
            "source": "plex",
        },
    )
    settings = Settings(data_dir=Path("/tmp/home-tv-data"), movies_dir=Path("/data/movies"))
    repaired = repair_catalog_metadata(conn, settings)
    media = conn.execute("SELECT * FROM media WHERE path = ?", (path,)).fetchone()
    assert repaired == 1
    assert media["kind"] == "movie"
    assert media["library"] == "Movies"
    assert media["show_title"] is None
    assert media["season_number"] is None
    assert media["episode_number"] is None
    assert media["episode_title"] is None


def test_repair_catalog_metadata_keeps_real_episode_marker_in_movie_root() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    path = "/data/movies/The Boys/The Boys S04E01 Department of Dirty Tricks.mkv"
    upsert_media(
        conn,
        {
            "path": path,
            "title": "Department of Dirty Tricks",
            "sort_title": "boys 04 001 department of dirty tricks",
            "kind": "tv",
            "library": "TV Shows",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 100,
            "year": 2024,
            "show_title": "The Boys",
            "season_number": 4,
            "episode_number": 1,
            "episode_title": "Department of Dirty Tricks",
            "metadata_source": "plex",
            "source": "plex",
        },
    )
    settings = Settings(data_dir=Path("/tmp/home-tv-data"), movies_dir=Path("/data/movies"))
    repaired = repair_catalog_metadata(conn, settings)
    media = conn.execute("SELECT * FROM media WHERE path = ?", (path,)).fetchone()
    assert repaired == 0
    assert media["kind"] == "tv"
    assert media["show_title"] == "The Boys"


def test_media_download_endpoint_serves_file_attachment(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    movie_path = tmp_path / "Movies" / "Download Me.mkv"
    movie_path.parent.mkdir(parents=True)
    movie_path.write_bytes(b"movie-bytes")
    media_id = upsert_media(
        conn,
        {
            "path": str(movie_path),
            "title": "Download Me",
            "sort_title": "download me",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": movie_path.stat().st_size,
            "source": "scan",
        },
    )

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "download-user", "password": "correct horse battery"})
        response = client.get(f"/api/media/{media_id}/download")
        assert response.status_code == 200
        assert response.content == b"movie-bytes"
        disposition = response.headers["content-disposition"]
        assert disposition.startswith("attachment;")
        assert "Download%20Me.mkv" in disposition
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_album_api_keeps_release_folders_as_album_identity() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for folder, path, title in [
        ("2001 09 04 - Toxicity", "/music/System of a Down/2001 09 04 - Toxicity/01.mp3", "Prison Song"),
        ("2002 01 23 - Toxicity (CD1)", "/music/System of a Down/2002 01 23 - Toxicity (CD1)/01.mp3", "Toxicity"),
    ]:
        upsert_media(
            conn,
            {
                "path": path,
                "title": title,
                "sort_title": title.lower(),
                "kind": "music",
                "library": "Music",
                "container": "mp3",
                "mime_type": "audio/mpeg",
                "size_bytes": 100,
                "artist": "System of a Down",
                "album": "Toxicity",
                "track": 1,
                "parent_title": folder,
                "source": "scan",
            },
        )

    assert reconcile_music_albums(conn) == 0

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "album-user", "password": "correct horse battery"})
        albums = client.get("/api/albums?limit=20").json()["items"]
        toxicity = [album for album in albums if album["artist"] == "System of a Down" and album["album"] == "Toxicity"]
        assert all(album["id"] for album in toxicity)
        assert {album["folder_key"] for album in toxicity} == {
            "2001 09 04 - Toxicity",
            "2002 01 23 - Toxicity (CD1)",
        }
        selected_album = next(album for album in toxicity if album["folder_key"] == "2002 01 23 - Toxicity (CD1)")
        detail = client.get(
            "/api/albums/detail",
            params={"album_id": selected_album["id"]},
        ).json()
        assert detail["id"] == selected_album["id"]
        assert detail["track_count"] == 1
        assert detail["tracks"][0]["title"] == "Toxicity"
    finally:
        app_module.app.dependency_overrides.clear()


def test_scan_merges_duplicate_album_rows_with_same_clean_identity(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for folder, offset in [("Kid A Mnesia rip A", 0), ("Kid A Mnesia rip B", 10)]:
        for track in range(1, 3):
            upsert_media(
                conn,
                {
                    "path": f"/music/Radiohead/{folder}/{track:02d}.flac",
                    "title": f"Track {offset + track}",
                    "sort_title": f"track {offset + track}",
                    "kind": "music",
                    "library": "Music",
                    "container": "flac",
                    "mime_type": "audio/flac",
                    "size_bytes": 100,
                    "artist": "Radiohead",
                    "album": "Kid A Mnesia",
                    "year": 2021,
                    "track": offset + track,
                    "source": "scan",
                },
            )
    conn.commit()
    before = conn.execute("SELECT COUNT(*) AS count FROM albums").fetchone()["count"]
    assert before == 2

    settings = Settings(data_dir=tmp_path / "data", music_dir=tmp_path / "music")
    result = MediaScanner(settings).scan(conn, full=True)

    assert result["album_repairs"] == 1
    albums = conn.execute(
        """
        SELECT a.id, a.artist, a.title, a.year, COUNT(m.id) AS track_count
          FROM albums a
          JOIN media m ON m.album_id = a.id
         GROUP BY a.id
        """
    ).fetchall()
    assert [(row["artist"], row["title"], row["year"], row["track_count"]) for row in albums] == [
        ("Radiohead", "Kid A Mnesia", 2021, 4)
    ]


def test_album_detail_falls_back_after_album_id_is_merged() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for folder, offset in [("The Division Bell rip A", 0), ("The Division Bell rip B", 10)]:
        for track in range(1, 3):
            upsert_media(
                conn,
                {
                    "path": f"/music/Pink Floyd/{folder}/{track:02d}.flac",
                    "title": f"Track {offset + track}",
                    "sort_title": f"track {offset + track}",
                    "kind": "music",
                    "library": "Music",
                    "container": "flac",
                    "mime_type": "audio/flac",
                    "size_bytes": 100,
                    "artist": "Pink Floyd",
                    "album": "The Division Bell",
                    "year": 1994,
                    "track": offset + track,
                    "source": "scan",
                },
            )
    album_ids = [row["id"] for row in conn.execute("SELECT id FROM albums ORDER BY id").fetchall()]
    stale_album_id = album_ids[-1]
    assert reconcile_music_albums(conn) == 1

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "merged-album-user", "password": "correct horse battery"})
        detail = client.get(
            "/api/albums/detail",
            params={
                "album_id": stale_album_id,
                "artist": "Pink Floyd",
                "album": "The Division Bell",
                "folder_key": "The Division Bell rip B",
            },
        )
        assert detail.status_code == 200
        body = detail.json()
        assert body["id"] != stale_album_id
        assert body["album"] == "The Division Bell"
        assert body["track_count"] == 4
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_album_list_does_not_run_repairs_during_read() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/music/Pink Floyd/The Division Bell/01.flac",
            "title": "Cluster One",
            "sort_title": "cluster one",
            "kind": "music",
            "library": "Music",
            "container": "flac",
            "mime_type": "audio/flac",
            "size_bytes": 100,
            "artist": "Pink Floyd",
            "album": "The Division Bell",
            "year": 1994,
            "track": 1,
            "source": "scan",
        },
    )
    conn.execute("UPDATE media SET album_id = NULL WHERE id = ?", (media_id,))

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "album-repair-user", "password": "correct horse battery"})
        albums = client.get("/api/albums", params={"q": "Division Bell"}).json()["items"]
        assert albums == []
        media = conn.execute("SELECT album_id FROM media WHERE id = ?", (media_id,)).fetchone()
        assert media["album_id"] is None
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_album_api_paginates_album_browser_results() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for index, album in enumerate(["Alpha", "Beta", "Gamma"], start=1):
        upsert_media(
            conn,
            {
                "path": f"/music/Artist/{album}/01.flac",
                "title": "Track",
                "sort_title": "track",
                "kind": "music",
                "library": "Music",
                "container": "flac",
                "mime_type": "audio/flac",
                "size_bytes": 100,
                "artist": "Artist",
                "album": album,
                "year": 2000 + index,
                "track": 1,
                "source": "scan",
            },
        )

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "album-page-user", "password": "correct horse battery"})
        page = client.get("/api/albums", params={"limit": 1, "offset": 1, "sort": "title_asc"}).json()
        assert page["total"] == 3
        assert page["limit"] == 1
        assert page["offset"] == 1
        assert page["sort"] == "title_asc"
        assert [item["album"] for item in page["items"]] == ["Beta"]
        year_page = client.get("/api/albums", params={"limit": 2, "sort": "year_desc"}).json()
        assert [item["album"] for item in year_page["items"]] == ["Gamma", "Beta"]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_media_api_paginates_and_sorts_results() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for title, year in [("Alpha", 2001), ("Beta", 2003), ("Gamma", 2002)]:
        upsert_media(
            conn,
            {
                "path": f"/movies/{title}.mkv",
                "title": title,
                "sort_title": title.lower(),
                "kind": "movie",
                "library": "Movies",
                "container": "mkv",
                "mime_type": "video/x-matroska",
                "size_bytes": 100,
                "year": year,
                "source": "scan",
            },
        )

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "media-page-user", "password": "correct horse battery"})
        page = client.get("/api/media", params={"kind": "movie", "limit": 2, "offset": 0, "sort": "year_desc"}).json()
        assert page["total"] == 3
        assert page["sort"] == "year_desc"
        assert [item["title"] for item in page["items"]] == ["Beta", "Gamma"]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_series_api_paginates_and_sorts_results() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    shows = [("Short Show", 1), ("Long Show", 3), ("Middle Show", 2)]
    for show_title, episodes in shows:
        for episode in range(1, episodes + 1):
            upsert_media(
                conn,
                {
                    "path": f"/tv/{show_title}/S01E{episode:02d}.mkv",
                    "title": f"{show_title} Episode {episode}",
                    "sort_title": f"{show_title.lower()} episode {episode}",
                    "kind": "tv",
                    "library": "TV",
                    "container": "mkv",
                    "mime_type": "video/x-matroska",
                    "size_bytes": 100,
                    "year": 2020,
                    "show_title": show_title,
                    "season_number": 1,
                    "episode_number": episode,
                    "source": "scan",
                },
            )

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "series-page-user", "password": "correct horse battery"})
        page = client.get("/api/series", params={"limit": 2, "offset": 0, "sort": "episodes_desc"}).json()
        assert page["total"] == 3
        assert page["sort"] == "episodes_desc"
        assert [(item["show_title"], item["episode_count"]) for item in page["items"]] == [
            ("Long Show", 3),
            ("Middle Show", 2),
        ]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_album_backfill_merges_preexisting_split_labels_by_folder() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    now = "2026-06-19T00:00:00+00:00"
    base_path = "/music/Johann Sebastian Bach/Ultimate Bach The Essential Masterpieces Box Set (2006) {FLAC}"
    labels = [
        ("Ultimate Bach The Essential Masterpieces Box Set (2006) {FLAC}", 1),
        ("Ultimate Bach: The Essential Masterpieces", 0),
        ("Ultimate Bach: The Essential Masterpieces Box Set", 1),
    ]
    for index, (album, label_dirty) in enumerate(labels, start=1):
        conn.execute(
            """
            INSERT INTO media (
              path, title, sort_title, kind, library, container, mime_type, size_bytes,
              artist, album, year, track, label_dirty, source, added_at, updated_at, last_seen_at
            ) VALUES (?, ?, ?, 'music', 'Music', 'flac', 'audio/flac', 100, ?, ?, 2006, ?, ?, 'scan', ?, ?, ?)
            """,
            (
                f"{base_path}/track-{index}.flac",
                f"Track {index}",
                f"track {index}",
                "Johann Sebastian Bach",
                album,
                index,
                label_dirty,
                now,
                now,
                now,
            ),
        )

    assert backfill_media_album_ids(conn) == 3
    album_ids = {row["album_id"] for row in conn.execute("SELECT album_id FROM media").fetchall()}
    assert len(album_ids) == 1
    album_id = next(iter(album_ids))
    album = conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    assert album["title"] == "Ultimate Bach: The Essential Masterpieces"

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "split-album-user", "password": "correct horse battery"})
        albums = client.get("/api/albums", params={"q": "Ultimate Bach"}).json()["items"]
        assert [(item["id"], item["album"], item["track_count"]) for item in albums] == [
            (album_id, "Ultimate Bach: The Essential Masterpieces", 3)
        ]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_init_db_migrates_catalog_columns(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "home-tv.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE media (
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
          source TEXT NOT NULL DEFAULT 'scan',
          added_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          last_seen_at TEXT NOT NULL
        );
        CREATE TABLE user_settings (
          user_id INTEGER PRIMARY KEY,
          show_activity INTEGER NOT NULL DEFAULT 0,
          show_taste INTEGER NOT NULL DEFAULT 0,
          avatar_path TEXT,
          movie_taste_description TEXT,
          music_taste_description TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        """
    )
    conn.close()
    settings = Settings(data_dir=data)
    init_db(settings)
    migrated = sqlite3.connect(db_path)
    columns = {row[1] for row in migrated.execute("PRAGMA table_info(media)").fetchall()}
    assert "genres" in columns
    assert "show_title" in columns
    assert "art_path" in columns
    assert "tags" in columns
    assert "duplicate_of_id" in columns
    assert "external_ratings" in columns
    assert "audio_tracks" in columns
    assert "scan_fingerprint" in columns
    assert "label_dirty" in columns
    assert "label_cleaned_at" in columns
    assert "art_source" in columns
    assert "playback_optimization_candidate" in columns
    assert "playback_optimization_reason" in columns
    assert "playback_optimized_at" in columns
    user_settings_columns = {row[1] for row in migrated.execute("PRAGMA table_info(user_settings)").fetchall()}
    assert "language" in user_settings_columns
    tables = {row[0] for row in migrated.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    assert "user_media_progress" in tables
    assert "user_watch_events" in tables
    assert "user_playback_state" in tables
    assert "user_lists" in tables
    assert "user_list_items" in tables
    assert "user_friendships" in tables
    assert "user_recommendations" in tables
    assert "user_notifications" in tables
