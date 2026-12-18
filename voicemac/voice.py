"""Push-to-talk microphone, local speech-to-text, the stop hotkey, and spoken replies.

- Hold Right Option to talk, let go to send. (Change with --hold-key.)
- Tap Esc twice quickly to stop whatever the agent is doing.
- Speech-to-text runs on your Mac (Whisper), so no audio leaves the machine and it costs nothing.
"""
from __future__ import annotations

import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from . import mac as macmod

SAMPLE_RATE = 16000


class Transcriber:
    """Local Whisper. Prefers mlx-whisper (Apple Silicon), falls back to faster-whisper."""

    # Whisper often "hears" these in silence.
    JUNK = {"", "you", "thank you", "thanks for watching", "bye"}

    MLX_REPOS = {
        "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",  # most accurate fast option (default)
        "small.en": "mlx-community/whisper-small.en-mlx",
        "base.en": "mlx-community/whisper-base.en-mlx",
        "tiny.en": "mlx-community/whisper-tiny.en-mlx",
    }

    def __init__(self, model: str = "large-v3-turbo", vocab: Callable[[], str] | None = None) -> None:
        # MLX keeps GPU state per thread, so every call runs on this one worker thread.
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.vocab = vocab or (lambda: "")
        self.backend = None
        self.last_confident = True
        try:
            import mlx_whisper  # noqa: F401
            self.backend = "mlx"
            self.repo = self.MLX_REPOS.get(model, model)  # a short name or a full Hugging Face repo
        except ImportError:
            from faster_whisper import WhisperModel
            self.backend = "faster"
            self.fw = WhisperModel(model, compute_type="int8")

    def warm_up(self) -> None:
        import numpy as np
        self.transcribe(np.zeros(SAMPLE_RATE // 2, dtype="float32"))

    def transcribe(self, audio) -> str:
        text, confident = self.pool.submit(self._transcribe, audio).result()
        self.last_confident = confident
        return "" if text.lower().strip(" .!?") in self.JUNK else text

    def _transcribe(self, audio) -> tuple[str, bool]:
        # The prompt nudges Whisper toward words you actually say (apps, names), from preferences.md.
        prompt = self.vocab() or None
        if self.backend == "mlx":
            import mlx_whisper
            out = mlx_whisper.transcribe(audio, path_or_hf_repo=self.repo, language="en",
                                         condition_on_previous_text=False, initial_prompt=prompt)
            segs = out.get("segments") or []
            return (out.get("text") or "").strip(), _confident(segs)
        segments, _ = self.fw.transcribe(audio, language="en", beam_size=5, vad_filter=True,
                                         condition_on_previous_text=False, initial_prompt=prompt)
        segs = list(segments)
        text = " ".join(s.text.strip() for s in segs).strip()
        return text, _confident([{"avg_logprob": s.avg_logprob} for s in segs])


def _confident(segments) -> bool:
    """Whisper's own average log-probability: below about -0.7 the words are often wrong."""
    probs = [s.get("avg_logprob") for s in segments if s.get("avg_logprob") is not None]
    return not probs or (sum(probs) / len(probs)) > -0.7


class Hotkeys:
    """Global key listener (needs Input Monitoring permission for your terminal app)."""

    def __init__(self, on_talk_start: Callable[[], None] | None, on_talk_end: Callable[[], None] | None,
                 on_stop: Callable[[], None], hold_key: str = "alt_r") -> None:
        from pynput import keyboard
        self.kb = keyboard
        self.hold = getattr(keyboard.Key, hold_key)
        self.on_talk_start, self.on_talk_end, self.on_stop = on_talk_start, on_talk_end, on_stop
        self._held = False
        self._last_esc = 0.0
        self.listener = keyboard.Listener(on_press=self._press, on_release=self._release)

    def start(self) -> None:
        self.listener.start()

    def _press(self, key) -> None:
        if key == self.kb.Key.esc:
            now = time.monotonic()
            if now - macmod.LAST_SYNTHETIC_ESC[0] < 0.5:
                return  # that Esc came from the agent itself, not from you
            if now - self._last_esc < 0.6:
                self.on_stop()
            self._last_esc = now
        elif key == self.hold and not self._held and self.on_talk_start:
            self._held = True
            self.on_talk_start()

    def _release(self, key) -> None:
        if key == self.hold and self._held:
            self._held = False
            if self.on_talk_end:
                self.on_talk_end()


class PushToTalk:
    def __init__(self, transcriber: Transcriber, on_text: Callable[[str], None],
                 on_status: Callable[[str, str], None] | None = None) -> None:
        import sounddevice as sd
        self.sd = sd
        self.status = on_status or (lambda kind, msg: print(msg, flush=True))
        self.transcriber, self.on_text = transcriber, on_text
        self.frames: list = []
        self.stream = None
        self.lock = threading.Lock()

    def begin(self) -> None:
        with self.lock:
            self.frames = []
            self.stream = self.sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                                              callback=lambda data, *_: self.frames.append(data.copy()))
            self.stream.start()
        self.status("status", "Listening… let go to send")

    def end(self) -> None:
        import numpy as np
        with self.lock:
            if self.stream is None:
                return
            self.stream.stop()
            self.stream.close()
            self.stream = None
            frames = self.frames
        if not frames:
            return
        audio = np.concatenate(frames)[:, 0]
        if len(audio) < SAMPLE_RATE * 0.3:  # under 0.3 s: probably a stray tap
            return
        if float(np.sqrt(np.mean(audio ** 2))) < 0.005:  # silence
            self.status("status", "Didn't hear anything")
            return
        threading.Thread(target=self._finish, args=(audio,), daemon=True).start()

    def _finish(self, audio) -> None:
        t0 = time.monotonic()
        text = self.transcriber.transcribe(audio)
        unsure = "" if self.transcriber.last_confident else ", not sure I heard right"
        self.status("stats", f"heard in {time.monotonic() - t0:.1f}s{unsure}")
        if text:
            self.on_text(text if self.transcriber.last_confident else f"{text} [UNSURE]")


class Speaker:
    def __init__(self, enabled: bool = True, rate: int = 220) -> None:
        self.enabled, self.rate = enabled, rate
        self.proc: subprocess.Popen | None = None

    def say(self, text: str) -> None:
        self.stop()
        if self.enabled and text:
            self.proc = subprocess.Popen(["say", "-r", str(self.rate), "--", text])

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
