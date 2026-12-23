"""Propose isolated yellow brush bands missed by the page-scale text layout."""

import re

import cv2 as cv
import numpy as np
from rapidocr.ch_ppocr_rec.typings import TextRecInput
from rapidocr.utils.process_img import get_rotate_crop_image

from ocr_curved_strokes import trace_band


def _covered_by_text_row(band, boxes, heights, typical):
    xs = np.unique(np.linspace(0, len(band.top) - 1, 7).astype(int))
    midpoints = np.column_stack((band.left + xs, (band.top[xs] + band.bottom[xs]) / 2))
    for box, height in zip(boxes, heights):
        if height > max(1.5 * typical, 1.62 * band.depth):
            continue
        if np.any(box.max(axis=0) < midpoints.min(axis=0)) or np.any(box.min(axis=0) > midpoints.max(axis=0)):
            continue
        if sum(cv.pointPolygonTest(box, tuple(point), False) >= 0 for point in midpoints) >= 4:
            return True
    return False


def uncovered_highlight_bands(lab, raw_mask, boxes, heights, typical, *, limit=8):
    """Find intact, saturated brush strokes without a usable main-line box."""
    yellow = raw_mask & ((lab[:, :, 1] <= 128) & (lab[:, :, 2] >= 148)).astype(np.uint8)
    cleaned = cv.morphologyEx(yellow, cv.MORPH_OPEN, np.ones((3, 3), np.uint8))
    closed = cv.morphologyEx(cleaned, cv.MORPH_CLOSE,
                             cv.getStructuringElement(cv.MORPH_ELLIPSE, (2 * max(2, round(.12 * typical)) + 1, 5)))
    contours, _ = cv.findContours(closed, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)
    proposals = []
    for contour in sorted(contours, key=cv.contourArea, reverse=True):
        x, y, width, height = cv.boundingRect(contour)
        if not 0.25 * typical <= height <= 2.1 * typical or not 0.70 * typical <= width <= 9 * typical:
            continue
        if cv.contourArea(contour) < .33 * width * height:
            continue
        band = trace_band(contour, yellow, max(8, .28 * typical), 1.32 * typical)
        if band is None or _covered_by_text_row(band, boxes, heights, typical):
            continue
        columns = x + np.arange(width)
        edge_rows = np.rint(np.stack((band.top, band.bottom))).astype(int)
        padding = max(3, round(.18 * band.depth))
        above = np.clip(edge_rows[0] - padding, 0, lab.shape[0] - 1)
        below = np.clip(edge_rows[1] + padding, 0, lab.shape[0] - 1)
        middle = np.rint(edge_rows.mean(axis=0)).astype(int)
        color = lab[middle, columns, 2].astype(np.int16)
        paper = np.minimum(lab[above, columns, 2], lab[below, columns, 2])
        if np.quantile(color - paper, .75) < 13:
            continue
        proposals.append(band)
        if len(proposals) >= limit:
            break
    return proposals


def uncovered_crop_views(gray, band):
    """Keep a stable straight text axis within a locally bent brush stroke."""
    x = np.arange(len(band.top), dtype=np.float32)
    slope, _ = np.polyfit(x, (band.top + band.bottom) / 2, 1)
    upper = np.median(band.top - slope * x)
    lower = np.median(band.bottom - slope * x)
    depth = lower - upper
    for left, right, top, bottom in ((0, 0, .08, .04), (.03, .03, .15, .08), (.02, .07, .20, .10),
                                     (.05, .06, .23, .08), (.04, .10, .25, .11), (.02, .04, .28, .14),
                                     (0, .02, .20, .06), (.03, .03, .17, .18)):
        x0 = left * x[-1]
        x1 = (1 - right) * x[-1]
        y0, y1 = upper + top * depth, lower - bottom * depth
        box = np.float32([[x0, y0 + slope * x0], [x1, y0 + slope * x1],
                          [x1, y1 + slope * x1], [x0, y1 + slope * x0]])
        box[:, 0] += band.left
        crop = get_rotate_crop_image(gray, box)
        yield box, cv.cvtColor(crop, cv.COLOR_GRAY2BGR)


def read_uncovered_bands(engine, gray, bands, punctuation):
    """Read only single words stable across several straight crop margins."""
    if not bands:
        return []
    views = [list(uncovered_crop_views(gray, band)) for band in bands]
    outputs = engine.text_rec(TextRecInput(img=[crop for group in views for _, crop in group], return_word_box=False))
    results = []
    offset = 0
    for group in views:
        decoded = [text.strip(punctuation) for text in outputs.txts[offset:offset + len(group)]]
        confidence = outputs.scores[offset:offset + len(group)]
        offset += len(group)
        eligible = {word for word in decoded if re.fullmatch(r"[A-Za-z][A-Za-z'’-]{2,23}", word)}
        for word in sorted(eligible):
            hits = [i for i, text in enumerate(decoded) if text == word and confidence[i] >= .93]
            if len(hits) < 6:
                continue
            polygon = np.median([group[i][0] for i in hits], axis=0).astype(np.float32)
            results.append((word, min(float(confidence[i]) for i in hits), polygon))
    return results
