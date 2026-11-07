import asyncio
import sqlite3

import pytest
from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.iptv import (
    IPTV_PRESETS,
    IptvError,
    enrich_channels_from_grouped_m3u,
    parse_m3u,
    rewrite_hls_playlist,
    validate_remote_url,
)


def test_m3u_parser_extracts_channel_metadata_and_resolves_relative_urls() -> None:
    playlist = """#EXTM3U
#EXTINF:-1 tvg-id="news.example" tvg-logo="https://img.example/news.png" tvg-country="CH;DE" tvg-language="German" group-title="News;Public",Example News (1080p)
streams/news/master.m3u8
#EXTINF:-1 group-title="Radio",Unsupported UDP
udp://239.0.0.1:1234
"""

    channels = parse_m3u(
        playlist,
        {
            "id": 7,
            "name": "Example",
            "url": "https://tv.example/guide/list.m3u",
            "preset_id": None,
        },
    )

    assert len(channels) == 1
    channel = channels[0]
    assert channel["title"] == "Example News (1080p)"
    assert channel["url"] == "https://tv.example/guide/streams/news/master.m3u8"
    assert channel["categories"] == ["News", "Public"]
    assert channel["countries"] == ["CH", "DE"]
    assert channel["languages"] == ["German"]
    assert channel["format"] == "hls"
    assert len(channel["id"]) == 24


def test_world_grouped_playlists_populate_language_and_country_facets() -> None:
    base_playlist = """#EXTM3U
#EXTINF:-1 tvg-id="example.ch@SD" group-title="News",Example TV
https://stream.example/live.m3u8
"""
    language_playlist = """#EXTM3U
#EXTINF:-1 tvg-id="example.ch@SD" group-title="French",Example TV
https://stream.example/live.m3u8
"""
    country_playlist = """#EXTM3U
#EXTINF:-1 tvg-id="example.ch@SD" group-title="Switzerland",Example TV
https://stream.example/live.m3u8
"""
    source = {
        "id": 4,
        "name": "Worldwide",
        "url": "https://iptv.example/index.m3u",
        "preset_id": "world",
    }

    channels = parse_m3u(base_playlist, source)
    enrich_channels_from_grouped_m3u(
        channels,
        language_playlist,
        "https://iptv.example/index.language.m3u",
        "languages",
    )
    enrich_channels_from_grouped_m3u(
        channels,
        country_playlist,
        "https://iptv.example/index.country.m3u",
        "countries",
    )

    assert channels[0]["categories"] == ["News"]
    assert channels[0]["languages"] == ["French"]
    assert channels[0]["countries"] == ["Switzerland"]

    language_channels = parse_m3u(
        language_playlist,
        {**source, "preset_id": "world-language"},
    )
    assert language_channels[0]["categories"] == []
    assert language_channels[0]["languages"] == ["French"]


def test_hls_rewriter_makes_nested_resources_opaque_and_same_origin() -> None:
    manifest = """#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI="keys/live.key"
#EXT-X-STREAM-INF:BANDWIDTH=1200000
720/index.m3u8
"""

    rewritten = rewrite_hls_playlist(manifest, "https://stream.example/live/master.m3u8", False)

    assert "https://stream.example" not in rewritten
    assert 'URI="/api/iptv/proxy/' in rewritten
    assert "/api/iptv/proxy/" in rewritten.splitlines()[-1]


def test_private_iptv_hosts_are_blocked_unless_explicitly_allowed() -> None:
    with pytest.raises(IptvError, match="Private-network"):
        asyncio.run(validate_remote_url("http://127.0.0.1/channels.m3u", False))

    assert asyncio.run(validate_remote_url("http://127.0.0.1/channels.m3u", True)) == "http://127.0.0.1/channels.m3u"


def test_admin_can_configure_iptv_presets_but_regular_users_cannot() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        owner = TestClient(app_module.app)
        assert owner.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"}).status_code == 200

        settings = owner.get("/api/admin/iptv")
        assert settings.status_code == 200
        assert settings.json()["config"]["enabled"] is False
        assert len(settings.json()["presets"]) == len(IPTV_PRESETS)
        assert len(IPTV_PRESETS) >= 100

        updated = owner.patch(
            "/api/admin/iptv",
            json={"enabled": True, "proxy_streams": True, "cache_minutes": 45},
        )
        assert updated.status_code == 200
        assert updated.json()["enabled"] is True
        assert updated.json()["cache_minutes"] == 45

        created = owner.post("/api/admin/iptv/sources", json={"preset_id": "country-ch"})
        assert created.status_code == 200
        assert created.json()["name"] == "Switzerland"
        assert created.json()["url"].endswith("/countries/ch.m3u")
        assert owner.post("/api/admin/iptv/sources", json={"preset_id": "country-ch"}).status_code == 409

        regular = TestClient(app_module.app)
        assert regular.post("/api/auth/register", json={"username": "viewer", "password": "correct horse battery staple", "invitation_token": owner.post("/api/admin/invitations", json={}).json()["token"]}).status_code == 200
        assert regular.get("/api/admin/iptv").status_code == 403
        status = regular.get("/api/status").json()
        assert status["iptv"] == {"enabled": True, "source_count": 1, "channel_count": 0}
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_channel_catalog_is_filterable_and_does_not_expose_proxy_targets(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    async def fake_channels(source, config, force=False):
        assert config["enabled"] is True
        return [
            {
                "id": "channel-news",
                "kind": "iptv",
                "title": "Alpine News",
                "logo": "https://img.example/news.png",
                "tvg_id": "alpine.news",
                "group": "News",
                "categories": ["News", "Public"],
                "countries": ["Switzerland"],
                "languages": ["German"],
                "source_id": int(source["id"]),
                "source_name": source["name"],
                "library": source["name"],
                "format": "hls",
                "url": "https://stream.example/secret/master.m3u8?token=hidden",
            },
            {
                "id": "channel-sport",
                "kind": "iptv",
                "title": "Alpine Sport",
                "logo": "",
                "tvg_id": "alpine.sport",
                "group": "Sports",
                "categories": ["Sports"],
                "countries": ["Switzerland"],
                "languages": ["German"],
                "source_id": int(source["id"]),
                "source_name": source["name"],
                "library": source["name"],
                "format": "hls",
                "url": "https://stream.example/sport/master.m3u8",
            },
        ]

    monkeypatch.setattr(app_module, "refresh_iptv_source_channels", fake_channels)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"}).status_code == 200
        assert client.patch("/api/admin/iptv", json={"enabled": True}).status_code == 200
        assert client.post(
            "/api/admin/iptv/sources",
            json={"name": "Alpine", "url": "https://guide.example/channels.m3u"},
        ).status_code == 200

        response = client.get("/api/iptv/channels", params={"category": "News", "q": "alpine"})
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert body["items"][0]["title"] == "Alpine News"
        assert body["items"][0]["playback_url"] == "/api/iptv/stream/channel-news"
        assert "url" not in body["items"][0]
        assert "token=hidden" not in response.text
        assert body["channel_count"] == 2
        assert body["facets"]["categories"][0] == {"name": "News", "count": 1}
        assert {item["name"] for item in body["facets"]["categories"]} == {"News", "Public", "Sports"}
        assert client.get("/api/sidebar").json()["counts"]["iptv"] == 2
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()
