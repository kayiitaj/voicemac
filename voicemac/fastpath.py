"""Instant commands that skip Claude entirely (well under a second).

Only safe, obvious requests live here. Anything else goes to Claude.
"""
from __future__ import annotations

import re

SITES = {
    "gmail": "https://mail.google.com", "google calendar": "https://calendar.google.com",
    "calendar": "https://calendar.google.com", "youtube": "https://www.youtube.com",
    "google docs": "https://docs.google.com", "google drive": "https://drive.google.com",
    "linkedin": "https://www.linkedin.com", "github": "https://github.com",
    "claude": "https://claude.ai", "google calendar app": "https://calendar.google.com",
}

PATTERNS: list[tuple[re.Pattern, object]] = [
    (re.compile(r"^(?:open|launch|start|switch to)\s+(?:the\s+)?(.+?)(?:\s+app)?$", re.I),
     lambda m: ("open", m.group(1))),
    (re.compile(r"^(?:go to|open|pull up)\s+((?:https?://)?[\w-]+(?:\.[\w-]+)+(?:/\S*)?)$", re.I),
     lambda m: ("url", m.group(1))),
    (re.compile(r"^(?:new|open a new) tab$", re.I), lambda m: ("key", "cmd+t")),
    (re.compile(r"^close (?:this |the )?tab$", re.I), lambda m: ("key", "cmd+w")),
    (re.compile(r"^(?:go )?back$", re.I), lambda m: ("key", "cmd+[")),
    (re.compile(r"^scroll (down|up)(?: a lot)?$", re.I), lambda m: ("scroll", m.group(1), "a lot" in m.group(0))),
]


def clean(text: str) -> str:
    return re.sub(r"[.!?,]+$", "", text.strip()).strip()


def try_fastpath(text: str, mac) -> str | None:
    """Return a spoken reply if handled locally, else None."""
    t = clean(text)
    for pat, fn in PATTERNS:
        m = pat.match(t)
        if not m:
            continue
        kind, *rest = fn(m)  # type: ignore[operator]
        if kind == "open":
            name = re.sub(r"^(?:my|the)\s+", "", rest[0].strip(), flags=re.I)
            low = name.lower()
            if low in SITES:
                mac.open_url(SITES[low])
                return f"Opened {name}."
            if "." in name or " and " in low or len(name.split()) > 3:
                return None  # looks like a site or a multi-step ask: let Claude handle it
            result = mac.open_app(name.title() if name.islower() else name)
            return None if result.startswith("could not") else f"Opened {name}."
        if kind == "url":
            url = rest[0]
            mac.open_url(url if url.startswith("http") else "https://" + url)
            return "Done."
        if kind == "key":
            mac.key(rest[0])
            return "Done."
        if kind == "scroll":
            direction, lots = rest
            mac.scroll(-15 if direction == "down" and lots else -5 if direction == "down" else 15 if lots else 5)
            return "Done."
    return None
