"""Bounded interpreter for AI-generated naming rules; never executes model code."""
from __future__ import annotations

import json
import re
import sys

FIELDS = {"show_title", "season_number", "episode_number", "title", "year"}


def integer(value: object, minimum: int, maximum: int) -> int:
    if type(value) is int:
        result = value
    elif isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 4:
        result = int(value)
    else:
        raise ValueError("Invalid numeric field")
    if not minimum <= result <= maximum:
        raise ValueError("Numeric field outside permitted range")
    return result


def label(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 240:
        raise ValueError("Missing or oversized label")
    if any(ord(char) < 32 for char in value):
        raise ValueError("Control character in label")
    return value.strip()


def evaluate(plan: dict, paths: list[str]) -> dict[str, dict]:
    if not isinstance(plan, dict) or set(plan) - {"kind", "confidence", "reason", "rules"}:
        raise ValueError("Invalid plan fields")
    if plan.get("kind") not in {"tv", "movie"}:
        raise ValueError("Unresolved classification")
    confidence = plan.get("confidence")
    if type(confidence) not in {int, float} or not 0.9 <= confidence <= 1:
        raise ValueError("Classification confidence below 0.9")
    rules = plan.get("rules")
    if not isinstance(rules, list) or not 1 <= len(rules) <= 8:
        raise ValueError("Invalid rule count")
    if not isinstance(paths, list) or not 1 <= len(paths) <= 1000:
        raise ValueError("Invalid file count")
    compiled = []
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) - {"pattern", "show_title", "season_number", "title", "year", "episode_offset"}:
            raise ValueError("Invalid rule fields")
        pattern = rule.get("pattern")
        if not isinstance(pattern, str) or not 1 <= len(pattern) <= 512:
            raise ValueError("Invalid naming pattern")
        regex = re.compile(pattern, re.IGNORECASE)
        if set(regex.groupindex) - FIELDS:
            raise ValueError("Unsupported capture group")
        if plan["kind"] == "tv" and "episode_number" not in regex.groupindex:
            raise ValueError("Episodes must be extracted from filenames")
        compiled.append((rule, regex))
    results = {}
    identities = set()
    for path in paths:
        if not isinstance(path, str) or not 1 <= len(path) <= 1024:
            raise ValueError("Invalid relative filename")
        matches = [(rule, match) for rule, regex in compiled if (match := regex.fullmatch(path))]
        if len(matches) > 1:
            raise ValueError("Overlapping naming rules")
        if not matches:
            continue
        rule, match = matches[0]
        values = {**rule, **{key: value for key, value in match.groupdict().items() if value is not None}}
        item = {"kind": plan["kind"]}
        if plan["kind"] == "tv":
            show = label(values.get("show_title"))
            season = integer(values.get("season_number"), 0, 99)
            episode = integer(values.get("episode_number"), 1, 999)
            episode -= integer(rule.get("episode_offset", 0), 0, 998)
            episode = integer(episode, 1, 999)
            title = label(values["title"]) if values.get("title") else f"S{season:02d}E{episode:02d}"
            item.update(show_title=show, season_number=season, episode_number=episode,
                        title=title, episode_title=title if values.get("title") else None)
            identity = (show.casefold(), season, episode)
        else:
            title = label(values.get("title"))
            year = integer(values["year"], 1888, 2100) if values.get("year") is not None else None
            item.update(title=title, year=year)
            identity = (title.casefold(), year)
        if identity in identities:
            raise ValueError("Duplicate episode or movie identities")
        identities.add(identity)
        results[path] = item
    if not results:
        raise ValueError("Naming rules did not match any files")
    return results


def main() -> None:
    # Regex is the only generated language. Bound pathological expressions in
    # this disposable process, separate from the scanner and HTTP server.
    if sys.platform.startswith("linux"):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    try:
        raw = sys.stdin.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("Rule input too large")
        payload = json.loads(raw)
        result = evaluate(payload["plan"], payload["paths"])
        print(json.dumps({"items": result}))
    except (ValueError, TypeError, KeyError, re.error, MemoryError):
        print(json.dumps({"error": "Invalid, ambiguous, or unsupported naming rule"}))
        sys.exit(1)


if __name__ == "__main__":
    main()
