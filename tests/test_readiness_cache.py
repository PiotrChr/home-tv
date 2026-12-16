import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from hometv import app as app_module
from hometv.config import Settings
from hometv.transcode import HLS_PACKAGE_FORMAT_VERSION, HlsManager


def package_fixture(manager, media_id=1):
    version = f"v{media_id:016x}"
    root = manager.version_dir(media_id, version)
    video = root / "video"
    video.mkdir(parents=True)
    (root / "package.json").write_text(json.dumps({
        "version": version, "package_format_version": HLS_PACKAGE_FORMAT_VERSION,
    }))
    (root / "master.m3u8").write_text(
        '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nvideo/index.m3u8\n'
    )
    (video / "index.m3u8").write_text(
        '#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-TARGETDURATION:4\n'
        '#EXT-X-MAP:URI="init.mp4"\n#EXTINF:4,\nsegment.m4s\n#EXT-X-ENDLIST\n'
    )
    (video / "init.mp4").write_bytes(b"fixture-init")
    (video / "segment.m4s").write_bytes(b"fixture-segment")
    manager._publish_current(media_id, version)
    return root, version


def test_repeated_and_concurrent_readiness_checks_validate_only_once(tmp_path, monkeypatch):
    manager = HlsManager(Settings(data_dir=tmp_path))
    package_fixture(manager)
    validate = Mock(wraps=manager.validate_package)
    monkeypatch.setattr(manager, "validate_package", validate)
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(lambda _: manager.package_ready(1), range(16)))
    assert validate.call_count == 1


def test_control_file_changes_invalidate_cached_readiness(tmp_path, monkeypatch):
    manager = HlsManager(Settings(data_dir=tmp_path))
    root, _ = package_fixture(manager)
    validate = Mock(wraps=manager.validate_package)
    monkeypatch.setattr(manager, "validate_package", validate)
    assert manager.package_ready(1)
    (root / "video/init.mp4").write_bytes(b"changed-init")
    assert manager.package_ready(1)
    assert validate.call_count == 2
    playlist = root / "video/index.m3u8"
    playlist.write_text(playlist.read_text().replace("TARGETDURATION:4", "TARGETDURATION:0"))
    assert not manager.package_ready(1)
    playlist.write_text(playlist.read_text().replace("TARGETDURATION:0", "TARGETDURATION:4"))
    assert manager.package_ready(1), "A transient failure must not be negatively cached"
    metadata = root / "package.json"
    metadata.write_text(json.dumps({"package_format_version": HLS_PACKAGE_FORMAT_VERSION + 1}))
    assert not manager.package_ready(1)


def test_missing_asset_can_evict_receipt_and_require_full_validation(tmp_path):
    manager = HlsManager(Settings(data_dir=tmp_path))
    root, version = package_fixture(manager)
    assert manager.package_ready(1)
    (root / "video/segment.m4s").unlink()
    manager.invalidate_readiness(1, version)
    assert not manager.package_ready(1)


def test_missing_asset_response_invalidates_readiness(tmp_path, monkeypatch):
    import sqlite3

    manager = HlsManager(Settings(data_dir=tmp_path))
    root, version = package_fixture(manager)
    assert manager.package_ready(1)
    (root / "video/segment.m4s").unlink()
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO media VALUES (1)")
    monkeypatch.setattr(app_module, "hls", manager)
    try:
        with pytest.raises(HTTPException) as error:
            app_module._hls_asset_response(1, version, "video/segment.m4s", conn)
        assert error.value.status_code == 404
        assert not manager.package_ready(1)
    finally:
        conn.close()


def test_missing_control_file_and_replaced_current_version_are_not_cached(tmp_path):
    manager = HlsManager(Settings(data_dir=tmp_path))
    root, _ = package_fixture(manager)
    assert manager.package_ready(1)
    master = root / "master.m3u8"
    saved = master.read_text()
    master.unlink()
    assert not manager.package_ready(1)
    master.write_text(saved)
    assert manager.package_ready(1)
    manager._publish_current(1, "vffffffffffffffff")
    assert not manager.package_ready(1)


def test_retargeted_manifest_symlink_invalidates_readiness(tmp_path):
    manager = HlsManager(Settings(data_dir=tmp_path))
    root, _ = package_fixture(manager)
    playlist = root / "video/index.m3u8"
    original = playlist.with_name("good.m3u8")
    playlist.rename(original)
    playlist.symlink_to(original)
    assert manager.package_ready(1)
    broken = playlist.with_name("bad.m3u8")
    broken.write_text(original.read_text().replace("TARGETDURATION:4", "TARGETDURATION:0"))
    playlist.unlink()
    playlist.symlink_to(broken)
    assert not manager.package_ready(1)


def test_published_packages_seed_the_readiness_cache(tmp_path, monkeypatch):
    manager = HlsManager(Settings(data_dir=tmp_path))
    root, version = package_fixture(manager)
    staged = tmp_path / "staged"
    root.rename(staged)
    validate = Mock(wraps=manager.validate_package)
    monkeypatch.setattr(manager, "validate_package", validate)
    manager.publish_staged_package(1, version, staged)
    assert validate.call_count == 1
    assert manager.package_ready(1)
    assert validate.call_count == 1, "Publication already validated this immutable version"


def test_readiness_cache_is_bounded_and_uses_recent_entries(tmp_path, monkeypatch):
    monkeypatch.setattr("hometv.transcode.HLS_READINESS_CACHE_MAX_ENTRIES", 2)
    manager = HlsManager(Settings(data_dir=tmp_path))
    for media_id in (1, 2, 3):
        package_fixture(manager, media_id)
    validate = Mock(wraps=manager.validate_package)
    monkeypatch.setattr(manager, "validate_package", validate)
    for media_id in (1, 2, 1, 3, 1):
        assert manager.package_ready(media_id)
    assert validate.call_count == 3
    assert manager.package_ready(2)
    assert validate.call_count == 4
