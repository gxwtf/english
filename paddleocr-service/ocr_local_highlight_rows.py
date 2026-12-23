"""Reread printed rows inside fluorescent regions left by the full-page pass."""

from dataclasses import dataclass
import re

import cv2 as cv
import numpy as np

from ocr_curved_strokes import _overlap


_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]{2,28}\Z")
_VALUES = np.arange(256)
_YELLOW_RATIO = np.ceil(.145 * _VALUES).astype(np.uint8)
_GREEN_RATIO = np.ceil(.84 * _VALUES).astype(np.uint8)
_RED_RATIO = np.ceil(.82 * _VALUES).astype(np.uint8)


@dataclass(frozen=True)
class Read:
    text: str
    polygon: np.ndarray
    confidence: float
    covered: float
    density: float


def _fluorescent_yellow(image):
    blue, green, red = cv.split(image)
    difference = cv.subtract(green, blue)
    return np.uint8((green >= 87) & (difference >= 19) & (difference >= cv.LUT(green, _YELLOW_RATIO))
                    & (green >= cv.LUT(red, _GREEN_RATIO)) & (red >= cv.LUT(green, _RED_RATIO)))


def _proposals(image, grayscale, marker, known, limit):
    from ocr_marker_geometry import marker_color

    visible = np.zeros_like(marker)
    for polygon in known:
        cv.fillPoly(visible, [np.int32(np.rint(polygon))], 1)
    heights = [np.ptp(polygon[:, 1]) for polygon in known]
    body = float(np.median(heights))
    margin = max(2, round(.13 * body))
    visible = cv.dilate(visible, cv.getStructuringElement(cv.MORPH_ELLIPSE, (2 * margin + 1,) * 2))

    clean = cv.morphologyEx(marker, cv.MORPH_OPEN, np.ones((3, 3), np.uint8))
    joined = cv.morphologyEx(clean, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_ELLIPSE, (7, 5)))
    _, labels, stats, _ = cv.connectedComponentsWithStats(joined)
    glyph_hole = cv.getStructuringElement(cv.MORPH_ELLIPSE, (round(.28 * body) | 1,) * 2)
    proposals = []
    gray = None
    for index, (left, top, width, height, area) in enumerate(stats[1:], 1):
        if not 1.9 * body <= width <= 15 * body or not .55 * body <= height <= 4.8 * body:
            continue
        if area < .70 * body * width or width < 1.34 * height:
            continue
        box = np.s_[top:top + height, left:left + width]
        selected = (labels[box] == index) & (marker[box] != 0)
        available = selected & (visible[box] == 0)
        if available.sum() < .30 * selected.sum() or np.count_nonzero(available.mean(axis=0) >= .17) < 1.35 * body:
            continue
        # A loosely yellow printed table can survive the detector's low-light
        # mask. A local recovery needs a true fluorescent core of its own.
        if (marker_color(image[box])[available] == 1).mean() < .24:
            continue
        # Do not reread a broad brush margin with no unexplained printed ink.
        # Fill letter-sized holes in the paint before looking for dark glyphs.
        if gray is None:
            gray = grayscale(image)
        painted = cv.morphologyEx(np.uint8(selected), cv.MORPH_CLOSE, glyph_hole)
        patch = gray[box]
        background = cv.GaussianBlur(patch, (0, 0), max(3, .14 * body))
        ink = (cv.subtract(background, patch) > 32) & (painted != 0) & (visible[box] == 0)
        _, _, glyphs, _ = cv.connectedComponentsWithStats(np.uint8(ink))
        widths, heights, areas = glyphs[1:, 2:].T
        legible = ((widths >= 2) & (widths <= body) & (heights >= .2 * body)
                   & (heights <= 1.6 * body) & (areas >= .055 * body * body))
        if np.count_nonzero(legible) < 3:
            continue
        proposals.append((int(available.sum()), (left, top, width, height, area / width)))
    proposals.sort(reverse=True)
    return gray, [box for _, box in proposals[:limit]]


def _recognize_view(engine, layout_boxes, sample_word, gray, marker, box, padding, scale, punctuation):
    from rapidocr.ch_ppocr_rec.typings import TextRecInput
    from rapidocr.utils.process_img import get_rotate_crop_image

    left, top, width, height, thickness = box
    margin = max(4, round(padding * thickness))
    x, y = max(0, left - margin), max(0, top - margin)
    patch = gray[y:top + height + margin, x:left + width + margin]
    if scale != 1:
        patch = cv.resize(patch, None, fx=scale, fy=scale, interpolation=cv.INTER_CUBIC)
    image = cv.cvtColor(patch, cv.COLOR_GRAY2BGR)
    boxes = layout_boxes(engine, image)
    if not len(boxes):
        return []

    crops = [get_rotate_crop_image(image, polygon) for polygon in boxes]
    raw = engine.text_rec(TextRecInput(img=crops, return_word_box=True))
    details = raw.word_results
    results = engine.cal_rec_boxes(crops, np.asarray(boxes, np.float32), raw)
    reads = []
    for transcript, info, words in zip(results.txts, details, results.word_results):
        if info is None or not words:
            continue
        offset = 0
        for token, _, points in words:
            start = transcript.find(token, offset)
            if start < 0:
                continue
            offset = start + len(token)
            text = token.strip(punctuation)
            if points is None or not _WORD.fullmatch(text):
                continue
            scores = info.confs[start:offset]
            if not len(scores) or np.mean(scores) < .94:
                continue
            polygon = np.float32(points) / scale + np.float32([x, y])
            if polygon.shape != (4, 2) or not np.isfinite(polygon).all():
                continue
            selected = sample_word(marker, polygon)
            if selected is None:
                continue
            support = selected[4:20].mean(axis=0)
            covered, density = float((support >= .25).mean()), float(support.mean())
            if covered >= .84 and density >= .60:
                reads.append(Read(text, polygon, float(np.mean(scores)), covered, density))
    return reads


def recover_local_highlight_rows(image, words, *, grayscale, engine, lock, layout_boxes, sample_word, punctuation,
                                 limit=6):
    """Require a paint-backed printed word in two differently scaled local detections."""
    automatic = [word for word in words if word['decision'] == 'auto']
    if sum(word['ocrConfidence'] >= .94 and len(word['text']) >= 3 for word in automatic) < 3:
        return []
    known = [np.float32(word['polygon']) for word in automatic]
    marker = _fluorescent_yellow(image)
    gray, proposals = _proposals(image, grayscale, marker, known, limit)
    if not proposals:
        return []
    matches = []
    with lock:
        engine = engine()
        for index, box in enumerate(proposals):
            first = _recognize_view(engine, layout_boxes, sample_word, gray, marker, box, .12, 1, punctuation)
            second = _recognize_view(engine, layout_boxes, sample_word, gray, marker, box, .29, 2, punctuation)
            for read in second:
                if any(_overlap(read.polygon, polygon)[1] >= .33 for polygon in known):
                    continue
                if any(read.text == alternative.text and _overlap(read.polygon, alternative.polygon)[0] >= .42
                       for alternative in first):
                    matches.append((index, read.text, read.confidence, read.polygon, read.covered, read.density))
                    known.append(read.polygon)
    return matches
