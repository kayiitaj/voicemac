"""Mac control layer: reads the screen as text (Accessibility API) and acts.

Why text and not screenshots: a screenshot costs ~1,000-1,800 input tokens and the
model has to guess pixel positions. The accessibility tree gives every button and
field a name and a role, so the model can say "press e12" and we press the real
element. That is the main speed lever. Screenshots stay as a fallback for apps
that expose no accessibility tree (some games, canvases, remote desktops).

This module only does mechanics. Safety decisions live in tools.py and safety.py.
"""
from __future__ import annotations

import base64
import os
import threading
import subprocess
import tempfile
import time
from dataclasses import dataclass

INTERACTIVE_ROLES = {
    "AXButton", "AXTextField", "AXTextArea", "AXCheckBox", "AXRadioButton",
    "AXPopUpButton", "AXMenuButton", "AXLink", "AXComboBox", "AXSlider",
    "AXMenuItem", "AXMenuBarItem", "AXTab", "AXDisclosureTriangle", "AXCell",
    "AXRow", "AXSearchField", "AXIncrementor", "AXColorWell", "AXSegment",
}
TEXT_ROLES = {"AXStaticText", "AXHeading"}
CHROMIUM_APPS = {"google chrome", "chrome", "arc", "brave browser", "microsoft edge",
                 "slack", "discord", "notion", "visual studio code", "code", "spotify",
                 "whatsapp", "claude", "chatgpt", "figma", "linear", "cursor"}
SHORT_ROLE = {"AXButton": "button", "AXTextField": "textfield", "AXTextArea": "textarea",
              "AXCheckBox": "checkbox", "AXRadioButton": "radio", "AXPopUpButton": "popup",
              "AXMenuButton": "menubutton", "AXLink": "link", "AXComboBox": "combobox",
              "AXSlider": "slider", "AXMenuItem": "menuitem", "AXMenuBarItem": "menu",
              "AXTab": "tab", "AXDisclosureTriangle": "disclosure", "AXCell": "cell",
              "AXRow": "row", "AXSearchField": "search", "AXStaticText": "text",
              "AXHeading": "heading", "AXSegment": "segment", "AXIncrementor": "stepper",
              "AXColorWell": "color"}

# US keyboard virtual key codes.
KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
    "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "enter": 36, "l": 37,
    "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46,
    ".": 47, "tab": 48, "space": 49, "`": 50, "delete": 51, "escape": 53,
    "left": 123, "right": 124, "down": 125, "up": 126, "home": 115, "end": 119,
    "pageup": 116, "pagedown": 121, "forwarddelete": 117,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100,
    "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}


# When we post Esc ourselves, the stop hotkey listener must not treat it as the user's double-Esc.
LAST_SYNTHETIC_ESC = [0.0]
BROWSER_APPS = {"safari", "google chrome", "chrome", "arc", "brave browser", "microsoft edge", "firefox"}


@dataclass
class Element:
    eid: str
    role: str
    label: str
    value: str
    secure: bool
    center: tuple[float, float] | None
    ref: object = None  # the live AXUIElement (None in tests)

    def describe(self) -> str:
        role = SHORT_ROLE.get(self.role, self.role.removeprefix("AX").lower())
        parts = [self.eid, role]
        if self.label:
            parts.append(f'"{self.label}"')
        if self.secure:
            parts.append("[password field: never type here]")
        elif self.value and self.value != self.label:
            parts.append(f'value="{self.value}"')
        if self.center:
            parts.append(f"({int(self.center[0])},{int(self.center[1])})")
        return " ".join(parts)


def _clip(s: object, n: int = 70) -> str:
    if s is None:
        return ""
    s = str(s).replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


class RealMac:
    """Talks to macOS through PyObjC. Only importable on a Mac."""

    def __init__(self) -> None:
        import ApplicationServices as AS  # noqa: N811 - pyobjc module names
        import Quartz
        from AppKit import NSRunningApplication

        self.AS, self.Q, self.NSRunningApplication = AS, Quartz, NSRunningApplication
        self.elements: dict[str, Element] = {}
        self.last_shot_scale: float = 1.0
        self._flagged_pids: set[int] = set()
        self._lock = threading.Lock()
        if not AS.AXIsProcessTrusted():
            raise PermissionError(
                "macOS hasn't given this terminal Accessibility access yet. Open System Settings > "
                "Privacy & Security > Accessibility, turn on your terminal app, then restart it."
            )
        # One slow app shouldn't stall us: cap every AX call at 1 second (applies globally).
        AS.AXUIElementSetMessagingTimeout(AS.AXUIElementCreateSystemWide(), 1.0)

    # ---- reading ----------------------------------------------------------
    # NSWorkspace's frontmost/running lists only refresh on the main run loop, which asyncio owns,
    # so ask the Accessibility API and the window server instead. Both are always live.
    def _front_pid(self) -> int | None:
        app = self._attr(self.AS.AXUIElementCreateSystemWide(), "AXFocusedApplication")
        if app is None:
            return None
        err, pid = self.AS.AXUIElementGetPid(app, None)
        return int(pid) if err == 0 else None

    def _pid_for(self, name: str | None) -> int | None:
        if not name:
            return self._front_pid()
        Q = self.Q
        wins = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionAll, Q.kCGNullWindowID) or []
        for w in wins:
            owner = w.get(Q.kCGWindowOwnerName)
            if owner and str(owner).lower() == name.lower():
                return int(w.get(Q.kCGWindowOwnerPID))
        return None

    def _name_for(self, pid: int | None) -> str:
        if pid is None:
            return ""
        ns = self.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        return str(ns.localizedName()) if ns is not None and ns.localizedName() else ""

    def frontmost_app(self) -> str:
        return self._name_for(self._front_pid())

    def activate(self, name: str) -> None:
        pid = self._pid_for(name)
        if pid is not None:
            ns = self.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if ns is not None:
                ns.activateWithOptions_(0)
                time.sleep(0.15)

    def _attr(self, el, attr: str):
        err, val = self.AS.AXUIElementCopyAttributeValue(el, attr, None)
        return val if err == 0 else None

    def _point(self, val, kind):
        if val is None:
            return None
        ok, pt = self.AS.AXValueGetValue(val, kind, None)
        return pt if ok else None

    def snapshot(self, app_name: str | None = None, query: str | None = None,
                 include_menus: bool = False, max_items: int = 180) -> str:
        pid = self._pid_for(app_name)
        if pid is None:
            return f"No running app named {app_name!r}." if app_name else "No app is in front."
        root = self.AS.AXUIElementCreateApplication(pid)
        name = self._name_for(pid) or (app_name or "")
        if name.lower() in CHROMIUM_APPS and pid not in self._flagged_pids:
            # Chromium and Electron apps only expose web content when asked to, and build it
            # a moment later, so give them a beat the first time.
            self.AS.AXUIElementSetAttributeValue(root, "AXManualAccessibility", True)
            self._flagged_pids.add(pid)
            time.sleep(0.3)

        window = self._attr(root, "AXFocusedWindow")
        if window is None:
            wins = self._attr(root, "AXWindows") or []
            window = wins[0] if wins else None
        starts = [w for w in (window,) if w is not None]
        if include_menus:
            mb = self._attr(root, "AXMenuBar")
            if mb is not None:
                starts.append(mb)
        title = _clip(self._attr(window, "AXTitle")) if window is not None else ""

        self.elements = {}
        found: list[Element] = []
        texts = 0
        q = query.lower() if query else None
        stack = [(s, 0) for s in reversed(starts)]
        visited, deadline = 0, time.monotonic() + 2.0
        while stack and visited < 4000 and time.monotonic() < deadline:
            el, depth = stack.pop()
            visited += 1
            role = str(self._attr(el, "AXRole") or "")
            subrole = str(self._attr(el, "AXSubrole") or "")
            if role in INTERACTIVE_ROLES or (role in TEXT_ROLES and texts < 80):
                label = _clip(self._attr(el, "AXTitle") or self._attr(el, "AXDescription")
                              or self._attr(el, "AXPlaceholderValue") or "")
                secure = subrole == "AXSecureTextField" or role == "AXSecureTextField"
                value = "" if secure else _clip(self._attr(el, "AXValue"), 60)
                if role in TEXT_ROLES:
                    label, value = value or label, ""
                pos = self._point(self._attr(el, "AXPosition"), self.AS.kAXValueCGPointType)
                size = self._point(self._attr(el, "AXSize"), self.AS.kAXValueCGSizeType)
                center = None
                hidden = False
                if pos is not None and size is not None:
                    hidden = size.width <= 0 or size.height <= 0
                    center = (pos.x + size.width / 2, pos.y + size.height / 2)
                if not hidden and (label or value or role in {"AXTextField", "AXTextArea"}) and (
                        not q or q in (label + " " + value).lower()):
                    if role in TEXT_ROLES:
                        texts += 1
                    eid = f"e{len(found) + 1}"
                    found.append(Element(eid, role, label, value, secure, center, el))
                    if len(found) >= max_items:
                        break
            if depth < 40:
                kids = self._attr(el, "AXChildren") or []
                for k in reversed(list(kids)):
                    stack.append((k, depth + 1))
        self.elements = {e.eid: e for e in found}
        head = f'App: {name}' + (f' | window "{title}"' if title else "")
        lines = [head] + [e.describe() for e in found]
        if not found:
            lines.append("(No readable elements. This app may not support accessibility. "
                         "Use screenshot instead.)")
        elif len(found) >= max_items:
            lines.append(f"(Stopped at {max_items} items. Use look with a query to filter.)")
        return "\n".join(lines)

    def focused_is_secure(self) -> bool:
        sw = self.AS.AXUIElementCreateSystemWide()
        el = self._attr(sw, "AXFocusedUIElement")
        if el is None:
            return False
        return "AXSecureTextField" in (str(self._attr(el, "AXSubrole") or ""),
                                       str(self._attr(el, "AXRole") or ""))

    def _labels(self, el, parents: int = 3) -> str:
        bits = []
        for _ in range(parents + 1):
            if el is None:
                break
            for attr in ("AXTitle", "AXDescription", "AXValue", "AXHelp"):
                v = self._attr(el, attr)
                if isinstance(v, str) and v.strip() and len(v) < 80:
                    bits.append(v.strip())
            el = self._attr(el, "AXParent")
        return " | ".join(bits)

    def focused_info(self) -> tuple[str, str]:
        """(role, labels) of the focused element, for safety checks on Enter and Space."""
        el = self._attr(self.AS.AXUIElementCreateSystemWide(), "AXFocusedUIElement")
        if el is None:
            return "", ""
        return str(self._attr(el, "AXRole") or ""), self._labels(el, parents=0)

    def label_at(self, x: float, y: float) -> str:
        """Names of the real element under a point (and a few of its parents)."""
        err, el = self.AS.AXUIElementCopyElementAtPosition(
            self.AS.AXUIElementCreateSystemWide(), float(x), float(y), None)
        return self._labels(el) if err == 0 else ""

    # ---- acting -----------------------------------------------------------
    def press(self, eid: str) -> str:
        el = self.elements[eid]
        if el.role in {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}:
            return self.focus(eid)
        err = self.AS.AXUIElementPerformAction(el.ref, "AXPress")
        if err == 0:
            return "pressed"
        if el.center:
            self.click(*el.center)
            return "clicked (AXPress unsupported)"
        raise RuntimeError(f"could not press {eid} (AX error {err})")

    def focus(self, eid: str) -> str:
        el = self.elements[eid]
        err = self.AS.AXUIElementSetAttributeValue(el.ref, "AXFocused", True)
        if err == 0:
            return "focused"
        if el.center:
            self.click(*el.center)
            return "focused by click"
        raise RuntimeError(f"could not focus {eid} (AX error {err})")

    def click(self, x: float, y: float, button: str = "left", count: int = 1) -> str:
        Q = self.Q
        btn = {"left": Q.kCGMouseButtonLeft, "right": Q.kCGMouseButtonRight}[button]
        down = Q.kCGEventLeftMouseDown if button == "left" else Q.kCGEventRightMouseDown
        up = Q.kCGEventLeftMouseUp if button == "left" else Q.kCGEventRightMouseUp
        for i in range(1, count + 1):
            for kind in (down, up):
                ev = Q.CGEventCreateMouseEvent(None, kind, (x, y), btn)
                Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, i)
                Q.CGEventPost(Q.kCGHIDEventTap, ev)
            time.sleep(0.03)
        return "clicked"

    def type_text(self, text: str) -> str:
        Q = self.Q
        for i in range(0, len(text), 20):
            chunk = text[i:i + 20]
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(None, 0, down)
                Q.CGEventKeyboardSetUnicodeString(ev, len(chunk.encode("utf-16-le")) // 2, chunk)
                Q.CGEventPost(Q.kCGHIDEventTap, ev)
            time.sleep(0.01)
        return f"typed {len(text)} characters"

    def key(self, combo: str) -> str:
        from .safety import normalize_combo
        Q = self.Q
        parts = normalize_combo(combo).split("+")
        flags = 0
        masks = {"cmd": Q.kCGEventFlagMaskCommand, "shift": Q.kCGEventFlagMaskShift,
                 "opt": Q.kCGEventFlagMaskAlternate, "ctrl": Q.kCGEventFlagMaskControl,
                 "fn": Q.kCGEventFlagMaskSecondaryFn}
        key = None
        for p in parts:
            if p in masks:
                flags |= masks[p]
            else:
                key = p
        if key is None or key not in KEYCODES:
            raise RuntimeError(f"unknown key {combo!r}")
        if key == "escape":
            LAST_SYNTHETIC_ESC[0] = time.monotonic()
        for down in (True, False):
            ev = Q.CGEventCreateKeyboardEvent(None, KEYCODES[key], down)
            Q.CGEventSetFlags(ev, flags)
            Q.CGEventPost(Q.kCGHIDEventTap, ev)
        return f"pressed {combo}"

    def scroll(self, dy: int = -5, dx: int = 0) -> str:
        Q = self.Q
        if hasattr(Q, "CGEventCreateScrollWheelEvent2"):  # non-variadic, safer from Python
            ev = Q.CGEventCreateScrollWheelEvent2(None, Q.kCGScrollEventUnitLine, 2, int(dy), int(dx), 0)
        else:
            ev = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitLine, 2, int(dy), int(dx))
        # Scroll events go to whatever is under the pointer, so aim at the front window's middle.
        pid = self._front_pid()
        if pid is not None:
            win = self._attr(self.AS.AXUIElementCreateApplication(pid), "AXFocusedWindow")
            pos = self._point(self._attr(win, "AXPosition"), self.AS.kAXValueCGPointType) if win else None
            size = self._point(self._attr(win, "AXSize"), self.AS.kAXValueCGSizeType) if win else None
            if pos is not None and size is not None:
                Q.CGEventSetLocation(ev, (pos.x + size.width / 2, pos.y + size.height / 2))
        Q.CGEventPost(Q.kCGHIDEventTap, ev)
        return "scrolled"

    def open_app(self, name: str) -> str:
        r = subprocess.run(["open", "-a", name], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return f"could not open {name}: {r.stderr.strip()}"
        for _ in range(40):  # wait up to 2 s for it to come forward
            if self.frontmost_app().lower() == name.lower():
                break
            time.sleep(0.05)
        return f"opened {name}"

    def open_url(self, url: str) -> str:
        from .prefs import config
        browser = config().get("browser")
        cmd = ["open", "-a", browser, url] if browser else ["open", url]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if r.returncode != 0 and browser:  # browser not installed: fall back to the default one
            subprocess.run(["open", url], capture_output=True, timeout=10)
        return f"opened {url}" + (f" in {browser}" if browser and r.returncode == 0 else "")

    def popup_buttons(self) -> list[tuple[str, object]]:
        """Buttons inside a dialog, sheet or welcome screen of the front app, if one is open."""
        pid = self._front_pid()
        if pid is None:
            return []
        root = self.AS.AXUIElementCreateApplication(pid)
        targets = []
        for w in self._attr(root, "AXWindows") or []:
            sub = str(self._attr(w, "AXSubrole") or "")
            if sub in ("AXDialog", "AXSystemDialog"):
                targets.append(w)
            for c in self._attr(w, "AXChildren") or []:
                if str(self._attr(c, "AXRole") or "") == "AXSheet":
                    targets.append(c)
        found: list[tuple[str, object]] = []
        for t in targets:
            stack = [(t, 0)]
            while stack and len(found) < 30:
                el, d = stack.pop()
                if str(self._attr(el, "AXRole") or "") == "AXButton":
                    label = _clip(self._attr(el, "AXTitle") or self._attr(el, "AXDescription") or "")
                    if label:
                        found.append((label, el))
                if d < 8:
                    stack.extend((k, d + 1) for k in (self._attr(el, "AXChildren") or []))
        return found

    def press_ref(self, ref) -> str:
        err = self.AS.AXUIElementPerformAction(ref, "AXPress")
        if err != 0:
            raise RuntimeError(f"could not press (AX error {err})")
        return "pressed"

    def screenshot(self, max_edge: int = 1280) -> tuple[str, int, int]:
        # JPEG at 1280 px keeps a busy Retina screen to roughly 100 to 300 KB, which is faster to
        # send and stays well inside the SDK's message limit (a full PNG can pass 1 MB).
        fd, path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        try:
            subprocess.run(["screencapture", "-x", "-t", "jpg", path], check=True, timeout=10)
            subprocess.run(["sips", "-Z", str(max_edge), "-s", "format", "jpeg",
                            "-s", "formatOptions", "60", path], capture_output=True, timeout=10)
            out = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", path],
                                 capture_output=True, text=True, timeout=10).stdout
            w = int(out.split("pixelWidth:")[1].split()[0])
            h = int(out.split("pixelHeight:")[1].split()[0])
            screen_w = self.Q.CGDisplayBounds(self.Q.CGMainDisplayID()).size.width
            self.last_shot_scale = float(screen_w) / w
            with open(path, "rb") as f:
                return base64.b64encode(f.read()).decode(), w, h
        finally:
            os.unlink(path)

    def run_applescript(self, src: str) -> str:
        r = subprocess.run(["osascript", "-e", src], capture_output=True, text=True, timeout=30)
        return (r.stdout or r.stderr).strip()[:2000] or "done"

    def run_shortcut(self, name: str, text_input: str | None = None) -> str:
        cmd = ["shortcuts", "run", name]
        tmp = None
        if text_input:
            fd, tmp = tempfile.mkstemp(suffix=".txt")
            with os.fdopen(fd, "w") as f:
                f.write(text_input)
            cmd += ["-i", tmp]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            return (r.stdout or r.stderr).strip()[:2000] or "done"
        finally:
            if tmp:
                os.unlink(tmp)


class FakeMac:
    """A pretend Mac for tests and dry runs. Records every action."""

    def __init__(self, app: str = "Mail") -> None:
        self.app = app
        self.actions: list[tuple] = []
        self.last_shot_scale = 1.0
        self.focused_secure = False
        self.elements: dict[str, Element] = {}
        self._ui = [
            ("AXButton", "New Message", ""), ("AXTextField", "To", ""),
            ("AXTextField", "Subject", ""), ("AXTextArea", "Message body", ""),
            ("AXButton", "Send", ""), ("AXButton", "Delete", ""),
            ("AXSecureTextField", "Password", ""), ("AXStaticText", "", "Inbox (3)"),
        ]

    def frontmost_app(self) -> str:
        return self.app

    def snapshot(self, app_name=None, query=None, include_menus=False, max_items=180) -> str:
        self.elements = {}
        lines = [f"App: {app_name or self.app}"]
        for i, (role, label, value) in enumerate(self._ui, 1):
            secure = role == "AXSecureTextField"
            el = Element(f"e{i}", "AXTextField" if secure else role, label or value, "",
                         secure, (100.0 * i, 50.0))
            if query and query.lower() not in el.label.lower():
                continue
            self.elements[el.eid] = el
            lines.append(el.describe())
        return "\n".join(lines)

    def focused_is_secure(self) -> bool:
        return self.focused_secure

    focused = ("", "")  # (role, labels) tests can set
    under_point = ""     # label tests can set for label_at

    def focused_info(self):
        return self.focused

    def label_at(self, x, y):
        return self.under_point

    def activate(self, name):
        self.actions.append(("activate", name))

    def press(self, eid):
        self.actions.append(("press", eid))
        el = self.elements[eid]
        self.focused_secure = el.secure
        return "pressed"

    def focus(self, eid):
        self.actions.append(("focus", eid))
        self.focused_secure = self.elements[eid].secure
        return "focused"

    def click(self, x, y, button="left", count=1):
        self.actions.append(("click", x, y, button, count))
        return "clicked"

    def type_text(self, text):
        self.actions.append(("type", text))
        return f"typed {len(text)} characters"

    def key(self, combo):
        self.actions.append(("key", combo))
        return f"pressed {combo}"

    def scroll(self, dy=-5, dx=0):
        self.actions.append(("scroll", dy, dx))
        return "scrolled"

    def open_app(self, name):
        self.actions.append(("open_app", name))
        self.app = name
        return f"opened {name}"

    def open_url(self, url):
        self.actions.append(("open_url", url))
        return f"opened {url}"

    def screenshot(self, max_edge=1280):
        self.actions.append(("screenshot",))
        # 1x1 transparent PNG
        png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
               "60e6kgAAAABJRU5ErkJggg==")
        self.last_shot_scale = 2.0
        return png, 1, 1

    def run_applescript(self, src):
        self.actions.append(("applescript", src))
        return "done"

    def run_shortcut(self, name, text_input=None):
        self.actions.append(("shortcut", name, text_input))
        return "done"

    popups: list = []  # tests set [(label, ref)] lists; each call pops the first

    def popup_buttons(self):
        return self.popups.pop(0) if self.popups else []

    def press_ref(self, ref):
        self.actions.append(("press_ref", ref))
        return "pressed"
