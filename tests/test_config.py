from pathlib import Path

from hometv.config import Settings


def test_transcode_dir_defaults_to_data_directory(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", transcode_root=None)

    assert settings.transcode_dir == tmp_path / "data" / "transcodes"


def test_transcode_dir_can_be_configured_independently(
    tmp_path: Path, monkeypatch
) -> None:
    transcodes = tmp_path / "bulk" / "home-tv" / "transcodes"
    monkeypatch.setenv("HOME_TV_TRANSCODE_DIR", str(transcodes))

    settings = Settings(data_dir=tmp_path / "fast")

    assert settings.transcode_dir == transcodes
    assert settings.db_path == tmp_path / "fast" / "home-tv.sqlite"
