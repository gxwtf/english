"""Recover a printed word boundary where paint stops inside a joined read."""

from dataclasses import replace

import cv2 as cv
import numpy as np


def _seam(gray, paint):
    height, width = gray.shape
    paper = np.quantile(gray, .75, axis=0)
    ink = (gray < .84 * paper)[4:-4].sum(axis=0)
    gaps = np.flatnonzero(np.diff(np.r_[False, ink <= 1, False])).reshape(-1, 2)
    options = []
    for start, end in gaps:
        if end - start < .14 * height or min(start, width - end) < .65 * height:
            continue
        left = paint[:, :start].mean()
        right = paint[:, end:].mean()
        if min(left, right) <= .12 and max(left, right) >= .48:
            boundary = (start + end) // 2
            near = max(4, round(.23 * height))
            shoulders = (paint[:, start - near:start].mean(), paint[:, end:end + near].mean())
            if min(shoulders) <= .12 and max(shoulders) >= .40:
                options.append(boundary)
    return options[0] if len(options) == 1 else None


def _split_polygon(polygon, fraction):
    top = polygon[0] + fraction * (polygon[1] - polygon[0])
    bottom = polygon[3] + fraction * (polygon[2] - polygon[3])
    return np.float32([polygon[0], top, bottom, polygon[3]]), np.float32([top, polygon[1], polygon[2], bottom])


def split_painted_words(gray, lab, mask, words, *, coverage, sample_word, engine, lock, punctuation):
    """Split only when a real ink gap, a paint edge and two OCR reads agree."""
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    proposals, crops = [], []
    paint = None
    for index, word in enumerate(words):
        if not (6 <= len(word.text) <= 24 and word.text.isascii() and word.text.isalpha() and word.confidence >= .90):
            continue
        width, density = coverage(mask, word)
        if not (.25 <= width <= .74 and density >= .22):
            continue
        if paint is None:
            light, green_red, blue_yellow = cv.split(lab)
            paint = ((light >= 95) & (green_red <= 132) & (blue_yellow >= 145)).astype(np.uint8)
        ink = sample_word(gray, word.polygon, output_height=36, interpolation=cv.INTER_LINEAR)
        color = sample_word(paint, word.polygon, output_height=36)
        if ink is None or color is None:
            continue
        seam = _seam(ink, color)
        if seam is not None:
            proposals.append((index, seam / ink.shape[1]))
            crops.extend(cv.cvtColor(view, cv.COLOR_GRAY2BGR) for view in (ink[:, :seam], ink[:, seam:]))
    if not proposals:
        return

    with lock:
        decoded = engine().text_rec(TextRecInput(img=crops, return_word_box=False))
    if not decoded.txts:
        return
    for number, (index, fraction) in reversed(list(enumerate(proposals))):
        word = words[index]
        texts = [text.strip(punctuation) for text in decoded.txts[2 * number:2 * number + 2]]
        scores = decoded.scores[2 * number:2 * number + 2]
        if (len(texts) != 2 or len(scores) != 2 or min(scores) < .94
                or any(len(text) < 2 or not text.isascii() or not text.isalpha() for text in texts)
                or ''.join(texts).casefold() != word.text.casefold()):
            continue
        boundary = len(texts[0])
        polygons = _split_polygon(word.polygon, fraction)
        words[index:index + 1] = [
            replace(word, text=text, polygon=polygon, outline=None, confidence=float(score))
            for text, polygon, score in zip((word.text[:boundary], word.text[boundary:]), polygons, scores)
        ]
