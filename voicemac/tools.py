"""The tools Claude gets, and the one place where every action is checked.

Five tools, kept few on purpose (fewer tool definitions = smaller prompt = faster):
  look        read the frontmost app as a numbered list of buttons, fields and text
  act         run several steps in one go, then return a fresh look (the speed lever)
  screenshot  fallback picture for apps with no accessibility tree
  applescript run AppleScript (always asks you first)
  shortcut    run one of your Shortcuts (asks first unless you trusted it)
"""
from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlparse

from .mac import BROWSER_APPS
from .safety import Safety, Stopped

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "look",
        "description": (
            "Read the frontmost app (or the named app) as text: one line per button, field, "
            "link or text, each with an id like e12. Ids are only valid until the next look or act. "
            "Pass query to list only items whose label contains that word (faster)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "app": {"type": "string", "description": "App name, e.g. Safari. Omit for the frontmost app."},
                "query": {"type": "string", "description": "Only list items whose label contains this text."},
                "include_menus": {"type": "boolean", "description": "Also list the menu bar."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "act",
        "description": (
            "Run a list of steps in order, then return a fresh look. Put every step you are sure of in one "
            "call (for example open_app, press, type, key) instead of one call per step. If a step fails "
            "or is refused, the rest are skipped and you are told why.\n"
            "Ops: press{id}, focus{id}, type{text, id?}, key{combo like 'cmd+t' or 'enter'}, "
            "click{x, y, label, in_screenshot?, button?, count?}, scroll{dy (negative = down), dx?}, "
            "open_app{name}, open_url{url}, wait{seconds<=5}, dismiss_popup{} (closes a welcome screen or "
            "dialog with its safest button; open_app already does this for you)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 15,
                    "items": {
                        "type": "object",
                        "properties": {
                            "op": {"type": "string", "enum": ["press", "focus", "type", "key", "click",
                                                               "scroll", "open_app", "open_url", "wait",
                                                               "dismiss_popup"]},
                            "id": {"type": "string"},
                            "text": {"type": "string"},
                            "combo": {"type": "string"},
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "label": {"type": "string", "description": "What you are clicking, e.g. 'Send button'."},
                            "in_screenshot": {"type": "boolean", "description": "x,y are screenshot pixels."},
                            "button": {"type": "string", "enum": ["left", "right"]},
                            "count": {"type": "integer", "minimum": 1, "maximum": 3},
                            "dy": {"type": "integer"},
                            "dx": {"type": "integer"},
                            "name": {"type": "string"},
                            "url": {"type": "string"},
                            "seconds": {"type": "number"},
                        },
                        "required": ["op"],
                        "additionalProperties": False,
                    },
                },
                "look_after": {"type": "boolean", "description": "Return a fresh look when done (default true)."},
                "query": {"type": "string", "description": "Filter for the look after."},
            },
            "required": ["steps"],
            "additionalProperties": False,
        },
    },
    {
        "name": "screenshot",
        "description": "Take a screenshot. Use only when look shows nothing useful. Costs more and is slower.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "applescript",
        "description": "Run AppleScript for things the UI can't reach quickly. The user must approve every script.",
        "input_schema": {
            "type": "object",
            "properties": {"script": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["script", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "shortcut",
        "description": "Run one of the user's Shortcuts by its exact name, with optional text input.",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "input": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
]


def describe_call(name: str, args: dict) -> str:
    """One readable line for a tool call, for the terminal and the side panel."""
    if name == "act":
        bits = []
        for s in args.get("steps") or []:
            op = s.get("op")
            if op == "type":
                t = s.get("text", "")
                bits.append(f'type "{t[:40]}{"…" if len(t) > 40 else ""}"')
            elif op == "key":
                bits.append(f"key {s.get('combo')}")
            elif op in ("open_app", "open_url"):
                bits.append(f"open {s.get('name') or s.get('url')}")
            elif op in ("press", "focus", "click"):
                bits.append(f"{op} {s.get('label') or s.get('id') or ''}".strip())
            else:
                bits.append(str(op))
        return "Doing: " + ", ".join(bits)
    if name == "look":
        return "Reading the screen" + (f" ({args['query']})" if args.get("query") else "")
    if name == "screenshot":
        return "Taking a screenshot"
    if name == "applescript":
        return f"AppleScript: {args.get('reason', '')}"
    if name == "shortcut":
        return f"Shortcut: {args.get('name', '')}"
    return name


def text(s: str) -> list[dict]:
    return [{"type": "text", "text": s}]


class Toolbox:
    def __init__(self, mac: Any, safety: Safety) -> None:
        self.mac = mac
        self.safety = safety
        self.stats = {"actions": 0, "model_tool_calls": 0, "tool_seconds": 0.0}

    # Entry point used by both brains. Returns MCP-style content blocks.
    def call(self, name: str, args: dict[str, Any]) -> tuple[list[dict], bool]:
        """Returns (content, is_error)."""
        t0 = time.monotonic()
        self.stats["model_tool_calls"] += 1
        try:
            handler = getattr(self, f"_t_{name}", None)
            if handler is None:
                return text(f"Unknown tool {name}."), True
            return handler(args or {}), False
        except Stopped as e:
            return text(f"STOPPED: {e} Do nothing else. Tell the user in one short sentence."), True
        except Exception as e:  # keep the loop alive, tell the model
            self.safety.log({"event": "tool_error", "tool": name, "error": repr(e)})
            return text(f"Error in {name}: {e}"), True
        finally:
            self.stats["tool_seconds"] += time.monotonic() - t0

    # ---- tools ------------------------------------------------------------
    def _t_look(self, a: dict) -> list[dict]:
        self.safety.check()
        return text(self.mac.snapshot(a.get("app"), a.get("query"), bool(a.get("include_menus"))))

    def _t_screenshot(self, a: dict) -> list[dict]:
        self.safety.check()
        data, w, h = self.mac.screenshot()
        note = (f"Screenshot {w}x{h}. To click something you see here, use act click with "
                f"in_screenshot=true and these pixel coordinates, plus a label.")
        mime = "image/png" if data.startswith("iVBOR") else "image/jpeg"
        return [{"type": "image", "data": data, "mimeType": mime}, {"type": "text", "text": note}]

    def _t_applescript(self, a: dict) -> list[dict]:
        self.safety.check()
        script, reason = a.get("script", ""), a.get("reason", "")
        if not self.safety.confirm(f"run AppleScript ({reason}):\n\n{script}"):
            return text("You said no. The script did not run.")
        self.safety.log({"event": "applescript", "script": script})
        return text(self.mac.run_applescript(script))

    def _t_shortcut(self, a: dict) -> list[dict]:
        self.safety.check()
        name = a.get("name", "")
        if name.lower() not in self.safety.trusted_shortcuts:
            if not self.safety.confirm(f'run your Shortcut "{name}"'):
                return text("You said no. The shortcut did not run.")
        self.safety.log({"event": "shortcut", "name": name})
        return text(self.mac.run_shortcut(name, a.get("input")))

    def _t_act(self, a: dict) -> list[dict]:
        steps = a.get("steps") or []
        lines: list[str] = []
        for i, step in enumerate(steps, 1):
            try:
                self.safety.check()
                result, ok = self._step(step)
            except Stopped:
                raise
            except KeyError as e:
                result, ok = f"unknown element {e}; call look again for fresh ids", False
            except Exception as e:
                result, ok = f"failed: {e}", False
            if ok:
                self.stats["actions"] += 1
            self.safety.log({"event": "step", "step": step, "result": result, "ok": ok})
            lines.append(f"{i}. {step.get('op')}: {result}")
            if not ok:
                skipped = len(steps) - i
                if skipped:
                    lines.append(f"Stopped here; {skipped} later step(s) not run.")
                break
        if a.get("look_after", True):
            time.sleep(0.15)  # let the UI settle
            lines.append("---")
            lines.append(self.mac.snapshot(None, a.get("query")))
        return text("\n".join(lines))

    SAFE_BUTTONS = ["not now", "later", "remind me later", "skip", "no thanks", "no, thanks", "maybe later",
                    "close", "dismiss", "cancel", "continue", "get started", "ok", "done", "got it"]

    def _dismiss_popups(self, rounds: int = 2) -> str:
        """Close welcome screens and first-run dialogs with their safest button, then look again once."""
        closed = []
        for _ in range(rounds):
            buttons = self.mac.popup_buttons()
            if not buttons:
                break
            by_label = {lbl.lower().strip(): (lbl, ref) for lbl, ref in buttons}
            pick = next((by_label[b] for b in self.SAFE_BUTTONS if b in by_label
                         and not self.safety.label_is_risky(by_label[b][0])), None)
            if pick is None:
                closed.append("a pop-up is open but has no safe button to close it; ask the user")
                break
            self.safety.check()
            self.mac.press_ref(pick[1])
            self.safety.log({"event": "dismissed_popup", "button": pick[0]})
            closed.append(f'closed a pop-up with "{pick[0]}"')
            time.sleep(0.3)
        return "; ".join(closed)

    def _ask(self, what: str, front: str) -> bool:
        """Confirm, then put the target app back in front and re-check the stop flag."""
        if not self.safety.confirm(what):
            return False
        if front:
            self.mac.activate(front)  # the dialog took focus
        self.safety.still_go()
        return True

    # One step. Returns (message, ok).
    def _step(self, s: dict) -> tuple[str, bool]:
        op = s.get("op")
        m = self.mac
        front = m.frontmost_app()
        if op in ("press", "focus"):
            el = m.elements[s["id"]]
            text_roles = ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox")
            if self.safety.label_is_risky(el.label if el.role in text_roles else f"{el.label} {el.value}"):
                if not self._ask(f'{op} "{el.label}" in {front}', front):
                    return f'you said no to "{el.label}"', False
            return (m.press if op == "press" else m.focus)(s["id"]), True
        if op == "type":
            if s.get("id"):
                el = m.elements[s["id"]]
                if el.secure:
                    return "refused: that is a password field. Ask the user to type it.", False
                m.focus(s["id"])
            if m.focused_is_secure():
                return "refused: the focused field is a password field. Ask the user to type it.", False
            txt = s.get("text", "")
            if self.safety.text_is_risky(txt, front):
                if not self._ask(f"type text with a line break in {front} (this may send or run it):\n{txt}",
                                 front):
                    return "you said no to typing that", False
            return m.type_text(txt), True
        if op == "key":
            from .safety import normalize_combo
            combo = s.get("combo", "")
            risky = self.safety.combo_is_risky(combo, front)
            if not risky and normalize_combo(combo) in ("enter", "space"):
                # Enter/Space act on whatever has focus: a Send button, a dialog's default, a web chat box.
                role, labels = m.focused_info()
                risky = (role in ("AXButton", "AXMenuItem", "AXLink") and self.safety.label_is_risky(labels)) \
                    or (role == "AXTextArea" and front.lower() in BROWSER_APPS and normalize_combo(combo) == "enter")
            if risky:
                if not self._ask(f"press {combo} in {front} (this may send, submit or delete)", front):
                    return f"you said no to {combo}", False
            return m.key(combo), True
        if op == "click" and s.get("id") and "x" not in s:
            s = {**s, "op": "press"}  # the model sometimes "clicks" an element id: treat it as press
            return self._step(s)
        if op == "click":
            x, y = float(s["x"]), float(s["y"])
            if s.get("in_screenshot"):
                x, y = x * m.last_shot_scale, y * m.last_shot_scale
            label = s.get("label") or "unlabeled spot"
            real = m.label_at(x, y)  # don't rely only on the model's own label
            if self.safety.label_is_risky(label) or self.safety.label_is_risky(real):
                if not self._ask(f'click "{real or label}" in {front}', front):
                    return f'you said no to "{real or label}"', False
            return m.click(x, y, s.get("button", "left"), int(s.get("count", 1))), True
        if op == "scroll":
            return m.scroll(int(s.get("dy", -5)), int(s.get("dx", 0))), True
        if op == "open_app":
            msg = m.open_app(s.get("name", ""))
            if msg.startswith("could not"):
                return msg, False
            time.sleep(0.4)  # first-run sheets appear a moment after launch
            closed = self._dismiss_popups()
            return msg + (f"; {closed}" if closed else ""), True
        if op == "dismiss_popup":
            return self._dismiss_popups() or "no pop-up found", True
        if op == "open_url":
            url = s.get("url", "")
            if urlparse(url).scheme not in ("http", "https"):
                return "refused: only http and https links", False
            return m.open_url(url), True
        if op == "wait":
            time.sleep(min(float(s.get("seconds", 0.5)), 5.0))
            return "waited", True
        return f"unknown op {op!r}", False
