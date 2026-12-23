"""Distinguish a printed en dash from nearby dash characters in a word."""

import re

import cv2
import numpy as np


_BETWEEN_LETTERS = re.compile(r'(?<=[^\W\d_]{2})[-—](?=[^\W\d_]{2})')


def _en_dash_stroke(sample, fraction):
    """Find a closed, single midline stroke about one x-height long."""
    if sample is None or sample.shape[1] >= 480 or np.ptp(sample) < 35:
        return None
    threshold, dark = cv2.threshold(sample, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    stroke = _dash_component(dark, fraction)
    if stroke is not None:
        return stroke
    # A lighter JPEG fringe can connect nearby strokes that are distinct in
    # the darker ink. Require the remaining dash to have the same geometry.
    _, dark = cv2.threshold(sample, max(0, threshold - .09 * np.ptp(sample)), 1, cv2.THRESH_BINARY_INV)
    return _dash_component(dark, fraction)


def _dash_component(dark, fraction):
    height, width = dark.shape
    position = fraction * width
    _, labels, stats, _ = cv2.connectedComponentsWithStats(dark)
    glyphs = stats[1:]
    x, y, w, h, area = glyphs.T
    midpoint = x + w / 2
    letters = ((h >= 0.22 * height) & (h <= 0.85 * height) & (w <= 2.2 * h)
               & (area >= 0.18 * w * h) & (np.abs(midpoint - position) <= 2.0 * height))
    left_letters = letters & (midpoint < position)
    right_letters = letters & (midpoint > position)
    if np.count_nonzero(left_letters) < 2 or np.count_nonzero(right_letters) < 2:
        return None
    x_height = np.median(h[letters])
    baseline = np.median((y + h)[letters])
    body_height = np.quantile(h[letters], .35)

    def find_strokes(glyph_height, minimum_length):
        middle = (baseline - y - h / 2) / glyph_height
        return np.flatnonzero((np.abs(midpoint - position) <= .65 * glyph_height) & (h <= .28 * glyph_height)
                              & (w >= 2.8 * h) & (area >= .58 * w * h) & (middle >= .27) & (middle <= .79)
                              & (w >= minimum_length * glyph_height) & (w <= 1.35 * glyph_height))

    candidates = find_strokes(x_height, .86)
    # Ascenders can dominate a short neighborhood. Test its smaller letter
    # bodies only when they form a distinct height and the stroke is nearly
    # as long as one of those bodies.
    if not len(candidates) and .68 * x_height <= body_height < .87 * x_height:
        x_height = body_height
        candidates = find_strokes(x_height, .94)
    if not len(candidates):
        span = _attached_dash(dark, labels, glyphs, letters, position, body_height, baseline)
        return (*span, body_height, baseline) if span else None
    if len(candidates) != 1:
        return None
    index = candidates[0]
    left, right = int(x[index]), int(x[index] + w[index])
    before = x[left_letters] + w[left_letters]
    after = x[right_letters]
    if max(left - before.max(), after.min() - right) > .42 * x_height:
        return None
    return left, right, x_height, baseline


def _attached_dash(ink, labels, glyphs, letters, position, x_height, baseline):
    """Isolate the thin overhang where a printed dash touches a letter."""
    height, width = ink.shape
    top = np.argmax(ink, axis=0)
    bottom = height - np.argmax(ink[::-1], axis=0)
    middle = (baseline - (top + bottom) / 2) / x_height
    thin = ink.any(axis=0) & (bottom - top <= .28 * x_height) & (middle >= .27) & (middle <= .79)
    runs = np.flatnonzero(np.diff(np.r_[False, thin, False])).reshape(-1, 2)
    matches = []
    for left, right in runs:
        length = right - left
        if not .96 * x_height <= length <= 1.35 * x_height or abs((left + right) / 2 - position) > .65 * x_height:
            continue
        start, stop = top[left:right].min(), bottom[left:right].max()
        if stop - start > .28 * x_height or ink[start:stop, left:right].mean() < .65:
            continue
        connected = np.unique(labels[start:stop, left:right])
        connected = connected[connected != 0]
        if len(connected) != 1:
            continue
        x, _, w, h, _ = glyphs[connected[0] - 1]
        left_tail, right_tail = left - x, x + w - right
        if (h < .65 * x_height or min(left_tail, right_tail) > .14 * x_height
                or max(left_tail, right_tail) < .20 * x_height or not 0 < left < right < width):
            continue
        # The free end still needs a neighboring letter close to the stroke.
        letters_left = glyphs[letters, 0]
        letters_right = letters_left + glyphs[letters, 2]
        gap = (left - letters_right[letters_right <= left].max(initial=-width) if right_tail > left_tail
               else letters_left[letters_left >= right].min(initial=2 * width) - right)
        if gap <= .42 * x_height:
            matches.append((int(left), int(right)))
    return matches[0] if len(matches) == 1 else None


def _ink_is_marked(mark, stroke):
    """Require highlight across the dash and across its immediate neighbors."""
    left, right, x_height, baseline = stroke
    row_start = max(0, int(baseline - x_height))
    row_end = min(mark.shape[0], int(baseline + 1))
    reach = max(2, round(.85 * x_height))
    for start, end in ((left - reach, left), (left, right), (right, right + reach)):
        region = mark[row_start:row_end, max(0, start):min(mark.shape[1], end)] > 0
        if (not region.size or region.mean() < .38
                or np.count_nonzero(region.mean(axis=0) >= .25) < max(1, int(.72 * region.shape[1]))):
            return False
    return True


def _missing_dash_candidates(text, columns):
    steps = np.diff(columns)
    advance = np.median(steps)
    if advance <= 0:
        return []
    return [index for index in range(2, len(text) - 1)
            if steps[index - 1] >= 1.75 * advance
            and text[index - 2:index + 2].isalpha()]


def repair_inline_dashes(gray, mask, polygon, text, columns, confidences, *, sample_word):
    """Recover a fully marked en dash without changing unrelated text spans."""
    if len(text) < 5 or len(columns) != len(text) or len(confidences) != len(text) or columns[-1] <= columns[0]:
        return text, columns, confidences
    explicit = [(match.start(), False) for match in _BETWEEN_LETTERS.finditer(text)]
    omitted = [(index, True) for index in _missing_dash_candidates(text, columns)]
    if not explicit and not omitted:
        return text, columns, confidences
    mark = sample_word(mask, polygon, output_height=40)
    if mark is None or mark.mean() < .24:
        return text, columns, confidences
    sample = sample_word(gray, polygon, output_height=40, interpolation=cv2.INTER_LINEAR)
    if sample is None:
        return text, columns, confidences
    step = (columns[-1] - columns[0]) / (len(text) - 1)
    width = columns[-1] - columns[0] + step
    used_strokes = set()
    for index, inserted in sorted(explicit + omitted, reverse=True):
        column = (columns[index - 1] + columns[index]) / 2 if inserted else columns[index]
        fraction = (column - columns[0] + step / 2) / width
        stroke = _en_dash_stroke(sample, fraction)
        if stroke is None or stroke[:2] in used_strokes or not _ink_is_marked(mark, stroke):
            continue
        used_strokes.add(stroke[:2])
        if inserted:
            text = text[:index] + '–' + text[index:]
            columns = [*columns[:index], column, *columns[index:]]
            confidence = min(confidences[index - 1], confidences[index])
            confidences = [*confidences[:index], confidence, *confidences[index:]]
        else:
            text = text[:index] + '–' + text[index + 1:]
    return text, columns, confidences
