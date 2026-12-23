"""Reread fully marked fragments whose word box clips letters."""

from dataclasses import replace

import cv2
import numpy as np


def _paint_extensions(mask, polygon, axis, normal, aspect, sample_word):
    a, b, c, d = polygon
    search = np.float32([a - 5 * axis - 0.15 * normal, b + 5 * axis - 0.15 * normal,
                         c + 5 * axis + 0.15 * normal, d - 5 * axis + 0.15 * normal])
    sample = sample_word(mask, search, output_height=40)
    if sample is None:
        return None
    columns = (sample[8:32].mean(axis=0) >= 0.34).astype(np.uint8)
    closed = cv2.morphologyEx(columns[None], cv2.MORPH_CLOSE, np.ones((1, 7), np.uint8))[0]
    runs = np.flatnonzero(np.diff(np.r_[False, closed != 0, False])).reshape(-1, 2)
    advance = sample.shape[1] / (10 + aspect)
    center = (5 + aspect / 2) * advance
    for left, right in runs:
        if left <= center < right and left > 1 and right < sample.shape[1] - 1:
            return 5 - left / advance, right / advance - 5 - aspect
    return None


def _single_ink_span(binary):
    dark = (binary == 0).astype(np.uint8)
    columns = np.flatnonzero(dark[4:-4].sum(axis=0) >= 2)
    if len(columns) < 8:
        return False
    _, _, stats, _ = cv2.connectedComponentsWithStats(dark)
    letters = stats[1:][(stats[1:, cv2.CC_STAT_HEIGHT] >= 7) & (stats[1:, cv2.CC_STAT_AREA] >= 9)]
    if len(letters) < 2:
        return False
    letter_height = np.median(letters[:, cv2.CC_STAT_HEIGHT])
    return np.diff(columns).max() - 1 <= max(5, 0.44 * letter_height)


def _touches_other_word(extended, words, index):
    current = words[index]
    for other_index, other in enumerate(words):
        if other_index == index or other.line_id != current.line_id:
            continue
        smaller = min(cv2.contourArea(extended), cv2.contourArea(other.polygon))
        if smaller >= 1 and cv2.intersectConvexConvex(extended, other.polygon)[0] >= 0.22 * smaller:
            return True
    return False


def _crop_pair(gray, polygon, sample_word, *, require_single):
    if np.any(polygon < 0) or np.any(polygon > [gray.shape[1] - 1, gray.shape[0] - 1]):
        return None
    sample = sample_word(gray, polygon, output_height=48, interpolation=cv2.INTER_CUBIC)
    if sample is None or np.ptp(sample) < 35:
        return None
    _, binary = cv2.threshold(sample, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    if not 0.06 <= np.mean(binary == 0) <= 0.60 or (require_single and not _single_ink_span(binary)):
        return None
    crops = []
    for image in (sample, binary):
        padded = cv2.copyMakeBorder(image, 5, 5, 5, 5, cv2.BORDER_CONSTANT, value=255)
        crops.append(cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR))
    return crops


def _expanded_crop(gray, mask, words, index, sample_word):
    word = words[index]
    a, b, c, d = word.polygon
    normal = (d - a + c - b) / 2
    height = np.linalg.norm(normal)
    horizontal = (b - a + c - d) / 2
    width = np.linalg.norm(horizontal)
    if height < 8 or not 0.65 * height <= width <= 5 * height:
        return None
    axis = horizontal * (height / width)
    ends = _paint_extensions(mask, word.polygon, axis, normal, width / height, sample_word)
    if ends is None:
        return None
    left, right = ends
    side = None
    if max(ends) < 1.35:
        left, right = 0, 0
    else:
        if len(word.text) > 3 or min(ends) >= 1.35:
            return None
        side = 'left' if left > right else 'right'
        left, right = (left - 0.27, 0.14) if side == 'left' else (0.14, right - 0.27)

    extended = np.float32([a - left * axis - 0.38 * normal, b + right * axis - 0.38 * normal,
                           c + right * axis + 0.20 * normal, d - left * axis + 0.20 * normal])
    if side and _touches_other_word(extended, words, index):
        return None
    crops = _crop_pair(gray, extended, sample_word, require_single=bool(side))
    if crops is None:
        return None
    if side:
        balanced = extended + np.float32([0.21 * normal, 0.21 * normal, -0.03 * normal, -0.03 * normal])
        supporting = _crop_pair(gray, balanced, sample_word, require_single=True)
        if supporting is None:
            return None
        crops.extend(supporting)
    return extended, crops, side


def _restores_letters(current, proposed, side):
    if not proposed.isascii() or not proposed.isalpha():
        return False
    gain = len(proposed) - len(current)
    current, proposed = current.casefold(), proposed.casefold()
    if side == 'left':
        return 3 <= gain <= 12 and (proposed.endswith(current) or proposed[:-1].endswith(current))
    if side == 'right':
        return 3 <= gain <= 12 and (proposed.startswith(current) or proposed[1:].startswith(current))
    letters = iter(proposed)
    return 1 <= gain <= 4 and all(letter in letters for letter in current)


def reread_low_confidence_words(gray, mask, words, *, coverage, sample_word, ink_box, engine, lock):
    """Update a bounded batch of existing words using paint and two agreeing reads."""
    candidates = []
    for index, word in enumerate(words):
        if (not 0.40 <= word.confidence < 0.72 or not 2 <= len(word.text) <= 5
                or not word.text.isascii() or not word.text.isalpha()):
            continue
        width, density = coverage(mask, word)
        if width >= 0.82 and density >= 0.55:
            candidates.append((density, index))

    proposals, crops = [], []
    for _, index in sorted(candidates, reverse=True)[:8]:
        drafted = _expanded_crop(gray, mask, words, index, sample_word)
        if drafted is None:
            continue
        polygon, variants, side = drafted
        proposals.append((index, polygon, side, len(crops), len(crops) + len(variants)))
        crops.extend(variants)
    if not crops:
        return 0

    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    with lock:
        decoded = engine().text_rec(TextRecInput(img=crops, return_word_box=False))
    repaired = 0
    for index, polygon, side, start, end in proposals:
        readings = decoded.txts[start:end]
        if len(readings) != end - start or len(set(readings)) != 1:
            continue
        confidence = max(float(min(decoded.scores[offset:offset + 2])) for offset in range(start, end, 2))
        text = readings[0]
        old = words[index]
        if confidence < 0.985 or not _restores_letters(old.text, text, side):
            continue
        if side and _touches_other_word(polygon, words, index):
            continue
        fitted = ink_box(gray, polygon, keep_extents=True)
        corrected = replace(old, text=text, confidence=confidence, polygon=fitted, outline=polygon)
        width, density = coverage(mask, corrected)
        if width >= 0.70 and density >= 0.36:
            words[index] = corrected
            repaired += 1
    return repaired


def _source_word_extent(image, polygon, sample_word):
    a, b, c, d = np.float32(polygon)
    horizontal = (b - a + c - d) / 2
    vertical = (d - a + c - b) / 2
    width, height = np.linalg.norm(horizontal), np.linalg.norm(vertical)
    if height < 9 or not 1.3 * height <= width <= 8 * height:
        return None
    reach = 1.2 * height
    margin = horizontal * (reach / width)
    upper_left, upper_right = a - margin - .23 * vertical, b + margin - .23 * vertical
    lower_left, lower_right = d - margin + .12 * vertical, c + margin + .12 * vertical
    patch = sample_word(image, np.float32([upper_left, upper_right, lower_right, lower_left]),
                        output_height=52, interpolation=cv2.INTER_CUBIC)
    if patch is None:
        return None
    gray = patch.max(axis=2)
    if np.ptp(gray) < 42:
        return None
    ink = cv2.threshold(gray, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
    columns = np.flatnonzero(ink[4:-4].sum(axis=0) >= 2)
    if len(columns) < 12:
        return None
    scale = (patch.shape[1] - 1) / (width + 2 * reach)
    step = height * scale
    start, finish = reach * scale, (reach + width) * scale
    spans = np.split(columns, np.flatnonzero(np.diff(columns) > max(5, .21 * step)) + 1)
    for span in spans:
        left, right = int(span[0]), int(span[-1]) + 1
        if min(right, finish) - max(left, start) < .73 * (finish - start):
            continue
        extends_left = .24 * step <= start - left <= .83 * step and abs(right - finish) <= .35 * step
        extends_right = .24 * step <= right - finish <= .83 * step and abs(left - start) <= .35 * step
        if not (extends_left or extends_right):
            continue
        # The same stroke must cover the recovered glyphs and the original word.
        lab = cv2.cvtColor(patch, cv2.COLOR_BGR2LAB).astype(np.float32)
        chroma = lab[..., 1:] - 128
        color = (lab[..., 0] >= 103) & (np.linalg.norm(chroma, axis=2) >= 17)
        begin, end = int(max(left, start)), int(min(right, finish))
        core = color[8:44, begin:end]
        added = slice(left, round(start)) if extends_left else slice(round(finish), right)
        if core.mean() < .33:
            continue
        hue = np.median(chroma[8:44, begin:end][core], axis=0)
        matched = color[8:44, added] & (np.linalg.norm(chroma[8:44, added] - hue, axis=2) <= 20)
        if matched.mean() < .31:
            continue
        lo = (left - .11 * step - start) / (width * scale) if extends_left else 0
        hi = (right + .11 * step - start) / (width * scale) if extends_right else 1
        return np.float32([a + lo * (b - a), a + hi * (b - a), d + hi * (c - d), d + lo * (c - d)])
    return None


def reread_source_clipped_words(image, occurrences, *, sample_word, engine, lock, punctuation):
    """Restore clipped paint-covered glyphs from the original photograph."""
    from ocr_dictionary_review import _one_edit
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    proposals, crops = [], []
    for word in occurrences:
        text = word['text']
        if (word['decision'] != 'auto' or not .72 <= word['ocrConfidence'] < .89
                or word.get('highlightWidth', 0) < .75 or word.get('highlightDensity', 0) < .34
                or not 4 <= len(text) <= 16 or not text.isascii() or not text.isalpha()
                or len(word['polygon']) != 4):
            continue
        polygon = _source_word_extent(image, word['polygon'], sample_word)
        if polygon is None:
            continue
        # Sample two row heights without changing the inferred word boundaries.
        a, b, c, d = polygon
        vertical = (d - a + c - b) / 2
        views = []
        for padding in (.06, .14):
            quad = polygon + np.float32([-padding * vertical, -padding * vertical,
                                         padding * vertical, padding * vertical])
            if np.any(quad < 0) or np.any(quad > [image.shape[1] - 1, image.shape[0] - 1]):
                break
            sample = sample_word(image, quad, output_height=48, interpolation=cv2.INTER_CUBIC)
            if sample is None:
                break
            gray = sample.max(axis=2)
            binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
            views.extend(cv2.cvtColor(cv2.copyMakeBorder(view, 5, 5, 6, 6, cv2.BORDER_CONSTANT, value=255),
                                       cv2.COLOR_GRAY2BGR) for view in (gray, binary))
        if len(views) == 4:
            proposals.append((word, polygon))
            crops.extend(views)
            if len(proposals) == 8:
                break
    if not crops:
        return
    with lock:
        decoded = engine().text_rec(TextRecInput(img=crops, return_word_box=False))
    if not decoded.txts:
        return
    for index, (word, polygon) in enumerate(proposals):
        start = 4 * index
        reads = [read.strip(punctuation) for read in decoded.txts[start:start + 4]]
        scores = decoded.scores[start:start + 4]
        if len(reads) != 4 or any(read != reads[0] for read in reads):
            continue
        text = reads[0]
        supporting = [score for score in scores if score >= .985]
        if (len(supporting) < 3
                or not text.isascii() or not text.isalpha() or len(text) != len(word['text']) + 1
                or not _one_edit(word['text'], text)):
            continue
        word['text'] = text
        word['polygon'] = np.round(polygon.astype(float), 2).tolist()
        word['ocrConfidence'] = round(float(min(supporting)), 4)
