# Image classifier: healthy / sick / not a dog

A MobileNetV2 (ImageNet weights, frozen) turns a photo into 1,280 numbers; we train only the last layer
on those, with flipped / cropped / brightened copies of each photo. Results come from 5-fold
stratified cross-validation, so every photo is scored by a model that never saw it or a look-alike.

## Train

    python -m training.classifier.train

Photos go in one folder per class (names are matched loosely: `rabid` counts as `sick`):

    training/classifier/data/healthy/
    training/classifier/data/sick/
    training/classifier/data/not_dog/

It writes `models/dog_classifier.pt` and `models/dog_classifier.json` (classes, photo counts and the
cross-validation accuracy, F1 and confusion matrix). Restart the server or press
**Load the classifier again** in Settings.

## Get the photos

    git clone -c core.longpaths=true https://github.com/SLaha2005/DOG_RABIES-DETECTION.git
    python -m training.classifier.prepare_photos path/to/DOG_RABIES-DETECTION/data/images

`prepare_photos.py` cleans our teammate's 655 photos: it moves 150 dogs out of `not_dog`, leaves out the
86 posters, drawings and collages in `excluded_photos.txt`, drops 24 copies and cuts out the animal.

## Current model

545 photos (352 healthy, 123 sick, 70 not a dog): accuracy 0.88, macro F1 0.87.

| true \ predicted | healthy | sick | not_dog |
|---|---|---|---|
| healthy | 331 | 21 | 0 |
| sick | 37 | 86 | 0 |
| not_dog | 7 | 1 | 62 |

Limits:
- The sick photos come from web searches. Many are snarling dogs, none has a confirmed diagnosis, and
  30% of them are missed. Keep the illness alert off until the model is tested on real street dogs.
- Nearly all `not_dog` photos are cats. Add cows, goats and people. The not-a-dog filter also uses the
  detector itself (a cat / cow / horse box in the same place), which works without the classifier.

The photos are not in git (`training/**/data/` is ignored).
