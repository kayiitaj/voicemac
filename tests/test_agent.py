"""Tests that run anywhere (no Mac, no network, no model calls).

    python -m unittest discover -s tests -v
"""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from voicemac.mac import FakeMac  # noqa: E402
from voicemac.safety import Safety, normalize_combo  # noqa: E402
from voicemac.tools import TOOL_SPECS, Toolbox  # noqa: E402


def make(confirm_answer=False):
    asked = []

    def confirm(what):
        asked.append(what)
        return confirm_answer

    tmp = Path(tempfile.mkdtemp())
    s = Safety(log_path=tmp / "actions.log", confirm_fn=confirm)
    mac = FakeMac()
    tb = Toolbox(mac, s)
    tb.call("look", {})
    return tb, mac, s, asked


def body(content):
    return "\n".join(b["text"] for b in content if b["type"] == "text")


class SafetyTests(unittest.TestCase):
    def test_risky_labels(self):
        for word in ["Send", "Buy now", "Place order", "Delete", "Move to Trash", "Post", "Pay"]:
            self.assertTrue(Safety.label_is_risky(word), word)
        for word in ["Subject", "Inbox", "New Message", "Sender name"]:
            self.assertFalse(Safety.label_is_risky(word), word)

    def test_combos(self):
        self.assertEqual(normalize_combo("Command+Return"), "cmd+enter")
        self.assertTrue(Safety.combo_is_risky("cmd+enter", "Safari"))
        self.assertTrue(Safety.combo_is_risky("enter", "Messages"))
        self.assertFalse(Safety.combo_is_risky("enter", "Safari"))
        self.assertFalse(Safety.combo_is_risky("cmd+t", "Safari"))


class ToolboxTests(unittest.TestCase):
    def test_batch_runs_in_order_and_returns_fresh_look(self):
        tb, mac, s, asked = make()
        out, err = tb.call("act", {"steps": [
            {"op": "press", "id": "e1"},
            {"op": "type", "id": "e3", "text": "Hello"},
            {"op": "key", "combo": "cmd+t"},
        ]})
        self.assertFalse(err)
        self.assertEqual(mac.actions[0], ("press", "e1"))
        self.assertIn(("type", "Hello"), mac.actions)
        self.assertIn("App: Mail", body(out))  # fresh look appended
        self.assertEqual(asked, [])

    def test_send_needs_confirmation_and_no_stops_the_batch(self):
        tb, mac, s, asked = make(confirm_answer=False)
        out, _ = tb.call("act", {"steps": [{"op": "press", "id": "e5"}, {"op": "key", "combo": "cmd+n"}]})
        self.assertEqual(len(asked), 1)
        self.assertIn("Send", asked[0])
        self.assertNotIn(("press", "e5"), mac.actions)
        self.assertNotIn(("key", "cmd+n"), mac.actions)
        self.assertIn("1 later step(s) not run", body(out))

    def test_send_goes_ahead_on_yes(self):
        tb, mac, s, asked = make(confirm_answer=True)
        tb.call("act", {"steps": [{"op": "press", "id": "e5"}]})
        self.assertIn(("press", "e5"), mac.actions)

    def test_password_field_is_refused(self):
        tb, mac, s, asked = make(confirm_answer=True)
        out, _ = tb.call("act", {"steps": [{"op": "type", "id": "e7", "text": "hunter2"}]})
        self.assertIn("password field", body(out))
        self.assertFalse(any(a[0] == "type" for a in mac.actions))

    def test_typing_into_focused_password_field_is_refused(self):
        tb, mac, s, asked = make()
        mac.focused_secure = True
        out, _ = tb.call("act", {"steps": [{"op": "type", "text": "secret"}]})
        self.assertIn("refused", body(out))

    def test_stop_halts_everything(self):
        tb, mac, s, asked = make()
        s.stop()
        out, err = tb.call("act", {"steps": [{"op": "press", "id": "e1"}]})
        self.assertTrue(err)
        self.assertIn("STOPPED", body(out))
        self.assertEqual(mac.actions, [])
        s.new_command()
        tb.call("act", {"steps": [{"op": "press", "id": "e1"}]})
        self.assertEqual(mac.actions, [("press", "e1")])

    def test_action_cap(self):
        tb, mac, s, asked = make()
        s.max_actions_per_command = 3
        s.new_command()
        out, err = tb.call("act", {"steps": [{"op": "wait", "seconds": 0}] * 6})
        self.assertTrue(err)
        self.assertIn("cap", body(out))

    def test_only_web_links(self):
        tb, mac, s, asked = make()
        out, _ = tb.call("act", {"steps": [{"op": "open_url", "url": "file:///etc/passwd"}]})
        self.assertIn("refused", body(out))
        tb.call("act", {"steps": [{"op": "open_url", "url": "https://mail.google.com"}]})
        self.assertIn(("open_url", "https://mail.google.com"), mac.actions)

    def test_applescript_always_asks(self):
        tb, mac, s, asked = make(confirm_answer=False)
        out, _ = tb.call("applescript", {"script": 'tell app "Finder" to empty trash', "reason": "x"})
        self.assertEqual(len(asked), 1)
        self.assertIn("did not run", body(out))
        self.assertEqual(mac.actions, [])

    def test_trusted_shortcut_skips_dialog(self):
        tb, mac, s, asked = make(confirm_answer=False)
        s.trusted_shortcuts.add("focus mode on")
        tb.call("shortcut", {"name": "Focus Mode On"})
        self.assertEqual(asked, [])
        self.assertIn(("shortcut", "Focus Mode On", None), mac.actions)

    def test_screenshot_click_is_scaled(self):
        tb, mac, s, asked = make()
        content, _ = tb.call("screenshot", {})
        self.assertEqual(content[0]["type"], "image")
        tb.call("act", {"steps": [{"op": "click", "x": 10, "y": 20, "label": "Inbox", "in_screenshot": True}],
                        "look_after": False})
        self.assertIn(("click", 20.0, 40.0, "left", 1), mac.actions)

    def test_click_on_an_id_becomes_press(self):
        tb, mac, s, asked = make(confirm_answer=False)
        out, _ = tb.call("act", {"steps": [{"op": "click", "id": "e5", "label": "Send button"}]})
        self.assertEqual(len(asked), 1)  # still asks before Send
        tb2, mac2, *_ = make()
        tb2.call("act", {"steps": [{"op": "click", "id": "e1"}]})
        self.assertIn(("press", "e1"), mac2.actions)

    def test_stale_id_is_reported(self):
        tb, mac, s, asked = make()
        out, _ = tb.call("act", {"steps": [{"op": "press", "id": "e99"}]})
        self.assertIn("look again", body(out))

    def test_newline_in_chat_app_asks(self):
        tb, mac, s, asked = make(confirm_answer=False)
        mac.app = "Messages"
        out, _ = tb.call("act", {"steps": [{"op": "type", "text": "on my way\n"}]})
        self.assertEqual(len(asked), 1)
        self.assertFalse(any(a[0] == "type" for a in mac.actions))
        tb.call("act", {"steps": [{"op": "type", "text": "on my way"}]})  # no newline: no question
        self.assertEqual(len(asked), 1)

    def test_enter_in_terminal_asks(self):
        tb, mac, s, asked = make(confirm_answer=False)
        mac.app = "Terminal"
        tb.call("act", {"steps": [{"op": "key", "combo": "return"}]})
        self.assertEqual(len(asked), 1)

    def test_enter_on_focused_send_button_asks(self):
        tb, mac, s, asked = make(confirm_answer=False)
        mac.focused = ("AXButton", "Send")
        tb.call("act", {"steps": [{"op": "key", "combo": "space"}]})
        self.assertEqual(len(asked), 1)
        self.assertNotIn(("key", "space"), mac.actions)

    def test_click_checks_the_real_element(self):
        tb, mac, s, asked = make(confirm_answer=False)
        mac.under_point = "Send | Compose window"
        tb.call("act", {"steps": [{"op": "click", "x": 5, "y": 5, "label": "harmless spot"}]})
        self.assertEqual(len(asked), 1)
        self.assertFalse(any(a[0] == "click" for a in mac.actions))

    def test_yes_refocuses_the_app(self):
        tb, mac, s, asked = make(confirm_answer=True)
        tb.call("act", {"steps": [{"op": "press", "id": "e5"}]})
        self.assertIn(("activate", "Mail"), mac.actions)

    def test_specs_are_valid_shapes(self):
        names = [t["name"] for t in TOOL_SPECS]
        self.assertEqual(names, ["look", "act", "screenshot", "applescript", "shortcut"])
        for t in TOOL_SPECS:
            self.assertEqual(t["input_schema"]["type"], "object")


class PopupAndPrefsTests(unittest.TestCase):
    def test_open_app_closes_welcome_sheet_with_safest_button(self):
        tb, mac, s, asked = make()
        mac.popups = [[("Continue", "ref-continue"), ("Turn On Sync", "ref-sync")], []]
        out, _ = tb.call("act", {"steps": [{"op": "open_app", "name": "Notes"}], "look_after": False})
        self.assertIn(("press_ref", "ref-continue"), mac.actions)
        self.assertIn('closed a pop-up with "Continue"', body(out))

    def test_prefers_not_now_and_never_presses_risky_buttons(self):
        tb, mac, s, asked = make()
        mac.popups = [[("Allow", "ref-allow"), ("Not Now", "ref-not-now")]]
        tb.call("act", {"steps": [{"op": "dismiss_popup"}], "look_after": False})
        self.assertIn(("press_ref", "ref-not-now"), mac.actions)
        mac.popups = [[("Allow", "ref-allow"), ("Delete", "ref-del")]]
        out, _ = tb.call("act", {"steps": [{"op": "dismiss_popup"}], "look_after": False})
        self.assertNotIn(("press_ref", "ref-allow"), mac.actions)
        self.assertIn("ask the user", body(out))

    def test_preferences_file_is_seeded_and_read(self):
        from voicemac import prefs
        d = Path(tempfile.mkdtemp())
        prefs.HOME_DIR, prefs.PREFS, prefs.CONFIG = d, d / "preferences.md", d / "config.json"
        prefs.ensure_files()
        self.assertEqual(prefs.prefs_text(), "")  # examples ship commented out
        prefs.PREFS.write_text(prefs.PREFS.read_text() + "- Use Chrome for the web.\n")
        text = prefs.prefs_text()
        self.assertIn("Use Chrome for the web", text)
        self.assertNotIn("#", text.splitlines()[0])
        self.assertEqual(prefs.config()["browser"], "")
        self.assertIn("Gmail", prefs.vocab())
        self.assertNotIn("Words:", prefs.prefs_text())

    def test_old_preferences_file_gets_words_line_once(self):
        from voicemac import prefs
        d = Path(tempfile.mkdtemp())
        prefs.HOME_DIR, prefs.PREFS, prefs.CONFIG = d, d / "preferences.md", d / "config.json"
        prefs.PREFS.write_text("- I use Chrome.\n")
        prefs.ensure_files()
        prefs.ensure_files()
        self.assertEqual(sum(l.startswith("Words:") for l in prefs.PREFS.read_text().splitlines()), 1)
        self.assertIn("I use Chrome", prefs.PREFS.read_text())

    def test_whisper_confidence(self):
        from voicemac.voice import _confident
        self.assertTrue(_confident([{"avg_logprob": -0.2}]))
        self.assertFalse(_confident([{"avg_logprob": -1.1}, {"avg_logprob": -0.6}]))
        self.assertTrue(_confident([]))


class PanelTests(unittest.TestCase):
    def test_readable_step_lines(self):
        from voicemac.tools import describe_call
        line = describe_call("act", {"steps": [{"op": "focus", "id": "e2", "label": "To field"},
                                                {"op": "type", "text": "hello"}, {"op": "key", "combo": "cmd+t"}]})
        self.assertEqual(line, 'Doing: focus To field, type "hello", key cmd+t')

    def test_writer_appends_json_lines(self):
        import json
        from voicemac.panel import PanelWriter
        path = str(Path(tempfile.mkdtemp()) / "panel.jsonl")
        w = PanelWriter(path)
        w("you", "open notes")
        w("reply", "Done.")
        with open(path) as f:
            rows = [json.loads(l) for l in f]
        self.assertEqual([r["kind"] for r in rows], ["you", "reply"])


class FastpathTests(unittest.TestCase):
    def test_simple_commands_skip_claude(self):
        from voicemac.fastpath import try_fastpath
        mac = FakeMac()
        self.assertEqual(try_fastpath("Open Safari.", mac), "Opened Safari.")
        self.assertIn(("open_app", "Safari"), mac.actions)
        self.assertIsNotNone(try_fastpath("open gmail", mac))
        self.assertIn(("open_url", "https://mail.google.com"), mac.actions)
        self.assertIsNotNone(try_fastpath("go to nytimes.com", mac))
        self.assertIn(("open_url", "https://nytimes.com"), mac.actions)
        self.assertIsNotNone(try_fastpath("new tab", mac))
        self.assertEqual(try_fastpath("open my calendar", mac), "Opened calendar.")
        self.assertIn(("open_url", "https://calendar.google.com"), mac.actions)
        self.assertIn(("key", "cmd+t"), mac.actions)

    def test_real_requests_go_to_claude(self):
        from voicemac.fastpath import try_fastpath
        mac = FakeMac()
        for cmd in ["reply to Dana and say thanks", "open the latest email from my landlord and summarize it",
                    "send Sam a text", "delete this file"]:
            self.assertIsNone(try_fastpath(cmd, mac), cmd)


class SdkBrainTests(unittest.TestCase):
    def setUp(self):
        try:
            import claude_agent_sdk  # noqa: F401
        except ImportError:
            self.skipTest("claude-agent-sdk not installed")

    def test_tool_handlers_route_to_toolbox(self):
        from voicemac.brain_sdk import make_tools
        tb, mac, s, asked = make()
        tools = {t.name: t for t in make_tools(tb)}
        self.assertEqual(set(tools), {"look", "act", "screenshot", "applescript", "shortcut"})
        res = asyncio.run(tools["act"].handler({"steps": [{"op": "press", "id": "e1"}]}))
        self.assertIn(("press", "e1"), mac.actions)
        self.assertNotIn("is_error", res)
        s.stop()
        res = asyncio.run(tools["look"].handler({}))
        self.assertTrue(res["is_error"])

    def test_broken_session_is_replaced(self):
        from voicemac.brain_sdk import SdkBrain
        tb, *_ = make()
        brain = SdkBrain(tb)

        class Broken:
            async def query(self, _):
                raise RuntimeError("JSON message exceeded maximum buffer size")

            async def disconnect(self):
                pass

        brain.client = Broken()
        with self.assertRaises(RuntimeError):
            asyncio.run(brain.run("update the workout event"))
        self.assertIsNone(brain.client)  # next command starts a fresh session

    def test_cli_flags_lock_it_down(self):
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
        from voicemac.brain_sdk import SdkBrain
        tb, *_ = make()
        opts = SdkBrain(tb)._options()
        opts.cli_path = "/bin/true"  # only building the command line, not running it
        cmd = SubprocessCLITransport(prompt="", options=opts)._build_command()
        joined = " ".join(cmd)
        self.assertIn("--tools=", joined)                       # no built-in tools
        self.assertIn("--permission-mode", joined)
        self.assertIn("dontAsk", joined)
        self.assertIn("mcp__mac__act", joined)
        self.assertIn("claude-haiku-5-5", joined)
        self.assertEqual(opts.max_buffer_size, 16 * 1024 * 1024)
        self.assertNotIn("ANTHROPIC_API_KEY", joined)


class ApiBrainTests(unittest.TestCase):
    def setUp(self):
        try:
            import anthropic  # noqa: F401
        except ImportError:
            self.skipTest("anthropic not installed")

    def test_loop_with_fake_client(self):
        from voicemac.brain_api import ApiBrain
        tb, mac, s, asked = make()
        usage = SimpleNamespace(input_tokens=1000, output_tokens=50, cache_read_input_tokens=0,
                                cache_creation_input_tokens=0)
        r1 = SimpleNamespace(stop_reason="tool_use", usage=usage, content=[
            SimpleNamespace(type="tool_use", id="t1", name="act",
                            input={"steps": [{"op": "press", "id": "e1"}]})])
        r2 = SimpleNamespace(stop_reason="end_turn", usage=usage, content=[
            SimpleNamespace(type="text", text="Opened a new message.")])
        sent = []

        class FakeMessages:
            def create(self, **kw):
                sent.append(kw)
                return [r1, r2][len(sent) - 1]

        brain = ApiBrain(tb, client=SimpleNamespace(messages=FakeMessages()), on_event=lambda *_: None)
        reply = asyncio.run(brain.run("start a new email"))
        self.assertEqual(reply, "Opened a new message.")
        self.assertIn(("press", "e1"), mac.actions)
        last = sent[1]["messages"][2]["content"][0]
        self.assertEqual(last["type"], "tool_result")
        self.assertEqual(last["tool_use_id"], "t1")
        self.assertEqual(sent[0]["model"], "claude-haiku-5-5")
        self.assertEqual(sent[0]["output_config"], {"effort": "low"})
        self.assertAlmostEqual(brain.cost_usd(), (2000 * 0.10 + 100 * 0.50) / 1e6)


if __name__ == "__main__":
    unittest.main()
