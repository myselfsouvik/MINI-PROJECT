"""
Sound: how loud a camera's surroundings are, and barking.

Three places the sound can come from, all cut into 0.25-second windows:

    FileAudio    the sound track of a video file, kept in step with the picture
                 (decoded once with ffmpeg; the imageio-ffmpeg package brings it)
    MicAudio     this computer's microphone (sounddevice package), given to the
                 first webcam that is watched
    PushAudio    a phone's microphone: the /phone page measures the windows in the
                 browser and sends only the numbers, never the sound itself

For every window we measure

    level   loudness in dBFS (0 = the loudest possible, -60 = very quiet)
    zcr     zero-crossing rate: how often the wave crosses zero; higher = harsher,
            noisier sound (shown for information)

Barking (``BarkDetector``) is a transparent rule, not a trained model:

    noise floor   the usual quiet level of the place: 20th percentile of the last 10 s
                  (short bursts don't move it; a place that stays louder does)
    loud          a window at least MARGIN_DB above the noise floor (and above MIN_DB)
    bark          a quiet -> loud change (one burst). A long loud noise, like a horn
                  or traffic, counts once, not once per window
    barking       at least ``bark_count`` barks within BARK_WINDOW seconds: raises a
                  "barking" alert (then waits ALERT_COOLDOWN before the next one)

It hears any short loud bursts (shouts, claps), so a barking alert means "loud
repeated sounds while dogs are around", and the photo and clip let a person check.
"""

from __future__ import annotations

import math
import queue
import shutil
import subprocess
import threading
from collections import deque
from dataclasses import dataclass

import numpy as np

SAMPLE_RATE = 16000
WINDOW = 0.25                 # seconds per measurement
WINDOW_SAMPLES = int(SAMPLE_RATE * WINDOW)
FLOOR_SECONDS = 10.0          # history used for the noise floor
MARGIN_DB = 12.0              # louder than the floor by this much = loud
MIN_DB = -40.0                # never call anything quieter than this loud
BARK_WINDOW = 10.0            # seconds in which barks are counted
BARK_COUNT = 4                # barks in BARK_WINDOW that make an alert
ALERT_COOLDOWN = 60.0
HISTORY_SECONDS = 60          # loudness history kept for the dashboard's sound chart
MAX_CATCH_UP = 2.0            # never analyse more than this much file audio in one go
SILENT_DB = -100.0


def level_db(x: np.ndarray) -> float:
    """Loudness of float samples in -1..1, in dBFS."""
    if x.size == 0:
        return SILENT_DB
    rms = float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))
    return max(SILENT_DB, 20 * math.log10(rms)) if rms > 0 else SILENT_DB


def zero_crossing_rate(x: np.ndarray) -> float:
    if x.size < 2:
        return 0.0
    signs = np.signbit(x)
    return float(np.count_nonzero(signs[1:] != signs[:-1]) / (x.size - 1))


def windows_from_samples(x: np.ndarray) -> list[tuple[float, float]]:
    """Cut samples into 0.25 s windows -> [(level_db, zcr), ...] (a last partial window is dropped)."""
    out = []
    for i in range(0, len(x) - WINDOW_SAMPLES + 1, WINDOW_SAMPLES):
        w = x[i:i + WINDOW_SAMPLES]
        out.append((level_db(w), zero_crossing_rate(w)))
    return out


# -- barking rule -------------------------------------------------------------------

class BarkDetector:
    def __init__(self):
        self.levels: deque = deque(maxlen=int(FLOOR_SECONDS / WINDOW))
        self.barks: deque = deque()          # times of barks
        self.was_loud = False
        self.last_alert = -1e9
        self.level = SILENT_DB
        self.zcr = 0.0
        self.floor = SILENT_DB
        self.loud = False

    def add(self, t: float, level: float, zcr: float) -> bool:
        """One window. Returns True if this window starts a bark."""
        self.level, self.zcr = level, zcr
        floor_hist = list(self.levels) or [level]
        self.floor = float(np.percentile(floor_hist, 20))
        self.loud = level >= max(self.floor + MARGIN_DB, MIN_DB)
        # The 20th percentile ignores short bursts, but follows a place that stays louder.
        self.levels.append(level)
        bark = self.loud and not self.was_loud
        self.was_loud = self.loud
        if bark:
            self.barks.append(t)
        while self.barks and t - self.barks[0] > BARK_WINDOW:
            self.barks.popleft()
        return bark

    def barking(self, t: float, bark_count: int = BARK_COUNT) -> bool:
        """True when an alert should be raised now (and starts the cooldown)."""
        if len(self.barks) >= bark_count and t - self.last_alert >= ALERT_COOLDOWN:
            self.last_alert = t
            return True
        return False


# -- sound sources ---------------------------------------------------------------------

class AudioInput:
    kind = "none"

    def __init__(self):
        self.status = "starting"         # starting | listening | no_sound | error
        self.error = ""

    def drain(self, now: float) -> list[tuple[float, float]]:
        """Windows (level_db, zcr) that arrived since the last call."""
        return []

    def close(self) -> None:
        pass


def ffmpeg_exe() -> str | None:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def decode_audio(path: str, timeout: float = 120.0) -> np.ndarray | None:
    """Whole sound track as 16 kHz mono float32, or None if the file has no sound."""
    exe = ffmpeg_exe()
    if exe is None:
        raise RuntimeError("ffmpeg not found (pip install imageio-ffmpeg)")
    cmd = [exe, "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
           "-f", "s16le", "-"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=flags)
    if proc.returncode != 0 or not proc.stdout:
        return None
    return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0


class FileAudio(AudioInput):
    """The sound track of a video file, read at the position the video has reached."""
    kind = "video"

    def __init__(self, path: str, position):
        super().__init__()
        self.path = path
        self.position = position         # function -> current video position in seconds
        self.samples: np.ndarray | None = None
        self._last_pos: float | None = None
        threading.Thread(target=self._load, name="audio-decode", daemon=True).start()

    def _load(self) -> None:
        try:
            self.samples = decode_audio(self.path)
            self.status = "listening" if self.samples is not None and self.samples.size else "no_sound"
        except Exception as e:
            self.status, self.error = "error", str(e)

    def drain(self, now: float) -> list[tuple[float, float]]:
        if self.samples is None:
            return []
        pos = self.position()
        if pos is None:
            return []
        last = self._last_pos
        if last is None or pos < last or pos - last > MAX_CATCH_UP:   # start, loop or jump
            last = max(0.0, pos - WINDOW)
        n = int((pos - last) / WINDOW)
        if n <= 0:
            return []
        start = int(last * SAMPLE_RATE)
        chunk = self.samples[start:start + n * WINDOW_SAMPLES]
        self._last_pos = last + n * WINDOW
        return windows_from_samples(chunk)


class MicAudio(AudioInput):
    """This computer's microphone."""
    kind = "microphone"

    def __init__(self, device=None):
        super().__init__()
        self._q: queue.Queue = queue.Queue(maxsize=200)
        self._buf = np.zeros(0, np.float32)
        self._stream = None
        try:
            import sounddevice as sd
            self._stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                                          blocksize=WINDOW_SAMPLES, device=device, callback=self._callback)
            self._stream.start()
            self.status = "listening"
            try:
                self.device_name = sd.query_devices(device, kind="input")["name"]
            except Exception:
                self.device_name = "microphone"
        except Exception as e:
            self.status, self.error = "error", f"Can't open the microphone: {e}"

    def _callback(self, indata, frames, time_info, status) -> None:
        try:
            self._q.put_nowait(indata[:, 0].copy())
        except queue.Full:
            pass

    def drain(self, now: float) -> list[tuple[float, float]]:
        parts = []
        while True:
            try:
                parts.append(self._q.get_nowait())
            except queue.Empty:
                break
        if not parts:
            return []
        self._buf = np.concatenate([self._buf, *parts])
        usable = len(self._buf) // WINDOW_SAMPLES * WINDOW_SAMPLES
        out = windows_from_samples(self._buf[:usable])
        self._buf = self._buf[usable:]
        return out

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


class PushAudio(AudioInput):
    """Windows measured somewhere else (the phone's browser) and pushed here."""
    kind = "phone"

    def __init__(self):
        super().__init__()
        self.status = "listening"
        self._pending: deque = deque(maxlen=200)

    def push(self, windows) -> int:
        n = 0
        for w in windows:
            try:
                level, zcr = float(w[0]), float(w[1])
            except (TypeError, ValueError, IndexError):
                continue
            if math.isfinite(level) and math.isfinite(zcr):
                self._pending.append((max(SILENT_DB, min(0.0, level)), max(0.0, min(1.0, zcr))))
                n += 1
        return n

    def drain(self, now: float) -> list[tuple[float, float]]:
        out = list(self._pending)
        self._pending.clear()
        return out


# -- what the pipeline uses ----------------------------------------------------------

@dataclass
class SoundEvent:
    type: str
    message: str


class AudioMonitor:
    """One per camera: turns an AudioInput into a live level, a history and barking alerts."""

    def __init__(self, source: AudioInput):
        self.source = source
        self.detector = BarkDetector()
        self.history: deque = deque(maxlen=HISTORY_SECONDS)   # (second, loudest level in it)
        self.barks_total = 0
        self.updated = 0.0

    def update(self, now: float, bark_count: int = BARK_COUNT) -> list[SoundEvent]:
        windows = self.source.drain(now)
        if not windows:
            return []
        events = []
        n = len(windows)
        for i, (level, zcr) in enumerate(windows):
            t = now - (n - 1 - i) * WINDOW            # spread a batch over the time it covers
            if self.detector.add(t, level, zcr):
                self.barks_total += 1
            sec = int(t)
            if self.history and self.history[-1][0] == sec:
                self.history[-1] = (sec, max(self.history[-1][1], level))
            else:
                self.history.append((sec, level))
        self.updated = now
        if self.detector.barking(now, bark_count):
            events.append(SoundEvent("barking", f"Barking: {len(self.detector.barks)} loud barks "
                                                f"in {BARK_WINDOW:.0f} s ({self.source.kind} sound)"))
        return events

    def snapshot(self, now: float) -> dict:
        d = self.detector
        fresh = now - self.updated < 2.0
        return {
            "source": self.source.kind,
            "status": self.source.status,
            "error": self.source.error,
            "level_db": round(d.level, 1) if fresh else None,
            "floor_db": round(d.floor, 1) if fresh else None,
            "zcr": round(d.zcr, 3) if fresh else None,
            "loud": bool(d.loud and fresh),
            "barks_recent": len([t for t in d.barks if now - t <= BARK_WINDOW]),
            "barks_total": self.barks_total,
            "history": [round(v, 1) for _, v in self.history],
        }

    def close(self) -> None:
        self.source.close()
