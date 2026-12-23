"""Separate printed color callouts from OCR word boxes."""

from dataclasses import replace
import re

import cv2
import numpy as np


_ANNOTATION_SUFFIX = re.compile(r'(?<=[^\W\d_])[®©™*†‡¹²³⁰⁴-⁹①-⑳0-9]$')
_ANNOTATION_PREFIX = re.compile(r'^[①-⑳](?=[^\W\d_]{2})')
_EMBEDDED_ANNOTATION = re.compile(r'(?<=[^\W\d_]{2})[®©™*†‡¹²³⁰⁴-⁹①-⑳](?=[^\W\d_]{2})')
_MARGIN_X = .20
_MARGIN_TOP = .20
_MARGIN_BOTTOM = .12


def _badge_evidence(patch, *, leading=False):
    peak = patch.max(axis=2)
    hue = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)[..., 0]
    chroma = peak - patch.min(axis=2)
    # Yellow highlighter can saturate the entire patch. Warm ink and cool
    # ink still form distinct components in the remaining hues.
    colored = (chroma >= 28) & ((hue <= 20) | (hue >= 45))
    # The body-height badge at the start of a line needs a wider paper
    # sample than a superscript at the end of a word.
    loss = cv2.subtract(cv2.medianBlur(peak, 33 if leading else 23), peak)
    return colored, loss


def _filled_badges(colored, loss, body_height, *, leading=False):
    _, labels, stats, _ = cv2.connectedComponentsWithStats(colored.astype(np.uint8))
    min_height, max_height = (.55, 1.17) if leading else (.23, .72)
    for label, (x, y, w, h, area) in enumerate(stats[1:], 1):
        if (not min_height * body_height <= h <= max_height * body_height or not .63 * h <= w <= 1.55 * h
                or area < .54 * w * h):
            continue
        component = labels[y:y + h, x:x + w] == label
        middle = component[h // 4:h - h // 4, w // 4:w - w // 4]
        if middle.mean() >= .56 and (loss[y:y + h, x:x + w][component] >= 14).mean() >= .35:
            yield x, y, w, h


def _badge_start(patch, *, leading=False):
    """Find a filled color badge next to neutral ink on its left."""
    height, width = patch.shape[:2]
    body_height = height / (1 + _MARGIN_TOP + _MARGIN_BOTTOM)
    colored, loss = _badge_evidence(patch, leading=leading)
    edges = []
    for x, y, w, h in _filled_badges(colored, loss, body_height, leading=leading):
        if x < .53 * width or width - (x + w) > .72 * body_height:
            continue

        # Estimate the baseline from the nearby word's neutral ink.
        before = max(0, round(x - 2.4 * body_height))
        top = round(_MARGIN_TOP * body_height)
        bottom = round((_MARGIN_TOP + .99) * body_height)
        rows, columns = np.nonzero((loss[top:bottom, before:x] >= 24) & ~colored[top:bottom, before:x])
        if len(rows) < body_height:
            continue
        baseline = top + np.quantile(rows, .94)
        rise = (baseline - (y + h)) / body_height
        if leading and not -.25 <= rise <= .24 or not leading and rise < .15:
            continue
        # Check below the badge's fringe for a nearby body glyph. Without
        # this check, the darkest edge of a detached badge can look like ink.
        lower_ink = columns[rows + top >= y + (.5 * h if leading else h + .065 * body_height)]
        if lower_ink.size and x - (before + int(lower_ink.max())) <= .36 * body_height:
            edges.append(int(x))
    return edges[0] if len(edges) == 1 else None


def _sample_envelope(image, polygon, sample_word):
    a, b, c, d = polygon
    vertical = ((d - a) + (c - b)) / 2
    horizontal = ((b - a) + (c - d)) / 2
    height = np.linalg.norm(vertical)
    width = np.linalg.norm(horizontal)
    if height < 6 or width < 1.2 * height:
        return None
    margin = horizontal * (_MARGIN_X * height / width)
    envelope = np.float32([a - margin - _MARGIN_TOP * vertical, b + margin - _MARGIN_TOP * vertical,
                           c + margin + _MARGIN_BOTTOM * vertical, d - margin + _MARGIN_BOTTOM * vertical])
    patch = sample_word(image, envelope, output_height=64, interpolation=cv2.INTER_LINEAR)
    return (patch, envelope) if patch is not None else None


def _envelope_transform(patch, envelope, *, leading=False):
    rows, cols = patch.shape[:2]
    grid = np.float32([[0, 0], [cols - 1, 0], [cols - 1, rows - 1], [0, rows - 1]])
    if leading:
        grid = grid[[1, 0, 3, 2]]
    return cv2.getPerspectiveTransform(envelope, grid), cv2.getPerspectiveTransform(grid, envelope)


def _clip_badge(polygon, to_patch, to_image, edge, leading):
    if leading:
        polygon = polygon[[1, 0, 3, 2]]
    shape = cv2.perspectiveTransform(polygon[None], to_patch)[0]
    for left, right in ((0, 1), (3, 2)):
        span = shape[right] - shape[left]
        if span[0] <= 0 or edge < shape[left, 0] + .45 * span[0]:
            return None
        fraction = min(1., (edge - shape[left, 0]) / span[0])
        shape[right] = shape[left] + fraction * span
    clipped = cv2.perspectiveTransform(shape[None], to_image)[0]
    return clipped[[1, 0, 3, 2]] if leading else clipped


def _neutral_word_edges(ink, box, height):
    """Locate two printed bodies on the same baseline below the badge."""
    x, y, w, h = box
    _, width = ink.shape
    top = round(_MARGIN_TOP * height)
    bottom = round((_MARGIN_TOP + .99) * height)
    below = max(top, round(y + h + .065 * height))
    if bottom - below < .13 * height:
        return None
    left = max(0, round(x - 2.2 * height))
    right = min(width, round(x + w + 2.2 * height))
    before = ink[top:bottom, left:x]
    after = ink[top:bottom, x + w:right]
    rows_before = np.nonzero(before)[0]
    rows_after = np.nonzero(after)[0]
    if min(rows_before.size, rows_after.size) < height:
        return None
    before_rows = np.quantile(rows_before, (.25, .94))
    after_rows = np.quantile(rows_after, (.25, .94))
    if (min(before_rows[1], after_rows[1]) + top - (y + h) < .12 * height
            or np.max(np.abs(before_rows - after_rows)) > .22 * height):
        return None

    fringe = ink[below:bottom, x:x + w]
    if fringe.mean() > .10:
        return None
    columns_before = np.flatnonzero(before[below - top:].sum(axis=0) >= 2)
    columns_after = np.flatnonzero(after[below - top:].sum(axis=0) >= 2)
    if min(columns_before.size, columns_after.size) < .12 * height:
        return None
    end = left + int(columns_before[-1]) + 1
    start = x + w + int(columns_after[0])
    if x - end > .42 * height or start - (x + w) > .58 * height:
        return None
    # Leave room for ink that extends farther in the upper part of a glyph.
    end = min(x, max(end + .12 * height, x - .10 * height))
    start = max(x + w, min(start - .12 * height, x + w + .18 * height))
    return end, start


def split_inline_annotation(image, polygon, text, columns, *, sample_word):
    """Return (start, end, polygon) spans on either side of a detected badge."""
    matches = list(_EMBEDDED_ANNOTATION.finditer(text))
    if len(matches) != 1 or columns is None:
        return None
    columns = np.asarray(columns, dtype=float)
    if columns.shape != (len(text),) or not np.isfinite(columns).all() or np.any(np.diff(columns) <= 0):
        return None
    index = matches[0].start()
    polygon = np.asarray(polygon, dtype=np.float32)
    if polygon.shape != (4, 2) or not np.isfinite(polygon).all():
        return None
    sampled = _sample_envelope(image, polygon, sample_word)
    if sampled is None:
        return None
    patch, envelope = sampled
    to_patch, to_image = _envelope_transform(patch, envelope)
    shape = cv2.perspectiveTransform(polygon[None], to_patch)[0]
    left, right = (shape[0, 0] + shape[3, 0]) / 2, (shape[1, 0] + shape[2, 0]) / 2
    height = patch.shape[0] / (1 + _MARGIN_TOP + _MARGIN_BOTTOM)
    step = (columns[-1] - columns[0]) / (len(columns) - 1)
    positions = (columns[index - 1:index + 2] - columns[0] + step / 2) / (columns[-1] - columns[0] + step)
    previous, marker, following = left + positions * (right - left)
    colored, loss = _badge_evidence(patch)
    neutral = (loss >= 24) & ~colored
    extents = []
    for badge in _filled_badges(colored, loss, height):
        x, _, w, _ = badge
        if not (x - .20 * height <= marker <= x + w + .20 * height and previous < x + w / 2 < following):
            continue
        edges = _neutral_word_edges(neutral, badge, height)
        if edges is not None:
            extents.append(edges)
    if len(extents) != 1:
        return None

    end, start = extents[0]
    first, second = shape.copy(), shape.copy()
    for head, tail in ((0, 1), (3, 2)):
        span = shape[tail] - shape[head]
        offset = shape[head, 0]
        if not offset + .48 * height <= end < start <= shape[tail, 0] - .48 * height:
            return None
        first[tail] = shape[head] + (end - offset) / span[0] * span
        second[head] = shape[head] + (start - offset) / span[0] * span
    polygons = cv2.perspectiveTransform(np.stack((first, second)), to_image)
    return (0, index, polygons[0]), (index + 1, len(text), polygons[1])


def separate_inline_annotations(image, gray, words, *, sample_word, ink_box):
    """Update recognized words whose suffix corresponds to a colored callout."""
    for index, word in enumerate(words):
        leading = bool(_ANNOTATION_PREFIX.match(word.text))
        if len(word.text) < 3 or not (leading or _ANNOTATION_SUFFIX.search(word.text)):
            continue
        sampled = _sample_envelope(image, word.polygon, sample_word)
        if sampled is None:
            continue
        patch, envelope = sampled
        edge = _badge_start(cv2.flip(patch, 1) if leading else patch, leading=leading)
        if edge is None:
            continue
        to_patch, to_image = _envelope_transform(patch, envelope, leading=leading)
        polygon = _clip_badge(word.polygon, to_patch, to_image, edge - 1, leading)
        if polygon is None:
            continue
        outline = _clip_badge(word.outline, to_patch, to_image, edge - 1, leading) if word.outline is not None else None
        body = word.text[1:] if leading else word.text[:-1]
        words[index] = replace(word, text=body, polygon=ink_box(gray, polygon, keep_extents=True), outline=outline)
