"""Read a complete printed word around a compact yellow highlighter stroke."""

from difflib import SequenceMatcher
import re
import unicodedata

import cv2 as cv
import numpy as np


def _word_runs(columns, maximum_gap):
    active = np.flatnonzero(columns)
    if not active.size:
        return []
    breaks = np.flatnonzero(np.diff(active) > maximum_gap + 1) + 1
    return [(int(run[0]), int(run[-1]) + 1) for run in np.split(active, breaks)]


def _paint_patch(gray, labels, label, bounds):
    x, y, width, height, _ = bounds
    stripe = labels[y:y + height, x:x + width] == label
    mass = stripe.sum(axis=0)
    focus = mass >= .42 * mass.max()
    if focus.sum() < 5:
        return None
    depth = float(np.median(mass[focus]))
    if depth < 10 or not 1.3 * depth <= width <= 8.5 * depth:
        return None
    columns = np.arange(width) - width / 2
    center = (np.arange(height) @ stripe) / np.maximum(1, mass)
    slope, middle = np.polyfit(columns[focus], center[focus], 1)
    if abs(slope) > .33:
        return None

    left = max(0, x - round(1.9 * depth))
    right = min(gray.shape[1], x + width + round(1.9 * depth))
    radius = round(1.3 * depth)
    intercept = y + middle - slope * (x + width / 2)
    forward = np.array([[1, 0, -left], [-slope, 1, radius - intercept]], dtype=np.float32)
    size = right - left, 2 * radius + 1
    # Coordinates in the connected component are relative to its crop.
    local = forward.copy()
    local[:, 2] += forward[:, :2] @ np.float32([x, y])
    color = cv.warpAffine(stripe.astype(np.uint8), local, size, flags=cv.INTER_NEAREST)
    sample = cv.warpAffine(gray, forward, size, flags=cv.INTER_LINEAR, borderValue=255)
    return sample, color, depth, cv.invertAffineTransform(forward)


def _colored_badges(lab, depth):
    """Identify compact, filled red or blue print such as glossary numbers."""
    light, a, b = cv.split(lab)
    colored = ((a >= 141) | (b <= 114)) & (light <= 213)
    _, labels, stats, _ = cv.connectedComponentsWithStats(colored.astype(np.uint8))
    badges = np.zeros(lab.shape[:2], dtype=np.uint8)
    for label, (x, y, w, h, area) in enumerate(stats[1:], 1):
        if not (.24 * depth <= h <= .94 * depth and .64 * h <= w <= 1.46 * h
                and area >= .46 * w * h and area >= 15):
            continue
        component = labels[y:y + h, x:x + w] == label
        core = component[h // 4:h - h // 4, w // 4:w - w // 4]
        if core.mean() >= .58:
            badges[y:y + h, x:x + w] |= component
    return badges


def _glyph_row(gray, color, depth, badges=None):
    if np.ptp(gray) < 45:
        return None
    _, ink = cv.threshold(gray, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    if badges is not None:
        ink[badges != 0] = 0
    # Remove a continuous printed rule while retaining ascenders and descenders.
    rule = cv.morphologyEx(ink, cv.MORPH_OPEN, np.ones((1, max(10, round(2.5 * depth))), np.uint8))
    ink[rule != 0] = 0
    _, labels, stats, centers = cv.connectedComponentsWithStats(ink)
    x, y, width, height, mass = stats[1:].T
    bodies = ((height >= .31 * depth) & (height <= 1.26 * depth) & (width >= 2)
              & (width <= 2.3 * depth) & (mass >= .12 * height * width))
    if bodies.sum() < 3:
        return None
    center = centers[1:, 1]
    groups = (np.abs(center[:, None] - center) <= .28 * depth) & bodies
    touch = np.array([color[t:t + h, l:l + w].mean() for l, t, w, h in stats[1:, :4]])
    # A body can be split by its paint edge. Count each touched glyph once
    # and use the printed ink mass to break near ties within the same row.
    votes = np.minimum(1, 1.9 * touch) * bodies * np.minimum(1.4, mass / (.17 * depth ** 2))
    scores = groups @ votes
    chosen = np.argmax(scores)
    competing = np.count_nonzero(groups & groups[chosen], axis=1) < 2
    if scores[chosen] < 1.95 or scores[competing].max(initial=0) >= .65 * scores[chosen]:
        return None
    row = groups[chosen]
    body = stats[1:][row]
    glyph_centers = centers[1:][row]
    size = float(np.median(body[:, cv.CC_STAT_HEIGHT]))
    if row.sum() < 3 or size < .35 * depth:
        return None

    dx = glyph_centers[:, 0, None] - glyph_centers[:, 0]
    bottoms = body[:, cv.CC_STAT_TOP] + body[:, cv.CC_STAT_HEIGHT]
    delta = bottoms[:, None] - bottoms
    valid = np.abs(dx) >= 1.1 * size
    slopes = delta[valid] / dx[valid]
    slopes = slopes[np.abs(slopes) <= .23]
    slope = float(np.median(slopes)) if slopes.size else 0.0
    row_top = np.median(body[:, cv.CC_STAT_TOP] - slope * glyph_centers[:, 0])
    row_bottom = np.median(bottoms - slope * glyph_centers[:, 0])
    columns = np.arange(gray.shape[1])
    rows = np.arange(gray.shape[0])[:, None] - slope * columns
    # Keep detached i/j dots and short serif fragments on the same baseline.
    active = ((rows >= row_top - .27 * size) & (rows <= row_bottom + .20 * size))
    body_ink = ink.astype(bool) & active
    return body_ink, row_top, row_bottom, slope, size


def painted_word_boxes(gray, lab, raw_mask, *, limit=12):
    """Propose bounded word boxes from dark glyphs beside real yellow paint."""
    hue = (lab[..., 1] <= 132) & (lab[..., 2] >= 149)
    yellow = np.uint8(hue & (raw_mask != 0))
    yellow = cv.morphologyEx(yellow, cv.MORPH_OPEN, np.ones((3, 3), np.uint8))
    _, labels, stats, _ = cv.connectedComponentsWithStats(yellow)
    eligible = [i for i, (_, _, w, h, area) in enumerate(stats[1:], 1)
                if 10 <= h <= .09 * gray.shape[0] and 1.1 * h <= w <= 9 * h and area >= .48 * w * h]
    boxes = []
    for label in sorted(eligible, key=lambda i: -stats[i, cv.CC_STAT_AREA])[:limit]:
        patch = _paint_patch(gray, labels, label, stats[label])
        if patch is None:
            continue
        sample, color, depth, inverse = patch
        local_lab = cv.warpAffine(lab, cv.invertAffineTransform(inverse), sample.shape[::-1],
                                  flags=cv.INTER_LINEAR, borderValue=(255, 128, 128))
        badges = _colored_badges(local_lab, depth)
        # Suppress the colored disk and its JPEG fringe when locating word
        # gaps. Rereads still use the unmodified source pixels.
        if badges.any():
            badges = cv.dilate(badges, np.ones((3, 3), dtype=np.uint8))
        found = _glyph_row(sample, color, depth, badges)
        if found is None:
            continue
        ink, top, bottom, slope, size = found
        columns = np.arange(sample.shape[1])
        rows = np.arange(sample.shape[0])[:, None] - slope * columns
        body = (rows >= top - .11 * size) & (rows <= bottom + .11 * size)
        painted = (color & body).sum(axis=0) >= .27 * size
        candidates = []
        # A gap must exceed the spacing between ordinary serif letters.
        for left, right in _word_runs(ink.sum(axis=0) >= 2, max(2, round(.29 * size))):
            width = right - left
            if not (.95 * size <= width <= 10.5 * size and left >= 2 and right <= sample.shape[1] - 2):
                continue
            if painted[left:right].mean() < .47 or (color[:, left:right] & body[:, left:right]).mean() < .085:
                continue
            candidates.append((left, right))
        if len(candidates) != 1:
            continue
        for left, right in candidates:
            # The paper-colored gap is visible in the rectified row. A small
            # margin includes ink tips while retaining the neighboring gap.
            start = left - .08 * size
            end = right + .08 * size
            upper, lower = top - .18 * size, bottom + .18 * size
            quad = np.float32([[start, upper + slope * start], [end, upper + slope * end],
                               [end, lower + slope * end], [start, lower + slope * start]])
            boxes.append(cv.transform(quad[None], inverse)[0])
    return boxes


def _latin_token(text):
    return len(text) >= 3 and text.isalpha() and all(
        c.isascii() or unicodedata.name(c, '').startswith('LATIN ') for c in text)


def read_painted_word_boxes(engine, lock, gray, outlines, punctuation, *, min_votes=2, spaced=None):
    """Require the same English word in independent tight and padded crops."""
    from rapidocr.ch_ppocr_rec.typings import TextRecInput
    from rapidocr.utils.process_img import get_rotate_crop_image

    if not outlines:
        return []
    views = [(0., 0., 0.), (.13, .12, 0.), (.09, -.07, 0.)]
    if min_votes >= 3:
        # Include a little surrounding paper when the original crop cuts a serif.
        views.extend(((.05, .075, .08), (.20, -.04, .05)))
    crops = []
    for outline in outlines:
        a, b, c, d = outline
        normal = (d - a + c - b) / 2
        axis = (b - a + c - d) / 2
        axis *= np.linalg.norm(normal) / max(1., np.linalg.norm(axis))
        for top, bottom, side in views:
            dx = side * axis
            box = np.float32([a - top * normal - dx, b - top * normal + dx,
                              c + bottom * normal + dx, d + bottom * normal - dx])
            crop = get_rotate_crop_image(gray, box)
            crops.append(cv.cvtColor(crop, cv.COLOR_GRAY2BGR))
    with lock:
        decoded = engine.text_rec(TextRecInput(img=crops, return_word_box=False))
    results = []
    for i, outline in enumerate(outlines):
        region = slice(len(views) * i, len(views) * (i + 1))
        texts = [text.strip(punctuation) for text in decoded.txts[region]]
        scores = decoded.scores[region]
        for text in dict.fromkeys(texts):
            if (spaced is not None and min_votes >= 3 and re.fullmatch(r"[A-Za-z]{3,12} [A-Za-z]{3,12}", text)
                    and sum(t == text and c >= .96 for t, c in zip(texts, scores)) >= 3):
                spaced.append((outline, text.split()))
                break
            if not (re.fullmatch(r"[A-Za-z]{3,}(?:[-'][A-Za-z]+)*", text)
                    or min_votes >= 3 and _latin_token(text)):
                continue
            agreed = [float(score) for value, score in zip(texts, scores) if value == text and score >= .97]
            stable = (min_votes >= 3 and len(agreed) >= 2 and max(agreed) >= .99
                      and sum(t == text and c >= .92 for t, c in zip(texts, scores)) >= 4)
            if len(agreed) >= min_votes or stable:
                results.append((text, min(agreed), outline))
    return results


def _overlap(left, right):
    left, right = np.float32(left), np.float32(right)
    shared, _ = cv.intersectConvexConvex(left, right)
    smallest = min(cv.contourArea(left), cv.contourArea(right))
    return shared / max(1., smallest)


def _size(polygon):
    a, b, c, d = polygon
    return np.linalg.norm((b - a + c - d) / 2), np.linalg.norm((d - a + c - b) / 2)


def _related_read(first, second):
    a, b = first.casefold(), second.casefold()
    return a in b or b in a or SequenceMatcher(None, a, b, autojunk=False).ratio() >= .74


def _annotated_unpainted_extension(proposal, prior, lab, mask, word_type, coverage):
    """Verify that a longer read joined the marked word and an unmarked neighbor."""
    body, joined = proposal.text.casefold(), prior.text.casefold()
    if not 1 <= len(joined) - len(body) <= 8:
        return False
    right = joined.startswith(body)
    if not (right or joined.endswith(body)):
        return False
    a, b, c, d = proposal.polygon
    _, height = _size(proposal.polygon)
    across = (d - a + c - b) / 2
    along = (b - a + c - d) / 2
    along *= height / np.linalg.norm(along)
    if not right:
        along = -along
    top, bottom = (b, c) if right else (a, d)
    # Require a filled color badge at the exact word boundary and raised
    # over the neighboring baseline. A mere loss of highlight never cuts it.
    region = np.float32([top - .35 * along - .50 * across, top + 1.04 * along - .50 * across,
                         bottom + 1.04 * along + .10 * across, bottom - .35 * along + .10 * across])
    normalized = np.float32([[0, 0], [44, 0], [44, 51], [0, 51]])
    transform = cv.getPerspectiveTransform(region, normalized)
    patch = cv.warpPerspective(lab, transform, (45, 52), flags=cv.INTER_LINEAR,
                               borderValue=(255, 128, 128))
    badges = _colored_badges(patch, 52 / 1.60)
    y, x = np.nonzero(badges)
    if not x.size or not 7 <= np.mean(x) <= 34 or np.mean(y) > 30:
        return False

    direction = along / height
    edge = ((top + bottom) / 2) @ direction
    old = prior.polygon if right else prior.polygon[[1, 0, 3, 2]]
    low = ((old[0] + old[3]) / 2) @ direction
    high = ((old[1] + old[2]) / 2) @ direction
    if not .78 * height <= high - edge <= 3.5 * height:
        return False
    start = (edge + .42 * height - low) / (high - low)
    if not 0 < start < .84:
        return False
    tail = np.float32([old[0] + start * (old[1] - old[0]), old[1],
                       old[2], old[3] + start * (old[2] - old[3])])
    remainder = word_type('', prior.line_id, tail, prior.confidence)
    covered, density = coverage(mask, remainder)
    return covered <= .25 and density <= .18


def _joins_unpainted_dash_text(proposal, prior, mask, word_type, coverage):
    """Keep a painted dash segment separate from its unpainted neighbor."""
    text, part = proposal.text.casefold(), prior.text.casefold()
    for dash in ('-', '‐', '‑', '‒', '–', '—'):
        if text.endswith(dash + part):
            polygon = proposal.polygon
            break
        if text.startswith(part + dash):
            polygon = proposal.polygon[[1, 0, 3, 2]]
            break
    else:
        return False

    a, b, c, d = polygon
    width, height = _size(polygon)
    axis = (b - a + c - d) / (2 * width)
    boundary = np.min(prior.polygon @ axis) - ((a + d) / 2) @ axis
    if boundary < .40 * height or boundary >= .80 * width:
        return False
    fraction = (boundary - .12 * height) / width
    extension = np.float32([a, a + fraction * (b - a), d + fraction * (c - d), d])
    piece = word_type('', prior.line_id, extension, prior.confidence)
    covered, density = coverage(mask, piece)
    return covered < .40 or density < .21


def _crosses_paint_boundary(text, words, hits, established, mask, coverage):
    """A close crop can omit the space between a painted word and its neighbor."""
    if len(hits) != 2 or len(established) != 1:
        return False
    left, right = sorted((words[i] for i in hits), key=lambda w: w.polygon[:, 0].mean())
    if (left.line_id != right.line_id or min(left.confidence, right.confidence) < .90
            or min(len(left.text), len(right.text)) < 2
            or (left.text + right.text).casefold() != text.casefold()):
        return False
    if _overlap(left.polygon, right.polygon) > .10:
        return False
    widths = sorted(coverage(mask, word)[0] for word in (left, right))
    return widths[0] <= .15 and widths[1] >= .80


def merge_painted_words(words, readings, mask, word_type, *, coverage, lab=None):
    """Keep independently read glyph rows and remove competing clipped reads."""
    next_line = max((word.line_id for word in words), default=-1) + 1
    changes = 0
    for text, confidence, outline in readings:
        proposal = word_type(text, next_line, outline, confidence, outline=outline, stroke_read=True)
        covered, density = coverage(mask, proposal)
        if covered < .54 or density < .23:
            continue
        hits = [i for i, old in enumerate(words) if _overlap(outline, old.polygon) >= .61]
        established = [i for i in hits if words[i].confidence >= .90 and all(
            value >= limit for value, limit in zip(coverage(mask, words[i]), (.54, .21)))]
        exact = [i for i in hits if words[i].text == text]
        related = [i for i in hits if _related_read(text, words[i].text)]
        if any(i not in related for i in established):
            continue
        width, height = _size(outline)
        if not exact:
            if _crosses_paint_boundary(text, words, hits, established, mask, coverage):
                continue
            if any(_joins_unpainted_dash_text(proposal, words[i], mask, word_type, coverage)
                   for i in established):
                continue
            blockers = [i for i in established if len(words[i].text) >= len(text)
                        or _size(words[i].polygon)[0] >= .94 * width]
            if any(lab is None or not _annotated_unpainted_extension(proposal, words[i], lab, mask,
                                                                     word_type, coverage) for i in blockers):
                continue

        replacement = next(iter(exact or related), None)
        if replacement is None:
            words.append(proposal)
            next_line += 1
            changes += 1
            continue
        current = words[replacement]
        if current.text != text or current.confidence < .88 or _size(current.polygon)[1] >= 1.45 * height:
            proposal.line_id = current.line_id
            words[replacement] = proposal
            changes += 1
        for i in reversed(related):
            if i != replacement:
                del words[i]
                changes += 1
    return changes
