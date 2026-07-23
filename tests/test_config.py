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


def test_mail_provider_requires_complete_delivery_configuration(tmp_path: Path) -> None:
    base = {
        "data_dir": tmp_path / "data",
        "public_url": "https://hometv.example.test",
        "mail_from": "HomeTV <mail@example.test>",
    }

    assert Settings(**base, mail_provider="disabled").mail_enabled is False
    assert Settings(**base, mail_provider="resend", resend_api_key="re_test").mail_enabled is True
    assert Settings(
        **base,
        mail_provider="smtp",
        smtp_host="smtp.example.test",
        smtp_username="home-tv",
        smtp_password="secret",
    ).mail_enabled is True
    assert Settings(**base, mail_provider="smtp", smtp_password="").mail_enabled is False
