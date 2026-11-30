"""
Per-dog results of the image classifier, smoothed over time, and the not-a-dog filter.

Every tracked dog is checked now and then (often while it is new, then every
couple of seconds). Each check is a *vote*:

    {"healthy": 0.7, "sick": 0.2, "not_dog": 0.1}   from the image classifier
    {"not_dog": 1.0}                                 the detector also saw a cat / cow /
                                                     horse ... in the same place, and was
                                                     at least as sure about it
    {"not_dog": 0.0}                                 no classifier, nothing else there

The last few votes are averaged, so one bad frame (motion blur, half the dog
hidden) doesn't change the result.

    is_not_dog   average not_dog >= NOT_DOG_THRESHOLD over at least MIN_VOTES votes.
                 The pipeline then stops treating the track as a dog: no box, no
                 alerts, nothing stored. It can change back if later votes disagree.
    sick         average "sick" score. It says how much the dog *looks like* the
                 sick dogs in our training photos. It is not a diagnosis.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

MIN_VOTES = 2                 # votes needed before deciding dog / not a dog
CLEAR_DOG = 0.2               # ...unless the first one is clearly a dog (not_dog below this): then one is enough
NOT_DOG_THRESHOLD = 0.5
KEEP_VOTES = 8                # how many recent votes are averaged
FAST_CHECKS_FOR = 3.0         # seconds after a dog appears with frequent checks
FAST_EVERY = 0.25
SLOW_EVERY = 2.0
OVERLAP_IOU = 0.5             # dog box and other-animal box this similar = same thing
ILLNESS_MIN_VOTES = 6         # sick votes needed before an illness alert
ILLNESS_THRESHOLD = 0.75
LEVELS = ((0.7, "high"), (0.4, "medium"), (0.0, "low"))

# COCO animals that get mistaken for dogs on our streets.
OTHER_ANIMALS = ("cat", "horse", "sheep", "cow", "bird", "bear", "elephant", "zebra", "giraffe")


def iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    iw = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    ih = max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = iw * ih
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / union if union > 0 else 0.0


def overlapping_animal(box, conf: float, others: list[tuple]) -> str | None:
    """Name of another animal the detector saw in the same place, at least as confidently."""
    for other_box, other_conf, name in others:
        if other_conf >= conf - 0.05 and iou(box, other_box) >= OVERLAP_IOU:
            return name
    return None


@dataclass
class DogHealth:
    votes: deque = field(default_factory=lambda: deque(maxlen=KEEP_VOTES))
    first_check: float | None = None
    last_check: float = -1e9
    other_animal: str | None = None      # last animal name the detector saw here
    sick_votes: int = 0                  # all-time number of classifier votes
    alerted: bool = False

    def mean(self, key: str) -> float | None:
        vals = [v[key] for v in self.votes if key in v]
        return sum(vals) / len(vals) if vals else None

    @property
    def decided(self) -> bool:
        # One clear "dog" vote is enough to show it straight away; anything doubtful waits for
        # a second look. Later votes can still turn it into "not a dog".
        if len(self.votes) == 1:
            return self.votes[0].get("not_dog", 0.0) < CLEAR_DOG
        return len(self.votes) >= MIN_VOTES

    @property
    def is_not_dog(self) -> bool:
        nd = self.mean("not_dog")
        return self.decided and nd is not None and nd >= NOT_DOG_THRESHOLD

    @property
    def sick(self) -> float | None:
        return self.mean("sick")

    @property
    def level(self) -> str | None:
        s = self.sick
        if s is None or sum(1 for v in self.votes if "sick" in v) < 3:
            return None
        return next(name for limit, name in LEVELS if s >= limit)

    def summary(self) -> dict:
        s = self.sick
        return {"checks": len(self.votes), "sick": round(s, 3) if s is not None else None,
                "level": self.level, "not_dog": self.is_not_dog, "looks_like": self.other_animal}


class HealthTracker:
    def __init__(self):
        self.dogs: dict[int, DogHealth] = {}

    def get(self, track_id: int) -> DogHealth:
        return self.dogs.setdefault(track_id, DogHealth())

    def due(self, track_id: int, now: float) -> bool:
        h = self.get(track_id)
        if h.first_check is None:
            return True
        every = FAST_EVERY if now - h.first_check < FAST_CHECKS_FOR else SLOW_EVERY
        return now - h.last_check >= every

    def add_vote(self, track_id: int, now: float, probs: dict | None, other_animal: str | None) -> DogHealth:
        h = self.get(track_id)
        if h.first_check is None:
            h.first_check = now
        h.last_check = now
        vote = dict(probs or {})
        if other_animal:
            vote["not_dog"] = 1.0
            h.other_animal = other_animal
        vote.setdefault("not_dog", 0.0)
        if "sick" in vote:
            h.sick_votes += 1
        h.votes.append(vote)
        return h

    def illness_alert_due(self, track_id: int) -> bool:
        """True once per dog, when it has looked sick for long enough."""
        h = self.get(track_id)
        if h.alerted or h.is_not_dog or h.sick_votes < ILLNESS_MIN_VOTES:
            return False
        if (h.sick or 0.0) >= ILLNESS_THRESHOLD:
            h.alerted = True
            return True
        return False

    def forget(self, track_id: int) -> None:
        self.dogs.pop(track_id, None)

    def clear(self) -> None:
        self.dogs.clear()
