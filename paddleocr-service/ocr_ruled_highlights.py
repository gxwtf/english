"""Recover yellow-highlighted words above thin printed red rules."""

import cv2 as cv
import numpy as np

from ocr_curved_strokes import Band, _overlap, agreement, crop_curved, read_bands, trace_band


def _printed_rules(image, *, directional=False):
    blue, green, red = cv.split(image.astype(np.int16))
    red_green, red_blue = red - green, red - blue
    reddish = (2 * red_green >= red_blue) & (red >= 58)
    pigment = reddish & (red_green >= 20) & (red_blue >= 24)
    height, width = pigment.shape
    # The taller isotropic gap fill can join two thin parallel rails into one
    # thick component. A horizontal fill preserves their separation.
    bridge_size = (max(7, 2 * round(.008 * width) + 1), 3) if directional else (5, 5)
    bridge = cv.getStructuringElement(cv.MORPH_ELLIPSE, bridge_size)
    connected = cv.morphologyEx(pigment.astype(np.uint8), cv.MORPH_CLOSE, bridge)
    _, labels, stats, _ = cv.connectedComponentsWithStats(connected)
    minimum_span = max(85, .10 * width)
    maximum_thickness = max(3, .0040 * min(height, width))
    if directional:
        maximum_thickness = np.ceil(maximum_thickness)
    removal = np.zeros_like(connected)
    traces = []
    for index, (left, top, span, depth, area) in enumerate(stats[1:], 1):
        if (span < minimum_span or span < 4 * depth or area > maximum_thickness * span
                or top == 0 or top + depth == height):
            continue
        rows, columns = slice(top, top + depth), slice(left, left + span)
        component = labels[rows, columns] == index
        thickness = component.sum(axis=0)
        if np.quantile(thickness, .90) > maximum_thickness:
            continue
        removal[rows, columns] |= component
        y, x = component.nonzero()
        center = np.bincount(x, weights=y, minlength=span) / np.maximum(thickness, 1)
        occupied = thickness > 0
        traces.append((left + np.flatnonzero(occupied), top + center[occupied]))
    antialias = reddish & (red_green >= 8) & (red_blue >= 12)
    return cv.dilate(removal, np.ones((3, 3), np.uint8)) & antialias, traces


def printed_rail_traces(image):
    """Find repeated thin print rails without joining neighboring rails."""
    _, traces = _printed_rules(image, directional=True)
    return traces if len(traces) >= 3 else ()


def touches_printed_rail(polygon, traces):
    """Distinguish a baseline rail from a short handwritten correction."""
    a, b, c, d = polygon
    height = float(np.linalg.norm((c + d - a - b) / 2))
    span = float(c[0] - d[0])
    if height < 5 or span < 5:
        return False
    slope = float((c[1] - d[1]) / span)
    left_margin = d[0] - .35 * height
    right_margin = c[0] + .35 * height
    repeated_extent = sum(x[0] <= left_margin and x[-1] >= right_margin for x, _ in traces) >= 2
    for x, y in traces:
        left, right = max(d[0], x[0]), min(c[0], x[-1])
        extends_left = x[0] <= left_margin
        extends_right = x[-1] >= right_margin
        # The highlight can hide part of one rail. When adjacent rows confirm
        # the same long printed extent, accept visible support across most of the word.
        if not (extends_left and extends_right
                or repeated_extent and (extends_left or extends_right) and right - left >= .65 * span):
            continue
        points = np.array([left, (left + right) / 2, right])
        baseline = d[1] + slope * (points - d[0])
        separation = np.interp(points, x, y) - baseline
        if np.all(np.abs(separation) <= .32 * height):
            return True
    return False


def _rule_below_band(band, rules):
    columns = np.arange(band.left, band.left + len(band.top))
    center = columns[len(columns) // 2]
    original_bottom = np.median(band.bottom)
    options = []
    for x, y in rules:
        distance = max(0, x[0] - columns[-1], columns[0] - x[-1])
        if distance > .45 * band.depth:
            continue
        nearby = (x >= columns[0] - 2.7 * band.depth) & (x <= columns[-1] + 2.7 * band.depth)
        if np.count_nonzero(nearby) < .80 * band.depth:
            continue
        transverse = (x[nearby] - center) / band.depth
        curve = np.polynomial.polynomial.polyfit(transverse, y[nearby], 2)
        estimate = np.polynomial.polynomial.polyval((columns - center) / band.depth, curve)
        level = np.median(estimate - band.top) / band.depth
        if not .52 <= level <= 1.19:
            continue
        if np.quantile(np.abs(estimate - band.bottom), .85) > .60 * band.depth:
            continue
        options.append((abs(curve[0] - original_bottom), estimate))
    return min(options, key=lambda option: option[0])[1] if options else None


def _remove_rules_near_bands(gray, removal, bands):
    height, width = gray.shape
    padding = [round(band.depth) + 6 for band in bands]
    left = max(0, min(band.left - pad for band, pad in zip(bands, padding)))
    right = min(width, max(band.left + len(band.top) + pad for band, pad in zip(bands, padding)))
    top = max(0, min(int(band.top.min()) - pad for band, pad in zip(bands, padding)))
    bottom = min(height, max(int(np.ceil(band.bottom.max())) + pad for band, pad in zip(bands, padding)))
    rows, columns = slice(top, bottom), slice(left, right)
    cleaned = gray.copy()
    cleaned[rows, columns] = cv.inpaint(gray[rows, columns], removal[rows, columns], 3, cv.INPAINT_NS)
    return cleaned


def recover_ruled_highlights(engine, lock, image, gray, punctuation):
    """Read separate yellow components using an adjacent printed line as a baseline."""
    hue, saturation, value = cv.split(cv.cvtColor(image, cv.COLOR_BGR2HSV))
    seed = ((hue >= 17) & (hue <= 49) & (saturation >= 110) & (value >= 125)).astype(np.uint8)
    yellow = cv.medianBlur(seed, 3)
    if cv.countNonZero(yellow) < 35:
        return []
    removal, rules = _printed_rules(image)
    if len(rules) < 3:
        return []
    scale = max(12, min(yellow.shape) / 60)
    contours, _ = cv.findContours(yellow, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)
    bands = []
    for contour in sorted(contours, key=cv.contourArea, reverse=True):
        band = trace_band(contour, yellow, max(6, .30 * scale), max(27, 2.45 * scale))
        if band is None:
            continue
        rule = _rule_below_band(band, rules)
        if rule is None:
            continue
        bottom = np.minimum(band.bottom, rule + 1).astype(np.float32)
        depth = float(np.median(bottom - band.top + 1))
        if depth < .52 * band.depth or np.any(bottom <= band.top):
            continue
        bands.append(Band(band.left, band.top, bottom, depth))
        if len(bands) >= 16:
            break
    if not bands:
        return []
    cleaned = _remove_rules_near_bands(gray, removal, bands)
    with lock:
        readings = read_bands(engine, cleaned, bands, punctuation)
    proposals = []
    for i, (band, reads) in enumerate(zip(bands, readings)):
        text, _, _ = agreement(reads)
        confident = [score for word, score in reads if word == text and score >= .90]
        if len(confident) < 2:
            continue
        confidence = min(confident)
        support = crop_curved(yellow, band, 0, 0, 0)
        covered = float((support.mean(axis=0) >= .25).mean())
        density = float(support.mean())
        if covered >= .73 and density >= .42:
            proposals.append((i, text, confidence, band.polygon(), covered, density))
    return proposals


def _paper_and_ink_support(image, polygon, sample_word):
    a, b, c, d = polygon
    vertical = (c + d - a - b) / 2
    if np.linalg.norm(vertical) < 5:
        return None
    expanded = np.float32([a - .70 * vertical, b - .70 * vertical, c + .70 * vertical, d + .70 * vertical])
    bounds = np.array([image.shape[1] - 1, image.shape[0] - 1])
    if np.any((expanded < 0) | (expanded > bounds)):
        return None
    patch = sample_word(image, expanded, output_height=96, interpolation=cv.INTER_LINEAR)
    if patch is None:
        return None
    brightness = patch.max(axis=2)
    chroma = cv.cvtColor(patch, cv.COLOR_BGR2LAB)[:, :, 1:].astype(np.float32)
    outside = np.concatenate([brightness[:23], brightness[73:]])
    reference = np.concatenate([chroma[:23], chroma[73:]])
    paper = np.median(reference[outside >= np.quantile(outside, .52)], axis=0)
    distinctive = np.linalg.norm(chroma - paper, axis=2) >= 10
    light = brightness >= .75 * np.quantile(outside, .72)
    paint = cv.medianBlur((distinctive & light).astype(np.uint8), 3)
    middle = paint[34:62]
    density = float(middle.mean())
    row_support = middle.mean(axis=1)
    if .08 <= density <= .32:
        # An overflowing stroke has color outside the word on the marked
        # side, even when a printed baseline adds color to its lower edge.
        above, below = paint[14:33].mean(), paint[63:82].mean()
        if above >= .60 and below <= .12:
            return (density, -2)
        if below >= .60 and above <= .12:
            return (density, 2)
    if density < .08 and row_support.max() < .35:
        return (0., 0)
    if density < .045:
        return (density, 0)

    active = row_support >= .22
    if not active.any() or active.mean() >= .38:
        return (density, 0)
    runs = np.flatnonzero(np.diff(np.r_[False, active, False])).reshape(-1, 2)
    first, stop = max(runs, key=lambda run: run[1] - run[0])
    if stop - first < .65 * active.sum():
        return (density, 0)
    offset = (first + stop - len(middle)) / 2
    if abs(offset) < .22 * len(middle):
        return (density, 0)
    dark = cv.threshold(brightness[28:68], 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)[1]
    blue, green, red = cv.split(patch[28:68].astype(np.int16))
    red_green = red - green
    dark[(red_green >= 15) & (2 * red_green >= red - blue)] = 0
    _, labels, stats, _ = cv.connectedComponentsWithStats(dark)
    allowed = [i for i, (_, _, width, height, area) in enumerate(stats[1:], 1)
               if 5 <= height <= 30 and area >= 8 and width <= .90 * dark.shape[1]]
    if len(allowed) < 2:
        return (density, 0)
    glyphs = np.isin(labels, allowed).astype(np.uint8)
    near_ink = cv.dilate(glyphs, np.ones((3, 7), np.uint8)) & (1 - dark)
    if not near_ink.any() or (near_ink & paint[28:68]).sum() >= .22 * near_ink.sum():
        return (density, 0)
    return (density, -1 if offset < 0 else 1)


def _marked_neighbor_on_side(polygon, alternatives, side):
    a, b, c, d = polygon
    vertical = (c + d - a - b) / 2
    horizontal = (b + c - a - d) / 2
    height, width = np.linalg.norm(vertical), np.linalg.norm(horizontal)
    if min(height, width) < 1:
        return False
    center = polygon.mean(axis=0)
    normal, along = vertical / height, horizontal / width
    span = (polygon - center) @ along
    direction = np.sign(side)
    maximum_gap = 2.20 if abs(side) == 2 else 1.40
    for _, _, outline in alternatives:
        row = (outline.mean(axis=0) - center) @ normal
        if not .20 * height <= direction * row <= maximum_gap * height:
            continue
        other = (outline - center) @ along
        shared = min(span.max(), other.max()) - max(span.min(), other.min())
        if shared >= .42 * width:
            return True
    return False


def _has_broad_color_in_word(image, word, polygon, sample_word):
    """Confirm a strong mark even when the surrounding paper sample is painted."""
    if (word['ocrConfidence'] < .93 or word.get('highlightWidth', 0) < .76
            or word.get('highlightDensity', 0) < .52):
        return False
    patch = sample_word(image, polygon, output_height=48, interpolation=cv.INTER_LINEAR)
    if patch is None:
        return False
    from ocr_marker_geometry import broad_marker

    if broad_marker(patch[8:40]):
        return True
    hue, saturation, value = cv.split(cv.cvtColor(patch[8:40], cv.COLOR_BGR2HSV))
    colored = (saturation >= 110) & (value >= 125)
    if (colored.mean() < .40 or (colored.mean(axis=0) >= .30).mean() < .55
            or (colored.mean(axis=1) >= .24).mean() < .75):
        return False
    angles = hue[colored] * (np.pi / 90)
    return np.hypot(np.cos(angles).mean(), np.sin(angles).mean()) >= .80


def _unpainted_extension(image, polygon, band, sample_word):
    a, b, c, d = polygon
    start, end = (a + d) / 2, (b + c) / 2
    axis = end - start
    length = np.linalg.norm(axis)
    if length < 1:
        return False
    projected = (band - start) @ (axis / length ** 2)
    first, last = projected.min(), projected.max()
    if abs(first) <= .13 and .55 <= last <= .83:
        fraction = last + .04
        tail = [a + fraction * (b - a), b, c, d + fraction * (c - d)]
    elif abs(last - 1) <= .13 and .17 <= first <= .45:
        fraction = first - .04
        tail = [a, a + fraction * (b - a), d + fraction * (c - d), d]
    else:
        return False
    support = _paper_and_ink_support(image, np.float32(tail), sample_word)
    return support is not None and support[0] < .045


def _replace_extended_reads(image, automatic, positions, transform, proposals, sample_word):
    replacements = {}
    for _, text, confidence, band, covered, density in proposals:
        if confidence < .90 or covered < .84 or density < .53:
            continue
        overlapping = [
            word for word in automatic
            if _overlap(positions[word['id']], band)[0] >= .48
        ]
        if len(overlapping) != 1:
            continue
        word = overlapping[0]
        polygon = positions[word['id']]
        if (word['id'] in replacements or len(polygon) != 4 or word['text'].casefold() == text.casefold()
                or word['ocrConfidence'] + .08 > confidence or _overlap(polygon, band)[1] < .88
                or not _unpainted_extension(image, polygon, band, sample_word)):
            continue
        projected = cv.perspectiveTransform(band[None], np.linalg.inv(transform))[0]
        replacements[word['id']] = {
            **word, 'text': text, 'polygon': np.round(projected.astype(float), 2).tolist(),
            'ocrConfidence': round(confidence, 4), 'highlightWidth': round(covered, 4),
            'highlightDensity': round(density, 4),
        }
        positions[word['id']] = band
    return replacements


def suppress_ruled_artifacts(image, occurrences, original_to_working, proposals, *, sample_word, rail_traces=None):
    """Remove an unsupported read in a printed-rule scene while retaining other ink colors."""
    automatic = [word for word in occurrences if word['decision'] == 'auto']
    if not automatic:
        return occurrences
    _, rules = _printed_rules(image)
    if len(rules) < 3:
        if rail_traces is None:
            rail_traces = printed_rail_traces(image)
        if not rail_traces:
            return occurrences
    positions = {word['id']: cv.perspectiveTransform(np.float32([word['polygon']]), original_to_working)[0]
                 for word in automatic}
    replacements = _replace_extended_reads(image, automatic, positions, original_to_working, proposals, sample_word)
    if replacements:
        occurrences = [replacements.get(word['id'], word) for word in occurrences]
        automatic = [replacements.get(word['id'], word) for word in automatic]
    confirmed = [
        (text.casefold(), confidence, outline)
        for _, text, confidence, outline, _, _ in proposals
        if any(word['text'].casefold() == text.casefold() and _overlap(positions[word['id']], outline)[0] >= .30
               for word in automatic)
    ]
    trusted_ids = {
        word['id'] for word in automatic
        if any(word['text'].casefold() == text and _overlap(positions[word['id']], outline)[0] >= .30
               for text, _, outline in confirmed)
    }
    local_paint = {
        word_id: _paper_and_ink_support(image, polygon, sample_word)
        for word_id, polygon in positions.items() if word_id not in trusted_ids and len(polygon) == 4
    }
    marked_neighbors = [*confirmed]
    for word in automatic:
        support = local_paint.get(word['id'])
        if support is not None and support[0] >= .36 and support[1] == 0 and word['ocrConfidence'] >= .93:
            marked_neighbors.append((word['text'].casefold(), word['ocrConfidence'], positions[word['id']]))

    excluded = set()
    for word in automatic:
        polygon = positions[word['id']]
        if word['id'] in trusted_ids:
            continue
        for _, confidence, outline in confirmed:
            if confidence < .92 or word['ocrConfidence'] + .14 > confidence:
                continue
            iou, containment = _overlap(polygon, outline)
            if iou >= .48 and containment >= .79:
                excluded.add(word['id'])
                break
        if word['id'] in excluded:
            continue
        support = local_paint.get(word['id'])
        if support is None:
            continue
        density, side = support
        no_paint = density < .045 and not _has_broad_color_in_word(image, word, polygon, sample_word)
        if no_paint or side and _marked_neighbor_on_side(polygon, marked_neighbors, side):
            excluded.add(word['id'])
    return [word for word in occurrences if word['id'] not in excluded] if excluded else occurrences
