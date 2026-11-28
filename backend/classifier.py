"""
Dog image classifier: looks at the crop of one dog and says how likely it is

    healthy   a dog with no visible signs of illness
    sick      a dog with visible signs (drooling, wounds, mange, very thin, ...)
    not_dog   not a dog at all (cat, goat, cow, bag, ...): the detector was wrong

It is a MobileNetV2 (pretrained on ImageNet) whose last layer we train on our
own photos, see training/classifier. The files are

    models/dog_classifier.pt     weights (a plain state_dict, loaded with weights_only=True)
    models/dog_classifier.json   class names + test results from training

The model only looks at one picture. A "sick" score means the picture looks like
the sick dogs it was trained on; it is NOT a diagnosis of rabies or any illness.

The same preprocessing (``preprocess``) is used for training and in the live
server, so the model sees identical input in both places.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

IMAGE_SIZE = 224
MEAN = (0.485, 0.456, 0.406)
STD = (0.229, 0.224, 0.225)

# Folder names the training data may use, mapped to the three meanings above.
LABEL_ALIASES = {
    "healthy": "healthy", "normal": "healthy", "dog": "healthy",
    "sick": "sick", "rabid": "sick", "symptoms": "sick", "unwell": "sick", "ill": "sick",
    "not_dog": "not_dog", "notdog": "not_dog", "other": "not_dog", "non_dog": "not_dog",
}


def canonical(label: str) -> str | None:
    return LABEL_ALIASES.get(str(label).strip().lower())


def build_network(num_classes: int, pretrained: bool = False):
    """MobileNetV2 with a new last layer. ``pretrained`` downloads ImageNet weights (training only)."""
    import torch.nn as nn
    from torchvision import models

    weights = models.MobileNet_V2_Weights.IMAGENET1K_V1 if pretrained else None
    net = models.mobilenet_v2(weights=weights)
    net.classifier[1] = nn.Linear(net.classifier[1].in_features, num_classes)
    return net


def preprocess(rgb: np.ndarray):
    """RGB uint8 image (H, W, 3) -> normalised float tensor (3, 224, 224)."""
    import cv2
    import torch

    img = cv2.resize(rgb, (IMAGE_SIZE, IMAGE_SIZE), interpolation=cv2.INTER_AREA)
    x = torch.from_numpy(img).float().div_(255.0).permute(2, 0, 1)
    mean = torch.tensor(MEAN).view(3, 1, 1)
    std = torch.tensor(STD).view(3, 1, 1)
    return (x - mean) / std


def meta_path_for(weights: Path) -> Path:
    return Path(weights).with_suffix(".json")


class DogClassifier:
    """Loads the trained classifier and scores dog crops (BGR, straight from OpenCV)."""

    def __init__(self, weights_path: str | Path):
        import torch

        self.path = Path(weights_path)
        state = torch.load(self.path, map_location="cpu", weights_only=True)
        num_classes = int(state["classifier.1.weight"].shape[0])

        meta = {}
        meta_file = meta_path_for(self.path)
        # Older files from the first prototype used "cnn_meta.json" next to the weights.
        for candidate in (meta_file, self.path.parent / "cnn_meta.json"):
            if candidate.is_file():
                meta = json.loads(candidate.read_text(encoding="utf-8"))
                break
        classes = meta.get("classes")
        if not classes or len(classes) != num_classes:
            raise ValueError(f"{self.path.name}: {num_classes} outputs but the class list "
                             f"in {meta_file.name} is {classes!r}")
        self.raw_classes = list(classes)
        self.classes = [canonical(c) or str(c) for c in classes]
        self.metrics = meta.get("metrics")
        self.trained = meta.get("trained")

        self.net = build_network(num_classes)
        self.net.load_state_dict(state)
        self.net.eval()

    @classmethod
    def load_if_exists(cls, path: str | Path) -> "DogClassifier | None":
        p = Path(path)
        if not p.is_file():
            return None
        try:
            return cls(p)
        except Exception as e:           # a broken file must not stop the server
            print(f"[classifier] can't load {p.name}: {e}")
            return None

    @property
    def can_reject(self) -> bool:
        return "not_dog" in self.classes

    def predict(self, crops_bgr: list[np.ndarray]) -> list[dict[str, float]]:
        """Probabilities per crop, e.g. {"healthy": 0.8, "sick": 0.15, "not_dog": 0.05}."""
        import cv2
        import torch

        good = [c for c in crops_bgr if c is not None and c.size and min(c.shape[:2]) >= 8]
        if not good:
            return [{} for _ in crops_bgr]
        batch = torch.stack([preprocess(cv2.cvtColor(c, cv2.COLOR_BGR2RGB)) for c in good])
        with torch.inference_mode():
            probs = torch.softmax(self.net(batch), dim=1).numpy()
        out, it = [], iter(probs)
        for c in crops_bgr:
            if c is None or not c.size or min(c.shape[:2]) < 8:
                out.append({})
            else:
                row = next(it)
                out.append({name: float(p) for name, p in zip(self.classes, row)})
        return out

    def info(self) -> dict:
        return {"file": self.path.name, "classes": self.classes, "metrics": self.metrics,
                "trained": self.trained}
