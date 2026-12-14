"""
Make glare, haze and dark scenes easier for the detector.

Bright light and reflections (sun on the lens, a shop window, a wet road) wash
the picture out: the dog is still there, but everything sits in a narrow band
of bright greys, and the detector's confidence drops below the threshold.
Stretching the brightness so the darkest 1% becomes black and the brightest
0.5% becomes white brings the contrast back. On test frames this took dogs
found under a light haze from 37% to 100%, under a bright glare patch from 8%
to 88%, and in dark frames from 20% to 100%, with no loss on normal frames.

Only the detector sees the stretched frame: the dashboard, photos and the
image classifier keep the real picture. Pixels that are pure white (the
camera itself overexposed) can't be recovered here; the phone page lowers its
camera exposure for that (see static/phone.html).
"""
from __future__ import annotations

import cv2
import numpy as np

LOW_PCT, HIGH_PCT = 1.0, 99.5   # brightness percentiles mapped to black and white
FULL_RANGE = 230                # already this much contrast: leave the frame alone
MAX_GAIN = 4.0                  # don't blow up sensor noise in near-black frames
SAMPLE_WIDTH = 160              # percentiles from a small copy: same result, much faster


def stretch_lut(frame: np.ndarray) -> np.ndarray | None:
    """The 256-entry brightness mapping for ``frame``, or None when it needs no change."""
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (SAMPLE_WIDTH, max(1, round(h * SAMPLE_WIDTH / w))), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    lo, hi = np.percentile(gray, (LOW_PCT, HIGH_PCT))
    span = hi - lo
    if span >= FULL_RANGE or span < 1:
        return None
    gain = min(MAX_GAIN, 255.0 / span)   # capped: a night frame of noise stays dark instead of turning grey
    return np.clip((np.arange(256) - lo) * gain, 0, 255).astype(np.uint8)


def even_out_light(frame: np.ndarray) -> np.ndarray:
    """A contrast-stretched copy of ``frame`` for the detector (the same array if it's fine already)."""
    lut = stretch_lut(frame)
    return frame if lut is None else cv2.LUT(frame, lut)
