import json
import sqlite3
import subprocess
from dataclasses import replace

import httpx
import pytest

from hometv import classification
from hometv.config import Settings
from hometv.database import SCHEMA, ensure_media_columns
from hometv.media import MediaScanner, parse_media_file, upsert_media
from hometv.naming_rules import evaluate


TV_PLAN = {
    "kind": "tv", "confidence": 0.98, "reason": "Volume and chapter numbering",
    "rules": [{"pattern": r"Volume (?P<season_number>\d+)/Chapter (?P<episode_number>\d+) - (?P<title>.+)\.avi",
               "show_title": "Example Show"}],
}


@pytest.fixture
def catalog(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "data", downloads_dir=tmp_path / "downloads",
        movies_dir=tmp_path / "movies", tv_dir=tmp_path / "tv", music_dir=tmp_path / "music",
        subtitles_dir=tmp_path / "subtitles", probe_on_scan=False, tvmaze_enabled=False,
        generate_art=False, ai_api_url="https://ai.example.test/v1", ai_api_key="test-key",
        ai_api_model="configured-model", ai_classification_enabled=True,
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    yield conn, settings
    conn.close()


def add_file(catalog, name, **updates):
    conn, settings = catalog
    path = settings.downloads_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.truncate(30 * 1024 * 1024)
    item = parse_media_file(path, "Downloads", "download")
    item.update(updates)
    media_id = upsert_media(conn, item)
    conn.commit()
    return media_id, path


def test_scanner_classifies_and_reuses_rule_for_new_episodes(catalog, monkeypatch):
    conn, settings = catalog
    first_id, first_path = add_file(catalog, "Example Show/Volume 2/Chapter 07 - Arrival.avi",
                                    hls_status="ready", hls_version="v1234567890abcdef")
    add_file(catalog, "Example Show/Volume 2/Chapter 08 - Departure.avi")
    calls = []
    monkeypatch.setattr(classification, "request_classification", lambda *args: calls.append(args) or TV_PLAN)
    result = MediaScanner(settings).scan(conn)
    assert result["ai_classified"] == 2
    assert result["ai_classification_requests"] == 1
    row = conn.execute("SELECT * FROM media WHERE id = ?", (first_id,)).fetchone()
    assert (row["kind"], row["show_title"], row["season_number"], row["episode_number"]) == ("tv", "Example Show", 2, 7)
    assert (row["path"], row["hls_status"], row["hls_version"]) == (str(first_path), "ready", "v1234567890abcdef")
    rule_path = settings.data_dir / "classification-rules" / f"{row['classification_rule_key']}.json"
    assert json.loads(rule_path.read_text())["plan"] == TV_PLAN
    assert "test-key" not in rule_path.read_text()

    add_file(catalog, "Example Show/Volume 2/Chapter 09 - Home.avi")
    result = MediaScanner(settings).scan(conn)
    assert result["ai_classified"] == 1
    assert result["ai_classification_cached"] == 1
    assert len(calls) == 1
    assert MediaScanner(settings).scan(conn)["ai_classification_requests"] == 0

    # TVmaze enrichment uses metadata_source independently of classification.
    conn.execute("UPDATE media SET title='Enriched episode', episode_title='Enriched episode', metadata_source='tvmaze' WHERE id=?", (first_id,))
    settings = replace(settings, ai_api_key="")
    MediaScanner(settings).scan(conn)
    row = conn.execute("SELECT * FROM media WHERE id=?", (first_id,)).fetchone()
    assert (row["kind"], row["title"], row["metadata_source"], row["classification_source"]) == (
        "tv", "Enriched episode", "tvmaze", "ai-classification",
    )


@pytest.mark.parametrize("change", [
    {"ai_api_key": ""}, {"ai_api_url": ""}, {"ai_api_model": ""},
    {"ai_classification_enabled": False},
])
def test_disabled_or_incomplete_configuration_makes_no_request(catalog, monkeypatch, change):
    conn, settings = catalog
    settings = replace(settings, **change)
    add_file(catalog, "Example Show/Volume 2/Chapter 07 - Arrival.avi")
    monkeypatch.setattr(classification, "request_classification", lambda *args: pytest.fail("AI must be skipped"))
    result = MediaScanner(settings).scan(conn)
    assert result["ai_classification_requests"] == 0
    assert conn.execute("SELECT kind FROM media").fetchone()[0] == "video"
    assert not (settings.data_dir / "classification-rules").exists()


def test_movie_classification_and_flat_download_isolation(catalog, monkeypatch):
    conn, settings = catalog
    add_file(catalog, "arrival.2016.1080p.mkv")
    add_file(catalog, "unrelated.mp4")
    def request(settings, context, timeout):
        if context["folder"].startswith("arrival"):
            assert len(context["files"]) == 1
            return {"kind": "movie", "confidence": 0.99, "rules": [
                {"pattern": r"arrival\.2016\.1080p\.mkv", "title": "Arrival", "year": 2016},
            ]}
        return {"kind": "unknown", "confidence": 0.2, "rules": []}
    monkeypatch.setattr(classification, "request_classification", request)
    result = MediaScanner(settings).scan(conn)
    assert result["ai_classified"] == 1
    assert [(r["kind"], r["title"]) for r in conn.execute("SELECT * FROM media ORDER BY id")] == [
        ("movie", "Arrival"), ("video", "unrelated"),
    ]


@pytest.mark.parametrize("updates", [
    {"label_dirty": 0}, {"label_cleaned_at": "2026-01-01"},
    {"source": "plex"}, {"metadata_source": "tmdb"},
])
def test_curated_and_external_metadata_is_not_reclassified(catalog, monkeypatch, updates):
    conn, settings = catalog
    add_file(catalog, "Example Show/Volume 2/Chapter 07 - Arrival.avi", **updates)
    monkeypatch.setattr(classification, "request_classification", lambda *args: pytest.fail("Curated item must be preserved"))
    assert classification.classify_downloads(conn, settings)["ai_classification_requests"] == 0


@pytest.mark.parametrize("plan", [
    {**TV_PLAN, "confidence": 0.4},
    {"kind": "unknown", "confidence": 1, "rules": []},
    {**TV_PLAN, "script": "import os; os.remove('/data/home-tv.sqlite')"},
    {**TV_PLAN, "rules": [{"pattern": ".*", "show_title": "Example", "season_number": 1, "episode_number": 1}]},
    {**TV_PLAN, "rules": [{"pattern": "["}]},
    {**TV_PLAN, "rules": [TV_PLAN["rules"][0], TV_PLAN["rules"][0]]},
])
def test_unsafe_uncertain_or_invalid_output_is_cached_without_changes(catalog, monkeypatch, plan):
    conn, settings = catalog
    media_id, _ = add_file(catalog, "Example Show/Volume 2/Chapter 07 - Arrival.avi")
    before = dict(conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone())
    calls = []
    monkeypatch.setattr(classification, "request_classification", lambda *args: calls.append(1) or plan)
    assert classification.classify_downloads(conn, settings)["ai_classified"] == 0
    assert classification.classify_downloads(conn, settings)["ai_classification_requests"] == 0
    assert len(calls) == 1
    assert dict(conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()) == before


def test_provider_failure_does_not_abort_scan_or_leak_credentials(catalog, monkeypatch):
    conn, settings = catalog
    add_file(catalog, "Example Show/Volume 2/Chapter 07 - Arrival.avi")
    def fail(*args):
        raise httpx.ReadTimeout("secret-token-in-provider-error")
    monkeypatch.setattr(classification, "request_classification", fail)
    logs = []
    result = MediaScanner(settings).scan(conn, progress=lambda *args: logs.append(args))
    assert result["media"] == 1
    assert result["ai_classification_failed"] == 1
    cache = next((settings.data_dir / "classification-rules").glob("*.json")).read_text()
    assert "secret-token" not in cache + repr(logs)


def test_request_budget_defers_remaining_groups(catalog, monkeypatch):
    conn, settings = catalog
    settings = replace(settings, ai_classification_max_groups=1)
    for name in ("one.mp4", "two.mp4", "three.mp4"):
        add_file(catalog, name)
    calls = []
    monkeypatch.setattr(classification, "request_classification", lambda *args: calls.append(1) or {"kind": "unknown"})
    result = classification.classify_downloads(conn, settings)
    assert result["ai_classification_requests"] == len(calls) == 1
    assert result["ai_classification_skipped"] == 3
    # The cached first group no longer consumes the next scan's request budget.
    assert classification.classify_downloads(conn, settings)["ai_classification_requests"] == 1


def test_conflicts_with_known_episode_even_if_rule_does_not_match_it(catalog, monkeypatch):
    conn, settings = catalog
    add_file(catalog, "Example Show/Volume 2/Chapter 07 - Arrival.avi")
    add_file(catalog, "Example Show/Example Show S02E07 Existing.mkv")
    monkeypatch.setattr(classification, "request_classification", lambda *args: TV_PLAN)
    result = classification.classify_downloads(conn, settings)
    assert result["ai_classification_failed"] == 1
    assert result["ai_classified"] == 0


def test_duplicate_coordinates_and_episode_offsets_are_validated():
    paths = ["Volume 2/Chapter 07 - Arrival.avi", "Volume 2/Chapter 07 - Copy.avi"]
    with pytest.raises(ValueError, match="Duplicate"):
        evaluate(TV_PLAN, paths)
    invalid_offset = {**TV_PLAN, "rules": [{**TV_PLAN["rules"][0], "episode_offset": 7}]}
    with pytest.raises(ValueError, match="range"):
        evaluate(invalid_offset, paths[:1])


def test_pathological_regex_is_terminated_without_running_code(monkeypatch):
    def timeout(*args, **kwargs):
        assert kwargs["timeout"] == 3
        assert "shell" not in kwargs
        raise subprocess.TimeoutExpired(args[0], 3)
    monkeypatch.setattr(classification.subprocess, "run", timeout)
    with pytest.raises(ValueError, match="time limit"):
        classification.run_naming_rules(TV_PLAN, ["anything"])


@pytest.mark.parametrize("model", ["configured-model", "deepseek-v4-flash"])
def test_existing_endpoint_model_and_key_are_used(catalog, monkeypatch, model):
    _, settings = catalog
    settings = replace(settings, ai_api_model=model)
    actual_client = httpx.Client
    def handle(request):
        assert str(request.url) == "https://ai.example.test/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key"
        payload = json.loads(request.content)
        assert payload["model"] == model
        if model.startswith("deepseek-"):
            assert payload["thinking"] == {"type": "disabled"}
            assert payload["response_format"] == {"type": "json_object"}
        else:
            assert "thinking" not in payload
        assert len(payload["messages"]) == 2
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(TV_PLAN)}}]})
    monkeypatch.setattr(classification.httpx, "Client", lambda **kwargs: actual_client(transport=httpx.MockTransport(handle), **kwargs))
    assert classification.request_classification(settings, {"folder": "Example"}, 3) == TV_PLAN


def test_schema_migration_adds_classification_columns():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.replace("  classification_source TEXT,\n", "").replace("  classification_rule_key TEXT,\n", ""))
    ensure_media_columns(conn)
    ensure_media_columns(conn)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(media)")}
    assert {"classification_source", "classification_rule_key"} <= columns


def test_staged_publish_preserves_classification_and_playback(catalog, monkeypatch):
    from hometv import app as app_module
    from hometv.database import connect
    from hometv.media import utcnow

    conn, settings = catalog
    media_id, _ = add_file(catalog, "Example Show/Volume 2/Chapter 07 - Arrival.avi",
                           hls_status="ready", hls_version="v1234567890abcdef")
    settings.data_dir.mkdir(parents=True)
    with sqlite3.connect(settings.db_path) as live:
        conn.backup(live)
    stage_path = settings.data_dir / "stage.sqlite"
    with sqlite3.connect(stage_path) as stage:
        conn.backup(stage)
    monkeypatch.setattr(app_module, "settings", settings)
    monkeypatch.setattr(classification, "request_classification", lambda *args: TV_PLAN)
    started = utcnow()
    with connect(stage_path) as stage:
        MediaScanner(settings).scan(stage)
    app_module.publish_staged_catalog(stage_path, set(), started)
    with connect(settings.db_path) as live:
        row = live.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        assert (row["kind"], row["show_title"], row["classification_source"]) == ("tv", "Example Show", "ai-classification")
        assert row["classification_rule_key"]
        assert (row["hls_status"], row["hls_version"]) == ("ready", "v1234567890abcdef")
        MediaScanner(replace(settings, ai_classification_enabled=False)).scan(live)
        assert live.execute("SELECT kind FROM media WHERE id=?", (media_id,)).fetchone()[0] == "tv"


def test_zero_time_budget_makes_no_network_request(catalog, monkeypatch):
    conn, settings = catalog
    add_file(catalog, "unresolved.mp4")
    monkeypatch.setattr(classification, "request_classification", lambda *args: pytest.fail("Budget exhausted"))
    result = classification.classify_downloads(conn, replace(settings, ai_classification_budget_seconds=0))
    assert result["ai_classification_requests"] == 0
    assert result["ai_classification_skipped"] == 1
