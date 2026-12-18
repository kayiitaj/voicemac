"""A floating side panel with big text, so you don't have to watch Terminal.

Runs as its own little process (macOS wants windows on a main thread, and the agent's main
thread is busy). The agent appends JSON lines to a file; this panel shows them.
It never takes focus, so the agent keeps working on the app you were in.

    python -m voicemac.panel ~/.voicemac/panel.jsonl <parent pid>
"""
from __future__ import annotations

import json
import os
import sys

STYLES = {  # kind: (font size, bold, (r, g, b))
    "you": (22, True, (1.0, 1.0, 1.0)),
    "heard": (22, True, (1.0, 1.0, 1.0)),
    "step": (15, False, (0.62, 0.66, 0.72)),
    "reply": (22, False, (0.56, 0.85, 0.65)),
    "stats": (13, False, (0.55, 0.55, 0.55)),
    "status": (16, False, (0.98, 0.76, 0.35)),
}
MAX_CHARS = 12000


def main(path: str, parent_pid: int) -> None:
    from AppKit import (NSApplication, NSColor, NSFont, NSFontAttributeName,
                        NSForegroundColorAttributeName, NSPanel, NSScreen, NSScrollView,
                        NSTextView)
    from Foundation import NSAttributedString, NSMakeRect, NSObject, NSTimer
    from PyObjCTools import AppHelper

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(1)  # accessory: no Dock icon, never steals focus

    vis = NSScreen.mainScreen().visibleFrame()
    w, h = 440, min(620, vis.size.height - 40)
    x = vis.origin.x + vis.size.width - w - 12
    y = vis.origin.y + vis.size.height - h - 12
    # titled | closable | resizable | utility | non-activating
    style = 1 | 2 | 8 | 16 | 128
    panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(x, y, w, h), style, 2, False)
    panel.setTitle_("voicemac")
    panel.setLevel_(3)                      # floats above normal windows
    panel.setFloatingPanel_(True)
    panel.setHidesOnDeactivate_(False)
    panel.setBecomesKeyOnlyIfNeeded_(True)
    panel.setCollectionBehavior_(1 | 256)   # all Spaces, and beside full-screen apps
    panel.setAlphaValue_(0.96)

    scroll = NSScrollView.alloc().initWithFrame_(panel.contentView().bounds())
    scroll.setHasVerticalScroller_(True)
    scroll.setAutoresizingMask_(2 | 16)     # width and height follow the panel
    text = NSTextView.alloc().initWithFrame_(scroll.contentView().bounds())
    text.setMinSize_((0, h))
    text.setMaxSize_((1e7, 1e7))
    text.setVerticallyResizable_(True)
    text.setHorizontallyResizable_(False)
    text.textContainer().setWidthTracksTextView_(True)
    text.setEditable_(False)
    text.setSelectable_(True)
    text.setAutoresizingMask_(2)
    text.setBackgroundColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(0.11, 0.12, 0.14, 1.0))
    text.setTextContainerInset_((12, 12))
    scroll.setDocumentView_(text)
    panel.contentView().addSubview_(scroll)
    panel.orderFrontRegardless()

    def attrs(kind: str):
        size, bold, (r, g, b) = STYLES.get(kind, STYLES["step"])
        font = NSFont.boldSystemFontOfSize_(size) if bold else NSFont.systemFontOfSize_(size)
        color = NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 1.0)
        return {NSFontAttributeName: font, NSForegroundColorAttributeName: color}

    state = {"pos": 0}

    class Ticker(NSObject):
        def tick_(self, _timer):
            if os.getppid() != parent_pid:   # the agent quit: close too
                app.terminate_(None)
                return
            try:
                with open(path, "r", encoding="utf-8") as f:
                    f.seek(state["pos"])
                    lines = f.readlines()
                    state["pos"] = f.tell()
            except OSError:
                return
            if not lines:
                return
            store = text.textStorage()
            for line in lines:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind, msg = ev.get("kind", "step"), str(ev.get("text", ""))
                prefix = {"you": "\n", "heard": "\n"}.get(kind, "")
                store.appendAttributedString_(
                    NSAttributedString.alloc().initWithString_attributes_(prefix + msg + "\n", attrs(kind)))
            n = store.length()
            if n > MAX_CHARS:
                store.deleteCharactersInRange_((0, n - MAX_CHARS))
            text.scrollRangeToVisible_((store.length(), 0))

    ticker = Ticker.alloc().init()
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(0.2, ticker, "tick:", None, True)
    AppHelper.runEventLoop()


class PanelWriter:
    """Used by the agent: append events for the panel to show."""

    def __init__(self, path: str) -> None:
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()  # fresh panel each run
        self.proc = None

    def start(self) -> None:
        import subprocess
        self.proc = subprocess.Popen([sys.executable, "-m", "voicemac.panel", self.path, str(os.getpid())])

    def __call__(self, kind: str, text: str) -> None:
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"kind": kind, "text": text}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]))
