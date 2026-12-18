"""Run it:  python -m voicemac            (voice, subscription brain, real Mac)
           python -m voicemac --text     (type commands instead of talking)
           python -m voicemac --dry-run  (pretend Mac: nothing on your screen is touched)
           python -m voicemac --brain api  (use your Claude API account instead)
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time

import os

from .fastpath import try_fastpath
from .prefs import ensure_files, prefs_text, vocab, PREFS
from .safety import Safety
from .tools import Toolbox

BANNER = """
voicemac is running with: {brain}, model {model}
  Hold {hold} to talk, let go to send.{text_hint}
  STOP: tap Esc twice, or press Ctrl+C here.
  Sends, buys, deletes, AppleScript and Shortcuts ask you in a pop-up first. Cancel is the default.
  Every action is logged to ~/.voicemac/actions.log
"""


def parse() -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="voicemac")
    p.add_argument("--brain", choices=["max", "api"], default="max",
                   help="max = your own Claude subscription via the Claude Agent SDK (default); api = your Claude API account")
    p.add_argument("--model", default="claude-haiku-5-5",
                   help="claude-haiku-5-5 (fastest, default), claude-sonnet-5-5, or claude-opus-5-5")
    p.add_argument("--effort", default="low", choices=["low", "medium", "high"])
    p.add_argument("--text", action="store_true", help="type commands instead of speaking")
    p.add_argument("--dry-run", action="store_true", help="use a pretend Mac; touches nothing")
    p.add_argument("--hold-key", default="alt_r", help="push-to-talk key name from pynput (default alt_r)")
    p.add_argument("--stt-model", default="large-v3-turbo",
                   help="Whisper model: large-v3-turbo (default, most accurate), small.en, base.en (fastest)")
    p.add_argument("--speak", action="store_true", help="read replies aloud (off by default)")
    p.add_argument("--no-fastpath", action="store_true", help="send every command to Claude")
    p.add_argument("--no-panel", action="store_true", help="don't show the floating side panel")
    return p.parse_args()


async def main() -> None:
    args = parse()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str] = asyncio.Queue()
    ensure_files()
    safety = Safety()

    if args.dry_run:
        from .mac import FakeMac
        mac = FakeMac()
        def dry_confirm(what: str) -> bool:
            print(f"\n[dry run] would ask you: {what}  -> answered No", flush=True)
            return False
        safety.confirm_fn = dry_confirm
    else:
        from .mac import RealMac
        mac = RealMac()
    toolbox = Toolbox(mac, safety)

    panel = None
    if sys.platform == "darwin" and not args.no_panel:
        from .panel import PanelWriter
        panel = PanelWriter(os.path.expanduser("~/.voicemac/panel.jsonl"))
        try:
            panel.start()
        except Exception as e:
            print(f"(Side panel unavailable: {e})")
            panel = None

    def show(kind: str, text: str) -> None:
        prefix = {"you": "\n[working] ", "reply": "claude> ", "step": "  ", "stats": "  "}.get(kind, "")
        print(prefix + text, flush=True)
        if panel:
            panel(kind, text)

    def event(line: str) -> None:
        show("step", line)

    if args.brain == "max":
        # Make sure the subscription brain can't quietly fall back to API billing.
        for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            if os.environ.pop(var, None):
                print(f"(Ignoring {var} so this runs on your Claude subscription, not API billing.)")

    if args.brain == "api":
        from .brain_api import ApiBrain
        brain = ApiBrain(toolbox, args.model, args.effort, event)
    else:
        from .brain_sdk import SdkBrain
        brain = SdkBrain(toolbox, args.model, args.effort, event)

    from .voice import Speaker
    speaker = Speaker(enabled=args.speak and sys.platform == "darwin")

    def stop() -> None:
        safety.stop()
        speaker.stop()
        show("status", "STOP: stopping now")
        asyncio.run_coroutine_threadsafe(brain.interrupt(), loop)

    def submit(text: str) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, text)

    hotkeys = None
    try:
        from .voice import Hotkeys
        if args.text:
            hotkeys = Hotkeys(None, None, stop)
        else:
            from .voice import PushToTalk, Transcriber
            print("Loading speech-to-text (the first run downloads the model, about 1.6 GB)…", flush=True)
            stt = Transcriber(args.stt_model, vocab)
            stt.warm_up()
            ptt = PushToTalk(stt, submit, show)
            hotkeys = Hotkeys(ptt.begin, ptt.end, stop, args.hold_key)
        hotkeys.start()
    except Exception as e:  # pynput missing or no Input Monitoring permission
        if not args.text:
            raise
        print(f"(Global stop hotkey unavailable: {e}. Use Ctrl+C to stop.)")

    show("status", "Starting Claude…")
    await brain.start()
    show("status", "Ready. " + ("Type in Terminal." if args.text else f"Hold {args.hold_key} to talk.")
         + (" (dry run: pretend Mac)" if args.dry_run else ""))
    print(f"  Your preferences: {PREFS} (edit any time)")
    print(BANNER.format(brain=brain.name, model=args.model, hold=args.hold_key,
                        text_hint="\n  Text mode: type a command and press Enter." if args.text else ""))

    if args.text:
        import threading

        def read_lines() -> None:  # a daemon thread, so Ctrl+C quits at once
            while True:
                try:
                    line = input("you> ")
                except (EOFError, KeyboardInterrupt):
                    return
                if line.strip():
                    submit(line.strip())
        threading.Thread(target=read_lines, daemon=True).start()

    try:
        while True:
            command = await queue.get()
            safety.new_command()
            before = dict(toolbox.stats)
            t0 = time.monotonic()
            spoken = not args.text
            unsure = command.endswith(" [UNSURE]")
            command = command.removesuffix(" [UNSURE]")
            show("you", command + ("  (not sure I heard right)" if unsure else ""))
            try:
                reply = None if args.no_fastpath else try_fastpath(command, mac)
                if reply is not None:
                    safety.log({"event": "fastpath", "command": command})
                else:
                    # Read the screen now and send it with the command: saves Claude one round trip.
                    screen, _ = toolbox.call("look", {})
                    note = ("\n\n[Dry run: this is a pretend Mac and nothing real happens. In your reply, say it "
                            "was a dry run and that nothing on the screen was changed.]") if args.dry_run else ""
                    if spoken:
                        note += ("\n\n[This request came from speech-to-text and may have wrong words. If it "
                                 "doesn't read as a clear request, do nothing and reply with your best guess of "
                                 "what was meant, asking the user to confirm.]")
                    if unsure:
                        note += ("\n\n[Speech-to-text was NOT confident about this one. Do nothing yet: reply "
                                 "with your best guess and ask the user to confirm.]")
                    prefs = prefs_text()
                    pref_block = f"\n\n[The user's preferences]\n{prefs}" if prefs else ""
                    reply = await brain.run(
                        f"{command}{note}{pref_block}\n\n[Current screen]\n{screen[0]['text']}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                reply = f"Something went wrong: {e or repr(e)}"
            secs = time.monotonic() - t0
            acts = toolbox.stats["actions"] - before["actions"]
            calls = toolbox.stats["model_tool_calls"] - before["model_tool_calls"]
            rate = acts / secs * 60 if secs > 0 else 0
            show("reply", reply)
            show("stats", f"{secs:.1f}s | {calls} tool calls | {acts} actions | {rate:.0f} actions/min")
            if hasattr(brain, "cost_usd"):
                print(f"[API cost so far (estimate): ${brain.cost_usd():.4f}]")
            safety.log({"event": "command_done", "command": command, "seconds": round(secs, 2),
                        "actions": acts, "tool_calls": calls})
            speaker.say(reply)
    finally:
        await brain.close()
        if panel:
            panel.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBye.")
