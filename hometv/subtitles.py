from __future__ import annotations

import asyncio
import io
import math
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from .config import Settings

try:
    from charset_normalizer import from_bytes
except ImportError:  # pragma: no cover - optional quality improvement.
    from_bytes = None


VTT_TIMESTAMP_PATTERN = r"(?:\d{2,}:)?\d{2}:\d{2}\.\d{3}"
VTT_TIMING_LINE_RE = re.compile(
    rf"^(?P<prefix>\s*)(?P<start>{VTT_TIMESTAMP_PATTERN})\s+-->\s+"
    rf"(?P<end>{VTT_TIMESTAMP_PATTERN})(?P<suffix>.*)$"
)


def srt_to_vtt(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    output = ["WEBVTT", ""]
    for line in lines:
        if "-->" in line:
            line = line.replace(",", ".")
        output.append(line)
    return "\n".join(output)


def _ass_time_to_vtt(value: str) -> str | None:
    match = re.fullmatch(r"\s*(\d+):(\d{1,2}):(\d{1,2})[.,](\d{1,3})\s*", value or "")
    if not match:
        return None
    hours, minutes, seconds, frac = match.groups()
    millis = int(frac.ljust(3, "0")[:3])
    return f"{int(hours):02d}:{int(minutes):02d}:{int(seconds):02d}.{millis:03d}"


def ass_to_vtt(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    output = ["WEBVTT", ""]
    start_idx, end_idx, text_idx = 1, 2, 9
    for raw_line in normalized.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if line.lower().startswith("format:"):
            fields = [part.strip().lower() for part in line.split(":", 1)[1].split(",")]
            if "start" in fields and "end" in fields and "text" in fields:
                start_idx = fields.index("start")
                end_idx = fields.index("end")
                text_idx = fields.index("text")
            continue
        if not line.lower().startswith("dialogue:"):
            continue
        payload = line.split(":", 1)[1].lstrip()
        parts = payload.split(",", text_idx)
        if len(parts) <= text_idx:
            continue
        start = _ass_time_to_vtt(parts[start_idx])
        end = _ass_time_to_vtt(parts[end_idx])
        if not start or not end:
            continue
        body = re.sub(r"\{[^}]*\}", "", parts[text_idx])
        body = body.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ").strip()
        if not body:
            continue
        output.append(f"{start} --> {end}")
        output.append(body)
        output.append("")
    return "\n".join(output)


def parse_vtt_timestamp(value: str) -> float | None:
    parts = value.split(":")
    if len(parts) not in {2, 3}:
        return None
    try:
        seconds, millis = parts[-1].split(".", 1)
        if len(parts) == 3:
            hours = int(parts[0])
            minutes = int(parts[1])
        else:
            hours = 0
            minutes = int(parts[0])
        return (hours * 3600) + (minutes * 60) + int(seconds) + (int(millis) / 1000)
    except (TypeError, ValueError):
        return None


def format_vtt_timestamp(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{whole_seconds:02}.{millis:03}"


def shifted_vtt_body(text: str, offset_seconds: float = 0.0) -> str:
    try:
        offset = max(0.0, float(offset_seconds or 0.0))
    except (TypeError, ValueError):
        offset = 0.0
    if offset <= 0:
        return text

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    shifted_blocks: list[str] = []
    for block in re.split(r"\n{2,}", normalized):
        if not block.strip():
            continue
        lines = block.split("\n")
        timing_index = next((index for index, line in enumerate(lines) if "-->" in line), None)
        if timing_index is None:
            shifted_blocks.append(block)
            continue

        timing = VTT_TIMING_LINE_RE.match(lines[timing_index])
        if not timing:
            shifted_blocks.append(block)
            continue
        start = parse_vtt_timestamp(timing.group("start"))
        end = parse_vtt_timestamp(timing.group("end"))
        if start is None or end is None:
            shifted_blocks.append(block)
            continue
        if end <= offset:
            continue

        lines[timing_index] = (
            f"{timing.group('prefix')}{format_vtt_timestamp(max(0.0, start - offset))} --> "
            f"{format_vtt_timestamp(max(0.0, end - offset))}{timing.group('suffix')}"
        )
        shifted_blocks.append("\n".join(lines))
    return "\n\n".join(shifted_blocks)


def decode_subtitle_bytes(body: bytes) -> str:
    for encoding in ["utf-8-sig", "utf-8", "cp1250", "iso-8859-2", "cp1252", "latin-1"]:
        try:
            text = body.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\ufffd" not in text:
            return text
    detected = from_bytes(body).best() if from_bytes else None
    if detected:
        return str(detected)
    return body.decode("utf-8", errors="replace")


def subtitle_match_tokens(value: Any) -> set[str]:
    text = str(value or "").lower()
    replacements = {
        r"web[\s._-]?dl": " webdl ",
        r"web[\s._-]?rip": " webrip ",
        r"blu[\s._-]?ray": " bluray ",
        r"b[\s._-]?d[\s._-]?rip": " bdrip ",
        r"h[\s._-]?264": " h264 ",
        r"h[\s._-]?265": " h265 ",
        r"x[\s._-]?264": " x264 ",
        r"x[\s._-]?265": " x265 ",
        r"ddp[\s._-]?5[\s._-]?1": " ddp51 ",
        r"dd[\s._-]?5[\s._-]?1": " dd51 ",
    }
    for pattern, replacement in replacements.items():
        text = re.sub(pattern, replacement, text)
    tokens = {
        token
        for token in re.split(r"[^a-z0-9]+", text)
        if len(token) > 1 and token not in {"the", "and", "with", "from", "proper", "repack", "extended"}
    }
    episode = re.search(r"s(\d{1,2})\s*e(\d{1,2})", text, flags=re.I)
    if episode:
        tokens.add(f"s{int(episode.group(1)):02d}e{int(episode.group(2)):02d}")
    return tokens


def subtitle_context_tokens(context: dict[str, Any]) -> set[str]:
    values: list[Any] = [
        context.get("path"),
        Path(context.get("path") or "").stem,
        context.get("title"),
        context.get("show_title"),
        context.get("episode_title"),
        context.get("container"),
        context.get("library"),
        context.get("year"),
    ]
    try:
        width = int(context.get("width") or 0)
    except (TypeError, ValueError):
        width = 0
    if width >= 3800:
        values.append("2160p")
    elif width >= 1800:
        values.append("1080p")
    elif width >= 1200:
        values.append("720p")
    season = context.get("season_number")
    episode = context.get("episode_number")
    if season is not None and episode is not None:
        try:
            values.append(f"s{int(season):02d}e{int(episode):02d}")
        except (TypeError, ValueError):
            pass
    tokens: set[str] = set()
    for value in values:
        tokens.update(subtitle_match_tokens(value))
    return tokens


def subtitle_download_count(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def rank_subtitle_items(
    context: dict[str, Any],
    items: list[dict[str, Any]],
    languages: list[str] | None = None,
) -> list[dict[str, Any]]:
    context_tokens = subtitle_context_tokens(context)
    lang_priority = {
        str(lang).strip().lower(): index
        for index, lang in enumerate(languages or [])
        if str(lang).strip()
    }
    ranked: list[dict[str, Any]] = []
    for item in items:
        release_tokens = subtitle_match_tokens(item.get("release"))
        overlap = sorted(context_tokens & release_tokens)
        score = len(overlap) * 12
        reasons: list[str] = []
        episode_tokens = [token for token in overlap if re.fullmatch(r"s\d{2}e\d{2}", token)]
        if episode_tokens:
            score += 40
            reasons.append(f"episode {episode_tokens[0].upper()}")
        quality_tokens = [token for token in overlap if token in {"2160p", "1080p", "720p", "webdl", "webrip", "bluray", "bdrip", "h264", "h265", "x264", "x265", "ddp51", "dd51", "amzn", "nf"}]
        if quality_tokens:
            score += min(30, len(quality_tokens) * 6)
            reasons.append("matches " + ", ".join(token.upper() for token in quality_tokens[:4]))
        year = str(context.get("year") or "")
        if year and year in release_tokens:
            score += 10
            reasons.append(f"year {year}")
        if item.get("from_trusted"):
            score += 8
            reasons.append("trusted")
        downloads = subtitle_download_count(item.get("downloads"))
        if downloads > 0:
            score += min(18, int(math.log10(downloads + 1) * 5))
        item_lang = str(item.get("language") or "").strip().lower().split("-", 1)[0]
        if lang_priority and item_lang in lang_priority:
            score += max(0, 6 - lang_priority[item_lang] * 2)
        if overlap and not reasons:
            reasons.append("title overlap")
        next_item = dict(item)
        next_item["match_score"] = score
        next_item["match_reasons"] = reasons
        next_item["best_match"] = False
        ranked.append(next_item)
    ranked.sort(
        key=lambda item: (
            -int(item.get("match_score") or 0),
            lang_priority.get(str(item.get("language") or "").strip().lower().split("-", 1)[0], 99),
            not bool(item.get("from_trusted")),
            -subtitle_download_count(item.get("downloads")),
            str(item.get("provider_label") or item.get("provider") or ""),
            str(item.get("release") or ""),
        )
    )
    if ranked and (int(ranked[0].get("match_score") or 0) > 0 or subtitle_download_count(ranked[0].get("downloads")) > 0):
        ranked[0]["best_match"] = True
    return ranked


def subtitle_body(path: Path, offset_seconds: float = 0.0) -> tuple[str, str]:
    text = decode_subtitle_bytes(path.read_bytes())
    suffix = path.suffix.lower()
    if suffix == ".vtt":
        return shifted_vtt_body(text, offset_seconds), "text/vtt; charset=utf-8"
    if suffix == ".srt":
        return shifted_vtt_body(srt_to_vtt(text), offset_seconds), "text/vtt; charset=utf-8"
    if suffix in {".ass", ".ssa"}:
        return shifted_vtt_body(ass_to_vtt(text), offset_seconds), "text/vtt; charset=utf-8"
    return text, "text/plain; charset=utf-8"


@dataclass(frozen=True)
class SubtitleDownload:
    body: bytes
    extension: str


class OpenSubtitlesClient:
    name = "opensubtitles"
    label = "OpenSubtitles"

    def __init__(self, settings: Settings):
        self.settings = settings
        self._token: str | None = None
        self._base_url = settings.opensubtitles_base_url.rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.settings.opensubtitles_api_key)

    def _headers(self, bearer: bool = True) -> dict[str, str]:
        headers = {
            "User-Agent": "HomeTV v0.1",
            "Api-Key": self.settings.opensubtitles_api_key,
        }
        if bearer and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _ensure_login(self) -> None:
        if self._token or not (self.settings.opensubtitles_username and self.settings.opensubtitles_password):
            return
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            response = await client.post(
                f"{self._base_url}/login",
                headers=self._headers(bearer=False),
                json={
                    "username": self.settings.opensubtitles_username,
                    "password": self.settings.opensubtitles_password,
                },
            )
            response.raise_for_status()
            data = response.json()
            if data.get("token"):
                self._token = data["token"]
            if data.get("base_url"):
                self._base_url = normalize_opensubtitles_base_url(str(data["base_url"]))

    async def search(self, context: dict[str, Any], languages: list[str]) -> list[dict[str, Any]]:
        if not self.configured:
            return []
        await self._ensure_login()
        query = context.get("show_title") if context.get("kind") == "tv" else context.get("title")
        params: dict[str, Any] = {
            "query": query or context.get("title") or "",
            "languages": ",".join(languages) if languages else "en",
            "order_by": "download_count",
            "order_direction": "desc",
        }
        if context.get("year") and context.get("kind") != "tv":
            params["year"] = context["year"]
        if context.get("season_number"):
            params["season_number"] = context["season_number"]
        if context.get("episode_number"):
            params["episode_number"] = context["episode_number"]
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.get(
                f"{self._base_url}/subtitles",
                headers=self._headers(),
                params=params,
            )
            if response.status_code == 401 and self._token:
                self._token = None
                await self._ensure_login()
                response = await client.get(
                    f"{self._base_url}/subtitles",
                    headers=self._headers(),
                    params=params,
                )
            response.raise_for_status()
            data = response.json()
        results: list[dict[str, Any]] = []
        for item in data.get("data", [])[:20]:
            attrs = item.get("attributes") or {}
            files = attrs.get("files") or []
            if not files:
                continue
            file_id = files[0].get("file_id")
            if not file_id:
                continue
            results.append(
                {
                    "provider": self.name,
                    "provider_label": self.label,
                    "id": item.get("id"),
                    "file_id": str(file_id),
                    "language": attrs.get("language") or attrs.get("language_code") or "und",
                    "release": attrs.get("release") or attrs.get("feature_details", {}).get("title"),
                    "downloads": attrs.get("download_count"),
                    "ratings": attrs.get("ratings"),
                    "from_trusted": attrs.get("from_trusted"),
                }
            )
        return results

    async def download(self, file_id: str) -> SubtitleDownload:
        if not self.configured:
            raise RuntimeError("OpenSubtitles is not configured")
        await self._ensure_login()
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.post(
                f"{self._base_url}/download",
                headers=self._headers(),
                json={"file_id": int(file_id)},
            )
            if response.status_code == 401 and self._token:
                self._token = None
                await self._ensure_login()
                response = await client.post(
                    f"{self._base_url}/download",
                    headers=self._headers(),
                    json={"file_id": int(file_id)},
                )
            response.raise_for_status()
            data = response.json()
            link = data.get("link")
            if not link:
                raise RuntimeError("OpenSubtitles did not return a download link")
            file_response = await client.get(link)
            file_response.raise_for_status()
            return SubtitleDownload(body=file_response.content, extension="srt")


class SubdlClient:
    name = "subdl"
    label = "SubDL"

    def __init__(self, settings: Settings):
        self.settings = settings
        self._base_url = settings.subdl_base_url.rstrip("/")
        self._download_base_url = settings.subdl_download_base_url.rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.settings.subdl_api_key)

    async def search(self, context: dict[str, Any], languages: list[str]) -> list[dict[str, Any]]:
        if not self.configured:
            return []
        kind = "tv" if context.get("kind") == "tv" else "movie"
        title = context.get("show_title") if kind == "tv" else context.get("title")
        params: dict[str, Any] = {
            "api_key": self.settings.subdl_api_key,
            "film_name": title or context.get("title") or "",
            "file_name": Path(context.get("path") or "").name,
            "type": kind,
            "languages": ",".join(language.upper() for language in languages) if languages else "EN",
            "subs_per_page": 30,
            "unpack": 1,
        }
        if context.get("year") and kind == "movie":
            params["year"] = context["year"]
        if context.get("season_number"):
            params["season_number"] = context["season_number"]
        if context.get("episode_number"):
            params["episode_number"] = context["episode_number"]
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.get(f"{self._base_url}/subtitles", params=params)
            response.raise_for_status()
            data = response.json()
        if not data.get("status"):
            return []
        results: list[dict[str, Any]] = []
        for item in data.get("subtitles", [])[:30]:
            unpacked = item.get("unpack_files") or []
            entries = unpacked or [item]
            for entry in entries:
                url = entry.get("url") or item.get("url")
                if not url:
                    continue
                results.append(
                    {
                        "provider": self.name,
                        "provider_label": self.label,
                        "id": entry.get("file_n_id") or item.get("n_id") or url,
                        "file_id": url,
                        "language": str(entry.get("language") or item.get("language") or "und").lower(),
                        "release": entry.get("release_name") or item.get("release_name") or entry.get("name") or item.get("name"),
                        "downloads": item.get("downloads"),
                        "ratings": item.get("rating"),
                        "from_trusted": None,
                    }
                )
        return results[:30]

    async def download(self, file_id: str) -> SubtitleDownload:
        if not self.configured:
            raise RuntimeError("SubDL is not configured")
        url = file_id if file_id.startswith("http") else f"{self._download_base_url}/{file_id.lstrip('/')}"
        separator = "&" if "?" in url else "?"
        url_with_key = f"{url}{separator}{urlencode({'api_key': self.settings.subdl_api_key})}"
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.get(url_with_key, headers={"x-api-key": self.settings.subdl_api_key})
            response.raise_for_status()
            body = response.content
            content_type = response.headers.get("content-type", "")
        if body.startswith(b"PK") or "zip" in content_type:
            return unpack_subtitle_zip(body)
        suffix = Path(file_id.split("?", 1)[0]).suffix.lower().lstrip(".")
        return SubtitleDownload(body=body, extension=suffix if suffix in {"srt", "vtt", "ass", "ssa"} else "srt")


def unpack_subtitle_zip(body: bytes) -> SubtitleDownload:
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = [
            name
            for name in archive.namelist()
            if Path(name).suffix.lower() in {".srt", ".vtt", ".ass", ".ssa"} and not name.endswith("/")
        ]
        if not names:
            raise RuntimeError("Subtitle archive did not contain a supported subtitle file")
        preferred = sorted(names, key=lambda name: (Path(name).suffix.lower() != ".srt", name.lower()))[0]
        extension = Path(preferred).suffix.lower().lstrip(".")
        return SubtitleDownload(body=archive.read(preferred), extension=extension)


class SubtitleProviderManager:
    def __init__(self, settings: Settings):
        self.providers = [OpenSubtitlesClient(settings), SubdlClient(settings)]

    @property
    def configured(self) -> bool:
        return any(provider.configured for provider in self.providers)

    def status(self) -> list[dict[str, Any]]:
        return [
            {"name": provider.name, "label": provider.label, "configured": provider.configured}
            for provider in self.providers
        ]

    async def search(self, context: dict[str, Any], languages: list[str]) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        configured_providers = [provider for provider in self.providers if provider.configured]
        if configured_providers:
            outcomes = await asyncio.gather(
                *(provider.search(context, languages) for provider in configured_providers),
                return_exceptions=True,
            )
            for provider, outcome in zip(configured_providers, outcomes):
                if isinstance(outcome, Exception):
                    errors.append({"provider": provider.name, "detail": str(outcome)})
                else:
                    items.extend(outcome)
        items = rank_subtitle_items(context, items, languages=languages)
        return {"items": items[:50], "providers": self.status(), "errors": errors}

    async def download(self, provider_name: str, file_id: str) -> SubtitleDownload:
        for provider in self.providers:
            if provider.name == provider_name:
                return await provider.download(file_id)
        raise RuntimeError(f"Unsupported subtitle provider: {provider_name}")


def normalize_opensubtitles_base_url(value: str) -> str:
    base = value.strip().rstrip("/")
    if not base:
        return "https://api.opensubtitles.com/api/v1"
    if not base.startswith("http"):
        base = f"https://{base}"
    if not base.endswith("/api/v1"):
        base = f"{base}/api/v1"
    return base
