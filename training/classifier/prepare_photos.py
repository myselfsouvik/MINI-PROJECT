"""
Clean the photos of https://github.com/SLaha2005/DOG_RABIES-DETECTION for training.

    git clone -c core.longpaths=true https://github.com/SLaha2005/DOG_RABIES-DETECTION.git
    python -m training.classifier.prepare_photos path/to/DOG_RABIES-DETECTION/data/images

Writes training/classifier/data/{healthy,sick,not_dog}/ (not in git). It
    1. moves the dogs in not_dog/ to healthy: pet_50 to pet_199 are bulldogs, pit bulls and
       basset hounds (fetch_pets.py took every Oxford-IIIT Pet breed for a cat),
    2. leaves out the pictures in excluded_photos.txt (posters, slides, drawings, ...),
    3. drops copies of the same photo,
    4. cuts out the animal with the detector, because the live server also scores crops.
"""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

import numpy as np

from backend.classifier import build_network, canonical
from training.classifier.train import DEFAULT_DATA, IMAGE_TYPES, ROOT, embed

EXCLUDED = Path(__file__).with_name("excluded_photos.txt")
SAME_PHOTO = 0.95       # cosine similarity of two embeddings above which they are the same photo
MAX_SIDE = 800
DOG = "dog"
NOT_DOGS = {"cat", "cow", "horse", "sheep", "bear", "elephant", "zebra", "giraffe", "bird", "person"}


def true_label(folder: str, stem: str) -> str | None:
    """The class of a photo, with the mislabelled Oxford pets corrected."""
    pet = re.fullmatch(r"pet_(\d+)", stem)
    if folder == "not_dog" and pet and 50 <= int(pet[1]) <= 199:
        return "healthy"
    return canonical(folder)


def read_rgb(path: Path) -> np.ndarray:
    from PIL import Image, ImageOps

    name = str(path.resolve())
    if os.name == "nt":
        name = "\\\\?\\" + name          # one file name is too long for Windows otherwise
    with Image.open(name) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((1600, 1600))
        return np.asarray(im)


def cut_out(rgb: np.ndarray, label: str, detector) -> np.ndarray:
    """The surest animal of the right kind, or the whole photo (close-ups often have no box)."""
    wanted = NOT_DOGS if label == "not_dog" else {DOG}
    ids = [i for i, n in detector.names.items() if n in wanted]
    boxes = detector.predict(rgb[:, :, ::-1], classes=ids, conf=0.25, imgsz=960, verbose=False)[0].boxes
    if boxes is None or not len(boxes):
        return rgb
    x1, y1, x2, y2 = (int(v) for v in boxes.xyxy[int(boxes.conf.argmax())].tolist())
    crop = rgb[max(0, y1):y2, max(0, x1):x2]
    return crop if min(crop.shape[:2]) >= 48 else rgb


def main() -> None:
    from PIL import Image
    from ultralytics import YOLO

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("photos", type=Path, help="data/images of the cloned repo")
    ap.add_argument("--out", type=Path, default=DEFAULT_DATA)
    a = ap.parse_args()
    if a.out.exists() and any(a.out.rglob("*.*")):
        raise SystemExit(f"{a.out} already has photos. Move them away first.")

    excluded = {s for s in EXCLUDED.read_text(encoding="utf-8").splitlines() if s and not s.startswith("#")}
    images, labels, names, left_out, moved = [], [], [], 0, 0
    for folder in sorted(p for p in a.photos.iterdir() if p.is_dir()):
        for f in sorted(folder.iterdir()):
            label = true_label(folder.name, f.stem)
            if label is None or f.suffix.lower() not in IMAGE_TYPES:
                continue
            if f"{folder.name}/{f.name}" in excluded:
                left_out += 1
                continue
            moved += label != canonical(folder.name)
            images.append(read_rgb(f))
            labels.append(label)
            names.append(f"{folder.name}_{f.stem}"[:70])
    if not images:
        raise SystemExit(f"No photos in {a.photos}/healthy, rabid and not_dog.")

    e = embed(images, build_network(3, pretrained=True).eval()).numpy()
    e /= np.linalg.norm(e, axis=1, keepdims=True)
    keep: list[int] = []
    for i in range(len(images)):
        if not keep or (e[keep] @ e[i]).max() < SAME_PHOTO:
            keep.append(i)

    detector = YOLO(str(ROOT / "models" / "yolo11n.pt"))
    for i in keep:
        out = a.out / labels[i] / f"{names[i]}.jpg"
        out.parent.mkdir(parents=True, exist_ok=True)
        im = Image.fromarray(cut_out(images[i], labels[i], detector))
        im.thumbnail((MAX_SIDE, MAX_SIDE))
        im.save(out, quality=92)

    kept = [labels[i] for i in keep]
    print(f"Moved from not_dog to healthy: {moved}\nLeft out: {left_out}\nCopies dropped: {len(images) - len(keep)}")
    print(f"Saved {len(keep)} photos in {a.out}: " + ", ".join(f"{kept.count(c)} {c}" for c in sorted(set(kept))))


if __name__ == "__main__":
    main()
