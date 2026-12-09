"""
Train the dog image classifier (healthy / sick / not_dog).

    python -m training.classifier.train                       # photos in training/classifier/data/
    python -m training.classifier.train --data path/to/photos --folds 5

Photos go in one folder per class (folder names are matched loosely, e.g.
"rabid" counts as "sick", "other" as "not_dog"):

    training/classifier/data/
        healthy/   dog photos with no visible signs of illness
        sick/      dogs with visible signs (drooling, wounds, mange, very thin, ...)
        not_dog/   cats, goats, cows, bags, people: things the detector mistakes for dogs

How it works
    1. A MobileNetV2 pretrained on ImageNet turns every photo into 1,280 numbers
       (an "embedding"). Its layers stay frozen: with a few dozen photos per class,
       training them would only memorise the photos.
    2. We train the last layer (1,280 -> number of classes) on those embeddings.
       Training photos are also shown flipped, cropped and with changed brightness
       ("augmentation"), so the layer learns the dog, not the exact picture.
    3. Cross-validation: the photos are split into K folds; each fold is predicted
       by a model that never saw it. That gives honest accuracy, F1 and a confusion
       matrix even with a small dataset (a single 80/20 split of 34 photos would
       test on 7 photos). Photos that look almost the same (the same dog, or
       another crop of the same picture) always go in the same fold.
    4. The final model is trained on all photos and saved as
           models/dog_classifier.pt     weights (the server loads them at start)
           models/dog_classifier.json   class names + the cross-validation results

The live server (backend/classifier.py) uses exactly the same preprocessing.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import cv2
import numpy as np

from backend.classifier import build_network, canonical, preprocess

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA = ROOT / "training" / "classifier" / "data"
DEFAULT_OUT = ROOT / "models" / "dog_classifier.pt"
CLASS_ORDER = ["healthy", "sick", "not_dog"]
IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


# -- data ---------------------------------------------------------------------

def load_images(data_dir: Path) -> tuple[list[np.ndarray], list[str], list[str]]:
    """RGB images, their class and their file name, from one folder per class."""
    from PIL import Image

    images, labels, names = [], [], []
    if not data_dir.is_dir():
        raise SystemExit(f"No folder {data_dir}. Put photos in {data_dir}/healthy, sick and not_dog.")
    for folder in sorted(p for p in data_dir.iterdir() if p.is_dir()):
        label = canonical(folder.name)
        if label is None:
            print(f"  skipping folder {folder.name!r} (not healthy / sick / not_dog)")
            continue
        for f in sorted(folder.iterdir()):
            if f.suffix.lower() not in IMAGE_TYPES:
                continue
            try:
                with Image.open(f) as im:
                    images.append(np.asarray(im.convert("RGB")))
            except Exception as e:
                print(f"  can't read {f.name}: {e}")
                continue
            labels.append(label)
            names.append(f"{folder.name}/{f.name}")
    return images, labels, names


def augment(rgb: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """A random flip, crop (70-100% of the picture) and brightness / contrast change."""
    h, w = rgb.shape[:2]
    scale = rng.uniform(0.7, 1.0)
    ch, cw = max(8, int(h * scale)), max(8, int(w * scale))
    y, x = rng.integers(0, h - ch + 1), rng.integers(0, w - cw + 1)
    out = rgb[y:y + ch, x:x + cw]
    if rng.random() < 0.5:
        out = out[:, ::-1]
    alpha, beta = rng.uniform(0.75, 1.25), rng.uniform(-25, 25)
    return np.clip(out.astype(np.float32) * alpha + beta, 0, 255).astype(np.uint8)


def embed(images: list[np.ndarray], net, batch: int = 16):
    """1,280-number embedding per image from the frozen MobileNetV2 body."""
    import torch

    out = []
    with torch.inference_mode():
        for i in range(0, len(images), batch):
            x = torch.stack([preprocess(np.ascontiguousarray(im)) for im in images[i:i + batch]])
            out.append(net.features(x).mean(dim=(2, 3)))
    return torch.cat(out)


# -- training the last layer -----------------------------------------------------

def train_head(x, y, num_classes: int, epochs: int = 300, seed: int = 0):
    """
    Logistic-regression-style last layer. Rare classes get no extra weight: with few not_dog
    photos that made the model call real dogs "not a dog", and the app hides those.
    """
    import torch
    import torch.nn as nn

    torch.manual_seed(seed)
    head = nn.Linear(x.shape[1], num_classes)
    loss_fn = nn.CrossEntropyLoss()
    opt = torch.optim.Adam(head.parameters(), lr=0.01, weight_decay=1e-2)
    for _ in range(epochs):
        opt.zero_grad()
        loss = loss_fn(head(x), y)
        loss.backward()
        opt.step()
    return head


def look_alike_groups(x, threshold: float = 0.85) -> np.ndarray:
    """Group number per photo; photos linked by very similar embeddings share one."""
    from scipy.sparse.csgraph import connected_components

    e = x.numpy() / np.linalg.norm(x.numpy(), axis=1, keepdims=True)
    return connected_components(e @ e.T >= threshold, directed=False)[1]


def views(idx, center, augmented):
    """Training rows for these images: the plain view plus every augmented view."""
    import torch

    xs = [center[idx]] + [augmented[:, k][idx] for k in range(augmented.shape[1])]
    return torch.cat(xs)


def metrics(y_true: list[str], y_pred: list[str], classes: list[str], folds: int) -> dict:
    from sklearn.metrics import accuracy_score, confusion_matrix, f1_score, precision_recall_fscore_support

    p, r, f, s = precision_recall_fscore_support(y_true, y_pred, labels=classes, zero_division=0)
    return {
        "method": f"{folds}-fold stratified cross-validation (each photo predicted by a model that never saw it "
                  "or a look-alike)",
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 4),
        "macro_f1": round(float(f1_score(y_true, y_pred, labels=classes, average="macro", zero_division=0)), 4),
        "per_class": {c: {"precision": round(float(p[i]), 4), "recall": round(float(r[i]), 4),
                          "f1": round(float(f[i]), 4), "support": int(s[i])} for i, c in enumerate(classes)},
        "labels": classes,
        "confusion_matrix": confusion_matrix(y_true, y_pred, labels=classes).tolist(),
        "folds": folds,
    }


def print_report(m: dict) -> None:
    classes = m["labels"]
    print(f"\nCross-validated results ({m['folds']} folds)")
    print(f"  accuracy  {m['accuracy']:.3f}")
    print(f"  macro F1  {m['macro_f1']:.3f}\n")
    print(f"  {'class':<10}{'precision':>10}{'recall':>8}{'f1':>8}{'photos':>8}")
    for c in classes:
        pc = m["per_class"][c]
        print(f"  {c:<10}{pc['precision']:>10.2f}{pc['recall']:>8.2f}{pc['f1']:>8.2f}{pc['support']:>8}")
    print("\n  confusion matrix (rows = true class, columns = predicted)")
    print("  " + " " * 10 + "".join(f"{c:>10}" for c in classes))
    for c, row in zip(classes, m["confusion_matrix"]):
        print(f"  {c:<10}" + "".join(f"{v:>10}" for v in row))


# -- main ---------------------------------------------------------------------------

def run(data_dir: Path, out: Path, folds: int = 5, aug_views: int = 6, seed: int = 0) -> dict:
    import torch
    from sklearn.model_selection import StratifiedGroupKFold

    images, labels, names = load_images(data_dir)
    classes = [c for c in CLASS_ORDER if c in set(labels)]
    counts = {c: labels.count(c) for c in classes}
    print(f"Photos: {len(images)}  {counts}")
    if len(classes) < 2:
        raise SystemExit("Need photos of at least 2 classes.")
    smallest = min(counts.values())
    folds = max(2, min(folds, smallest))
    if smallest < 2:
        raise SystemExit("Every class needs at least 2 photos.")

    print("Loading MobileNetV2 (ImageNet weights are downloaded once, about 14 MB)...")
    torch.manual_seed(seed)
    net = build_network(len(classes), pretrained=True).eval()

    rng = np.random.default_rng(seed)
    t0 = time.time()
    center = embed(images, net)
    augmented = torch.stack([embed([augment(im, rng) for im in images], net) for _ in range(aug_views)], dim=1)
    print(f"Embedded {len(images)} photos x {aug_views + 1} views in {time.time() - t0:.0f}s")

    y_all = torch.tensor([classes.index(l) for l in labels])
    reps = 1 + aug_views

    # 1. Honest results: every photo predicted by a model trained without it.
    predicted = [None] * len(images)
    groups = look_alike_groups(center)
    skf = StratifiedGroupKFold(n_splits=folds, shuffle=True, random_state=seed)
    for train_idx, test_idx in skf.split(np.zeros(len(labels)), labels, groups):
        head = train_head(views(train_idx, center, augmented), y_all[train_idx].repeat(reps), len(classes), seed=seed)
        with torch.inference_mode():
            pred = head(center[test_idx]).argmax(dim=1)
        for i, p in zip(test_idx, pred.tolist()):
            predicted[i] = classes[p]
    m = metrics(labels, predicted, classes, folds)
    print_report(m)
    wrong = [f"{n} -> {p}" for n, l, p in zip(names, labels, predicted) if l != p]
    if wrong:
        print("\n  photos predicted wrongly:\n    " + "\n    ".join(wrong[:20]))

    # 2. Final model on every photo, written into the full network so the server needs one file.
    all_idx = np.arange(len(images))
    head = train_head(views(all_idx, center, augmented), y_all.repeat(reps), len(classes), seed=seed)
    with torch.no_grad():
        net.classifier[1].weight.copy_(head.weight)
        net.classifier[1].bias.copy_(head.bias)

    out.parent.mkdir(parents=True, exist_ok=True)
    torch.save(net.state_dict(), out)
    meta = {"classes": classes, "trained": time.strftime("%Y-%m-%d %H:%M"), "photos": counts,
            "model": "MobileNetV2 (ImageNet) + our trained last layer", "metrics": m,
            "note": "Scores how much a photo looks like the training photos of sick dogs. Not a diagnosis."}
    out.with_suffix(".json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"\nSaved {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out} and its .json")
    print("Restart the server (or press Reload on the Settings page) to use it.")
    return meta


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, default=DEFAULT_DATA, help="folder with one sub-folder per class")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--views", type=int, default=6, help="augmented copies of each training photo")
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    run(a.data, a.out, a.folds, a.views, a.seed)


if __name__ == "__main__":
    main()
