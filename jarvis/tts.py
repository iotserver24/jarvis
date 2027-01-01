"""Piper text-to-speech (local) with playback."""
from __future__ import annotations

import tempfile
import threading
import wave
from pathlib import Path

from .config import Config

# guard: speak() while a previous speak is still playing would overlap
_play_lock = threading.Lock()
_proc = None


class Speaker:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._voice = None

    def _load_voice(self):
        if self._voice is None:
            from piper_tts import PiperVoice  # deferred: heavy

            models_dir = Path.home() / ".local" / "share" / "jarvis" / "voices"
            onnx = models_dir / f"{self.cfg.tts_voice}.onnx"
            if not onnx.exists():
                models_dir.mkdir(parents=True, exist_ok=True)
                import subprocess
                import sys

                subprocess.run(
                    [sys.executable, "-m", "piper_tts.download_voices",
                     self.cfg.tts_voice, "--data-dir", str(models_dir)],
                    check=True,
                )
            self._voice = PiperVoice.load(str(onnx))
        return self._voice

    def speak(self, text: str) -> None:
        """Synthesize with Piper and play through PulseAudio/PipeWire."""
        if not text.strip() or not self.cfg.tts_enabled:
            return

        def run():
            with _play_lock:
                try:
                    voice = self._load_voice()
                    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                        wav_path = f.name
                    with wave.open(wav_path, "wb") as wav_file:
                        voice.synthesize_wav(text, wav_file)
                    import subprocess
                    proc = subprocess.run(
                        ["paplay", wav_path],
                        capture_output=True,
                    )
                    Path(wav_path).unlink(missing_ok=True)
                    if proc.returncode != 0:
                        print(f"[jarvis] paplay failed: {proc.stderr.decode()[:200]}")
                except Exception as e:  # TTS must never kill the app
                    print(f"[jarvis] TTS error: {e}")

        threading.Thread(target=run, daemon=True).start()
