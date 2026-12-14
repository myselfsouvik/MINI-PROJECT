"""
Tests for the glare / haze / dark-scene fix (backend/lighting.py) and the
smaller WebP frames phones send on slow links.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from fastapi.testclient import TestClient

from backend.cameras import PushCameraSource
from backend.lighting import even_out_light, stretch_lut
from tests.test_phone import LOCAL, make_app

ROOT = Path(__file__).resolve().parent.parent
DOG_IMAGE = ROOT / "legacy" / "dog_images" / "dog_ID_5_002.jpg"


def washed_out(img: np.ndarray, amount: float = 0.6) -> np.ndarray:
    """What glare or a reflection does: everything pushed towards white, little contrast left."""
    return cv2.addWeighted(img, 1 - amount, np.full_like(img, 255), amount, 0)


def test_full_contrast_frame_is_left_alone():
    gradient = np.tile(np.linspace(0, 255, 640).astype(np.uint8), (360, 1))
    frame = cv2.merge([gradient] * 3)
    assert stretch_lut(frame) is None
    assert even_out_light(frame) is frame          # no copy, no work


def test_washed_out_frame_gets_its_contrast_back():
    img = cv2.imread(str(DOG_IMAGE))
    hazy = washed_out(img)
    fixed = even_out_light(hazy)
    assert fixed.shape == hazy.shape and fixed.dtype == np.uint8
    gray = lambda x: cv2.cvtColor(x, cv2.COLOR_BGR2GRAY)
    assert gray(fixed).std() > 2 * gray(hazy).std()
    assert np.percentile(gray(fixed), 1) < 20 and np.percentile(gray(fixed), 99.5) > 235


def test_flat_or_noisy_frames_are_not_blown_up():
    flat = np.full((120, 160, 3), 90, np.uint8)
    assert even_out_light(flat) is flat            # nothing to stretch
    rng = np.random.default_rng(0)
    dark = rng.integers(0, 12, (120, 160, 3), dtype=np.uint8)   # night: sensor noise only
    assert int(even_out_light(dark).max()) <= 12 * 4 + 5          # gain is capped


def test_dog_in_glare_is_found_again():
    from ultralytics import YOLO

    model = YOLO(str(ROOT / "models" / "yolo11n.pt"))

    def dog_conf(frame):
        r = model.predict(frame, imgsz=640, conf=0.05, classes=[16], verbose=False)[0]
        return float(r.boxes.conf.max()) if len(r.boxes) else 0.0

    hazy = washed_out(cv2.imread(str(DOG_IMAGE)), 0.7)
    assert dog_conf(hazy) < 0.5                    # the detector loses the dog in the glare...
    assert dog_conf(even_out_light(hazy)) >= 0.5   # ...and finds it in the fixed frame


def test_setting_can_be_switched_off(tmp_path):
    with TestClient(make_app(tmp_path), client=LOCAL) as c:
        assert c.get("/api/settings").json()["fix_lighting"] is True
        assert c.patch("/api/settings", json={"fix_lighting": False}).json()["fix_lighting"] is False


def test_phone_can_send_webp():
    img = cv2.imread(str(DOG_IMAGE))
    ok, webp = cv2.imencode(".webp", img, [cv2.IMWRITE_WEBP_QUALITY, 50])
    cam = PushCameraSource("Phone W").start()
    assert ok and cam.push_jpeg(webp.tobytes())
    assert cam.read().shape == img.shape
    cam.stop()
