from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from hometv.transcode import HlsManager


def manager_for(downloads: Path, *, enabled: bool = True) -> HlsManager:
    return HlsManager(SimpleNamespace(
        transcode_dir=downloads.parent / 'hls', downloads_dir=downloads,
        repair_download_permissions=enabled,
    ))


def zero_mode_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'media')
    path.chmod(0)
    return path


def test_repairs_only_owner_read_and_logs_the_repair(tmp_path, caplog):
    source = zero_mode_file(tmp_path / 'downloads' / 'movie.mkv')
    before = source.stat()
    manager = manager_for(source.parent)
    manager._prepare_download_input(source)
    after = source.stat()
    assert stat.S_IMODE(after.st_mode) == 0o400
    assert (after.st_uid, after.st_gid, after.st_mtime_ns) == (before.st_uid, before.st_gid, before.st_mtime_ns)
    assert source.read_bytes() == b'media'
    assert 'Restored owner-read permission' in caplog.text
    manager._prepare_download_input(source)
    assert caplog.text.count('Restored owner-read permission') == 1


@pytest.mark.parametrize('mode', [0o200, 0o400, 0o600, 0o640, 0o644, 0o777, 0o4000])
def test_preserves_existing_permissions(tmp_path, mode):
    source = zero_mode_file(tmp_path / 'movie.mkv')
    source.chmod(mode)
    manager_for(tmp_path)._prepare_download_input(source)
    assert stat.S_IMODE(source.stat().st_mode) == mode


def test_recovery_is_opt_in(tmp_path):
    source = zero_mode_file(tmp_path / 'movie.mkv')
    manager_for(tmp_path, enabled=False)._prepare_download_input(source)
    assert stat.S_IMODE(source.stat().st_mode) == 0


def test_does_not_change_another_users_file(tmp_path, monkeypatch):
    source = zero_mode_file(tmp_path / 'movie.mkv')
    monkeypatch.setattr('hometv.transcode.os.geteuid', lambda: source.stat().st_uid + 1)
    manager_for(tmp_path)._prepare_download_input(source)
    assert stat.S_IMODE(source.stat().st_mode) == 0


def test_rejects_files_outside_downloads_and_symlink_escapes(tmp_path):
    downloads = tmp_path / 'downloads'
    downloads.mkdir()
    outside = zero_mode_file(tmp_path / 'downloads-other' / 'movie.mkv')
    inside = zero_mode_file(downloads / 'movie.mkv')
    (downloads / 'external.mkv').symlink_to(outside)
    (downloads / 'internal.mkv').symlink_to(inside)
    (downloads / 'external-dir').symlink_to(outside.parent, target_is_directory=True)
    manager = manager_for(downloads)
    for path in (outside, downloads / 'external.mkv', downloads / 'internal.mkv', downloads / 'external-dir' / 'movie.mkv'):
        manager._prepare_download_input(path)
    assert stat.S_IMODE(outside.stat().st_mode) == 0
    assert stat.S_IMODE(inside.stat().st_mode) == 0


def test_does_not_change_directories(tmp_path):
    source = tmp_path / 'directory'
    source.mkdir()
    source.chmod(0)
    try:
        manager_for(tmp_path)._prepare_download_input(source)
        assert stat.S_IMODE(source.stat().st_mode) == 0
    finally:
        source.chmod(0o700)


def test_failed_repair_reports_storage_problem(tmp_path, monkeypatch):
    source = zero_mode_file(tmp_path / 'movie.mkv')
    def fail(*args, **kwargs):
        raise PermissionError('read-only share')
    monkeypatch.setattr('hometv.transcode.os.chmod', fail)
    with pytest.raises(RuntimeError, match='Cannot restore owner-read.*storage share'):
        manager_for(tmp_path)._prepare_download_input(source)
    assert stat.S_IMODE(source.stat().st_mode) == 0
