import asyncio
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media


class FakeSearchResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self.payload


class FakeSearchClient:
    def __init__(self, payload):
        self.payload = payload
        self.requests = []

    async def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return FakeSearchResponse(self.payload)


def test_local_search_prioritizes_title_relevance() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    upsert_media(
        conn,
        {
            "path": "/movies/steven-matrix.mkv",
            "title": "Steven Matrix",
            "sort_title": "steven matrix",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/movies/the-matrix.mkv",
            "title": "The Matrix",
            "sort_title": "matrix",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/movies/matrix-reloaded.mkv",
            "title": "Matrix Reloaded",
            "sort_title": "matrix reloaded",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    conn.commit()

    try:
        titles = [item["title"] for item in app_module.local_search_results(conn, "Matrix", 10)]
        assert titles[:3] == ["The Matrix", "Matrix Reloaded", "Steven Matrix"]
    finally:
        conn.close()


def test_global_search_returns_local_and_remote_results(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    upsert_media(
        conn,
        {
            "path": "/movies/example.mkv",
            "title": "Example Movie",
            "sort_title": "example movie",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/downloads/example-download.mp4",
            "title": "Example Download",
            "sort_title": "example download",
            "kind": "video",
            "library": "Downloads",
            "container": "mp4",
            "mime_type": "video/mp4",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/tv/example.s01e01.mkv",
            "title": "Example Pilot",
            "sort_title": "example show 01 001 example pilot",
            "kind": "tv",
            "library": "TV",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "show_title": "Example Show",
            "season_number": 1,
            "episode_number": 1,
            "episode_title": "Example Pilot",
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/music/example.mp3",
            "title": "Example Track",
            "sort_title": "example track",
            "kind": "music",
            "library": "Music",
            "container": "mp3",
            "mime_type": "audio/mpeg",
            "size_bytes": 10,
            "artist": "Example Artist",
            "album": "Example Album",
            "source": "scan",
        },
    )
    conn.commit()

    async def fake_remote_search(settings, query, limit):
        return [
            {
                "scope": "remote",
                "provider": "Fake",
                "type": "movie",
                "kind": "movie",
                "title": f"{query} Remote",
                "subtitle": "Movie · 2024",
                "external_url": "https://example.test/movie",
            }
        ]

    def override_db():
        yield conn

    monkeypatch.setattr(app_module, "remote_search_results", fake_remote_search)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        register = client.post(
            "/api/auth/register",
            json={"username": "searchuser", "password": "correct horse battery staple"},
        )
        assert register.status_code == 200

        body = client.get("/api/search?q=Example&limit=10").json()
        local_titles = {item["title"] for item in body["local"]}
        assert "Example Movie" in local_titles
        assert "Example Download" in local_titles
        assert "Example Show" in local_titles
        assert "Example Album" in local_titles
        assert body["remote"][0]["title"] == "Example Remote"
        assert body["remote"][0]["requestable"] is True

        def unexpected_remote(*args):
            raise AssertionError("Local search must never wait for public providers")

        monkeypatch.setattr(app_module, "remote_search_results", unexpected_remote)
        local_body = client.get("/api/search?q=Example&scope=local&limit=10").json()
        assert local_body["local"] == body["local"]
        assert local_body["remote"] == []
        monkeypatch.setattr(app_module, "remote_search_results", fake_remote_search)
        monkeypatch.setattr(app_module, "local_search_results", lambda *args: (_ for _ in ()).throw(
            AssertionError("Public discovery must not repeat the local catalog search")
        ))
        remote_body = client.get("/api/search?q=Example&scope=remote&limit=10").json()
        assert remote_body["local"] == []
        assert remote_body["remote"] == body["remote"]
        assert client.get("/api/search?q=Example&scope=invalid").status_code == 422
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_tmdb_search_prioritizes_exact_movie_match() -> None:
    settings = SimpleNamespace(
        tmdb_api_key="tmdb-key",
        tmdb_read_access_token="",
        tmdb_base_url="https://api.themoviedb.test/3",
        tmdb_image_base_url="https://image.tmdb.test/t/p/w342",
    )
    client = FakeSearchClient(
        {
            "results": [
                {
                    "id": 1,
                    "media_type": "movie",
                    "title": "Steven Matrix",
                    "release_date": "1993-01-01",
                    "poster_path": "/steven.jpg",
                    "popularity": 99,
                },
                {
                    "id": 2,
                    "media_type": "movie",
                    "title": "The Matrix",
                    "release_date": "1999-03-31",
                    "poster_path": "/matrix.jpg",
                    "vote_average": 8.2,
                    "popularity": 50,
                },
            ]
        }
    )

    results = asyncio.run(app_module.search_tmdb_multi(client, settings, "Matrix", 5))

    assert [item["title"] for item in results] == ["The Matrix", "Steven Matrix"]
    assert results[0]["provider"] == "TMDb"
    assert results[0]["external_url"] == "https://www.themoviedb.org/movie/2"
    assert results[0]["image_url"] == "https://image.tmdb.test/t/p/w342/matrix.jpg"


def test_musicbrainz_search_returns_album_results() -> None:
    settings = SimpleNamespace(
        musicbrainz_base_url="https://musicbrainz.test/ws/2",
        musicbrainz_user_agent="HomeTVTests/1.0",
    )
    client = FakeSearchClient(
        {
            "release-groups": [
                {
                    "id": "rg-1",
                    "title": "Toxicity",
                    "primary-type": "Album",
                    "first-release-date": "2001-09-04",
                    "artist-credit": [{"artist": {"name": "System of a Down"}}],
                }
            ]
        }
    )

    results = asyncio.run(app_module.search_musicbrainz_albums(client, settings, "Toxicity", 5))

    assert results == [
        {
            "scope": "remote",
            "provider": "MusicBrainz",
            "type": "album",
            "kind": "music",
            "title": "Toxicity",
            "subtitle": "Album · System of a Down · 2001",
            "year": "2001",
            "image_url": None,
            "external_url": "https://musicbrainz.org/release-group/rg-1",
        }
    ]
