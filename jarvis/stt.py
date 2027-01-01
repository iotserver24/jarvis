"""TinyASR speech-to-text (local) with microphone capture."""
from __future__ import annotations

import queue
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Callable

import numpy as np
import sounddevice as sd

from .config import Config

SAMPLE_RATE = 16000
LEAD_IN_SECONDS = 0.25  # recorded before the trigger so word onsets survive


def _join_words(words) -> str:
    """Format TinyASR Word tuples cleanly (respecting w.join if present)."""
    parts: list[str] = []
    for w in words:
        txt = str(getattr(w, "text", w))
        if not txt:
            continue
        if parts and not getattr(w, "join", False):
            parts.append(" ")
        parts.append(txt)
    return "".join(parts).strip()


class TranscriptionResult:
    def __init__(self, text: str):
        self.text = text.strip()

    @property
    def ok(self) -> bool:
        return bool(self.text)


class SpeechRecognizer:
    """Push-to-talk recorder + TinyASR transcriber.

    The STT model family id comes from config (e.g. 'en-es-it-pt' covers
    English; see `tinyasr` MODEL_IDS). Records until stop_event is set, then
    runs full-context transcription — push-to-talk makes end-of-turn
    implicit, so the streaming API is unnecessary here.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._model = None
        self._lock = threading.Lock()

    def _load_model(self):
        with self._lock:
            if self._model is None:
                from tinyasr import Model  # deferred: heavy

                self._model = Model(
                    self.cfg.stt_model, threads=self.cfg.stt_threads
                )
            return self._model

    def record_and_transcribe(
        self,
        stop_event: threading.Event,
        on_chunk: Callable[[float], None] | None = None,
        on_level: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TranscriptionResult:
        """Record the mic until stop_event is set, then transcribe.

        on_chunk(rms) is called per ~100 ms chunk during recording for live UI
        amplitude pulsing. on_level(rms) is called once at the end with overall RMS.
        If cancel_event is set, recording stops and returns empty without transcribing.
        """
        frames: list[np.ndarray] = []
        q: queue.Queue[np.ndarray] = queue.Queue()

        def callback(indata, _frames, _time, _status):
            q.put(indata.copy())

        def should_stop() -> bool:
            return stop_event.is_set() or (cancel_event is not None and cancel_event.is_set())

        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            device=self.cfg.mic_device,
            blocksize=int(SAMPLE_RATE * 0.1),
            callback=callback,
        ):
            # keep a short lead-in so the first word is not clipped
            lead_chunks = max(1, int(LEAD_IN_SECONDS / 0.1))
            while len(frames) < lead_chunks and not should_stop():
                try:
                    chunk = q.get(timeout=0.1).reshape(-1)
                    frames.append(chunk)
                    if on_chunk and chunk.size:
                        on_chunk(float(np.sqrt(np.mean(chunk**2))))
                except queue.Empty:
                    pass
            while not should_stop():
                try:
                    chunk = q.get(timeout=0.1).reshape(-1)
                    frames.append(chunk)
                    if on_chunk and chunk.size:
                        on_chunk(float(np.sqrt(np.mean(chunk**2))))
                except queue.Empty:
                    pass

        if cancel_event is not None and cancel_event.is_set():
            return TranscriptionResult("")

        while True:  # drain anything still queued
            try:
                frames.append(q.get_nowait().reshape(-1))
            except queue.Empty:
                break

        audio = np.concatenate(frames) if frames else np.zeros(0, np.float32)
        if audio.size < SAMPLE_RATE // 4:
            return TranscriptionResult("")

        if on_level:
            on_level(float(np.sqrt(np.mean(audio**2))))

        if cancel_event is not None and cancel_event.is_set():
            return TranscriptionResult("")

        # tinyasr wants a file path (or int16 stream); write a temp wav
        pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            wav_path = f.name
        try:
            with wave.open(wav_path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(SAMPLE_RATE)
                w.writeframes(pcm.tobytes())
            model = self._load_model()
            result = model.transcribe(wav_path, language=self.cfg.stt_language)
            if cancel_event is not None and cancel_event.is_set():
                return TranscriptionResult("")
            return TranscriptionResult(result.text)
        finally:
            Path(wav_path).unlink(missing_ok=True)

    def stream_utterance(
        self,
        stop_event: threading.Event,
        on_chunk: Callable[[float], None] | None = None,
        on_partial: Callable[[str], None] | None = None,
        silence_commit_sec: float = 1.6,
        max_session_sec: float = 240.0,
    ) -> TranscriptionResult:
        """Continuously stream mic audio into TinyASR with auto end-of-turn detection.

        Returns immediately when TinyASR emits Commit (VAD end-of-turn), or on
        silence_commit_sec fallback after partial speech, or empty on stop_event
        / max_session_sec recycle.
        """
        model = self._load_model()
        q: queue.Queue[np.ndarray] = queue.Queue()

        def callback(indata, _frames, _time, _status):
            q.put(indata.copy())

        last_partial = ""
        last_speech_time = 0.0
        started = time.monotonic()

        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            device=self.cfg.mic_device,
            blocksize=int(SAMPLE_RATE * 0.1),
            callback=callback,
        ):
            with model.stream(language=self.cfg.stt_language) as stream:
                while not stop_event.is_set():
                    if time.monotonic() - started >= max_session_sec:
                        break
                    try:
                        chunk = q.get(timeout=0.1).reshape(-1)
                    except queue.Empty:
                        if last_partial and (time.monotonic() - last_speech_time) >= silence_commit_sec:
                            break
                        continue
                    if not chunk.size:
                        continue
                    # Remove DC offset (ALC256/PipeWire ALSA wakeup thump hits +1.0 briefly).
                    chunk = chunk - float(np.mean(chunk))
                    rms = float(np.sqrt(np.mean(chunk**2)))
                    if time.monotonic() - started < 0.25:
                        continue
                    if on_chunk:
                        on_chunk(rms)
                    if rms >= 0.015:
                        last_speech_time = time.monotonic()

                    pcm = (np.clip(chunk, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                    events = stream.push(pcm)
                    for ev in events:
                        kind = type(ev).__name__
                        if kind == "Partial":
                            words = tuple(getattr(ev, "open", ())) + tuple(getattr(ev, "tail", ()))
                            txt = _join_words(words)
                            if txt and txt != last_partial:
                                last_partial = txt
                                last_speech_time = time.monotonic()
                                if on_partial:
                                    on_partial(txt)
                        elif kind == "Commit":
                            txt = _join_words(tuple(getattr(ev, "words", ())))
                            if txt:
                                return TranscriptionResult(txt)

                    if last_partial and last_speech_time and (time.monotonic() - last_speech_time) >= silence_commit_sec:
                        # Flush final commit cleanly from TinyASR
                        for ev in stream.finish():
                            if type(ev).__name__ == "Commit":
                                txt = _join_words(tuple(getattr(ev, "words", ())))
                                if txt:
                                    return TranscriptionResult(txt)
                        return TranscriptionResult(last_partial)

                if stop_event.is_set():
                    return TranscriptionResult("")
                for ev in stream.finish():
                    if type(ev).__name__ == "Commit":
                        txt = _join_words(tuple(getattr(ev, "words", ())))
                        if txt:
                            return TranscriptionResult(txt)
        return TranscriptionResult(last_partial if not stop_event.is_set() else "")
