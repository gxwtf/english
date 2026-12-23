"""Read separate printed rows where two pink highlighter strokes touch."""

from itertools import combinations

import cv2 as cv
import numpy as np

from ocr_curved_strokes import _overlap, _separate_baselines
from ocr_local_highlight_rows import _recognize_view


def _pink_paint(image):
    blue, green, red = cv.split(image)
    return np.uint8((red >= 160) & (green >= 76) & (cv.subtract(red, green) >= 30)
                    & (cv.subtract(blue, green) >= 5))


def recover_adjacent_pink_rows(image, words, *, grayscale, engine, lock, layout_boxes, sample_word, punctuation):
    """Find compact, multi-row patches corroborated by a separate pink word."""
    existing = [word for word in words if word['decision'] == 'auto']
    if not existing or np.count_nonzero(_pink_paint(image[::4, ::4])) < 20:
        return []
    marker = _pink_paint(image)
    seeds = []
    for word in existing:
        polygon = np.float32(word['polygon'])
        if polygon.shape != (4, 2) or word['ocrConfidence'] < .94:
            continue
        sample = sample_word(marker, polygon)
        if sample is not None and sample[4:20].mean() >= .60:
            seeds.append(polygon)
    if not seeds:
        return []
    body = float(np.median([np.ptp(polygon[:, 1]) for polygon in seeds]))
    if body < 8:
        return []

    clean = cv.morphologyEx(marker, cv.MORPH_OPEN, np.ones((3, 3), np.uint8))
    joined = cv.morphologyEx(clean, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_ELLIPSE, (7, 5)))
    _, _, stats, _ = cv.connectedComponentsWithStats(joined)
    boxes = []
    for x, y, width, height, area in stats[1:]:
        if not 2.5 * body <= width <= 12 * body or not 3.0 * body <= height <= 7.0 * body:
            continue
        if width < .72 * height or area < .52 * width * height:
            continue
        rectangle = np.float32([[x, y], [x + width, y], [x + width, y + height], [x, y + height]])
        if any(_overlap(rectangle, seed)[1] >= .33 for seed in seeds):
            continue
        boxes.append((int(area), (x, y, width, height, area / width)))
    if not boxes:
        return []

    gray = grayscale(image)
    known = [np.float32(word['polygon']) for word in existing]
    reads = []
    with lock:
        reader = engine()
        for index, (_, box) in enumerate(sorted(boxes, reverse=True)[:3]):
            first = _recognize_view(reader, layout_boxes, sample_word, gray, marker, box, .12, 1, punctuation)
            second = _recognize_view(reader, layout_boxes, sample_word, gray, marker, box, .25, 1.5, punctuation)
            agreed = [read for read in second if any(read.text == other.text
                      and _overlap(read.polygon, other.polygon)[0] >= .42 for other in first)]
            if not any(_separate_baselines(left.polygon, right.polygon) for left, right in combinations(agreed, 2)):
                continue
            for read in agreed:
                if any(_overlap(read.polygon, polygon)[1] >= .33 for polygon in known):
                    continue
                reads.append((index, read.text, read.confidence, read.polygon, read.covered, read.density))
                known.append(read.polygon)
    return reads
