"""Your preferences: a plain text file the agent reads before every command.

Edit ~/.voicemac/preferences.md any time (TextEdit is fine). Changes apply to the next command.
config.json beside it holds settings the program itself uses (browser, trusted Shortcuts).
"""
from __future__ import annotations

import json
from pathlib import Path

HOME_DIR = Path.home() / ".voicemac"
PREFS = HOME_DIR / "preferences.md"
CONFIG = HOME_DIR / "config.json"

SEED_PREFS = """\
# voicemac preferences
# One preference per line. The agent reads this before every command. Lines starting with # are ignored.
# Examples (remove the "# " in front to turn one on):
# - I work mostly in Google Chrome. Use Chrome for anything on the web.
# - "Calendar" means Google Calendar in Chrome (calendar.google.com), not the Apple Calendar app.
# - "Email" or "mail" means Gmail in Chrome (mail.google.com), not the Apple Mail app.

# Words: helps speech-to-text spell names and apps right. Add your own, separated by commas.
Words: Google Calendar, Gmail, Google Chrome, Safari, Notes, Finder
"""

SEED_CONFIG = {"browser": "", "trusted_shortcuts": []}  # browser "" = your default browser


def ensure_files() -> None:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    if not PREFS.exists():
        PREFS.write_text(SEED_PREFS)
    elif not any(l.lower().startswith("words:") for l in _lines()):
        with PREFS.open("a") as f:  # older file without a Words line: add it once
            f.write("\n# Words: helps speech-to-text spell names and apps right. Add your own, "
                    "separated by commas.\nWords: Google Calendar, Gmail, Google Chrome, Safari, Notes, Finder\n")
    if not CONFIG.exists():
        CONFIG.write_text(json.dumps(SEED_CONFIG, indent=2) + "\n")


def _lines() -> list[str]:
    try:
        return [l.strip() for l in PREFS.read_text().splitlines()]
    except OSError:
        return []


def prefs_text() -> str:
    keep = [l for l in _lines() if l and not l.startswith("#") and not l.lower().startswith("words:")]
    return "\n".join(keep)[:3000]


def vocab() -> str:
    """The Words: line(s), used as a spelling hint for speech-to-text."""
    words = [l.split(":", 1)[1].strip() for l in _lines() if l.lower().startswith("words:")]
    return ", ".join(w for w in words if w)[:600]


def config() -> dict:
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, json.JSONDecodeError):
        return dict(SEED_CONFIG)
