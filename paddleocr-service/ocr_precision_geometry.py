"""Fit the displayed word polygon to its printed glyphs when a box includes a rule or spare row."""

import cv2 as cv
import numpy as np


def crosses_colored_page_edge(lab, polygon, *, sample_word):
    """Find a persistent paper/background boundary through a narrow read."""
    a, b, c, d = np.asarray(polygon, np.float32)
    horizontal = (b - a + c - d) / 2
    vertical = (d - a + c - b) / 2
    width, height = np.linalg.norm(horizontal), np.linalg.norm(vertical)
    if width < 3 or height < 8 or width > .85 * height:
        return False
    margin = .85 * height * horizontal / width
    extended = np.float32([a - margin - .65 * vertical, b + margin - .65 * vertical,
                           c + margin + .65 * vertical, d - margin + .65 * vertical])
    extent = np.array([lab.shape[1] - 1, lab.shape[0] - 1])
    if np.any(extended < 0) or np.any(extended > extent):
        return False
    sample = sample_word(lab, extended, output_height=56, interpolation=cv.INTER_LINEAR)
    if sample is None:
        return False
    columns = sample.shape[1]
    span = round(columns * width / (width + 1.7 * height))
    start = (columns - span) // 2
    stop = start + span
    shoulder = max(3, round(.20 * columns))
    light = sample[:, :, 0].astype(np.float32)
    rows = (slice(2, 14), slice(16, 40), slice(42, 54))
    left = np.array([np.median(sample[row, :shoulder], axis=(0, 1)) for row in rows])
    right = np.array([np.median(sample[row, -shoulder:], axis=(0, 1)) for row in rows])
    if left[1, 0] > right[1, 0]:
        left, right = right, left
    if np.min(right[:, 0] - left[:, 0]) < 34 or np.linalg.norm(right[1, 1:] - left[1, 1:]) < 14:
        return False
    threshold = (left[1, 0] + right[1, 0]) / 2
    dark = (light[16:40, start:stop] < threshold).mean()
    return .15 <= dark <= .85


def _body_above_rule(image, polygon, sample_word):
    """Recenter a row when a colored baseline displaced the OCR box downwards."""
    a, b, c, d = polygon
    down = (d-a+c-b) / 2
    expanded = np.float32([a-.60*down, b-.60*down, c+.60*down, d+.60*down])
    patch = sample_word(image, expanded, 88, cv.INTER_LINEAR)
    if patch is None:
        return None
    blue, green, red = cv.split(patch)
    rule = (cv.subtract(red, green) >= 18) & (cv.subtract(red, blue) >= 17)
    rails = np.flatnonzero(rule.mean(axis=1) >= .72)
    if not 2 <= len(rails) <= 9 or not 49 <= rails[0] <= 62 or np.ptp(rails) > 9:
        return None
    field = patch[:rails[0]-2].max(axis=2)
    _, ink = cv.threshold(field, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    _, _, stats, _ = cv.connectedComponentsWithStats(ink)
    x, y, w, h, area = stats[1:].T
    valid = ((y+h >= rails[0]-12) & (h >= 13) & (h <= 47) & (area >= .09*w*h)
             & (w <= .55*field.shape[1]))
    if valid.sum() < 3 or np.ptp((x+.5*w)[valid]) < .55*field.shape[1]:
        return None
    first, stop = y[valid].min(), (y+h)[valid].max()
    if first < 2 or first > 19 or not 25 <= stop-first <= 48:
        return None
    top, bottom = np.float32([first-1, stop+1]) * (2.2/87) - .60
    return np.float32([a+top*down, b+top*down, b+bottom*down, a+bottom*down])


def restore_clipped_stems(image, polygon, *, sample_word):
    """Recover clipped stems and aligned dots when the box only spans the central body."""
    a, b, c, d = polygon
    down = (d - a + c - b) / 2
    height = np.linalg.norm(down)
    if height < 7 or np.linalg.norm(b - a + c - d) < 6 * height:
        return polygon
    expanded = np.float32([a-.70*down, b-.70*down, c+.70*down, d+.70*down])
    patch = sample_word(image, expanded, 96, cv.INTER_LINEAR)
    if patch is None:
        return polygon
    gray = patch.max(axis=2)
    if np.ptp(gray) < 55:
        return polygon
    _, ink = cv.threshold(gray, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    _, _, stats, _ = cv.connectedComponentsWithStats(ink)
    x, y, w, h, area = stats[1:].T
    # The original body occupies rows 28..67. Only count connected ink
    # traversing that body, so nearby printing cannot enlarge the box.
    inside = ((y <= 35) & (y+h >= 60) & (h <= 69) & (w <= .48*ink.shape[1])
              & (area >= .09*w*h) & (area >= 60))
    lower = inside & (y >= 22) & (y+h >= 76)
    if (inside.sum() < 3 or (x+w)[inside].max() - x[inside].min() < .74*ink.shape[1]):
        return polygon
    first, last = y[inside].min(), (y+h)[inside].max()
    # A detached dot can be the only piece missing above the body.
    # Require both a narrow stem and alignment with the ink under it.
    small = (w <= 13) & (h <= 13) & (area >= 19) & (y+h < first) & (y+h >= first-16)
    if lower.any() and small.any():
        centers = x+w/2
        stems = inside & (w <= .64*h)
        dot = small & (np.abs(centers[:, None]-centers[stems]) <= 6).any(axis=1)
        if dot.any():
            first = min(first, y[dot].min())
    # When the central row itself runs beyond both edges, allow a
    # single long stem to supply the remaining extent.
    spans = ((y <= 23) & (y+h >= 70) & inside).sum() >= 3
    if (first <= 1 or last >= 95 or first > 19 or last < 70
            or not (spans or lower.any()) or last-first < (55 if spans else 63)):
        return polygon
    top, bottom = np.float32([first-1, last]) * (2.4/95) - .70
    return np.float32([a+top*(d-a), b+top*(c-b), b+bottom*(c-b), a+bottom*(d-a)])


def refine_printed_word(image, mask, polygon, *, sample_word):
    polygon = np.asarray(polygon, np.float32)
    if polygon.shape != (4, 2):
        return polygon
    a, b, c, d = polygon
    vertical = (d - a + c - b) / 2
    height = np.linalg.norm(vertical)
    width = np.linalg.norm((b - a + c - d) / 2)
    if height < 10 or width < .72 * height:
        return polygon

    pad = .14
    extended = np.float32([a - pad * (d - a), b - pad * (c - b),
                           c + pad * (c - b), d + pad * (d - a)])
    extent = np.array([image.shape[1] - 1, image.shape[0] - 1])
    if np.any(extended < 0) or np.any(extended > extent):
        return polygon
    patch = sample_word(image, extended, output_height=64, interpolation=cv.INTER_LINEAR)
    paint = sample_word(mask, extended, output_height=64)
    if patch is None or paint is None:
        return polygon
    intensity = patch.max(axis=2)
    if np.ptp(intensity) < 45:
        return polygon
    _, ink = cv.threshold(intensity, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    blue, green, red = cv.split(patch.astype(np.int16))
    red_strength = red - green
    colored_rule = (red_strength >= 19) & (red - blue >= 21) & (2 * red_strength >= red - blue)
    if (colored_rule[37:58].mean(axis=1) >= .72).sum() >= 2 and paint.mean() >= .39:
        aligned = _body_above_rule(image, polygon, sample_word)
        if aligned is not None:
            return aligned
    ink[colored_rule] = 0
    # The rule can be dark or touch a descender. Clear its horizontal core
    # before measuring the separate glyphs in the oriented word patch.
    columns = ink.shape[1]
    rule = cv.morphologyEx(ink, cv.MORPH_OPEN, np.ones((1, max(9, round(.62 * columns))), np.uint8))
    ink[rule != 0] = 0
    if not .045 <= ink.mean() <= .46:
        return polygon

    _, _, stats, centers = cv.connectedComponentsWithStats(ink)
    glyphs = stats[1:]
    centers = centers[1:, 1]
    x, y, w, h, mass = glyphs.T
    usable = (h >= 8) & (h <= 47) & (w >= 2) & (mass >= 13) & (w <= .70 * columns)
    if usable.sum() < 2:
        return polygon
    # An adjacent print row inside the crop must not supply a competing set
    # of letters. Find the group of glyph centers carrying the word body.
    parts = glyphs[usable]
    centers = centers[usable]
    weights = mass[usable]
    groups = abs(centers[:, None] - centers) <= 10
    paint_support = np.asarray([
        paint[group[:, 1].min():(group[:, 1] + group[:, 3]).max()].mean()
        for group in (parts[group] for group in groups)
    ])
    group_mass = groups @ weights
    selected = np.argmax(group_mass * (.30 + paint_support))
    strongest = groups[selected]
    # A well painted body can sit at either edge of an oversized box. The
    # competing glyphs from an adjacent line must have less paint support.
    separated = ~np.any(groups[:, strongest], axis=1)
    alternative = paint_support[separated].max(initial=0)
    painted_body = paint_support[selected] >= .23 and paint_support[selected] >= alternative + .12
    minimum_mass = .75
    if painted_body:
        minimum_mass = .46 if paint_support[selected] >= .36 and alternative <= .16 else .54
    if strongest.sum() < 2 or group_mass[selected] < minimum_mass * mass.sum():
        return polygon
    body = glyphs[usable][strongest]
    left = body[:, cv.CC_STAT_LEFT].min()
    right = (body[:, cv.CC_STAT_LEFT] + body[:, cv.CC_STAT_WIDTH]).max()
    if right - left < .67 * columns:
        return polygon
    first = body[:, cv.CC_STAT_TOP].min()
    last = (body[:, cv.CC_STAT_TOP] + body[:, cv.CC_STAT_HEIGHT]).max()
    # A tall, narrow letter can exceed the component height limit for voting
    # on the text row. Do not cut it in half when its stem crosses the row.
    if columns >= 3 * 50 and paint.mean() >= .48:
        tall = ((h > 47) & (w < .24 * columns) & (y <= first + 2) & (y+h >= last - 2)
                & (mass >= .08*w*h) & (x+w >= left) & (x <= right))
        if tall.any():
            first, last = min(first, y[tall].min()), max(last, (y+h)[tall].max())
    # Dots can be detached from the body of i/j. Keep close components
    # aligned horizontally with the accepted glyphs.
    dots = (mass >= 4) & (h <= 7) & (w <= max(3, .14 * columns))
    close = dots & (y + h >= first - 7) & (y <= last + 3) & (x + w >= left) & (x <= right)
    # A narrow upright stroke can have a detached dot farther above the
    # main row. Require the dot to sit directly over that stroke.
    stem_x, stem_y, stem_width, stem_height, _ = body.T
    gap = stem_y - (y + h)[:, None]
    displacement = abs((x + .5 * w)[:, None] - (stem_x + .5 * stem_width))
    aligned = ((stem_width <= .50 * stem_height) & (displacement <= .27 * stem_width)
               & (gap >= 0) & (gap <= .36 * stem_height))
    close |= dots & (mass >= 8) & aligned.any(axis=1)
    if close.any():
        first, last = min(first, y[close].min()), max(last, (y + h)[close].max())
    first, last = max(0, first - 1), min(63, last)
    top, bottom = np.float32([first, last]) * ((1 + 2 * pad) / 63) - pad
    if not (.36 <= bottom - top <= .83 and -.10 <= top < bottom <= 1.13):
        return polygon
    center = (top + bottom) / 2
    if not painted_body and not .32 <= center <= .68:
        return polygon
    return np.float32([a + top * (d - a), b + top * (c - b),
                       b + bottom * (c - b), a + bottom * (d - a)])
