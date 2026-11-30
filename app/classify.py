"""Turn yt-dlp failures into a fixed taxonomy with a defined behaviour for each."""

from __future__ import annotations

import re
from dataclasses import dataclass

# class -> (retryable, advance_client_ladder, user hint)
TAXONOMY: dict[str, tuple[bool, bool, str]] = {
    "environment": (
        False,
        False,
        "Disk full or permission denied — free space / fix the folder, then retry.",
    ),
    "auth": (
        False,
        False,
        "YouTube wants a signed-in session. Set cookies (browser or cookies.txt) in Settings, then retry.",
    ),
    "cookies": (
        False,
        False,
        "Saved cookies are stale or unreadable. Re-export them, then retry.",
    ),
    "rate_limited": (
        True,
        False,
        "The site is rate-limiting this IP. The app will back off; lower concurrency/fragments if it repeats.",
    ),
    "forbidden": (
        True,
        True,
        "The media URL was rejected (403). Usually a stale client/signature — retrying with another client fixes it.",
    ),
    "geo": (
        False,
        False,
        "Geo-restricted for this IP. Use a proxy/VPN you are entitled to use, or find another source.",
    ),
    "unavailable": (
        False,
        False,
        "Video is gone, private, or otherwise unavailable. Nothing to retry.",
    ),
    "engine": (
        True,
        True,
        "The extractor broke (the usual cause). Update the engine, then retry.",
    ),
    "format": (
        True,
        True,
        "Requested format is not offered for this video. Retrying with a fallback client/format.",
    ),
    "network": (
        True,
        False,
        "Transient network failure. The app retries with backoff.",
    ),
    "cancelled": (False, False, "Cancelled."),
    "unknown": (True, True, "Unexpected failure — see the job log for the full error."),
}

_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("cancelled", re.compile(r"cancelled by user|canceling download", re.I)),
    ("environment", re.compile(
        r"no space left|permission denied|read-only file system|disk quota", re.I)),
    ("cookies", re.compile(
        r"cookies are no longer valid|failed to decrypt|could not copy.*cookie|"
        r"cookie.*could not be loaded|unable to (?:read|open).*cookies", re.I)),
    ("auth", re.compile(
        r"sign in to confirm (?:you'?re|your) not a bot|confirm you'?re not a bot|"
        r"sign in to confirm your age|age-restricted|login required|please log ?in|"
        r"account.*required|members-only|join this channel|this video requires payment|"
        r"private video|video is private", re.I)),
    ("rate_limited", re.compile(
        r"http error 429|too many requests|rate.?limit|throttl", re.I)),
    ("forbidden", re.compile(r"http error 403|forbidden|access denied", re.I)),
    ("geo", re.compile(
        r"geo.?restrict|not available in your country|blocked it in your country|"
        r"this video is not available from your location|http error 451", re.I)),
    ("unavailable", re.compile(
        r"this video is unavailable|video (?:is )?(?:no longer )?unavailable|"
        r"this video has been removed|does not exist|"
        r"has been terminated|http error 404|no video formats found", re.I)),
    ("format", re.compile(r"requested format is not available", re.I)),
    ("engine", re.compile(
        r"unable to extract|nsig|po.?token|requested format is not available|"
        r"failed to parse|signature|player response|needs to be reloaded|"
        r"unable to download (?:webpage|api page|json)|incomplete youtube id|"
        r"some formats may be missing|unable to (?:find|recognise).*player", re.I)),
    ("network", re.compile(
        r"timed out|timeout|connection reset|connection aborted|temporary failure|"
        r"network is unreachable|getaddrinfo|ssl|eof occurred|remote end closed|"
        r"urlopen error|incompleteread|read timed out|name or service not known", re.I)),
]


@dataclass(slots=True)
class Classification:
    error_class: str
    retryable: bool
    advance_client: bool
    hint: str

    def as_dict(self) -> dict:
        return {
            "error_class": self.error_class,
            "retryable": self.retryable,
            "advance_client": self.advance_client,
            "hint": self.hint,
        }


_TRANSLATE = str.maketrans(
    {"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u00a0": " "}
)


def normalise(text: str | None) -> str:
    """YouTube emits typographic quotes ("you’re not a bot"); patterns must still match."""
    return (text or "").translate(_TRANSLATE)


def classify(message: str | None) -> Classification:
    text = normalise(message).strip()
    error_class = "unknown"
    for name, pattern in _PATTERNS:
        if pattern.search(text):
            error_class = name
            break
    retryable, advance, hint = TAXONOMY[error_class]
    return Classification(error_class, retryable, advance, hint)


def is_bot_wall(message: str | None) -> bool:
    return classify(message).error_class == "auth"
