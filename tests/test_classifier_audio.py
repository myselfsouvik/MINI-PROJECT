"""
Tests for the image classifier, the not-a-dog filter and the sound analysis.

The pipeline tests feed fake detector results straight into Pipeline._process,
so they run in a second without YOLO and can make the classifier say anything.
"""

from __future__ import annotations

import math
import sqlite3
import time
import wave
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app import AppSettings, create_app
from backend.audio import (SAMPLE_RATE, WINDOW_SAMPLES, AudioMonitor, BarkDetector, FileAudio, PushAudio,
                           level_db, windows_from_samples, zero_crossing_rate)
from backend.cameras import PushCameraSource
from backend.classifier import DogClassifier, canonical
from backend.db import Database
from backend.health import MIN_VOTES, HealthTracker, iou, overlapping_animal
from backend.pipeline import Pipeline, PipelineSettings

ROOT = Path(__file__).resolve().parent.parent
MODEL = ROOT / "models" / "dog_classifier.pt"
DOG_IMAGE = ROOT / "legacy" / "dog_images" / "dog_ID_5_002.jpg"


# -- health / not-a-dog votes --------------------------------------------------------

def test_iou_and_overlap():
    assert iou((0, 0, 10, 10), (0, 0, 10, 10)) == 1.0
    assert iou((0, 0, 10, 10), (20, 20, 30, 30)) == 0.0
    others = [((1, 1, 10, 10), 0.8, "cat")]
    assert overlapping_animal((0, 0, 10, 10), 0.7, others) == "cat"
    assert overlapping_animal((0, 0, 10, 10), 0.95, others) is None      # detector surer it's a dog
    assert overlapping_animal((50, 50, 60, 60), 0.5, others) is None     # somewhere else


def test_votes_decide_dog_or_not():
    ht = HealthTracker()
    assert ht.due(1, 0.0)
    # A doubtful first look waits for a second one, which comes soon after.
    ht.add_vote(1, 0.0, {"healthy": 0.5, "sick": 0.1, "not_dog": 0.4}, None)
    assert not ht.get(1).decided and not ht.due(1, 0.1) and ht.due(1, 0.25)
    ht.add_vote(1, 0.25, {"healthy": 0.8, "sick": 0.1, "not_dog": 0.1}, None)
    assert ht.get(1).decided and not ht.get(1).is_not_dog

    # The detector also sees a cat there: that counts as a not_dog vote.
    for t in range(MIN_VOTES):
        ht.add_vote(2, t, None, "cat")
    h = ht.get(2)
    assert h.is_not_dog and h.other_animal == "cat" and h.sick is None


def test_clear_dog_is_shown_after_one_look():
    ht = HealthTracker()
    ht.add_vote(1, 0.0, {"healthy": 0.9, "sick": 0.05, "not_dog": 0.05}, None)
    assert ht.get(1).decided and not ht.get(1).is_not_dog
    ht.add_vote(2, 0.0, None, None)              # no classifier: nothing to wait for
    assert ht.get(2).decided
    ht.add_vote(3, 0.0, None, "cat")             # a cat in the same place is never decided on one look
    assert not ht.get(3).decided
    ht.add_vote(3, 0.3, None, "cat")
    assert ht.get(3).is_not_dog


def test_illness_alert_once_and_levels():
    ht = HealthTracker()
    for t in range(5):
        ht.add_vote(1, t, {"healthy": 0.1, "sick": 0.85, "not_dog": 0.05}, None)
    assert ht.get(1).level == "high"
    assert not ht.illness_alert_due(1)          # needs 6 sick checks
    ht.add_vote(1, 6, {"healthy": 0.1, "sick": 0.85, "not_dog": 0.05}, None)
    assert ht.illness_alert_due(1)
    assert not ht.illness_alert_due(1)          # only once per dog


def test_label_aliases():
    assert canonical("rabid") == "sick" and canonical("Healthy") == "healthy" and canonical("other") == "not_dog"
    assert canonical("cat") is None


# -- the trained classifier -------------------------------------------------------------

@pytest.mark.skipif(not MODEL.is_file(), reason="no trained classifier in models/")
def test_trained_classifier_scores_crops():
    clf = DogClassifier(MODEL)
    assert set(clf.classes) == {"healthy", "sick", "not_dog"} and clf.can_reject
    assert clf.metrics and 0 <= clf.metrics["accuracy"] <= 1 and clf.metrics["confusion_matrix"]
    out = clf.predict([cv2.imread(str(DOG_IMAGE)), np.zeros((2, 2, 3), np.uint8), None])
    assert set(out[0]) == {"healthy", "sick", "not_dog"}
    assert math.isclose(sum(out[0].values()), 1.0, abs_tol=1e-4)
    assert out[1] == {} and out[2] == {}


def test_missing_or_broken_classifier_is_ignored(tmp_path):
    assert DogClassifier.load_if_exists(tmp_path / "nope.pt") is None
    bad = tmp_path / "bad.pt"
    bad.write_bytes(b"not a model")
    assert DogClassifier.load_if_exists(bad) is None


# -- pipeline with fake detections ------------------------------------------------------------

class _T:
    """Looks enough like a torch tensor for Pipeline._process."""
    def __init__(self, a):
        self.a = np.asarray(a)

    def cpu(self):
        return self

    def numpy(self):
        return self.a


class _Boxes:
    def __init__(self, rows):              # rows: (x1, y1, x2, y2, cls, conf, track_id)
        a = np.asarray(rows, float).reshape(-1, 7)
        self.xyxy, self.cls, self.conf, self.id = _T(a[:, :4]), _T(a[:, 4]), _T(a[:, 5]), _T(a[:, 6])

    def __len__(self):
        return len(self.cls.a)


class _Result:
    def __init__(self, rows):
        self.boxes = _Boxes(rows)


class FakeClassifier:
    def __init__(self, probs):
        self.probs = probs
        self.calls = 0

    def predict(self, crops):
        self.calls += len(crops)
        return [dict(self.probs) for _ in crops]


@pytest.fixture()
def pipe(tmp_path):
    db = Database(tmp_path / "t.db")
    p = Pipeline("cam1", PushCameraSource("Test phone"), PipelineSettings(model_path="unused.pt"), db,
                 tmp_path / "storage")
    p._other_cls = {15: "cat"}
    yield p
    db.close()


FRAME = np.full((480, 640, 3), 120, np.uint8)


def run(pipe, rows, seconds=3.0, step=0.1, t0=1000.0):
    t = t0
    while t < t0 + seconds:
        pipe._process(FRAME.copy(), _Result(rows), t, 10.0)
        t += step
    return t


def test_dog_is_stored_with_sick_score(pipe):
    pipe.settings.classifier = FakeClassifier({"healthy": 0.2, "sick": 0.75, "not_dog": 0.05})
    run(pipe, [(100, 100, 300, 300, 16, 0.9, 1)])
    dogs = pipe.db.list_dogs()
    assert len(dogs) == 1 and dogs[0]["sick_score"] == pytest.approx(0.75) and dogs[0]["health_checks"] >= 3
    live = pipe.snapshot_live()
    assert live["dogs"][0]["health"]["level"] == "high" and live["not_dogs"] == []


def test_not_a_dog_is_never_stored(pipe):
    pipe.settings.classifier = FakeClassifier({"healthy": 0.1, "sick": 0.1, "not_dog": 0.8})
    run(pipe, [(100, 100, 300, 300, 16, 0.9, 1)])
    assert pipe.db.list_dogs(include_not_dogs=True) == []
    live = pipe.snapshot_live()
    assert live["dogs"] == [] and len(live["not_dogs"]) == 1


def test_cat_seen_by_detector_is_filtered_without_classifier(pipe):
    rows = [(100, 100, 300, 300, 16, 0.6, 1), (105, 100, 300, 305, 15, 0.8, 2)]
    run(pipe, rows)
    assert pipe.db.list_dogs(include_not_dogs=True) == []
    assert pipe.snapshot_live()["not_dogs"][0]["looks_like"] == "cat"


def test_filter_off_keeps_everything(pipe):
    pipe.settings.filter_not_dogs = False
    pipe.settings.classifier = FakeClassifier({"healthy": 0.1, "sick": 0.1, "not_dog": 0.8})
    run(pipe, [(100, 100, 300, 300, 16, 0.9, 1)])
    assert len(pipe.db.list_dogs()) == 1


def test_dog_later_found_not_to_be_a_dog_is_hidden(pipe):
    clf = FakeClassifier({"healthy": 0.9, "sick": 0.05, "not_dog": 0.05})
    pipe.settings.classifier = clf
    t = run(pipe, [(100, 100, 300, 300, 16, 0.9, 1)], seconds=2.0)
    assert len(pipe.db.list_dogs()) == 1                      # announced as a dog
    clf.probs = {"healthy": 0.0, "sick": 0.0, "not_dog": 1.0}
    run(pipe, [(100, 100, 300, 300, 16, 0.9, 1)], seconds=30.0, t0=t)
    assert pipe.db.list_dogs() == [] and len(pipe.db.list_dogs(include_not_dogs=True)) == 1
    assert pipe.db.list_events(type_="not_a_dog")


def test_illness_alert_is_raised(pipe):
    pipe.settings.classifier = FakeClassifier({"healthy": 0.05, "sick": 0.9, "not_dog": 0.05})
    pipe.settings.alert_clips = False
    pipe.settings.alerts.illness = True
    run(pipe, [(100, 100, 300, 300, 16, 0.9, 1)], seconds=12.0)
    alerts = pipe.db.list_events(type_="possible_illness")
    assert len(alerts) == 1 and "not a diagnosis" in alerts[0]["message"]


# -- sound ---------------------------------------------------------------------------------------

def tone(seconds, amp, freq=600.0):
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def noise(seconds, amp, seed=0):
    return (np.random.default_rng(seed).standard_normal(int(seconds * SAMPLE_RATE)) * amp).astype(np.float32)


def barky(n_barks=6, quiet=0.005, loud=0.4):
    parts = []
    for i in range(n_barks):
        parts += [noise(0.75, quiet, i), tone(0.25, loud)]
    return np.concatenate([noise(3.0, quiet, 99)] + parts)


def test_level_and_zcr():
    assert level_db(tone(0.25, 1.0)) == pytest.approx(-3.0, abs=0.1)        # sine RMS = 1/sqrt(2)
    assert level_db(np.zeros(100, np.float32)) == -100.0
    assert zero_crossing_rate(tone(0.25, 0.5, freq=1000)) == pytest.approx(2000 / SAMPLE_RATE, rel=0.02)
    assert len(windows_from_samples(np.zeros(WINDOW_SAMPLES * 3 + 10, np.float32))) == 3


def test_bark_detector_counts_bursts_not_long_noise():
    d = BarkDetector()
    t = 0.0
    for level, _ in windows_from_samples(barky(5)):
        d.add(t, level, 0.1)
        t += 0.25
    assert len(d.barks) == 5 and d.barking(t, 4) and not d.barking(t + 1, 4)    # then a cooldown

    d2 = BarkDetector()
    sig = np.concatenate([noise(3, 0.005), tone(6, 0.4)])                      # one long loud sound
    for i, (level, _) in enumerate(windows_from_samples(sig)):
        d2.add(i * 0.25, level, 0.1)
    assert len(d2.barks) == 1


def test_monitor_with_phone_sound():
    push = PushAudio()
    mon = AudioMonitor(push)
    assert push.push([[-60, 0.1], ["bad"], [float("nan"), 0], [5, 2]]) == 2   # bad rows skipped, values clamped
    events = []
    t = 100.0
    for level, z in windows_from_samples(barky(6)):
        push.push([[level, z]])
        events += mon.update(t, bark_count=4)
        t += 0.25
    assert [e.type for e in events] == ["barking"]
    snap = mon.snapshot(t)
    assert snap["source"] == "phone" and snap["barks_total"] >= 6 and snap["history"]


def write_wav(path: Path, samples: np.ndarray) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())
    return path


def test_file_audio_follows_the_video_position(tmp_path):
    wav = write_wav(tmp_path / "barks.wav", barky(6))
    pos = {"t": 0.0}
    fa = FileAudio(str(wav), lambda: pos["t"])
    deadline = time.monotonic() + 30
    while fa.status == "starting" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert fa.status == "listening", fa.error
    mon = AudioMonitor(fa)
    events = []
    now = 0.0
    while pos["t"] < 9.0:
        pos["t"] += 0.1
        now += 0.1
        events += mon.update(now, 4)
    assert mon.barks_total == 6 and [e.type for e in events] == ["barking"]
    pos["t"] = 0.0                                   # video looped: no crash, no catch-up flood
    assert len(fa.drain(now)) <= 1


def test_file_without_sound(tmp_path):
    video = tmp_path / "silent.mp4"
    w = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
    for _ in range(10):
        w.write(np.zeros((48, 64, 3), np.uint8))
    w.release()
    fa = FileAudio(str(video), lambda: 0.5)
    deadline = time.monotonic() + 30
    while fa.status == "starting" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert fa.status == "no_sound" and fa.drain(1.0) == []


# -- database ---------------------------------------------------------------------------------

def test_old_database_gets_new_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE dogs (id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, "
                "track_id INTEGER NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL, "
                "best_confidence REAL NOT NULL DEFAULT 0, snapshot TEXT, resting_s REAL NOT NULL DEFAULT 0, "
                "walking_s REAL NOT NULL DEFAULT 0, running_s REAL NOT NULL DEFAULT 0, "
                "max_speed REAL NOT NULL DEFAULT 0)")
    con.execute("INSERT INTO dogs (source_id, track_id, first_seen, last_seen) VALUES ('cam1', 1, 0, 5)")
    con.commit()
    con.close()
    db = Database(path)
    d = db.list_dogs()[0]
    assert d["not_dog"] == 0 and d["sick_score"] is None
    db.set_not_dog(d["id"], True)
    assert db.list_dogs() == [] and db.list_dogs(include_not_dogs=True)
    db.delete_dog(d["id"])
    assert db.list_dogs(include_not_dogs=True) == []
    db.close()


# -- API ------------------------------------------------------------------------------------

@pytest.fixture()
def client(tmp_path):
    app = create_app(AppSettings(storage_dir=str(tmp_path / "storage"), media_dir=str(tmp_path)))
    with TestClient(app, client=("127.0.0.1", 50000)) as c:
        yield c


def test_settings_for_classifier_and_sound(client):
    s = client.get("/api/settings").json()
    assert s["filter_not_dogs"] is True and s["use_sound"] is True and s["use_microphone"] is False
    assert s["alert_illness"] is False                # off until the classifier has enough photos
    r = client.patch("/api/settings", json={"use_classifier": False, "alert_barking": False, "bark_count": 6,
                                             "filter_not_dogs": False, "alert_illness": False})
    s = r.json()
    assert (s["use_classifier"], s["alert_barking"], s["bark_count"], s["filter_not_dogs"], s["alert_illness"]) \
        == (False, False, 6, False, False)
    assert client.patch("/api/settings", json={"bark_count": 1}).status_code == 422


@pytest.mark.skipif(not MODEL.is_file(), reason="no trained classifier in models/")
def test_classifier_info_and_reload(client):
    info = client.get("/api/models").json()["classifier"]
    assert info["loaded"] and info["classes"] == ["healthy", "sick", "not_dog"] and info["metrics"]["confusion_matrix"]
    assert info["enough_photos"] is (min(info["photos"].values()) >= 50)
    assert client.post("/api/models/classifier/reload").json()["loaded"]


def test_check_photo(client):
    ok, jpg = cv2.imencode(".jpg", cv2.imread(str(DOG_IMAGE)))
    r = client.post("/api/check-photo", content=jpg.tobytes())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dog_found"] and body["dogs"][0]["verdict"] in ("healthy", "sick", "dog")
    assert "not a diagnosis" in body["note"]
    assert client.post("/api/check-photo", content=b"hello").status_code == 400
    assert client.post("/api/check-photo", content=b"").status_code == 400


# -- weak detections keep tracks alive, but don't create dogs ------------------------------

def test_weak_detection_alone_is_not_a_dog(pipe):
    pipe.settings.filter_not_dogs = False
    run(pipe, [(100, 100, 300, 300, 16, 0.3, 1)])          # below the 0.5 setting the whole time
    assert pipe.db.list_dogs() == [] and pipe.snapshot_live()["dogs"] == []


def test_weak_frames_keep_a_confirmed_dog(pipe):
    pipe.settings.filter_not_dogs = False
    t = run(pipe, [(100, 100, 300, 300, 16, 0.8, 1)], seconds=1.5)     # confirmed
    run(pipe, [(130, 100, 330, 300, 16, 0.2, 1)], seconds=1.5, t0=t)   # blurry: weak, same track
    dogs = pipe.db.list_dogs()
    assert len(dogs) == 1                                               # still one dog, not two
    assert pipe.snapshot_live()["dogs"][0]["dog_id"] == dogs[0]["id"]   # and still shown


def test_weak_people_and_animals_are_ignored(pipe):
    pipe.settings.filter_not_dogs = True
    rows = [(100, 100, 300, 300, 16, 0.9, 1), (105, 100, 300, 305, 15, 0.3, 2), (400, 50, 450, 200, 0, 0.3, 3)]
    run(pipe, rows)
    live = pipe.snapshot_live()
    assert live["people"] == 0 and live["not_dogs"] == []               # a weak "cat" doesn't veto the dog
