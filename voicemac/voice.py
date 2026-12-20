"""Push-to-talk microphone, local speech-to-text, the stop hotkey, and spoken replies.

- Hold Right Option to talk, let go to send. (Change with --hold-key.)
- Tap Esc twice quickly to stop whatever the agent is doing.
- Speech-to-text runs on your Mac (Whisper), so no audio leaves the machine and it costs nothing.
"""
from __future__ import annotations

import atexit
import os
import queue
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
    """Mic start and stop run on their own daemon thread, never in the key listener's callbacks.

    CoreAudio has been seen to hang while stopping a stream. In a key callback that froze the
    listener (no more keys, no Esc-Esc) with the mic left open, and PortAudio's exit cleanup then
    hung on the same stream. So the callbacks only queue work, a stop that doesn't finish in time
    is reported, and a recording can't outlive MAX_SECONDS.
    """

    MAX_SECONDS = 60
    STOP_TIMEOUT_S = 3

    def __init__(self, transcriber: Transcriber, on_text: Callable[[str], None],
                 on_status: Callable[[str, str], None] | None = None) -> None:
        import sounddevice as sd
        self.sd = sd
        self.status = on_status or (lambda kind, msg: print(msg, flush=True))
        self.transcriber, self.on_text = transcriber, on_text
        self.frames: list = []
        self.stream = None
        self.timer: threading.Timer | None = None
        self.stuck = False
        self.jobs: queue.Queue = queue.Queue()
        threading.Thread(target=self._worker, name="voicemac-mic", daemon=True).start()

    def _worker(self) -> None:
        while True:
            job, done = self.jobs.get()
            try:
                job()
            except Exception as e:
                self.status("status", f"Microphone error: {e}")
            finally:
                done.set()

    def _submit(self, job: Callable[[], None]) -> threading.Event:
        done = threading.Event()
        self.jobs.put((job, done))
        return done

    def begin(self) -> None:
        if self.stuck:
            self.status("status", "The microphone is stuck. Press Ctrl+C and start voicemac again.")
            return
        self._submit(self._open)

    def end(self) -> None:
        if self.stuck:
            return
        done = self._submit(self._close)
        threading.Thread(target=self._watch, args=(done,), daemon=True).start()

    def _watch(self, done: threading.Event) -> None:
        if done.wait(self.STOP_TIMEOUT_S) or self.stuck:
            return
        self.stuck = True
        # sounddevice's exit handler (registered earlier, so it runs after this one) would hang
        # on the stuck stream: leave before it gets the chance.
        atexit.register(os._exit, 0)
        self.status("status", "The microphone got stuck. Press Ctrl+C and start voicemac again.")

    def _open(self) -> None:
        self.frames = []
        self.stream = self.sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                                          callback=lambda data, *_: self.frames.append(data.copy()))
        self.stream.start()
        self.timer = threading.Timer(self.MAX_SECONDS, self._too_long)
        self.timer.daemon = True
        self.timer.start()
        self.status("status", "Listening… let go to send")

    def _too_long(self) -> None:
        self.status("status", f"Stopped listening after {self.MAX_SECONDS} seconds")
        self.end()

    def _close(self) -> None:
        import numpy as np
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.stream is None:
            return
        stream, self.stream = self.stream, None
        stream.abort()  # drop, don't drain: we already have the frames
        stream.close()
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
