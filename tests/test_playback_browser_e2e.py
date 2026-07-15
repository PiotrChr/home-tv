from __future__ import annotations

import os
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from hometv import app as app_module
from hometv.config import Settings
from hometv.database import SCHEMA
from hometv.media import upsert_media, upsert_subtitle
from hometv.transcode import HlsManager

from playback_harness import DummySettings, make_problem_video, probe_media_summary

pytestmark = pytest.mark.skipif(
    os.getenv("HOME_TV_PLAYBACK_E2E") != "1",
    reason="set HOME_TV_PLAYBACK_E2E=1 to run browser playback regression tests",
)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def stop_hls_processes(manager: HlsManager) -> None:
    for key in list(manager.processes):
        manager._stop_process(key)  # noqa: SLF001 - browser fixture owns these ffmpeg children.


@pytest.fixture()
def playback_app(tmp_path: Path):
    source_env = os.getenv("HOME_TV_PLAYBACK_E2E_SOURCE", "").strip()
    if source_env:
        source = Path(source_env).expanduser().resolve()
        if not source.exists():
            raise AssertionError(f"HOME_TV_PLAYBACK_E2E_SOURCE does not exist: {source}")
        title = source.stem
        show_title = "Playback Fixture"
    else:
        source = make_problem_video(
            tmp_path,
            duration=24,
            audio_languages=("eng", "jpn"),
            embedded_subtitle=True,
        )
        title = "Playback Regression S01E01"
        show_title = "Playback Regression"
    source_summary = probe_media_summary(source)
    duration_seconds = float(source_summary.get("duration_seconds") or 0) or 24.0
    audio_tracks = source_summary.get("audio_tracks") or [
        {"index": 0, "codec": "ac3", "language": "eng", "label": "ENG · AC3"}
    ]
    subtitle_tracks = source_summary.get("subtitle_tracks") or []
    subtitle = tmp_path / "problem.en.vtt"
    subtitle.write_text(
        "WEBVTT\n\n"
        "00:00:00.000 --> 00:00:03.000\nOpening subtitle\n\n"
        "00:00:10.000 --> 00:00:14.000\nSeeked subtitle\n",
        encoding="utf-8",
    )
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": str(source),
            "title": title,
            "sort_title": title.lower(),
            "kind": "tv",
            "library": "Downloads",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": source.stat().st_size,
            "duration_seconds": duration_seconds,
            "show_title": show_title,
            "season_number": 1,
            "episode_number": 1,
            "audio_tracks": audio_tracks,
            "subtitle_tracks": subtitle_tracks,
            "playback_optimization_candidate": 1,
            "playback_optimization_reason": "Browser compatibility requires HLS",
            "source": "scan",
        },
    )
    upsert_subtitle(conn, media_id, subtitle, language="en")
    conn.commit()

    manager = HlsManager(DummySettings(tmp_path / "transcodes"))  # type: ignore[arg-type]
    package = manager.package(
        media_id,
        source,
        subtitle_sources=[{"path": str(subtitle), "language": "en", "label": "English"}],
    )
    conn.execute(
        "UPDATE media SET hls_status = 'ready', hls_version = ?, hls_updated_at = ? WHERE id = ?",
        (package["version"], app_module.utcnow(), media_id),
    )
    conn.commit()
    optimized_before_playback = True

    test_settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
        host="127.0.0.1",
        port=0,
        secret_key="playback-e2e-secret",
    )
    previous_settings = app_module.settings
    previous_hls = app_module.hls
    app_module.settings = test_settings
    app_module.hls = manager

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(app_module.app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, name="home-tv-playback-e2e", daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                break
        except OSError:
            time.sleep(0.1)
    else:
        raise AssertionError("test server did not start")

    try:
        yield {
            "base_url": base_url,
            "media_id": media_id,
            "source": str(source),
            "duration_seconds": duration_seconds,
            "audio_tracks": audio_tracks,
            "subtitle_tracks": subtitle_tracks,
            "optimized_before_playback": optimized_before_playback,
        }
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        app_module.settings = previous_settings
        app_module.hls = previous_hls
        app_module.app.dependency_overrides.clear()
        stop_hls_processes(manager)
        conn.close()


@pytest.fixture()
def browser():
    try:
        import selenium  # noqa: F401
    except ImportError as exc:
        raise AssertionError("Install playback browser dependencies with `pip install -e '.[test,playback-e2e]'`.") from exc
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options as ChromeOptions
    from selenium.webdriver.firefox.options import Options as FirefoxOptions

    choice = os.getenv("HOME_TV_PLAYBACK_E2E_BROWSER", "chrome").strip().lower()
    driver = None
    if choice == "chrome":
        options = ChromeOptions()
        options.add_argument("--headless=new")
        options.add_argument("--autoplay-policy=no-user-gesture-required")
        options.add_argument("--disable-gpu")
        try:
            driver = webdriver.Chrome(options=options)
        except Exception as exc:  # noqa: BLE001 - selected browser driver is an external test dependency.
            pytest.skip(f"Chrome WebDriver is not available: {exc}")
    elif choice == "firefox":
        options = FirefoxOptions()
        options.add_argument("-headless")
        try:
            driver = webdriver.Firefox(options=options)
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"Firefox WebDriver is not available: {exc}")
    elif choice == "safari":
        try:
            driver = webdriver.Safari()
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"Safari WebDriver is not available: {exc}")
    else:
        pytest.skip(f"unsupported HOME_TV_PLAYBACK_E2E_BROWSER={choice!r}")

    driver.set_window_size(1440, 950)
    try:
        yield driver
    finally:
        driver.quit()


def wait_until(driver, condition, timeout: float = 30.0, message: str = "condition was not met") -> Any:
    deadline = time.monotonic() + timeout
    last_value = None
    while time.monotonic() < deadline:
        try:
            last_value = condition()
        except Exception as exc:  # noqa: BLE001 - Selenium polls often race page mutations.
            last_value = f"{type(exc).__name__}: {exc}"
        if last_value:
            return last_value
        time.sleep(0.2)
    raise AssertionError(f"{message}; last value: {last_value!r}")


def playback_status(driver) -> dict[str, Any]:
    return driver.execute_script(
        """
        const v = document.getElementById('video-player');
        const q = v && v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality() : null;
        return {
          readyState: v ? v.readyState : 0,
          paused: v ? v.paused : true,
          currentTime: v ? v.currentTime : 0,
          duration: v ? v.duration : 0,
          videoWidth: v ? v.videoWidth : 0,
          videoHeight: v ? v.videoHeight : 0,
          frames: q ? q.totalVideoFrames : null,
          error: v && v.error ? v.error.message : '',
          barCurrent: document.getElementById('bar-current')?.textContent || '',
          mode: document.getElementById('bar-mode')?.textContent || '',
          hlsEvents: window.__playbackHlsEvents || [],
          subtitleTracks: v ? [...v.querySelectorAll('track')].map((track) => ({
            default: track.default,
            mode: track.track ? track.track.mode : '',
            label: track.label,
          })) : [],
          textTracks: v ? Array.from(v.textTracks).map((track) => ({
            kind: track.kind,
            label: track.label,
            language: track.language,
            mode: track.mode,
          })) : [],
        };
        """
    )


def parse_clock(value: str) -> float:
    parts = [part.strip() for part in value.split(":")]
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return 0.0


def wait_for_playing_frames(driver, previous_frames: int | None = None, timeout: float = 35.0) -> dict[str, Any]:
    started_at = time.monotonic()
    last_status: dict[str, Any] | None = None

    def ready():
        nonlocal last_status
        status = playback_status(driver)
        last_status = status
        frame_count = status["frames"]
        frames_ok = frame_count is None or previous_frames is None or frame_count > previous_frames
        if (
            status["readyState"] >= 2
            and status["videoWidth"] > 0
            and status["videoHeight"] > 0
            and not status["error"]
            and frames_ok
        ):
            return status
        return False

    try:
        status = wait_until(driver, ready, timeout=timeout, message="video did not become playable")
    except AssertionError as exc:
        logs = []
        try:
            logs = driver.get_log("browser")
        except Exception:  # noqa: BLE001 - log retrieval is browser-driver dependent.
            logs = []
        raise AssertionError(f"{exc}; last playback status: {last_status!r}; browser logs: {logs!r}") from exc
    status["waitSeconds"] = time.monotonic() - started_at
    return status


def assert_clock_near_fraction(status: dict[str, Any], fraction: float, duration_seconds: float, tolerance: float = 18.0) -> None:
    expected = max(0.0, fraction * duration_seconds)
    actual = parse_clock(status["barCurrent"])
    assert expected - tolerance <= actual <= expected + tolerance, (
        f"playback clock {actual:.1f}s is not near expected {expected:.1f}s "
        f"for seek fraction {fraction:.2f}; status={status!r}"
    )


def clock_near_fraction(status: dict[str, Any], fraction: float, duration_seconds: float, tolerance: float = 18.0) -> bool:
    expected = max(0.0, fraction * duration_seconds)
    actual = parse_clock(status["barCurrent"])
    return expected - tolerance <= actual <= expected + tolerance


def wait_for_seeked_playback(
    driver,
    fraction: float,
    duration_seconds: float,
    previous_frames: int | None = None,
    timeout: float = 45.0,
) -> dict[str, Any]:
    started_at = time.monotonic()
    last_status: dict[str, Any] | None = None

    def ready():
        nonlocal last_status
        status = playback_status(driver)
        last_status = status
        frame_count = status["frames"]
        frames_ok = frame_count is None or previous_frames is None or frame_count > previous_frames
        if (
            status["readyState"] >= 2
            and status["videoWidth"] > 0
            and status["videoHeight"] > 0
            and not status["error"]
            and frames_ok
            and clock_near_fraction(status, fraction, duration_seconds)
        ):
            return status
        return False

    try:
        status = wait_until(driver, ready, timeout=timeout, message=f"video did not seek to {fraction:.2f}")
    except AssertionError as exc:
        logs = []
        try:
            logs = driver.get_log("browser")
        except Exception:  # noqa: BLE001
            logs = []
        raise AssertionError(f"{exc}; last playback status: {last_status!r}; browser logs: {logs!r}") from exc
    status["waitSeconds"] = time.monotonic() - started_at
    return status


def max_playback_wait_seconds(default: float) -> float:
    raw = os.getenv("HOME_TV_PLAYBACK_E2E_MAX_WAIT", "").strip()
    if not raw:
        return default
    try:
        return max(1.0, float(raw))
    except ValueError:
        return default


def seek_to(driver, fraction: float) -> None:
    driver.execute_script(
        """
        const seek = document.getElementById('bar-seek');
        seek.value = String(Math.round(arguments[0] * 1000));
        seek.dispatchEvent(new Event('input', { bubbles: true }));
        """,
        fraction,
    )


def test_browser_hls_playback_seek_and_subtitle_track(playback_app, browser) -> None:
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import Select

    browser.get(playback_app["base_url"])
    wait_until(browser, lambda: browser.find_element(By.ID, "auth-register-tab"), timeout=20)
    browser.find_element(By.ID, "auth-register-tab").click()
    browser.find_element(By.ID, "username").send_keys("browser-playback")
    browser.find_element(By.ID, "password").send_keys("correct horse battery staple")
    browser.find_element(By.ID, "auth-submit").click()
    wait_until(
        browser,
        lambda: not browser.find_element(By.ID, "app").get_attribute("class").count("hidden"),
        timeout=20,
        message="app shell did not load after registration",
    )
    wait_until(
        browser,
        lambda: browser.execute_async_script(
            """
            const done = arguments[arguments.length - 1];
            api('/api/me').then((user) => done(Boolean(user && user.id))).catch(() => done(false));
            """
        ),
        timeout=20,
        message="browser session was not established after registration",
    )

    open_result = browser.execute_async_script(
        """
        const mediaId = arguments[0];
        const done = arguments[arguments.length - 1];
        openPlayer(mediaId).then(() => done(true)).catch((error) => done(String(error && error.message || error)));
        """,
        playback_app["media_id"],
    )
    assert open_result is True
    browser.execute_script(
        """
        window.__playbackHlsEvents = [];
        window.__playbackAudioEvents = [];
        if (state.hls && window.Hls) {
          state.hls.on(window.Hls.Events.ERROR, (_event, data) => {
            window.__playbackHlsEvents.push({
              type: data?.type || '',
              details: data?.details || '',
              fatal: Boolean(data?.fatal),
              reason: data?.reason || '',
              responseCode: data?.response?.code || null,
              url: data?.context?.url || '',
            });
          });
          for (const name of [window.Hls.Events.AUDIO_TRACK_SWITCHING, window.Hls.Events.AUDIO_TRACK_SWITCHED]) {
            state.hls.on(name, (_event, data) => {
              window.__playbackAudioEvents.push({ name, id: data?.id, url: data?.url || '' });
            });
          }
        }
        """
    )
    wait_until(browser, lambda: browser.find_element(By.ID, "player-dialog").get_attribute("open"), timeout=20)
    if playback_status(browser)["paused"]:
        browser.find_element(By.ID, "bar-play").click()

    duration_seconds = float(playback_app["duration_seconds"])
    source_is_external = bool(os.getenv("HOME_TV_PLAYBACK_E2E_SOURCE", "").strip())
    max_wait = max_playback_wait_seconds(90.0 if source_is_external else 35.0)

    first = wait_for_playing_frames(browser, timeout=max_wait)
    assert first["mode"] in {"HLS", "HLS Audio"}
    assert first["waitSeconds"] <= max_wait
    wait_until(
        browser,
        lambda: any(track["mode"] == "showing" for track in playback_status(browser)["subtitleTracks"]),
        timeout=20,
        message="downloaded subtitle track did not become visible",
    )
    subtitle_toggle = browser.find_element(By.ID, "bar-subtitles")
    subtitle_toggle.click()
    wait_until(
        browser,
        lambda: browser.execute_script("return !state.subtitlesEnabled")
        and subtitle_toggle.get_attribute("aria-pressed") == "false"
        and all(track["mode"] == "disabled" for track in playback_status(browser)["textTracks"]),
        timeout=20,
        message="global subtitle button did not turn the downloaded track off",
    )
    subtitle_toggle.click()
    wait_until(
        browser,
        lambda: browser.execute_script("return state.subtitlesEnabled")
        and subtitle_toggle.get_attribute("aria-pressed") == "true"
        and any(track["mode"] == "showing" for track in playback_status(browser)["subtitleTracks"]),
        timeout=20,
        message="global subtitle button did not restore the downloaded track",
    )

    hls_js_supported = browser.execute_script("return Boolean(window.Hls && window.Hls.isSupported())")
    if hls_js_supported:
        assert browser.execute_script("return Boolean(state.hls)")
    if hls_js_supported and len(playback_app["audio_tracks"]) > 1:
        target_audio_track = int(playback_app["audio_tracks"][1].get("index", 1))
        audio_select = Select(browser.find_element(By.ID, "audio-track-select"))
        audio_select.select_by_value(str(target_audio_track))
        wait_until(
            browser,
            lambda: browser.execute_script("return state.hls && state.hls.audioTrack === arguments[0]", target_audio_track),
            timeout=20,
            message="HLS.js did not select the requested audio track",
        )
        wait_until(
            browser,
            lambda: browser.execute_script(
                "return window.__playbackAudioEvents.some((entry) => entry.name === Hls.Events.AUDIO_TRACK_SWITCHED && entry.id === arguments[0])",
                target_audio_track,
            ),
            timeout=20,
            message="HLS.js did not complete the requested audio-track switch",
        )
        switched = wait_for_playing_frames(browser, previous_frames=first["frames"], timeout=max_wait)
        assert not switched["error"]

    browser.find_element(By.ID, "open-subtitle-dialog").click()
    wait_until(
        browser,
        lambda: "hidden" not in browser.find_element(By.ID, "subtitle-dialog").get_attribute("class").split(),
        timeout=20,
        message="subtitle dialog did not open",
    )
    embedded_button = wait_until(
        browser,
        lambda: next(
            iter(browser.find_elements(By.CSS_SELECTOR, "#embedded-subtitle-list .subtitle-row:not(.unavailable) button")),
            None,
        ),
        timeout=20,
        message="embedded subtitle choice was not rendered",
    )
    embedded_button.click()
    wait_until(
        browser,
        lambda: browser.execute_script(
            "return state.subtitlesEnabled && String(state.selectedSubtitleId).startsWith('embedded:')"
            " && (!state.hls || state.hls.subtitleTrack === 0)"
        ),
        timeout=20,
        message="embedded HLS subtitle track was not selected",
    )
    wait_until(
        browser,
        lambda: any(track["mode"] == "showing" for track in playback_status(browser)["textTracks"]),
        timeout=20,
        message="embedded subtitle TextTrack did not become visible",
    )
    browser.find_element(By.ID, "close-subtitle-dialog").click()
    assert subtitle_toggle.get_attribute("aria-pressed") == "true"

    subtitle_toggle.click()
    wait_until(
        browser,
        lambda: browser.execute_script(
            "return !state.subtitlesEnabled && (!state.hls || state.hls.subtitleTrack === -1)"
        )
        and browser.find_element(By.ID, "bar-subtitles").get_attribute("aria-pressed") == "false"
        and all(track["mode"] == "disabled" for track in playback_status(browser)["textTracks"]),
        timeout=20,
        message="global subtitle button did not turn every track off",
    )

    subtitle_toggle.click()
    wait_until(
        browser,
        lambda: browser.execute_script(
            "return state.subtitlesEnabled && (!state.hls || state.hls.subtitleTrack === 0)"
        )
        and browser.find_element(By.ID, "bar-subtitles").get_attribute("aria-pressed") == "true"
        and any(track["mode"] == "showing" for track in playback_status(browser)["textTracks"]),
        timeout=20,
        message="global subtitle button did not restore the selected embedded track",
    )

    seek_to(browser, 0.55)
    second = wait_for_seeked_playback(browser, 0.55, duration_seconds, previous_frames=first["frames"], timeout=max_wait)
    assert second["waitSeconds"] <= max_wait
    assert_clock_near_fraction(second, 0.55, duration_seconds)
    assert any(track["mode"] == "showing" for track in second["textTracks"])

    seek_to(browser, 0.20)
    third = wait_for_seeked_playback(browser, 0.20, duration_seconds, previous_frames=second["frames"], timeout=max_wait)
    assert third["waitSeconds"] <= max_wait
    assert_clock_near_fraction(third, 0.20, duration_seconds)
    assert any(track["mode"] == "showing" for track in third["textTracks"])
    assert not third["error"]
