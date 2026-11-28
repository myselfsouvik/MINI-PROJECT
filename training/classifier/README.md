# Image classifier: healthy / sick / not a dog

A MobileNetV2 (ImageNet weights, frozen) turns a photo into 1,280 numbers; we train only the last layer
on those, with flipped / cropped / brightened copies of each photo. Results come from 5-fold
stratified cross-validation, so every photo is scored by a model that never saw it.

## Train

    python -m training.classifier.train

Photos go in one folder per class (names are matched loosely: `rabid` counts as `sick`):

    training/classifier/data/healthy/
    training/classifier/data/sick/
    training/classifier/data/not_dog/

It writes `models/dog_classifier.pt` and `models/dog_classifier.json` (classes, photo counts and the
cross-validation accuracy, F1 and confusion matrix). Restart the server or press
**Load the classifier again** in Settings.

## Current model

34 photos from our teammate's dataset (10 healthy, 12 sick, 12 not a dog):
accuracy 0.82, macro F1 0.82.

| true \ predicted | healthy | sick | not_dog |
|---|---|---|---|
| healthy | 8 | 2 | 0 |
| sick | 2 | 10 | 0 |
| not_dog | 1 | 1 | 10 |

That is too few photos to trust the sick score: the app shows a warning and keeps the illness alert
off until every class has 50+ photos. The not-a-dog filter also uses the detector itself (a cat /
cow / horse box in the same place), which works without the classifier.

The photos are not in git (`training/**/data/` is ignored).
