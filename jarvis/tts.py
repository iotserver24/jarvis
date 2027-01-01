"""Piper text-to-speech (local) with interruptible playback and lifecycle callbacks."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path
from typing import Callable

from .config import Config

# guard: speak() while a previous speak is still playing would overlap
_play_lock = threading.Lock()


class Speaker:
    def __init__(
        self,
        cfg: Config,
        on_start: Callable[[], None] | None = None,
        on_end: Callable[[], None] | None = None,
    ):
        self.cfg = cfg
        self.on_start = on_start
        self.on_end = on_end
        self._voice = None
        self._proc: subprocess.Popen | None = None
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._gen = 0

    def _load_voice(self):
        if self._voice is None:
            from piper_tts import PiperVoice  # deferred: heavy

            models_dir = Path.home() / ".local" / "share" / "jarvis" / "voices"
            onnx = models_dir / f"{self.cfg.tts_voice}.onnx"
            if not onnx.exists():
                models_dir.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    [sys.executable, "-m", "piper_tts.download_voices",
                     self.cfg.tts_voice, "--data-dir", str(models_dir)],
                    check=True,
                )
            self._voice = PiperVoice.load(str(onnx))
        return self._voice

    def _terminate_proc(self) -> None:
        with self._state_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def stop(self) -> None:
        """Stop synthesis/playback promptly (target <100 ms)."""
        with self._state_lock:
            self._gen += 1
            self._stop_event.set()
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def speak(self, text: str) -> None:
        """Synthesize with Piper and play through PulseAudio/PipeWire."""
        if not text.strip() or not self.cfg.tts_enabled:
            return

        with self._state_lock:
            self._gen += 1
            my_gen = self._gen
            self._stop_event.set()  # preempt any previous utterance
            old_proc = self._proc
        if old_proc is not None and old_proc.poll() is None:
            try:
                old_proc.terminate()
            except Exception:
                pass

        my_stop = threading.Event()
        with self._state_lock:
            if self._gen != my_gen:
                return
            self._stop_event = my_stop

        def run():
            wav_path: str | None = None
            started_cb = False
            with _play_lock:
                if my_stop.is_set():
                    return
                try:
                    voice = self._load_voice()
                    if my_stop.is_set():
                        return
                    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                        wav_path = f.name
                    with wave.open(wav_path, "wb") as wav_file:
                        voice.synthesize_wav(text, wav_file)
                    if my_stop.is_set():
                        return
                    proc = subprocess.Popen(
                        ["paplay", wav_path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                    )
                    with self._state_lock:
                        if my_stop.is_set() or self._gen != my_gen:
                            proc.terminate()
                            return
                        self._proc = proc
                    if self.on_start:
                        started_cb = True
                        self.on_start()
                    while proc.poll() is None:
                        if my_stop.wait(0.025):
                            proc.terminate()
                            break
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    if not my_stop.is_set() and proc.returncode not in (0, None):
                        err = proc.stderr.read().decode(errors="replace")[:200] if proc.stderr else ""
                        print(f"[jarvis] paplay failed: {err}")
                except Exception as e:  # TTS must never kill the app
                    print(f"[jarvis] TTS error: {e}")
                finally:
                    with self._state_lock:
                        if self._gen == my_gen:
                            self._proc = None
                    if wav_path:
                        Path(wav_path).unlink(missing_ok=True)
                    with self._state_lock:
                        still_current = self._gen == my_gen
                    if self.on_end and still_current:
                        self.on_end()

        threading.Thread(target=run, daemon=True).start()
