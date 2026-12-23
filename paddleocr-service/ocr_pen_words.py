"""Re-read printed glyphs crossed by colored pen strokes."""

from collections import defaultdict
from dataclasses import replace
import re

import cv2
import numpy as np


def _red_excess(patch):
    blue, green, red = cv2.split(patch)
    return cv2.subtract(red, cv2.max(blue, green))


def has_red_line_evidence(image, polygon, sample_word):
    from ocr_pen_geometry import red_pigment

    left, right, lower_right, lower_left = polygon
    normal = (lower_left - left + lower_right - right) * .5
    envelope = np.float32([left - .16 * normal, right - .16 * normal,
                           lower_right + .16 * normal, lower_left + .16 * normal])
    patch = sample_word(image, envelope, output_height=44, interpolation=cv2.INTER_LINEAR)
    if patch is None:
        return False
    red = (_red_excess(patch) >= 7) & red_pigment(patch)
    # A thin pen line can occupy less than a quarter of every column.
    # This only allows the OCR read. Word selection uses the stroke geometry.
    return np.count_nonzero(np.sum(red, axis=0) >= 2) >= max(5, .016 * red.shape[1])


def _stroke_extent(image, polygon, sample_word):
    from ocr_pen_geometry import red_pigment

    left, right, lower_right, lower_left = polygon
    axis = ((right - left) + (lower_right - lower_left)) * .5
    normal = ((lower_left - left) + (lower_right - right)) * .5
    height, width = np.linalg.norm(normal), np.linalg.norm(axis)
    if height < 8 or width < .5 * height:
        return None
    shift = 2 * height * axis / width
    envelope = np.float32([left - shift - .2 * normal, right + shift - .2 * normal,
                           lower_right + shift + .2 * normal, lower_left - shift + .2 * normal])
    patch = sample_word(image, envelope, output_height=54, interpolation=cv2.INTER_LINEAR)
    if patch is None:
        return None
    red = np.where(red_pigment(patch), _red_excess(patch), 0)
    margin = round(red.shape[1] * 2 * height / (width + 4 * height))
    body = red[:, margin:red.shape[1] - margin]
    if not body.size or (body >= 8).mean() < .055 or np.mean(np.sum(body >= 8, axis=0) >= 3) < .38:
        return None
    columns = (red >= 14).sum(axis=0) >= 3
    joined = cv2.morphologyEx(columns[None].astype(np.uint8), cv2.MORPH_CLOSE,
                              np.ones((1, 13), np.uint8))[0]
    runs = np.flatnonzero(np.diff(np.r_[False, joined != 0, False])).reshape(-1, 2)
    run = max(runs, key=lambda span: min(span[1], red.shape[1] - margin) - max(span[0], margin), default=None)
    if run is None:
        return (None,)
    start, stop = (run / red.shape[1] * (width + 4 * height) - 2 * height)
    if not .45 * width <= stop - start <= 2.2 * width or not start < .45 * width < stop:
        return (None,)
    # Use a new horizontal boundary only when the stroke disagrees with the
    # word box by more than a small glyph margin.
    start = start if abs(start) > .27 * height else 0
    stop = stop if abs(stop - width) > .30 * height else width
    if start == 0 and stop == width:
        return (None,)
    horizontal = axis / width
    return (np.float32([left + start * horizontal, right + (stop - width) * horizontal,
                        lower_right + (stop - width) * horizontal, lower_left + start * horizontal]),)


def _crops(image, polygon, sample_word):
    left, right, lower_right, lower_left = polygon
    normal = ((lower_left - left) + (lower_right - right)) * .5
    width = np.linalg.norm(right - left)
    if width < 3:
        return []
    edge = (right - left) * (.07 * np.linalg.norm(normal) / width)
    envelope = np.float32([left - edge - .24 * normal, right + edge - .24 * normal,
                           lower_right + edge + .23 * normal, lower_left - edge + .23 * normal])
    patch = sample_word(image, envelope, output_height=58, interpolation=cv2.INTER_CUBIC)
    if patch is None:
        return []
    gray = patch.max(axis=2)
    red = cv2.subtract(_red_excess(patch), 4)
    suppressed = cv2.addWeighted(gray, 1, red, 1.15, 0)
    nearby = cv2.blur(red, (11, 1)) > 7
    background = np.percentile(suppressed, 76)
    light_stroke = nearby & (suppressed > .55 * background)
    def close(height):
        closed = cv2.morphologyEx(suppressed, cv2.MORPH_CLOSE, np.ones((height, 1), np.uint8))
        return np.where(light_stroke, closed, suppressed).astype(np.uint8)

    flat = cv2.morphologyEx(suppressed, cv2.MORPH_CLOSE, np.ones((15, 9), np.uint8))
    normalized = cv2.divide(suppressed, flat, scale=250)
    binary = cv2.threshold(normalized, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
    samples = [('gray', gray), ('gray', suppressed), ('pen', close(3)), ('pen', close(7)),
               ('flat', normalized), ('flat', binary)]
    return [(family, cv2.cvtColor(cv2.copyMakeBorder(sample, 5, 5, 8, 8, cv2.BORDER_CONSTANT,
                                                   value=int(np.percentile(sample, 80))), cv2.COLOR_GRAY2BGR))
            for family, sample in samples]


def _shift_crop(polygon):
    left, right, lower_right, lower_left = polygon
    axis = right - left + lower_right - lower_left
    normal = (lower_left - left + lower_right - right) * .5
    axis *= np.linalg.norm(normal) / np.linalg.norm(axis)
    return polygon + np.float32([.16 * axis, -.05 * axis, -.05 * axis, .16 * axis]) - .1 * normal


def reread_pen_words(engine, lock, image, gray, words, coverage, sample_word, ink_box, punctuation):
    """Replace a weak line read when independent pen-suppressed crops agree."""
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    crops, proposals = [], []
    for index, (word, (width, density)) in enumerate(zip(words, coverage)):
        if width < .35 or density < .14 or len(word.text) < 2 or word.stroke_read or word.confidence >= .992:
            continue
        extent = _stroke_extent(image, word.polygon, sample_word)
        if extent is None:
            continue
        fitted, = extent
        geometries = [(word.polygon, False)]
        if fitted is not None:
            geometries.append((fitted, True))
        for polygon, refit in geometries:
            for box, shifted in ((polygon, False), (_shift_crop(polygon), True)):
                proposal = _crops(image, box, sample_word)
                if proposal:
                    families, patches = zip(*proposal)
                    proposals.append((index, polygon, refit, not refit and not shifted, families, len(crops)))
                    crops.extend(patches)
    if not crops:
        return []
    with lock:
        decoded = engine.text_rec(TextRecInput(img=crops, return_word_box=False))

    readings = defaultdict(list)
    confirmed_original = set()
    for index, polygon, refit, original_view, families, offset in proposals:
        votes = defaultdict(list)
        for i, family in enumerate(families, offset):
            text = decoded.txts[i].strip(punctuation)
            score = float(decoded.scores[i])
            original = words[index]
            if (score >= .88 and re.fullmatch(r"[A-Za-z]{2,}(?:[-'][A-Za-z]+)*", text)
                    and (len(text) >= len(original.text) or original.confidence < .9)):
                votes[text].append((family, score))
        for text, items in votes.items():
            scores = sorted((score for _, score in items), reverse=True)
            different_views = len({family for family, _ in items}) >= 2
            if (original_view and text == words[index].text and words[index].confidence >= .90
                    and len({family for family, score in items if score >= .96}) >= 2):
                confirmed_original.add(index)
            if len(scores) >= 2 and (different_views or scores[1] >= .956):
                score = .6 * scores[0] + .4 * scores[1]
                strong_pen_agreement = sum(family == 'pen' and value >= .975 for family, value in items) >= 2
                readings[index].append((score, text, polygon, refit, strong_pen_agreement))
    changed = []
    for index, reads in readings.items():
        word = words[index]
        def selection(read):
            score, text, _, refit, strong_pen_agreement = read
            original_width = np.linalg.norm(word.polygon[1] - word.polygon[0])
            fitted_width = np.linalg.norm(read[2][1] - read[2][0])
            crop_bonus = (.048 if fitted_width <= .90 * original_width else .025) if refit else 0
            # A repeatedly decoded extension of the same glyph sequence is
            # preferable to clipping part of it at a stroke boundary.
            extension_bonus = .015 if refit and any(
                len(text) == len(other) + 1
                and any(text[:i] + text[i + 1:] == other for i in range(len(text)))
                for _, other, _, _, _ in reads
            ) else 0
            return score + crop_bonus + extension_bonus + (.012 if strong_pen_agreement else 0)

        score, text, polygon, _, _ = max(reads, key=selection)
        if '–' in word.text and text == word.text.replace('–', '-'):
            continue
        # Shifted crops can clip an edge glyph. Keep the spelling that the
        # original box confirms across independent ink-suppression views.
        if index in confirmed_original and len(text) == len(word.text):
            continue
        if text == word.text or score < max(.925, word.confidence + .008):
            continue
        words[index] = replace(word, text=text, polygon=ink_box(gray, polygon, keep_extents=True), confidence=score,
                               outline=polygon)
        changed.append(index)
    return changed
