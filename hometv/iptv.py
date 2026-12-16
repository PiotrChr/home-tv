from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx


IPTV_USER_AGENT = "HomeTV/0.1 (+https://github.com/iptv-org/iptv)"
MAX_PLAYLIST_BYTES = 12 * 1024 * 1024
MAX_CHANNELS_PER_SOURCE = 25_000
MAX_PROXY_TARGETS = 80_000
PROXY_TARGET_TTL_SECONDS = 6 * 60 * 60
M3U_ATTRIBUTE_RE = re.compile(r'([\w-]+)="([^"]*)"')
M3U_URI_ATTRIBUTE_RE = re.compile(r'URI="([^"]+)"', re.I)
HLS_CONTENT_TYPES = {
    "application/mpegurl",
    "application/vnd.apple.mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
}


def _preset(
    preset_id: str,
    name: str,
    url: str,
    group: str,
    *,
    country: str = "",
    language: str = "",
    category: str = "",
) -> dict[str, str]:
    return {
        "id": preset_id,
        "name": name,
        "url": url,
        "group": group,
        "country": country,
        "language": language,
        "category": category,
    }


_CATEGORY_PRESETS = (
    ("animation", "Animation"),
    ("auto", "Auto"),
    ("business", "Business"),
    ("classic", "Classic TV"),
    ("comedy", "Comedy"),
    ("cooking", "Cooking"),
    ("culture", "Culture"),
    ("documentary", "Documentary"),
    ("education", "Education"),
    ("entertainment", "Entertainment"),
    ("family", "Family"),
    ("general", "General"),
    ("kids", "Kids"),
    ("legislative", "Legislative"),
    ("lifestyle", "Lifestyle"),
    ("movies", "Movies"),
    ("music", "Music"),
    ("news", "News"),
    ("outdoor", "Outdoor"),
    ("public", "Public TV"),
    ("relax", "Relaxation"),
    ("religious", "Religious"),
    ("science", "Science"),
    ("series", "Series"),
    ("shop", "Shopping"),
    ("sports", "Sports"),
    ("travel", "Travel"),
    ("weather", "Weather"),
)

_LANGUAGE_PRESETS = (
    ("ara", "Arabic"),
    ("zho", "Chinese"),
    ("nld", "Dutch"),
    ("eng", "English"),
    ("fin", "Finnish"),
    ("fra", "French"),
    ("deu", "German"),
    ("ell", "Greek"),
    ("hin", "Hindi"),
    ("hun", "Hungarian"),
    ("ita", "Italian"),
    ("jpn", "Japanese"),
    ("kor", "Korean"),
    ("nor", "Norwegian"),
    ("fas", "Persian"),
    ("pol", "Polish"),
    ("por", "Portuguese"),
    ("ron", "Romanian"),
    ("rus", "Russian"),
    ("spa", "Spanish"),
    ("swe", "Swedish"),
    ("tur", "Turkish"),
    ("ukr", "Ukrainian"),
)

_COUNTRY_PRESETS = (
    ("ar", "Argentina"),
    ("au", "Australia"),
    ("at", "Austria"),
    ("be", "Belgium"),
    ("br", "Brazil"),
    ("bg", "Bulgaria"),
    ("ca", "Canada"),
    ("cl", "Chile"),
    ("cn", "China"),
    ("co", "Colombia"),
    ("hr", "Croatia"),
    ("cz", "Czechia"),
    ("dk", "Denmark"),
    ("eg", "Egypt"),
    ("ee", "Estonia"),
    ("fi", "Finland"),
    ("fr", "France"),
    ("de", "Germany"),
    ("gr", "Greece"),
    ("hk", "Hong Kong"),
    ("hu", "Hungary"),
    ("in", "India"),
    ("id", "Indonesia"),
    ("ie", "Ireland"),
    ("il", "Israel"),
    ("it", "Italy"),
    ("jp", "Japan"),
    ("kr", "South Korea"),
    ("lv", "Latvia"),
    ("lt", "Lithuania"),
    ("mx", "Mexico"),
    ("nl", "Netherlands"),
    ("nz", "New Zealand"),
    ("no", "Norway"),
    ("pk", "Pakistan"),
    ("pe", "Peru"),
    ("ph", "Philippines"),
    ("pl", "Poland"),
    ("pt", "Portugal"),
    ("ro", "Romania"),
    ("rs", "Serbia"),
    ("sg", "Singapore"),
    ("sk", "Slovakia"),
    ("si", "Slovenia"),
    ("za", "South Africa"),
    ("es", "Spain"),
    ("se", "Sweden"),
    ("ch", "Switzerland"),
    ("tw", "Taiwan"),
    ("th", "Thailand"),
    ("tr", "Türkiye"),
    ("ua", "Ukraine"),
    ("ae", "United Arab Emirates"),
    ("uk", "United Kingdom"),
    ("us", "United States"),
    ("uy", "Uruguay"),
    ("ve", "Venezuela"),
)

IPTV_PRESETS: tuple[dict[str, str], ...] = (
    _preset("world", "Worldwide · all public channels", "https://iptv-org.github.io/iptv/index.m3u", "Collections"),
    _preset("world-country", "Worldwide · grouped by country", "https://iptv-org.github.io/iptv/index.country.m3u", "Collections"),
    _preset("world-language", "Worldwide · grouped by language", "https://iptv-org.github.io/iptv/index.language.m3u", "Collections"),
    _preset("world-category", "Worldwide · grouped by category", "https://iptv-org.github.io/iptv/index.category.m3u", "Collections"),
    *(
        _preset(
            f"category-{slug}",
            label,
            f"https://iptv-org.github.io/iptv/categories/{slug}.m3u",
            "Categories",
            category=label,
        )
        for slug, label in _CATEGORY_PRESETS
    ),
    *(
        _preset(
            f"language-{code}",
            label,
            f"https://iptv-org.github.io/iptv/languages/{code}.m3u",
            "Languages",
            language=label,
        )
        for code, label in _LANGUAGE_PRESETS
    ),
    *(
        _preset(
            f"country-{code}",
            label,
            f"https://iptv-org.github.io/iptv/countries/{code}.m3u",
            "Countries",
            country=label,
        )
        for code, label in _COUNTRY_PRESETS
    ),
)
IPTV_PRESET_BY_ID = {preset["id"]: preset for preset in IPTV_PRESETS}
IPTV_PRESET_GROUP_FIELDS = {
    "world-country": "countries",
    "world-language": "languages",
}
IPTV_WORLD_FACET_PLAYLISTS = {
    "countries": "https://iptv-org.github.io/iptv/index.country.m3u",
    "languages": "https://iptv-org.github.io/iptv/index.language.m3u",
}


class IptvError(RuntimeError):
    pass


@dataclass
class PlaylistCacheEntry:
    fetched_at: float
    channels: list[dict[str, Any]]


@dataclass
class ProxyTarget:
    url: str
    allow_private_hosts: bool
    expires_at: float


_CACHE_LOCK = threading.RLock()
_PLAYLIST_CACHE: dict[int, PlaylistCacheEntry] = {}
_CHANNEL_INDEX: dict[str, dict[str, Any]] = {}
_PROXY_TARGETS: dict[str, ProxyTarget] = {}
_HOST_VALIDATION_CACHE: dict[str, tuple[float, bool]] = {}


def preset_for_source(source: dict[str, Any]) -> dict[str, str]:
    return IPTV_PRESET_BY_ID.get(str(source.get("preset_id") or ""), {})


def source_public_dict(source: dict[str, Any], *, include_url: bool = False) -> dict[str, Any]:
    item = {
        "id": int(source["id"]),
        "name": str(source.get("name") or "IPTV"),
        "preset_id": source.get("preset_id"),
        "enabled": bool(source.get("enabled")),
    }
    if include_url:
        item["url"] = str(source.get("url") or "")
    return item


def invalidate_source(source_id: int | None = None) -> None:
    with _CACHE_LOCK:
        if source_id is None:
            _PLAYLIST_CACHE.clear()
            _CHANNEL_INDEX.clear()
            _PROXY_TARGETS.clear()
            return
        _PLAYLIST_CACHE.pop(int(source_id), None)
        stale_ids = [channel_id for channel_id, channel in _CHANNEL_INDEX.items() if channel.get("source_id") == int(source_id)]
        for channel_id in stale_ids:
            _CHANNEL_INDEX.pop(channel_id, None)


def clean_http_url(value: str) -> str:
    url = str(value or "").strip()
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise IptvError("IPTV URLs must use http or https")
    if parsed.username or parsed.password:
        # Credentials in playlist URLs are supported but are only returned to admins.
        return url
    return url


async def validate_remote_url(url: str, allow_private_hosts: bool) -> str:
    url = clean_http_url(url)
    if allow_private_hosts:
        return url
    host = (urlparse(url).hostname or "").strip().lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise IptvError("Private-network IPTV URLs are disabled")
    now = time.time()
    with _CACHE_LOCK:
        cached = _HOST_VALIDATION_CACHE.get(host)
        if cached and cached[0] > now:
            if not cached[1]:
                raise IptvError("Private-network IPTV URLs are disabled")
            return url
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            records = await asyncio.to_thread(socket.getaddrinfo, host, None, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise IptvError(f"Could not resolve IPTV host {host}") from exc
        addresses = {ipaddress.ip_address(record[4][0].split("%", 1)[0]) for record in records}
    safe = bool(addresses) and all(address.is_global for address in addresses)
    with _CACHE_LOCK:
        _HOST_VALIDATION_CACHE[host] = (now + 5 * 60, safe)
    if not safe:
        raise IptvError("Private-network IPTV URLs are disabled")
    return url


async def open_remote(
    client: httpx.AsyncClient,
    url: str,
    *,
    allow_private_hosts: bool,
    headers: dict[str, str] | None = None,
    max_redirects: int = 5,
) -> httpx.Response:
    current = url
    for _attempt in range(max_redirects + 1):
        await validate_remote_url(current, allow_private_hosts)
        request = client.build_request("GET", current, headers=headers or {})
        response = await client.send(request, stream=True, follow_redirects=False)
        if response.status_code not in {301, 302, 303, 307, 308}:
            return response
        location = response.headers.get("location")
        await response.aclose()
        if not location:
            raise IptvError("IPTV server returned an empty redirect")
        current = urljoin(current, location)
    raise IptvError("IPTV server redirected too many times")


async def read_limited(response: httpx.Response, limit: int = MAX_PLAYLIST_BYTES) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > limit:
        raise IptvError("IPTV playlist is too large")
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body.extend(chunk)
        if len(body) > limit:
            raise IptvError("IPTV playlist is too large")
    return bytes(body)


async def fetch_playlist_text(
    client: httpx.AsyncClient,
    url: str,
    allow_private_hosts: bool,
) -> tuple[str, str]:
    response = await open_remote(
        client,
        url,
        allow_private_hosts=allow_private_hosts,
        headers={"Accept": "application/vnd.apple.mpegurl, application/x-mpegURL, text/plain, */*"},
    )
    try:
        if response.status_code >= 400:
            raise IptvError(f"IPTV playlist returned HTTP {response.status_code}")
        body = await read_limited(response)
        final_url = str(response.url)
    finally:
        await response.aclose()
    text = body.decode("utf-8-sig", errors="replace")
    if "#EXTM3U" not in text[:512].upper() and "#EXTINF" not in text.upper():
        raise IptvError("The source did not return an M3U playlist")
    return text, final_url


def enrich_channels_from_grouped_m3u(
    channels: list[dict[str, Any]],
    text: str,
    playlist_url: str,
    field: str,
) -> None:
    preset_id = "world-country" if field == "countries" else "world-language"
    grouped_channels = parse_m3u(
        text,
        {
            "id": -1,
            "name": "IPTV metadata",
            "url": playlist_url,
            "preset_id": preset_id,
        },
    )
    by_url: dict[str, set[str]] = {}
    by_tvg_id: dict[str, set[str]] = {}
    for channel in grouped_channels:
        values = {str(value) for value in channel.get(field) or [] if value}
        if not values:
            continue
        by_url.setdefault(str(channel.get("url") or ""), set()).update(values)
        tvg_id = str(channel.get("tvg_id") or "")
        if tvg_id:
            by_tvg_id.setdefault(tvg_id, set()).update(values)
    for channel in channels:
        values = set(channel.get(field) or [])
        values.update(by_url.get(str(channel.get("url") or ""), set()))
        tvg_id = str(channel.get("tvg_id") or "")
        if tvg_id:
            values.update(by_tvg_id.get(tvg_id, set()))
        channel[field] = sorted(values, key=str.casefold)


async def fetch_playlist(source: dict[str, Any], allow_private_hosts: bool) -> list[dict[str, Any]]:
    timeout = httpx.Timeout(18.0, connect=8.0)
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": IPTV_USER_AGENT}) as client:
        text, final_url = await fetch_playlist_text(client, str(source["url"]), allow_private_hosts)
        parsed_source = {**source, "url": final_url}
        channels = parse_m3u(text, parsed_source)
        if source.get("preset_id") == "world":
            fields = list(IPTV_WORLD_FACET_PLAYLISTS)
            results = await asyncio.gather(
                *(
                    fetch_playlist_text(client, IPTV_WORLD_FACET_PLAYLISTS[field], allow_private_hosts)
                    for field in fields
                ),
                return_exceptions=True,
            )
            for field, result in zip(fields, results):
                if isinstance(result, BaseException):
                    continue
                facet_text, facet_url = result
                enrich_channels_from_grouped_m3u(channels, facet_text, facet_url, field)
        return channels


def _split_attribute_values(value: str) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[;,]", value or ""):
        cleaned = " ".join(part.strip().split())
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            values.append(cleaned)
    return values


def _channel_format(url: str) -> str:
    path = urlparse(url).path.lower()
    if path.endswith((".m3u8", ".m3u")):
        return "hls"
    if path.endswith((".mp4", ".m4v", ".webm")):
        return "video"
    return "stream"


def parse_m3u(text: str, source: dict[str, Any]) -> list[dict[str, Any]]:
    source_id = int(source["id"])
    source_name = str(source.get("name") or "IPTV")
    source_url = str(source.get("url") or "")
    preset = preset_for_source(source)
    pending: dict[str, Any] | None = None
    channels: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF"):
            metadata, separator, title = line.partition(",")
            attributes = {match.group(1).lower(): match.group(2).strip() for match in M3U_ATTRIBUTE_RE.finditer(metadata)}
            pending = {
                "title": " ".join((title if separator else attributes.get("tvg-name", "Untitled channel")).strip().split()),
                "attributes": attributes,
            }
            continue
        if line.startswith("#"):
            if pending and line.upper().startswith("#EXTGRP:") and not pending["attributes"].get("group-title"):
                pending["attributes"]["group-title"] = line.split(":", 1)[1].strip()
            continue
        if pending is None:
            continue
        url = urljoin(source_url, line)
        try:
            url = clean_http_url(url)
        except IptvError:
            pending = None
            continue
        if url in seen_urls:
            pending = None
            continue
        seen_urls.add(url)
        attributes = pending["attributes"]
        raw_groups = _split_attribute_values(attributes.get("group-title", ""))
        group_field = IPTV_PRESET_GROUP_FIELDS.get(str(source.get("preset_id") or ""), "categories")
        groups = raw_groups if group_field == "categories" else []
        if not groups and preset.get("category"):
            groups = [preset["category"]]
        countries = _split_attribute_values(attributes.get("tvg-country", ""))
        if group_field == "countries":
            countries = raw_groups
        if not countries and preset.get("country"):
            countries = [preset["country"]]
        languages = _split_attribute_values(attributes.get("tvg-language", ""))
        if group_field == "languages":
            languages = raw_groups
        if not languages and preset.get("language"):
            languages = [preset["language"]]
        channel_id = hashlib.sha256(f"{source_id}\0{url}".encode("utf-8")).hexdigest()[:24]
        title = pending["title"] or attributes.get("tvg-name") or "Untitled channel"
        channels.append(
            {
                "id": channel_id,
                "kind": "iptv",
                "title": title,
                "logo": attributes.get("tvg-logo") or "",
                "tvg_id": attributes.get("tvg-id") or "",
                "group": raw_groups[0] if raw_groups else "Other",
                "categories": groups,
                "countries": countries,
                "languages": languages,
                "source_id": source_id,
                "source_name": source_name,
                "library": source_name,
                "format": _channel_format(url),
                "url": url,
            }
        )
        pending = None
        if len(channels) >= MAX_CHANNELS_PER_SOURCE:
            break
    return channels


async def load_source_channels(
    source: dict[str, Any],
    *,
    cache_minutes: int,
    allow_private_hosts: bool,
    force: bool = False,
) -> list[dict[str, Any]]:
    source_id = int(source["id"])
    with _CACHE_LOCK:
        cached = _PLAYLIST_CACHE.get(source_id)
        if not force and cached and time.time() - cached.fetched_at < max(1, cache_minutes) * 60:
            return [dict(channel) for channel in cached.channels]
    channels = await fetch_playlist(source, allow_private_hosts)
    with _CACHE_LOCK:
        old = _PLAYLIST_CACHE.get(source_id)
        if old:
            for channel in old.channels:
                _CHANNEL_INDEX.pop(channel["id"], None)
        cached_channels = [dict(channel) for channel in channels]
        _PLAYLIST_CACHE[source_id] = PlaylistCacheEntry(time.time(), cached_channels)
        for channel in cached_channels:
            _CHANNEL_INDEX[channel["id"]] = dict(channel)
    return [dict(channel) for channel in channels]


def channel_by_id(channel_id: str) -> dict[str, Any] | None:
    with _CACHE_LOCK:
        channel = _CHANNEL_INDEX.get(channel_id)
        return dict(channel) if channel else None


_LAST_PROXY_PRUNE = 0.0
_PROXY_PRUNE_INTERVAL_SECONDS = 30.0


def _prune_proxy_targets(now: float, *, force: bool = False) -> None:
    global _LAST_PROXY_PRUNE
    if not force and len(_PROXY_TARGETS) < MAX_PROXY_TARGETS and now - _LAST_PROXY_PRUNE < _PROXY_PRUNE_INTERVAL_SECONDS:
        return
    _LAST_PROXY_PRUNE = now
    expired = [key for key, target in _PROXY_TARGETS.items() if target.expires_at <= now]
    for key in expired:
        _PROXY_TARGETS.pop(key, None)
    while len(_PROXY_TARGETS) >= MAX_PROXY_TARGETS:
        _PROXY_TARGETS.pop(next(iter(_PROXY_TARGETS)))


def register_proxy_target(url: str, allow_private_hosts: bool) -> str:
    now = time.time()
    digest = hashlib.sha256(f"{url}\0{allow_private_hosts}".encode("utf-8")).hexdigest()[:32]
    with _CACHE_LOCK:
        _prune_proxy_targets(now)
        _PROXY_TARGETS[digest] = ProxyTarget(url, allow_private_hosts, now + PROXY_TARGET_TTL_SECONDS)
    return digest


def proxy_target(token: str) -> ProxyTarget | None:
    now = time.time()
    with _CACHE_LOCK:
        target = _PROXY_TARGETS.get(token)
        if not target:
            return None
        if target.expires_at <= now:
            _PROXY_TARGETS.pop(token, None)
            return None
        target.expires_at = now + PROXY_TARGET_TTL_SECONDS
        return ProxyTarget(target.url, target.allow_private_hosts, target.expires_at)


def is_hls_response(response: httpx.Response) -> bool:
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    path = urlparse(str(response.url)).path.lower()
    return content_type in HLS_CONTENT_TYPES or path.endswith((".m3u8", ".m3u"))


def rewrite_hls_playlist(text: str, base_url: str, allow_private_hosts: bool) -> str:
    output: list[str] = []

    def replace_uri(match: re.Match[str]) -> str:
        target = urljoin(base_url, match.group(1))
        token = register_proxy_target(target, allow_private_hosts)
        return f'URI="/api/iptv/proxy/{token}"'

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#"):
            target = urljoin(base_url, stripped)
            token = register_proxy_target(target, allow_private_hosts)
            output.append(f"/api/iptv/proxy/{token}")
        elif "URI=" in raw_line.upper():
            output.append(M3U_URI_ATTRIBUTE_RE.sub(replace_uri, raw_line))
        else:
            output.append(raw_line)
    return "\n".join(output) + "\n"


def channel_client_dict(channel: dict[str, Any], *, proxy_streams: bool) -> dict[str, Any]:
    item = {key: value for key, value in channel.items() if key != "url"}
    item["playback_url"] = f"/api/iptv/stream/{channel['id']}" if proxy_streams else channel["url"]
    return item
