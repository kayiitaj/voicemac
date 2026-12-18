"""Safety layer. Every Mac action passes through here before it runs.

Rules (enforced in code, not just in the prompt):
- A global STOP flag halts every action at once.
- Risky actions (send, buy, delete, post, AppleScript, Shortcuts, Enter in a chat app)
  need a yes in a native macOS dialog. Cancel is the default, and no answer in
  30 seconds counts as no.
- Typing into a password field is refused, always.
- Every action is written to ~/.voicemac/actions.log (one JSON line each).
- A per-command action cap stops runaway loops.
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

HOME_DIR = Path.home() / ".voicemac"

# Words on a button or menu item that mean "this reaches someone or can't be undone".
RISKY_WORDS = re.compile(
    r"\b(send|send now|reply all|buy|purchase|pay|pay now|place order|checkout|check out|"
    r"order now|subscribe|delete|remove|erase|trash|empty trash|discard|submit|confirm|"
    r"transfer|post|publish|tweet|share|sign|agree|accept|book|reserve|donate|"
    r"unsubscribe|cancel subscription|install|uninstall|log out|sign out|format|allow|approve|"
    r"authorize|grant|forward|upload|call|facetime|archive|leave|block|report|continue to payment)\b",
    re.IGNORECASE,
)

# Apps where a bare Enter usually sends a message.
CHAT_APPS = {
    "messages", "slack", "whatsapp", "discord", "telegram", "signal",
    "microsoft teams", "teams", "messenger", "zoom", "google chat",
}

# Apps where Enter runs a command.
TERMINAL_APPS = {"terminal", "iterm2", "iterm", "warp", "ghostty", "kitty", "alacritty", "wezterm",
                 "hyper"}

# Key combos that send or delete in most apps.
RISKY_COMBOS = {"cmd+enter", "cmd+return", "cmd+shift+d", "cmd+delete", "cmd+backspace",
                "cmd+shift+delete", "cmd+opt+delete", "cmd+alt+delete", "cmd+q"}


class Stopped(Exception):
    """Raised when the user hit the stop hotkey."""


@dataclass
class Safety:
    confirm_timeout_s: int = 30
    max_actions_per_command: int = 80
    log_path: Path = field(default_factory=lambda: HOME_DIR / "actions.log")
    trusted_shortcuts: set[str] = field(default_factory=set)
    # Test hook: replace the macOS dialog with a function (prompt -> bool).
    confirm_fn: object | None = None

    def __post_init__(self) -> None:
        self.stop_event = threading.Event()
        self._actions_this_command = 0
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        cfg = HOME_DIR / "config.json"
        if cfg.exists():
            try:
                data = json.loads(cfg.read_text())
                self.trusted_shortcuts |= {s.lower() for s in data.get("trusted_shortcuts", [])}
            except (OSError, json.JSONDecodeError):
                pass

    # ---- command lifecycle -------------------------------------------------
    def new_command(self) -> None:
        self.stop_event.clear()
        self._actions_this_command = 0

    def stop(self) -> None:
        self.stop_event.set()
        self.log({"event": "STOP"})

    def check(self) -> None:
        """Call before every action."""
        if self.stop_event.is_set():
            raise Stopped("Stopped by you.")
        self._actions_this_command += 1
        if self._actions_this_command > self.max_actions_per_command:
            raise Stopped(f"Hit the cap of {self.max_actions_per_command} actions for one command.")

    # ---- classification ---------------------------------------------------
    @staticmethod
    def label_is_risky(label: str | None) -> bool:
        return bool(label) and bool(RISKY_WORDS.search(label))

    @staticmethod
    def combo_is_risky(combo: str, frontmost_app: str | None) -> bool:
        c = normalize_combo(combo)
        if c in RISKY_COMBOS:
            return True
        if c == "enter" and frontmost_app and frontmost_app.lower() in CHAT_APPS | TERMINAL_APPS:
            return True
        return False

    @staticmethod
    def text_is_risky(text: str, frontmost_app: str | None) -> bool:
        """Typed newlines send messages in chat apps and run commands in terminals."""
        return ("\n" in text or "\r" in text) and bool(frontmost_app) and (
            frontmost_app.lower() in CHAT_APPS | TERMINAL_APPS)

    def still_go(self) -> None:
        """Re-check the stop flag (e.g. after a confirmation dialog) without counting an action."""
        if self.stop_event.is_set():
            raise Stopped("Stopped by you.")

    # ---- confirmation -----------------------------------------------------
    def confirm(self, what: str) -> bool:
        """Ask in a native dialog. Cancel is the default. Timeout means no."""
        self.log({"event": "confirm_asked", "what": what})
        if self.confirm_fn is not None:
            ok = bool(self.confirm_fn(what))  # type: ignore[operator]
        else:
            ok = _mac_dialog(what, self.confirm_timeout_s)
        self.log({"event": "confirm_answer", "what": what, "yes": ok})
        return ok

    def log(self, entry: dict) -> None:
        entry = {"t": round(time.time(), 3), **entry}
        try:
            with self.log_path.open("a") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass


def normalize_combo(combo: str) -> str:
    aliases = {"command": "cmd", "⌘": "cmd", "control": "ctrl", "option": "opt", "alt": "opt",
               "return": "enter", "esc": "escape", "backspace": "delete", "minus": "-",
               "plus": "=", "spacebar": "space"}
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    parts = [aliases.get(p, p) for p in parts]
    mods = [m for m in ("cmd", "ctrl", "opt", "shift", "fn") if m in parts]
    keys = [p for p in parts if p not in mods]
    return "+".join(mods + keys)


def _applescript_quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _mac_dialog(what: str, timeout_s: int) -> bool:
    msg = (what[:900] + "...") if len(what) > 900 else what
    script = (
        f"display dialog {_applescript_quote('Voice agent wants to: ' + msg)} "
        f'with title "Confirm action" buttons {{"Cancel", "Do it"}} '
        f'default button "Cancel" cancel button "Cancel" with icon caution '
        f"giving up after {int(timeout_s)}"
    )
    try:
        out = subprocess.run(["osascript", "-e", script], capture_output=True, text=True,
                             timeout=timeout_s + 5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0 and "button returned:Do it" in out.stdout and "gave up:true" not in out.stdout
