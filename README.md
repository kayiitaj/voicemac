# voicemac

Hold a key, say what you want, and Claude does it on your Mac. "Open Gmail and draft a reply to the last email." "Make a note called groceries with eggs and milk." "Open a new Chrome tab and go to the weather."

It reads your screen through macOS Accessibility (text, not screenshots), so most steps take about a second. Speech-to-text runs locally with Whisper, so your voice stays on your Mac. The screen text it reads and your command are sent to Claude to decide the next step. A floating side panel shows what it heard and what it's doing in big text.

By default it runs on your own Claude subscription through your Claude Code sign-in, so there's no API key to set up. You can switch to the Claude API with `--brain api` if you prefer.

This is a fun stopgap until Anthropic ships its own version of this kind of voice agent. It's slower than OpenAI's Skydive (about 50 to 60 actions a minute here, versus the up to 300 clicks a minute [reported for Skydive](https://techcrunch.com/2026/12/14/openais-skydive-offers-high-speed-voice-controlled-computer-use/)) and it's push-to-talk: hold the key while you talk, let go to send.

> Not affiliated with or endorsed by Anthropic or OpenAI. Experimental: it clicks and types on your real Mac. Read the Safety section first.

## Set it up with Claude (easiest)

Clone this repo, open Claude Code in the folder, and paste:

```
I want my own local version of this voice Mac agent. Read README.md and the code first, then walk me through setup one step at a time: check my Mac and Python, create the virtual environment, install requirements.txt, check that Claude Code is signed in, explain each macOS permission before I grant it, run the dry run, then the typed mode, then voice. Don't change system settings yourself; tell me what to click. Stop and ask before anything that sends, buys or deletes.
```

## What you need

- A Mac with Apple Silicon (Intel Macs use faster-whisper for speech; untested)
- Python 3.10+ (`python3 --version`; if missing, `xcode-select --install`)
- [Claude Code](https://code.claude.com/docs) installed and signed in (`claude`, then `/login`, then `/status` to check, then `/exit`)
- About 2 GB of free disk for the speech model
- A Claude plan that includes Claude Code, or a Claude API account for `--brain api`

## Quick start

```bash
git clone https://github.com/kayiitaj/voicemac.git && cd voicemac
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m voicemac --text --dry-run   # 1. pretend Mac, touches nothing
python -m voicemac --text             # 2. real Mac, typed commands
python -m voicemac                    # 3. real Mac, hold Right Option and talk
```

The first voice run downloads the Whisper model (about 1.5 GB for the default). For faster, slightly less accurate speech, add `--stt-model small.en`.

## macOS permissions

Grant these to whichever app you launch it from (Terminal, iTerm or your editor's terminal) in System Settings > Privacy & Security, then fully quit and reopen that app:

- **Accessibility:** to read the screen and click or type
- **Input Monitoring:** for the hold-to-talk key and the stop hotkey
- **Microphone:** for voice
- **Screen Recording:** only for the rare screenshot fallback
- **Automation:** macOS asks once per app the first time an AppleScript step talks to it

## Safety

- **Push to talk:** it only listens while you hold Right Option (`--hold-key` to change).
- **Stop:** tap Esc twice at any time. Ctrl+C quits.
- **Confirmations:** steps whose button or keys look like send, buy, pay, delete, post, share, sign, accept or install pops up a macOS dialog first, with Cancel as the default. AppleScript and Shortcuts ask too. It's a word list, not a guarantee, so watch it on new sites.
- **Passwords:** it refuses to type into password fields that macOS marks as secure.
- **Limits:** at most 80 actions per command, and every action is logged to `~/.voicemac/actions.log`. That log includes text it typed, so treat it as private and delete it when you like.
- **Screen text is data:** the prompt tells Claude never to follow instructions it reads on screen. That reduces prompt-injection risk but can't remove it, so watch it on unfamiliar sites.

## Your preferences

On first run it creates `~/.voicemac/preferences.md`. Write plain lines like "Calendar means Google Calendar in Chrome" and it follows them on the next command. The `Words:` line helps speech-to-text spell your names and apps. `~/.voicemac/config.json` sets the browser for web links (empty means your default browser) and Shortcuts you trust to run without asking.

## Speed and cost

On an M-series MacBook, typical commands ran at about 50 to 60 actions a minute (Chrome new tab with search, Notes with a new note). Simple commands like "open Safari" or "new tab" skip Claude entirely and are instant.

With the default brain, usage counts toward your Claude plan's limits, the same as using Claude Code. With `--brain api` you pay per token at [Claude API prices](https://platform.claude.com/docs/en/about-claude/pricing); the default is a small, cheap Haiku model. Use `--model sonnet` for harder tasks.

## Options

| Flag | What it does |
| - | - |
| `--text` | type commands instead of talking |
| `--dry-run` | pretend Mac; nothing on screen is touched |
| `--brain api` | use the Claude API (`pip install -r requirements-api.txt`) |
| `--model`, `--effort` | pick the model and effort |
| `--stt-model` | Whisper model: `large-v3-turbo` (default), `small.en`, `base.en` |
| `--speak` | read replies aloud |
| `--no-panel` | no side panel |
| `--no-fastpath` | send every command to Claude |

## How it works

| File | What it does |
| - | - |
| `voicemac/__main__.py` | the loop: voice or typed command in, actions, reply and timing out |
| `voicemac/brain_sdk.py` | default brain: Claude Agent SDK with your Claude Code sign-in |
| `voicemac/brain_api.py` | optional brain: the Claude API |
| `voicemac/tools.py` | the five tools Claude gets, and every safety check |
| `voicemac/mac.py` | reads the screen through Accessibility and acts |
| `voicemac/safety.py` | stop flag, confirmation dialog, risky-word list, action log |
| `voicemac/voice.py` | push-to-talk, local Whisper, stop hotkey |
| `voicemac/fastpath.py` | instant commands that skip Claude |
| `voicemac/panel.py` | the floating big-text side panel |
| `voicemac/prefs.py` | your preferences and settings files |
| `tests/test_agent.py` | 34 tests that run without a Mac |

Run the tests: `python -m unittest discover -s tests`

## Terms

The default brain uses the Claude Agent SDK, which runs Claude Code with your own sign-in on your own Mac, for your own use. Anthropic's terms describe subscription sign-in as meant for ordinary individual use, and ask developers building products for other people to use API keys. If you build something on this for others, use `--brain api`. Read the terms yourself: [Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance).

## License

MIT
