"""
Detection pipeline: one per camera.

    CameraSource ──► YOLO detect + track ──► BehaviourTracker ──► Database
                                       ├──► image classifier: healthy / sick / not a dog
                                       │    (backend/classifier.py, smoothed in health.py)
                                       ├──► AlertEngine (zones, running at person, pack)
                                       └──► annotated JPEG for the live stream
    sound (video track / microphone / phone) ──► AudioMonitor: level, barking alert

A new track is only treated as a dog once two checks agree it is one (about half
a second): the image classifier, and whether the detector saw a cat / cow /
horse ... in the same place. Things that aren't dogs get a grey box and are
never stored or alerted on.

Runs on its own thread. The web server only reads its latest results, so a
slow model never blocks the API.
"""

from __future__ import annotations

import threading
from collections import deque
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from backend.alerts import Alert, AlertEngine, AlertRules, DogView, Zone
from backend.audio import BARK_COUNT, BARK_WINDOW, AudioInput, AudioMonitor, FileAudio
from backend.behaviour import RESTING, RUNNING, WALKING, BehaviourTracker, TrackState
from backend.cameras import CameraSource
from backend.db import Database
from backend.health import OTHER_ANIMALS, DogHealth, HealthTracker, overlapping_animal
from backend.lighting import even_out_light
from backend.recording import VideoRecorder, write_clip

CLIP_BEFORE = 4.0    # seconds of video kept from before an alert
CLIP_AFTER = 4.0     # and recorded after it
CLIP_FPS = 10.0

PERSON_CLASS = 0     # COCO numbers, used by the stock model
DOG_CLASS = 16


def class_ids(names: dict[int, str]) -> tuple[int, int | None]:
    """
    Find the dog and person class numbers in a model. The stock COCO model has
    dog = 16, person = 0; our fine-tuned model may have only "dog" (= 0).
    """
    by_name = {str(n).lower(): i for i, n in names.items()}
    dog = by_name.get("dog")
    if dog is None:
        if len(names) == 1:                 # single-class model: that class is the dog
            dog = next(iter(names))
        else:
            raise ValueError(f"Model has no 'dog' class (classes: {list(names.values())[:10]})")
    return int(dog), by_name.get("person")


def other_animal_ids(names: dict[int, str]) -> dict[int, str]:
    """Class numbers of animals that get mistaken for dogs (only the stock COCO model has them)."""
    return {int(i): str(n).lower() for i, n in names.items() if str(n).lower() in OTHER_ANIMALS}

# BGR colours per activity, matching the dashboard palette
COLOURS = {
    RESTING: (242, 180, 143),  # light blue  #8FB4F2
    WALKING: (232, 118, 59),   # blue        #3B76E8
    RUNNING: (42, 138, 238),   # amber       #EE8A2A
}
PERSON_COLOUR = (170, 170, 170)
NOT_DOG_COLOUR = (130, 130, 130)
SICK_COLOUR = (31, 121, 183)         # ochre tag when a dog looks sick  #B7791F
ZONE_COLOUR = (240, 155, 110)        # soft blue  #6E9BF0
ZONE_ACTIVE_COLOUR = (59, 69, 209)   # red while a dog is inside  #D1453B

ANNOUNCE_AFTER = 1.0       # seconds a dog must be tracked before "dog appeared" (filters flicker)
TRACK_CONF = 0.1           # weakest detection the tracker gets (ByteTrack's own low threshold)
OBSERVATION_EVERY = 1.0    # seconds between stored observations per dog
SNAPSHOT_EVERY = 2.0       # min seconds between best-crop updates per dog


@dataclass
class PipelineSettings:
    model_path: str
    confidence: float = 0.5
    tracker: str = "bytetrack.yaml"
    jpeg_quality: int = 80
    max_fps: float = 0.0          # 0 = as fast as the computer allows
    imgsz: int = 960              # detector input size; smaller = faster, misses small/far dogs sooner
    draw_people: bool = True
    draw_trails: bool = True
    draw_zones: bool = True
    alert_clips: bool = True                 # save a short video with each alert
    alerts: AlertRules = field(default_factory=AlertRules)   # shared by all cameras
    behaviour_model: object | None = None    # backend.features.BehaviourModel, if trained
    use_behaviour_model: bool = True
    classifier: object | None = None         # backend.classifier.DogClassifier, if trained
    use_classifier: bool = True              # healthy / sick scores (and not_dog votes)
    filter_not_dogs: bool = True             # hide tracks that turn out not to be dogs
    fix_lighting: bool = True                # stretch contrast for the detector (glare, haze, dark)
    use_sound: bool = True                   # listen to video files' sound tracks
    bark_count: int = BARK_COUNT             # barks within 10 s that raise a barking alert


@dataclass
class _DogRecord:
    db_id: int | None = None       # database row, made once the track is confirmed as a dog
    rejected: bool = False         # currently judged "not a dog"
    announced: bool = False
    confirmed: bool = False        # reached the confidence setting at least once
    last_obs: float = 0.0
    last_snap: float = 0.0
    best_conf: float = 0.0
    max_speed: float = 0.0


@dataclass
class LiveState:
    status: str = "starting"           # starting | running | finished | error | stopped
    error: str = ""
    frame_width: int = 0
    frame_height: int = 0
    camera_fps: float = 0.0
    inference_fps: float = 0.0
    dogs: list = field(default_factory=list)
    people: int = 0
    not_dogs: list = field(default_factory=list)   # tracks hidden by the not-a-dog filter
    audio: dict | None = None
    updated: float = 0.0


class Pipeline:
    def __init__(self, source_id: str, camera: CameraSource, settings: PipelineSettings,
                 db: Database, storage_dir: Path):
        self.source_id = source_id
        self.camera = camera
        self.settings = settings
        self.db = db
        self.storage_dir = Path(storage_dir)
        (self.storage_dir / "dogs").mkdir(parents=True, exist_ok=True)
        (self.storage_dir / "alerts").mkdir(parents=True, exist_ok=True)

        self.behaviour = BehaviourTracker()
        self.alerts = AlertEngine(rules=settings.alerts)
        self.reload_zones()
        self._records: dict[int, _DogRecord] = {}
        self.health = HealthTracker()
        self.audio: AudioMonitor | None = None
        self._last_dog_seen = -1e9
        self._model = None
        self._dog_cls, self._person_cls = DOG_CLASS, PERSON_CLASS
        self._other_cls: dict[int, str] = {}
        self._pending_model = None   # (model, dog_cls, person_cls) waiting to be swapped in

        self._lock = threading.Lock()
        self._jpeg: bytes | None = None
        self._jpeg_id = 0
        self._raw_jpeg: bytes | None = None
        self.live = LiveState()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        # Alert clips: annotated JPEGs of the last CLIP_BEFORE seconds, and the
        # clips still collecting their "after" part.
        self._recent: deque = deque()
        self._clip_jobs: list[dict] = []
        # Manual recording (VideoRecorder) and whether it records the annotated view.
        self.recorder: VideoRecorder | None = None
        self._recorder_annotated = False

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> "Pipeline":
        from ultralytics import YOLO   # imported here so the module loads fast

        self._model = YOLO(self.settings.model_path)
        self._dog_cls, self._person_cls = class_ids(self._model.names)
        self._other_cls = other_animal_ids(self._model.names)
        if not self.camera.is_running:
            self.camera.start()
        if self.camera.kind == "file" and self.settings.use_sound:
            self.attach_audio(FileAudio(str(self.camera.value), lambda: self.camera.position))
        self._thread = threading.Thread(target=self._run, name=f"pipe-{self.source_id}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        self.stop_recording()
        for job in self._clip_jobs:              # save what we have of unfinished clips
            self._save_clip(job, background=False)
        self._clip_jobs = []
        self.camera.stop()
        self.detach_audio()
        self._flush_all(time.time())
        if self.live.status in ("running", "starting"):
            self.live.status = "stopped"

    # -- sound -------------------------------------------------------------------

    def attach_audio(self, source: AudioInput) -> None:
        """Listen to this sound for the camera (replaces any earlier one)."""
        old, self.audio = self.audio, AudioMonitor(source)
        if old is not None:
            old.close()

    def detach_audio(self) -> None:
        old, self.audio = self.audio, None
        if old is not None:
            old.close()
        with self._lock:
            self.live.audio = None

    @property
    def audio_kind(self) -> str | None:
        return self.audio.source.kind if self.audio else None

    @property
    def camera_key(self) -> str:
        """Stable name for this camera, used to keep its zones across restarts."""
        value = self.camera.value
        if self.camera.kind == "file":
            value = Path(str(value)).resolve()
        return f"{self.camera.kind}:{value}"

    def reload_zones(self) -> None:
        self.alerts.zones = [Zone(z["id"], z["name"], [tuple(p) for p in z["points"]])
                             for z in self.db.list_zones(self.camera_key)]

    def use_model(self, model) -> None:
        """Switch to another (already loaded) YOLO model at the next frame."""
        dog, person = class_ids(model.names)
        self._pending_model = (model, dog, person)
        if self._thread is None or not self._thread.is_alive():
            self._swap_model(time.time())

    def _swap_model(self, now: float) -> None:
        model, dog, person = self._pending_model
        self._pending_model = None
        # Track IDs restart with the new model's tracker, so close every current dog.
        for state in list(self.behaviour.tracks.values()):
            self._dog_left(state, now)
        self.behaviour = BehaviourTracker()
        self.health.clear()
        self._model, self._dog_cls, self._person_cls = model, dog, person
        self._other_cls = other_animal_ids(model.names)

    # -- manual recording ---------------------------------------------------------

    def start_recording(self, path: Path, annotated: bool = False, max_seconds: float = 600,
                        fps: float = 15.0) -> dict:
        if self.recorder and self.recorder.active:
            raise RuntimeError("Already recording this camera.")
        self.recorder = VideoRecorder(path, fps=fps, max_seconds=max_seconds)
        self._recorder_annotated = annotated
        if not annotated:            # clean frames straight from the camera, at camera speed
            self.camera.add_listener(self.recorder.feed)
        return self.recorder.status()

    def stop_recording(self) -> dict | None:
        rec = self.recorder
        if rec is None:
            return None
        self.camera.remove_listener(rec.feed)
        status = rec.stop()
        return status

    def recording_status(self) -> dict | None:
        if self.recorder is None:
            return None
        status = self.recorder.status()
        if not status["active"]:                 # finished by itself (time limit)
            self.camera.remove_listener(self.recorder.feed)
        return status

    # -- results for the API -------------------------------------------------

    def latest_jpeg(self, annotated: bool = True) -> tuple[int, bytes | None]:
        with self._lock:
            return self._jpeg_id, (self._jpeg if annotated else self._raw_jpeg)

    def snapshot_live(self) -> dict:
        with self._lock:
            s = self.live
            return {
                "status": s.status, "error": s.error,
                "frame_width": s.frame_width, "frame_height": s.frame_height,
                "camera_fps": round(s.camera_fps, 1), "inference_fps": round(s.inference_fps, 1),
                "dogs": list(s.dogs), "people": s.people, "updated": s.updated,
                "not_dogs": list(s.not_dogs), "audio": s.audio,
            }

    # -- main loop -----------------------------------------------------------

    def _run(self) -> None:
        self.live.status = "running"
        last_id = 0
        infer_fps = 0.0
        try:
            while not self._stop.is_set():
                frame = self.camera.wait_frame(timeout=1.0, after_id=last_id)
                if frame is None:
                    if self.camera.finished:
                        self.live.status = "finished"
                        break
                    continue
                last_id = self.camera.frame_id
                if self._pending_model is not None:
                    self._swap_model(time.time())

                t0 = time.perf_counter()
                wanted = [c for c in (self._person_cls, self._dog_cls) if c is not None]
                if self.settings.filter_not_dogs:
                    wanted += list(self._other_cls)
                # The tracker gets weak detections too: a blurry running dog often drops below the
                # confidence setting for a few frames, and without them its track breaks and it
                # restarts as a new dog. What counts as a dog still follows the setting (_process).
                # Glare, haze and dark scenes: the detector sees a contrast-stretched copy;
                # everything else (dashboard, photos, classifier) keeps the real frame.
                seen = even_out_light(frame) if self.settings.fix_lighting else frame
                result = self._model.track(
                    seen, persist=True, classes=wanted,
                    conf=min(self.settings.confidence, TRACK_CONF), tracker=self.settings.tracker,
                    imgsz=self.settings.imgsz, verbose=False,
                )[0]
                dt = time.perf_counter() - t0
                infer_fps = (1 / dt) if infer_fps == 0 else 0.85 * infer_fps + 0.15 * (1 / max(dt, 1e-6))

                self._process(frame, result, time.time(), infer_fps)

                if self.settings.max_fps > 0:
                    spare = 1 / self.settings.max_fps - (time.perf_counter() - t0)
                    if spare > 0:
                        self._stop.wait(spare)
        except Exception as e:  # keep the server alive, show the error on the dashboard
            self.live.status = "error"
            self.live.error = f"{type(e).__name__}: {e}"
            traceback.print_exc()

    def _process(self, frame: np.ndarray, result, now: float, infer_fps: float) -> None:
        raw = frame.copy()
        annotated = frame
        h, w = frame.shape[:2]
        dogs_live, people = [], 0
        person_boxes, dog_views = [], []
        s = self.settings
        self.behaviour.classifier = s.behaviour_model if s.use_behaviour_model else None

        other_animals: list[tuple] = []        # (box, confidence, name) of cats, cows, ...
        dog_boxes: list[tuple] = []            # (box, confidence, track id)
        boxes = result.boxes
        if boxes is not None and len(boxes):
            xyxy = boxes.xyxy.cpu().numpy()
            cls = boxes.cls.cpu().numpy().astype(int)
            conf = boxes.conf.cpu().numpy()
            ids = boxes.id.cpu().numpy().astype(int) if boxes.id is not None else [None] * len(cls)

            for box, c, p, tid in zip(xyxy, cls, conf, ids):
                # Plain Python numbers: numpy types break JSON and SQLite.
                box = tuple(float(v) for v in box)
                c, p = int(c), float(p)
                # Weak detections are only there to keep dog tracks alive (see _run).
                if c != self._dog_cls and p < s.confidence:
                    continue
                if c == self._person_cls:
                    people += 1
                    person_boxes.append(box)
                    if self.settings.draw_people:
                        x1, y1, x2, y2 = map(int, box)
                        cv2.rectangle(annotated, (x1, y1), (x2, y2), PERSON_COLOUR, 1)
                elif c in self._other_cls:
                    other_animals.append((box, p, self._other_cls[c]))
                elif c == self._dog_cls and tid is not None:   # None: tracker hasn't confirmed it yet
                    dog_boxes.append((box, p, int(tid)))

        # 1. Update every dog track, and collect the ones due for an image check.
        tracks, to_check = [], []
        for box, p, tid in dog_boxes:
            state, is_new = self.behaviour.update(tid, box, now, p)
            if is_new:
                self.health.forget(tid)
            rec = self._record_for(state, is_new, now)
            # A track counts as a dog once it reaches the confidence setting; after that,
            # weaker frames only keep it going.
            if p >= s.confidence:
                rec.confirmed = True
            if not rec.confirmed:
                continue
            if self.health.due(tid, now):
                other = overlapping_animal(box, p, other_animals) if s.filter_not_dogs else None
                to_check.append((tid, box, other))
            tracks.append((state, rec, box))

        # 2. Image classifier on all due crops at once (one batch is much faster than one by one).
        if to_check:
            clf = s.classifier if s.use_classifier else None
            probs = clf.predict([self._crop(raw, box) for _, box, _ in to_check]) if clf else [None] * len(to_check)
            for (tid, _, other), pr in zip(to_check, probs):
                self.health.add_vote(tid, now, pr or None, other)

        # 3. Dogs are stored, drawn and alerted on; tracks that aren't dogs (yet) are only drawn grey.
        sick_alerts, not_dogs = [], []
        for state, rec, box in tracks:
            hl = self.health.get(state.track_id)
            if s.filter_not_dogs and not hl.decided:
                self._draw_other(annotated, box, "checking...")
                continue
            if s.filter_not_dogs and hl.is_not_dog:
                self._reject(state, rec, hl, now)
                self._draw_other(annotated, box, f"not a dog ({hl.other_animal})" if hl.other_animal else "not a dog")
                not_dogs.append({"track_id": state.track_id, "box": [round(v, 1) for v in box],
                                 "looks_like": hl.other_animal})
                continue
            if rec.rejected:
                self._accept_again(rec)
            self._store(state, rec, raw, box, now, hl)
            self._draw_dog(annotated, state, rec, box, hl)
            info = self._dog_json(state, rec, box)
            info["health"] = hl.summary()
            info["zones"] = [z.name for z in self.alerts.zones_containing(box, w, h)]
            dogs_live.append(info)
            dog_views.append(DogView(rec.db_id, box, state.activity))
            if s.alerts.illness and self.health.illness_alert_due(state.track_id):
                sick_alerts.append(Alert("possible_illness",
                                         f"Dog #{rec.db_id} looks sick in {hl.sick * 100:.0f}% of recent checks "
                                         f"(image classifier, not a diagnosis)", dog_id=rec.db_id))
        if dogs_live:
            self._last_dog_seen = now

        for gone in self.behaviour.expire(now):
            self._dog_left(gone, now)

        # 4. Sound: level for the dashboard, and barking while a dog is (or just was) in view.
        audio_info, sound_alerts = None, []
        if self.audio is not None:
            for ev in self.audio.update(now, s.bark_count):
                if s.alerts.barking and now - self._last_dog_seen <= BARK_WINDOW:
                    sound_alerts.append(Alert(ev.type, ev.message))
            audio_info = self.audio.snapshot(now)

        if self.settings.draw_zones:
            self._draw_zones(annotated, dog_views, w, h)
        self._draw_hud(annotated, len(dogs_live), people, infer_fps, audio_info)

        for alert in self.alerts.evaluate(now, dog_views, person_boxes, w, h) + sick_alerts + sound_alerts:
            self._raise_alert(alert, annotated, now)

        q = [cv2.IMWRITE_JPEG_QUALITY, self.settings.jpeg_quality]
        ok1, jpg = cv2.imencode(".jpg", annotated, q)
        ok2, raw_jpg = cv2.imencode(".jpg", raw, q)
        if ok1:
            self._collect_clip_frames(jpg.tobytes(), now)
        if self.recorder is not None and self._recorder_annotated:
            self.recorder.feed(annotated, time.perf_counter())

        with self._lock:
            if ok1:
                self._jpeg = jpg.tobytes()
            if ok2:
                self._raw_jpeg = raw_jpg.tobytes()
            self._jpeg_id += 1
            self.live.frame_width, self.live.frame_height = w, h
            self.live.camera_fps = self.camera.stats.fps
            self.live.inference_fps = infer_fps
            self.live.dogs = dogs_live
            self.live.people = people
            self.live.not_dogs = not_dogs
            self.live.audio = audio_info
            self.live.updated = now

    # -- per-dog bookkeeping ---------------------------------------------------

    def _record_for(self, state: TrackState, is_new: bool, now: float) -> _DogRecord:
        rec = self._records.get(state.track_id)
        if rec is None or is_new:
            rec = _DogRecord()           # its database row is made once it is confirmed as a dog
            self._records[state.track_id] = rec
        return rec

    def _reject(self, state: TrackState, rec: _DogRecord, health: DogHealth, now: float) -> None:
        """The track turned out not to be a dog."""
        if rec.rejected:
            return
        rec.rejected = True
        if rec.db_id is None:
            return
        if not rec.announced:            # seen too briefly to matter: forget it completely
            self.db.delete_dog(rec.db_id)
            (self.storage_dir / f"dogs/dog_{rec.db_id}.jpg").unlink(missing_ok=True)
            self._records[state.track_id] = _DogRecord(rejected=True)
            return
        self.db.set_not_dog(rec.db_id, True)
        looks = f" (the detector also sees a {health.other_animal})" if health.other_animal else ""
        self.db.add_event(self.source_id, "not_a_dog", f"Dog #{rec.db_id} is probably not a dog{looks}",
                          dog_id=rec.db_id, snapshot=f"dogs/dog_{rec.db_id}.jpg", ts=now)

    def _accept_again(self, rec: _DogRecord) -> None:
        rec.rejected = False
        if rec.db_id is not None:
            self.db.set_not_dog(rec.db_id, False)

    @staticmethod
    def _crop(frame: np.ndarray, box) -> np.ndarray:
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = box
        return frame[int(max(0, y1)):int(min(h, y2)), int(max(0, x1)):int(min(w, x2))]

    def _store(self, state: TrackState, rec: _DogRecord, raw: np.ndarray, box, now: float,
               health: DogHealth | None = None) -> None:
        if rec.db_id is None:
            rec.db_id = self.db.add_dog(self.source_id, state.track_id, now, state.confidence)
        rec.max_speed = max(rec.max_speed, state.speed)
        snapshot = None
        best = None
        if (state.confidence > rec.best_conf + 0.03 and now - rec.last_snap >= SNAPSHOT_EVERY) \
                or rec.last_snap == 0:
            snapshot = self._save_crop(raw, box, f"dogs/dog_{rec.db_id}.jpg")
            if snapshot:
                rec.best_conf = max(rec.best_conf, state.confidence)
                best = rec.best_conf
                rec.last_snap = now

        if not rec.announced and state.duration >= ANNOUNCE_AFTER:
            rec.announced = True
            self.db.add_event(self.source_id, "dog_appeared",
                              f"Dog #{rec.db_id} appeared", dog_id=rec.db_id,
                              snapshot=f"dogs/dog_{rec.db_id}.jpg", ts=now)

        if now - rec.last_obs >= OBSERVATION_EVERY:
            rec.last_obs = now
            # Positions are stored as fractions of the frame (0..1) so the
            # heat map works the same for every camera resolution.
            fh, fw = raw.shape[:2]
            centre = (round(state.center[0] / fw, 4), round(state.center[1] / fh, 4))
            self.db.add_observation(rec.db_id, now, centre, state.speed,
                                    state.activity, state.confidence)
            sick = health.sick if health is not None else None
            self.db.update_dog(rec.db_id, last_seen=now, seconds_in=state.seconds_in,
                               max_speed=rec.max_speed, best_confidence=best, snapshot=snapshot,
                               sick_score=round(sick, 4) if sick is not None else None,
                               health_checks=health.sick_votes if health is not None else None)
        elif snapshot:
            self.db.update_dog(rec.db_id, last_seen=now, seconds_in=state.seconds_in,
                               max_speed=rec.max_speed, best_confidence=best, snapshot=snapshot)

    def _dog_left(self, state: TrackState, now: float) -> None:
        rec = self._records.pop(state.track_id, None)
        self.health.forget(state.track_id)
        if rec is None or rec.db_id is None:
            return
        if rec.rejected:                 # not a dog: already marked, no "left" event
            return
        self.db.update_dog(rec.db_id, last_seen=state.last_seen, seconds_in=state.seconds_in,
                           max_speed=rec.max_speed)
        if rec.announced:
            self.db.add_event(self.source_id, "dog_left",
                              f"Dog #{rec.db_id} left after {state.duration:.0f}s",
                              dog_id=rec.db_id, ts=now)

    def _flush_all(self, now: float) -> None:
        for state in list(self.behaviour.tracks.values()):
            self._dog_left(state, now)
        self.behaviour.tracks.clear()

    def _save_crop(self, frame: np.ndarray, box, rel_path: str) -> str | None:
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = box
        pad_x, pad_y = (x2 - x1) * 0.1, (y2 - y1) * 0.1
        x1, y1 = int(max(0, x1 - pad_x)), int(max(0, y1 - pad_y))
        x2, y2 = int(min(w, x2 + pad_x)), int(min(h, y2 + pad_y))
        crop = frame[y1:y2, x1:x2]
        if crop.size == 0:
            return None
        path = self.storage_dir / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        return rel_path if cv2.imwrite(str(path), crop) else None

    def _raise_alert(self, alert, annotated: np.ndarray, now: float) -> None:
        self._alert_count = getattr(self, "_alert_count", 0) + 1
        rel = f"alerts/{self.source_id}_{int(now * 1000)}_{self._alert_count}.jpg"
        path = self.storage_dir / rel
        snapshot = rel if cv2.imwrite(str(path), annotated) else None
        event_id = self.db.add_event(self.source_id, alert.type, alert.message, dog_id=alert.dog_id,
                                     snapshot=snapshot, ts=now)
        if not self.settings.alert_clips:
            return
        # Alerts close together share one clip.
        for job in self._clip_jobs:
            if now - job["start"] < 1.0:
                job["events"].append(event_id)
                return
        self._clip_jobs.append({"start": now, "until": now + CLIP_AFTER, "events": [event_id],
                                "frames": list(self._recent),
                                "file": f"alerts/{self.source_id}_{int(now * 1000)}.webm"})

    def _collect_clip_frames(self, jpg: bytes, now: float) -> None:
        self._recent.append((now, jpg))
        while self._recent and now - self._recent[0][0] > CLIP_BEFORE:
            self._recent.popleft()
        if not self._clip_jobs:
            return
        still = []
        for job in self._clip_jobs:
            job["frames"].append((now, jpg))
            if now >= job["until"]:
                self._save_clip(job)
            else:
                still.append(job)
        self._clip_jobs = still

    def _save_clip(self, job: dict, background: bool = True) -> None:
        def work():
            try:
                if write_clip(job["frames"], self.storage_dir / job["file"], CLIP_FPS):
                    for event_id in job["events"]:
                        self.db.set_event_clip(event_id, job["file"])
            except Exception as e:      # a clip is a bonus: never break detection over it
                print(f"[clip] {job['file']}: {e}")

        if background:
            threading.Thread(target=work, name="alert-clip", daemon=True).start()
        else:
            work()

    # -- drawing ---------------------------------------------------------------

    def _draw_zones(self, img: np.ndarray, dogs: list[DogView], w: int, h: int) -> None:
        if not self.alerts.zones:
            return
        occupied = {z.id for d in dogs for z in self.alerts.zones_containing(d.box, w, h)}
        overlay = img.copy()
        for zone in self.alerts.zones:
            pts = np.array([(x * w, y * h) for x, y in zone.points], np.int32).reshape(-1, 1, 2)
            colour = ZONE_ACTIVE_COLOUR if zone.id in occupied else ZONE_COLOUR
            cv2.fillPoly(overlay, [pts], colour)
            cv2.polylines(img, [pts], True, colour, 2, cv2.LINE_AA)
            x, y = pts[:, 0, 0].min(), pts[:, 0, 1].min()
            cv2.putText(img, zone.name, (int(x) + 4, int(y) + 18), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                        colour, 2, cv2.LINE_AA)
        cv2.addWeighted(overlay, 0.18, img, 0.82, 0, dst=img)

    def _draw_dog(self, img: np.ndarray, state: TrackState, rec: _DogRecord, box,
                  health: DogHealth | None = None) -> None:
        colour = COLOURS[state.activity]
        x1, y1, x2, y2 = map(int, box)
        if self.settings.draw_trails and len(state.trail) > 1:
            pts = np.array(state.trail, np.int32).reshape(-1, 1, 2)
            cv2.polylines(img, [pts], False, colour, 2, cv2.LINE_AA)
        cv2.rectangle(img, (x1, y1), (x2, y2), colour, 2)
        label = f"Dog #{rec.db_id}  {state.label or state.activity}  {state.speed:.2f}"
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 1)
        ty = max(th + 6, y1)
        cv2.rectangle(img, (x1, ty - th - 6), (x1 + tw + 6, ty), colour, -1)
        cv2.putText(img, label, (x1 + 3, ty - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                    (255, 255, 255), 1, cv2.LINE_AA)
        if health is not None and health.level in ("medium", "high"):
            tag = f"looks sick? {health.sick * 100:.0f}%"
            (gw, gh), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
            gy = min(img.shape[0] - 2, y2 + gh + 6)
            cv2.rectangle(img, (x1, gy - gh - 6), (x1 + gw + 6, gy), SICK_COLOUR, -1)
            cv2.putText(img, tag, (x1 + 3, gy - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                        (255, 255, 255), 1, cv2.LINE_AA)

    @staticmethod
    def _draw_other(img: np.ndarray, box, text: str) -> None:
        """Thin grey box for a track that isn't (or isn't yet) treated as a dog."""
        x1, y1, x2, y2 = map(int, box)
        cv2.rectangle(img, (x1, y1), (x2, y2), NOT_DOG_COLOUR, 1)
        cv2.putText(img, text, (x1 + 3, max(14, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                    NOT_DOG_COLOUR, 1, cv2.LINE_AA)

    def _draw_hud(self, img: np.ndarray, dogs: int, people: int, fps: float,
                  audio: dict | None = None) -> None:
        text = f"{self.camera.name}  |  dogs {dogs}  people {people}  |  {fps:.1f} fps"
        if audio and audio.get("level_db") is not None:
            text += f"  |  sound {audio['level_db']:.0f} dB" + ("  LOUD" if audio.get("loud") else "")
        (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 1)
        x2, y2 = min(img.shape[1], tw + 20), th + 16
        strip = img[0:y2, 0:x2]
        img[0:y2, 0:x2] = (strip * 0.35).astype(img.dtype)     # darken behind the text
        cv2.putText(img, text, (10, th + 8), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                    (255, 255, 255), 1, cv2.LINE_AA)

    @staticmethod
    def _dog_json(state: TrackState, rec: _DogRecord, box) -> dict:
        x1, y1, x2, y2 = (round(float(v), 1) for v in box)
        return {
            "dog_id": rec.db_id,
            "track_id": state.track_id,
            "box": [x1, y1, x2, y2],
            "activity": state.activity,
            "behaviour": state.label,                 # classifier label, None without a model
            "behaviour_conf": round(state.label_conf, 3) if state.label else None,
            "speed": round(state.speed, 3),
            "confidence": round(state.confidence, 3),
            "seconds_visible": round(state.duration, 1),
            "trail": list(state.trail)[-15:],
        }
