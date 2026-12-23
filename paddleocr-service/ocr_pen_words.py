"""Re-read printed glyphs crossed by colored pen strokes."""

from collections import defaultdict
from dataclasses import replace
import re

import cv2
import numpy as np


def _red_excess(patch):
    blue, green, red = cv2.split(patch)
    return cv2.subtract(red, cv2.max(blue, green))


def review_obscured_lines(engine, image, boxes, decoded):
    """Validate weak pen-only transcripts before RapidOCR computes character boxes.

    A line can cut a letter in half, creating a false space and shifting every
    later word box. Two local reconstructions must recover the original letters
    in order. Neither reconstruction supplies new spelling.
    """
    from rapidocr.ch_ppocr_rec.typings import TextRecInput
    from rapidocr.utils.process_img import get_rotate_crop_image

    candidates, crops = [], []
    for i, (box, text, score) in enumerate(zip(boxes, decoded.txts, decoded.scores)):
        letters = text.replace(' ', '')
        if score >= .96 or not 3 <= len(letters) <= 24 or not letters.isalpha():
            continue
        if cv2.contourArea(box) > 100_000:
            continue
        patch = get_rotate_crop_image(image, box.copy())
        gray = patch.max(axis=2)
        red = (_red_excess(patch) >= 15).astype(np.uint8)
        if not .015 <= red.mean() <= .32 or (red.sum(axis=0) >= 2).mean() < .35:
            continue
        # A vertical interpolation and a local inpaint see different context.
        light = cv2.add(gray, _red_excess(patch))
        blended = np.where(red, cv2.GaussianBlur(light, (1, 9), 2), gray)
        restored = cv2.inpaint(gray, red, 2, cv2.INPAINT_NS)
        candidates.append(i)
        crops.extend(cv2.cvtColor(p, cv2.COLOR_GRAY2BGR) for p in (blended, restored))
        if len(candidates) == 8:
            break
    if not crops:
        return decoded
    review = engine.text_rec(TextRecInput(img=crops, return_word_box=True))
    if (review.txts is None or len(review.txts) != len(crops)
            or len(review.scores) != len(crops) or len(review.word_results) != len(crops)):
        return decoded
    texts, scores, info = list(decoded.txts), list(decoded.scores), list(decoded.word_results)
    for j, i in enumerate(candidates):
        a, b = 2*j, 2*j+1
        value = review.txts[b]
        if (value != review.txts[a] or value.replace(' ', '') != texts[i].replace(' ', '')
                or min(review.scores[a], review.scores[b]) < .90
                or review.scores[b] < max(.98, scores[i] + .02)):
            continue
        texts[i], scores[i], info[i] = value, review.scores[b], review.word_results[b]
    return replace(decoded, txts=tuple(texts), scores=scores, word_results=tuple(info))


def suppress_pen_for_accents(image, gray, boxes):
    """Only remove the red pigment of confirmed strokes, leaving neutral marks alone."""
    clean = None
    for box in boxes:
        x, y, w, h = cv2.boundingRect(np.float32(box))
        if min(w, h) < 5 or w*h > 100_000:
            continue
        roi = np.s_[max(0, y-4):y+h+4, max(0, x-4):x+w+4]
        red = (_red_excess(image[roi]) >= 15).astype(np.uint8)
        if not .015 <= red.mean() <= .32:
            continue
        if clean is None:
            clean = gray.copy()
        clean[roi] = cv2.inpaint(gray[roi], red, 2, cv2.INPAINT_NS)
    return clean if clean is not None else gray


def split_partial_strokes(image, words, *, sample_word, engine, lock, punctuation):
    """Recheck a word gap at the end of a double pen stroke, including confident joins."""
    from ocr_pen_geometry import red_stroke_evidence
    from ocr_pen_loops import _crossed_gap
    from ocr_word_seams import _split_polygon, apply_splits

    proposals, crops = [], []
    for index, word in enumerate(words):
        if not (5 <= len(word.text) <= 24 and word.text.isalpha() and word.confidence >= .85):
            continue
        patch = sample_word(image, word.polygon, 48, cv2.INTER_LINEAR)
        if patch is None:
            continue
        red = (_red_excess(patch) >= 12).sum(axis=0) >= 3
        if not .24 <= red.mean() <= .79:
            continue
        painted = np.flatnonzero(red)
        lo, hi = int(painted[0]), int(painted[-1])+1
        width = len(red)
        if min(lo, width-hi) > .16*width or max(lo, width-hi) < .22*width or red[lo:hi].mean() < .72:
            continue
        left = lo < width-hi
        gray = patch.max(axis=2)
        cut = _crossed_gap(gray, (hi if left else lo)/width)
        if cut is None:
            continue
        fitted = _split_polygon(word.polygon, cut/width)[0 if left else 1]
        if not red_stroke_evidence(image, fitted):
            continue
        proposals.append((index, cut/width))
        for part in (gray[:, :cut], gray[:, cut:]):
            padded = cv2.copyMakeBorder(part, 4, 4, 5, 5, cv2.BORDER_CONSTANT, value=245)
            crops.append(cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR))
        if len(proposals) >= 12:
            break
    apply_splits(words, proposals, crops, engine=engine, lock=lock, punctuation=punctuation)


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
