"""Identify multiple sparse pen strokes aligned with an OCR word."""

from dataclasses import dataclass
from itertools import combinations

import cv2 as cv
import numpy as np


@dataclass
class Track:
    begin: int
    end: int
    intercept: float
    slope: float
    support: float


def _color_evidence(image, *, minimum_loss=28):
    blue, green, red = cv.split(image)
    chroma = cv.subtract(red, green)
    paper_chroma = cv.medianBlur(chroma, 31)
    red_excess = cv.subtract(chroma, paper_chroma)
    peak = cv.max(cv.max(blue, green), red)
    paper_light = cv.medianBlur(peak, 31)
    pen = (red_excess >= 4) & (chroma >= 5) & (cv.subtract(blue, red) <= 3) & (peak >= 48)
    light_loss = cv.subtract(paper_light, peak)
    dark = light_loss >= minimum_loss
    ink = (light_loss >= 28) & (red_excess <= 3)
    return pen.astype(np.uint8), ink.astype(np.uint8), dark.astype(np.uint8), red_excess


def red_pigment(image):
    """Select red and magenta pigment without admitting warm yellow paper."""
    blue, green, red = cv.split(image)
    against_green = cv.subtract(red, green)
    against_blue = cv.subtract(red, blue)
    return (against_green >= 5) & (cv.add(against_green, against_green) >= against_blue) & (blue <= cv.add(red, 3))


def red_stroke_masks(image):
    """Separate red ink and dark neutral print from a local BGR image window."""
    pen, ink, _, _ = _color_evidence(image)
    return pen & red_pigment(image).astype(np.uint8), ink


def _word_window(image, polygon):
    points = np.asarray(polygon, np.float32)
    if points.shape != (4, 2) or not np.isfinite(points).all():
        return None
    left, top, width, height = cv.boundingRect(points)
    margin = 17 + round(.23 * height)
    x0, y0 = max(0, left - margin), max(0, top - margin)
    x1, y1 = min(image.shape[1], left + width + margin), min(image.shape[0], top + height + margin)
    if x1 <= x0 or y1 <= y0:
        return None
    return image[y0:y1, x0:x1], points - np.float32([x0, y0])


def red_stroke_evidence(image, polygon):
    """Measure red-pen geometry in a word neighborhood, without page-sized masks."""
    window = _word_window(image, polygon)
    if window is None:
        return None
    crop, points = window
    pen, ink, shaded, excess = _color_evidence(crop, minimum_loss=8)
    pen &= red_pigment(crop).astype(np.uint8)
    shaded &= pen
    core = shaded & (excess >= 6).astype(np.uint8)
    evidence = multiple_red_strokes(pen, ink, points, shaded=shaded, core=core)
    single = evidence and _single_ridge(crop, points, excess)
    if single:
        evidence = None
    if not evidence and (excess >= 16).mean() > .015:
        # Very short words can leave too few clear columns for Hough lines.
        if not single:
            evidence = _dense_strokes(crop, points, excess, ink)
        if not evidence:
            evidence = _outer_strokes(crop, points, excess, ink)
    if evidence and _continues_as_printed_rule(image, polygon):
        return None
    return evidence


def _outer_strokes(crop, points, excess, printed):
    """A tight lowercase box can leave both strokes outside the detected ink."""
    b, _, r = cv.split(crop)
    strength = cv.min(excess, cv.add(cv.subtract(r, b), 4))
    patch = _rectify(strength, printed, points, intensities=True, padding=.42)
    if patch is None:
        return None
    red, _, height, pad = patch
    width = red.shape[1]
    x = np.arange(width)
    middle = pad + height // 2
    top = red[:middle].argmax(axis=0)
    bottom = red[middle:].argmax(axis=0) + middle
    weak = np.minimum(red[top, x], red[bottom, x])
    strong = np.maximum(red[top, x], red[bottom, x])
    gap = bottom - top
    # Inspect the same columns above and below the text. In particular a
    # single line curving across the baseline cannot produce a pair.
    dual = ((weak >= 11) & (strong >= 19) & (weak >= .24*strong)
            & (gap >= .69*height) & (gap <= 1.29*height))
    if dual.mean() < .57:
        return None
    center = (top + bottom) // 2
    valley = np.maximum.reduce([red[center+step, x] for step in (-1, 0, 1)])
    valid = dual & (valley <= .55*weak)
    if valid.mean() < .53 or any(s.mean() < .34 for s in np.array_split(valid, 3)):
        return None
    _, ink, _, offset = _rectify(printed, printed, points)
    body = ink[offset:offset+height]
    if body.mean() < .075 or body.any(axis=0).mean() < .36:
        return None
    # A rectangular border has two upright red sides reaching across the
    # valley. Look outside the detected word too, up to one text height.
    a, b, c, d = points
    axis = (b-a+c-d)/2
    if np.linalg.norm(axis) < 1:
        return None
    axis *= np.linalg.norm(d-a)/np.linalg.norm(axis)
    extended = np.float32([a-axis, b+axis, c+axis, d-axis])
    edge = _rectify(strength, printed, extended, intensities=True)
    if edge is None:
        return None
    frame, _, _, _ = edge
    upright = (frame[offset+round(.30*height):offset+round(.70*height)] >= 12).mean(axis=0) >= .81
    margin = min(round(1.2*height), len(upright)//3)
    if upright[:margin].any() and upright[-margin:].any():
        return None
    tracks = []
    cols = x[valid]
    for y in (top, bottom):
        left, right = np.array_split(cols, 2)
        slope = float((np.median(y[right])-np.median(y[left]))/(np.median(right)-np.median(left)))
        intercept = float(np.median(y[cols]-slope*cols))
        on_line = np.abs(y[cols] - (intercept+slope*cols)) <= .13*height
        if abs(slope) > .25 or on_line.mean() < .78:
            return None
        tracks.append(Track(int(cols[0]), int(cols[-1])+1, intercept, slope, float(on_line.sum()/width)))
    if abs(tracks[0].slope-tracks[1].slope) > .14:
        return None
    return {'outer': True, 'tracks': tracks, 'neutralInk': float(body.mean()),
            'overlap': float((cols[-1]-cols[0]+1)/width), 'sharedSupport': float(valid.mean()),
            'separation': float(np.median(gap[valid])/height), 'valleyFill': float((~valid[dual]).mean())}


def _dense_strokes(crop, points, excess, printed):
    """Two distinct, persistent peaks within the printed body, separated by a valley."""
    b, _, r = cv.split(crop)
    strength = cv.min(excess, cv.add(cv.subtract(r, b), 4))
    patch = _rectify(strength, printed, points, intensities=True)
    if patch is None:
        return None
    ink, _, height, pad = patch
    _, text, _, _ = _rectify(printed, printed, points)
    neutral = text[pad:pad+height].mean()
    if ink.shape[1] > 4 * height or neutral < .075:
        return None
    start = pad+round(.09*height)
    middle = ink[start:pad+round(.91*height)]
    # A single strike-through, an underline or the two sides of a printed
    # frame must not vote. Look for two persistent interior horizontal rows.
    profile = cv.dilate(middle, np.ones((3, 1), np.uint8))
    supported = profile >= 14
    possible = np.flatnonzero(supported.mean(axis=1) >= .57)
    for a, b in combinations(possible, 2):
        if not .24*height <= b-a <= .69*height:
            continue
        dual = supported[a] & supported[b]
        valley = middle[a+1:b].min(axis=0)
        valid = dual & (valley <= .55*np.minimum(profile[a], profile[b]))
        if valid.mean() > .47 and all(span.mean() >= .27 for span in np.array_split(valid, 3)):
            tracks = []
            for pos in (a, b):
                cols = np.flatnonzero(supported[pos])
                tracks.append(Track(int(cols[0]), int(cols[-1])+1, float(start+pos), 0.,
                                    float(supported[pos].mean())))
            return {'dense': True, 'tracks': tracks, 'neutralInk': float(neutral),
                    'overlap': float((min(t.end for t in tracks) - max(t.begin for t in tracks))/ink.shape[1]),
                    'sharedSupport': float(dual.mean()), 'separation': float((b-a)/height),
                    'valleyFill': float((~valid[dual]).mean())}
    return None


def _single_ridge(crop, points, excess):
    """Reject two fits to one red line when the source has only one intensity peak."""
    b, _, r = cv.split(crop)
    strength = cv.min(excess, cv.add(cv.subtract(r, b), 4))
    patch, _, height, pad = _rectify(strength, strength, points, intensities=True)
    columns = np.arange(patch.shape[1])
    dominant = patch.argmax(axis=0)
    strongest = patch[dominant, columns]
    # Do not veto sparse or very faint marks on the basis of JPEG chroma alone.
    if np.mean(strongest >= 9) < .65 or np.mean(strongest >= 23) < .30:
        return False
    rows = np.arange(len(patch))[:, None]
    distance = np.abs(rows - dominant)
    # A tight x-height crop can put the upper stroke at the padded edge.
    # Accept a more distant peak only when the other is inside the word.
    inside = (rows >= pad) & (rows < pad + height)
    main_inside = (dominant >= pad) & (dominant < pad + height)
    near_edge = (inside ^ main_inside) & (patch >= 12) & (strongest >= 18)
    secondary = (distance >= max(4, .16 * height)) & (
        (distance <= .85 * height) | (near_edge & (distance <= 1.04 * height)))
    secondary &= patch >= np.maximum(5, .18 * strongest)
    peaks = cv.dilate(patch, np.ones((max(3, round(.13 * height)), 1), np.uint8))
    y, x = np.nonzero(secondary & (patch == peaks))
    if x.size == 0:
        return True
    # Measure the valley at the same horizontal coordinate. Separate fragments
    # of a single wavy underline cannot vote for one another across the word.
    middle = np.rint((dominant[x] + y) / 2).astype(int)
    valley = np.minimum.reduce([patch[middle + step, x] for step in (-1, 0, 1)])
    distinct = valley <= .63 * patch[y, x]
    support = np.unique(x[distinct]).size
    if support < .16 * len(columns):
        return True
    # Compression near a dark letter can echo the main line. The echo
    # never approaches the dominant pigment on clear paper at that scale.
    level = np.quantile(strongest, .70)
    centered = (dominant >= pad+.14*height) & (dominant <= pad+.86*height)
    if level >= 32 and (centered & (strongest >= .48 * level)).mean() > .77:
        robust = distinct & (patch[y, x] >= .36 * level)
        if np.unique(x[robust]).size < .06 * len(columns):
            return True
    return False


def has_yellow_highlight(image, polygon):
    """Require a broad fluorescent field independent of nearby red pigment."""
    window = _word_window(image, polygon)
    if window is None:
        return False
    crop, points = window
    hue, saturation, value = cv.split(cv.cvtColor(crop, cv.COLOR_BGR2HSV))
    yellow = ((hue >= 20) & (hue <= 43) & (saturation >= 85) & (value >= 145)).astype(np.uint8)
    patch = _rectify(yellow, yellow, points, min_aspect=.18)
    if patch is None:
        return False
    paint, _, height, pad = patch
    body = paint[pad + round(.14 * height):pad + round(.86 * height)]
    return body.mean() >= .38 and (body.mean(axis=0) >= .28).mean() >= .75


def _continues_as_printed_rule(image, polygon):
    """Require a dark or colored rule to continue beyond the OCR word."""
    return _continues_as_dark_rule(image, polygon) or _continues_as_colored_rule(image, polygon)


def _continues_as_dark_rule(image, polygon):
    """Detect a dark baseline rule that continues beyond the OCR word."""
    a, b, c, d = np.float32(polygon)
    horizontal = (b - a + c - d) / 2
    width = float(np.linalg.norm(horizontal))
    height = float(np.linalg.norm((c - b + d - a) / 2))
    if width < 1 or height < 5:
        return False
    extension = .95 * height * horizontal / width
    expanded = np.float32([a - extension, b + extension, c + extension, d - extension])
    window = _word_window(image, expanded)
    if window is None:
        return False
    crop, points = window
    peak = crop.max(axis=2)
    dark = (cv.subtract(cv.medianBlur(peak, 31), peak) >= 65).astype(np.uint8)
    patch = _rectify(dark, dark, points)
    if patch is None:
        return False
    ink, _, rows, pad = patch
    cols = np.arange(ink.shape[1])
    margin = round(len(cols) * .95 * height / (width + 1.90 * height))
    if margin < 2:
        return False
    for track in _tracks(ink, rows):
        center = (track.intercept + track.slope * len(cols) / 2 - pad) / rows
        if abs(track.slope) > .07 or track.support < .82 or not .80 <= center <= 1.08:
            continue
        y = np.rint(track.intercept + track.slope * cols).astype(int)
        support = _at_rows(ink, cols, y, max(1, round(.025 * rows)))
        support &= (y >= 0) & (y < len(ink))
        if support[margin:-margin].mean() >= .85 and max(support[:margin].mean(), support[-margin:].mean()) >= .75:
            return True
    return False


def _continues_as_colored_rule(image, polygon):
    """Find a thin red rule of consistent thickness at a text-row edge."""
    points = np.asarray(polygon, np.float32)
    if points.shape != (4, 2) or not np.isfinite(points).all():
        return False
    a, b, c, d = points
    along = (b - a + c - d) / 2
    down = (d - a + c - b) / 2
    width, height = float(np.linalg.norm(along)), float(np.linalg.norm(down))
    if width < 2 or height < 4:
        return False

    normalized_height = 40
    margin, padding = 96, 21
    span = round(normalized_height * width / height)
    if not 4 <= span <= 420:
        return False
    cols_count = span + 2 * margin
    rows_count = normalized_height + 2 * padding
    sideways, vertical = 2.4 * height * along / width, .53 * down
    source = np.float32([a - sideways - vertical, b + sideways - vertical,
                         c + sideways + vertical, d - sideways + vertical])
    target = np.float32([[0, 0], [cols_count - 1, 0],
                         [cols_count - 1, rows_count - 1], [0, rows_count - 1]])
    # Sample a few more text heights for frame sides. Keep the original grid
    # and thresholds for the thin horizontal rule test below.
    extra = 4 * normalized_height
    mapping = cv.getPerspectiveTransform(source, target + np.float32([extra, 0]))
    sample = cv.warpPerspective(image, mapping, (cols_count + 2 * extra, rows_count), flags=cv.INTER_LINEAR)
    blue, green, red = cv.split(sample.astype(np.int16))
    red_green, red_blue = red - green, red - blue
    wide = (red_green >= 18) & (red_blue >= 20) & (2 * red_green >= red_blue) & (red >= 58)
    ink = wide[:, extra:-extra]
    if ink.mean() < .01:
        return False
    bands = cv.dilate(ink.astype(np.uint8), np.ones((3, 1), np.uint8)) != 0
    # The tight stroke detector's window may clip both vertical sides of
    # a printed frame. Reuse this wider source patch to verify closure.
    middle = wide[padding + 8:padding + normalized_height - 8]
    uprights = cv.dilate(middle.astype(np.uint8), np.ones((1, 3), np.uint8)).mean(axis=0) >= .84
    end = extra + margin + 5
    if uprights[:end].any() and uprights[-end:].any():
        body = bands[:, margin:-margin].mean(axis=1)
        if body[:padding + 10].max() >= .72 and body[padding + normalized_height - 10:].max() >= .72:
            return True
    columns = np.arange(cols_count)
    rows = np.arange(rows_count)
    phase = (rows - padding) / normalized_height
    # The underline of the preceding row can appear at the top of this crop.
    near_edge = rows[((phase >= -.43) & (phase <= .22)) | ((phase >= .66) & (phase <= 1.49))]
    for slope in (-.075, -.05, -.025, 0, .025, .05, .075):
        positions = np.rint(near_edge[:, None] + slope * (columns - cols_count / 2)).astype(int)
        in_image = (positions >= 0) & (positions < rows_count)
        support = bands[np.clip(positions, 0, rows_count - 1), columns] & in_image
        body = support[:, margin:-margin].mean(axis=1)
        beyond = np.maximum(support[:, :margin].mean(axis=1), support[:, -margin:].mean(axis=1))
        plausible = (body >= .72) & (beyond >= .65) & (support.mean(axis=1) >= .63)
        for index in np.flatnonzero(plausible):
            x = np.flatnonzero(support[index])
            y = positions[index, x]
            thickness = np.sum([ink[np.clip(y + offset, 0, rows_count - 1), x]
                                for offset in range(-6, 7)], axis=0)
            low, median, high = np.quantile(thickness, (.1, .50, .9))
            if 1 <= median <= 3.5 and high - low <= 1.5:
                return True
    return False


def printed_red_word(image, polygon, *, strong_highlight=False):
    """Identify red type by checking the color of the word's dark glyph pixels."""
    window = _word_window(image, polygon)
    if window is None:
        return False
    crop, points = window
    red, ink, dark, _ = _color_evidence(crop)
    patch = _rectify(dark, ink, points, min_aspect=.18)
    if patch is None:
        return False
    dark_patch, neutral, height, pad = patch
    interior = slice(pad, pad + height)
    mass = dark_patch[interior]
    neutral = neutral[interior]
    if mass.mean() < .08 or neutral.mean() >= .045 or neutral.any(axis=0).mean() >= .28:
        return False
    red_patch, _, _, _ = _rectify(red, dark, points, min_aspect=.18)
    pigment = red_patch[interior]
    if np.count_nonzero(mass & pigment) < .82 * np.count_nonzero(mass):
        return False
    if strong_highlight:
        # On a pink stripe, the spaces between the dark strokes are also
        # colored. Red print on plain paper only colors the glyphs.
        paper = mass == 0
        tinted = paper & (pigment != 0)
        if (paper.mean() >= .25 and tinted.sum() >= .65 * paper.sum()
                and (tinted.mean(axis=0) >= .24).mean() >= .50):
            return False
    return True


def _rectify(mask, ink, polygon, *, min_aspect=1.3, intensities=False, padding=.21):
    a, b, c, d = np.float32(polygon)
    vertical = (c - b + d - a) / 2
    height = float(np.linalg.norm(vertical))
    width = float((np.linalg.norm(b - a) + np.linalg.norm(c - d)) / 2)
    if height < 5 or width < min_aspect * height:
        return None
    h = int(np.clip(round(height), 28, 72))
    w = int(np.clip(round(h * width / height), 28, 520))
    pad = round(h * padding)
    source = np.float32([a - padding * vertical, b - padding * vertical,
                         c + padding * vertical, d + padding * vertical])
    transform = cv.getPerspectiveTransform(source, np.float32([[0, 0], [w - 1, 0], [w - 1, h + 2 * pad - 1],
                                                                  [0, h + 2 * pad - 1]]))
    if intensities:
        return cv.warpPerspective(mask, transform, (w, h + 2 * pad), flags=cv.INTER_LINEAR), None, h, pad
    pen = cv.warpPerspective(mask, transform, (w, h + 2 * pad), flags=cv.INTER_NEAREST)
    printed = cv.warpPerspective(ink, transform, (w, h + 2 * pad), flags=cv.INTER_NEAREST)
    return pen != 0, printed != 0, h, pad


def _runs(values):
    return np.flatnonzero(np.diff(np.r_[False, values, False])).reshape(-1, 2)


def _at_rows(pen, columns, rows, radius):
    height = pen.shape[0]
    return np.any([pen[np.clip(rows + shift, 0, height - 1), columns] for shift in range(-radius, radius + 1)], axis=0)


def _trace(pen, line, height):
    x0, y0, x1, y1 = map(float, line)
    width = pen.shape[1]
    if abs(x1 - x0) < .23 * width:
        return None
    slope = (y1 - y0) / (x1 - x0)
    if abs(slope) > .42:
        return None
    intercept = y0 - slope * x0
    x = np.arange(width)
    y = np.rint(intercept + slope * x).astype(int)
    support = _at_rows(pen, x, y, max(1, round(.042 * height)))
    support &= (y >= 0) & (y < pen.shape[0])
    gap = 2 * max(1, round(.15 * height)) + 1
    merged = cv.morphologyEx(support.astype(np.uint8)[None], cv.MORPH_CLOSE, np.ones((1, gap), np.uint8))[0]
    bounds = _runs(merged != 0)
    if not len(bounds):
        return None
    start, end = max(bounds, key=lambda span: np.count_nonzero(support[span[0]:span[1]]))
    actual = np.flatnonzero(support[start:end])
    if not len(actual):
        return None
    begin, finish = start + actual[0], start + actual[-1] + 1
    both_width = int(finish - begin)
    if both_width < max(.41 * width, .65 * height) or len(actual) < .39 * both_width:
        return None
    return Track(int(begin), int(finish), intercept, slope, float(len(actual) / width))


def _tracks(pen, height):
    width = pen.shape[1]
    lines = cv.HoughLinesP(pen.astype(np.uint8) * 255, 1, np.pi / 180,
                          threshold=max(9, min(25, round(.13 * width))),
                          minLineLength=max(12, round(.25 * width)), maxLineGap=max(3, round(.34 * height)))
    hypotheses = [line[0] for line in lines] if lines is not None else []
    tracks = []
    for line in hypotheses:
        track = _trace(pen, line, height)
        if track is not None:
            tracks.append(track)
    tracks.sort(key=lambda t: -t.support)
    distinct = []
    middle = width / 2
    for track in tracks:
        if any(abs((track.intercept - item.intercept) + (track.slope - item.slope) * middle) < max(2, .06 * height)
               and abs(track.slope - item.slope) < .14 for item in distinct):
            continue
        distinct.append(track)
        if len(distinct) >= 16:
            break
    return distinct


def _separated(pen, height, left, right):
    width = pen.shape[1]
    first, last = max(left.begin, right.begin), min(left.end, right.end)
    if last - first < .40 * width:
        return None
    if max(left.end, right.end) - min(left.begin, right.begin) < .69 * width:
        return None
    x = np.arange(first, last)
    y0, y1 = left.intercept + left.slope * x, right.intercept + right.slope * x
    gap = y0 - y1
    if abs(left.slope - right.slope) > .28 or np.any(gap[:-1] * gap[1:] < 0):
        return None
    distance = np.abs(gap)
    if np.quantile(distance, .2) < max(3, .086 * height) or np.quantile(distance, .8) > .78 * height:
        return None
    top, bottom = np.rint(y0).astype(int), np.rint(y1).astype(int)
    middle = np.rint((y0 + y1) / 2).astype(int)
    radius = max(1, round(.029 * height))
    support0 = _at_rows(pen, x, top, radius)
    support1 = _at_rows(pen, x, bottom, radius)
    between = _at_rows(pen, x, middle, 0)
    dual = support0 & support1
    if dual.mean() < .19 or between[dual].mean() > .47:
        return None
    return {'overlap': float((last - first) / width), 'sharedSupport': float(dual.mean()),
            'separation': float(np.median(distance) / height), 'valleyFill': float(between[dual].mean())}


def _track_coverage(mask, track, columns, height):
    rows = np.rint(track.intercept + track.slope * columns).astype(int)
    in_crop = (rows >= 0) & (rows < mask.shape[0])
    support = _at_rows(mask, columns, rows, max(1, round(.042 * height)))
    return np.mean(support & in_crop)


def _occluded_red_tracks(pen, shaded, core, printed, height, pad):
    """Fit two parallel red tracks whose gaps can be explained by black glyphs."""
    rows, width = pen.shape
    x = np.arange(width)
    center = width / 2
    row = np.arange(rows)[:, None]
    radius = max(1, round(.042 * height))
    kernel = np.ones((2 * radius + 1, 1), np.uint8)
    red_band = cv.dilate(shaded.astype(np.uint8), kernel) != 0
    core_band = cv.dilate(core.astype(np.uint8), kernel) != 0
    # Dark type can leave red fringes that line up across the word. A real
    # track must also leave some pigment clear of the printed glyph edges.
    print_margin = max(1, round(.07 * height))
    print_kernel = np.ones((2 * print_margin + 1, 2 * print_margin + 1), np.uint8)
    near_print = cv.dilate(printed.astype(np.uint8), print_kernel) != 0
    exposed_core = cv.dilate((core & ~near_print).astype(np.uint8), kernel) != 0

    # Vote for the two tracks in a common direction. Each column can vote
    # once for a track, so tall blobs cannot substitute for horizontal ink.
    for slope in np.linspace(-.16, .16, 9):
        y = np.rint(row + slope * (x - center)).astype(int)
        inside = (y >= 0) & (y < rows)
        y = np.clip(y, 0, rows - 1)
        red = red_band[y, x] & inside
        blocked = printed[y, x] & inside & ~red
        support = red.mean(axis=1)
        occlusion = blocked.mean(axis=1)
        eligible = ((support >= .22) & (support >= .52 * (1 - occlusion))
                    & ((core_band[y, x] & inside).mean(axis=1) >= .12)
                    & ((exposed_core[y, x] & inside).mean(axis=1) >= .025)
                    & (red[:, :width // 2].mean(axis=1) >= .12)
                    & (red[:, width // 2:].mean(axis=1) >= .12))

        for top, bottom in combinations(np.flatnonzero(eligible), 2):
            gap = bottom - top
            if not max(5, .17 * height) <= gap <= .74 * height:
                continue
            if not any(pad + .21 * height <= pos <= pad + .79 * height for pos in (top, bottom)):
                continue
            if max(occlusion[top], occlusion[bottom]) < .20:
                continue
            shared = red[top] & red[bottom]
            # Nearby tracks need more same-column ink to distinguish two
            # strokes from different stretches of one wavy underline.
            minimum_shared = .20 if gap <= .25 * height else .16
            if shared.mean() < minimum_shared:
                continue
            valley_fill = pen[y[(top + bottom) // 2], x][shared].mean()
            if valley_fill > .33:
                continue

            tracks = []
            for index in (top, bottom):
                active = np.flatnonzero(red[index])
                tracks.append(Track(int(active[0]), int(active[-1]) + 1, float(index - slope * center),
                                    float(slope), float(support[index])))
            left, right = tracks
            overlap = min(left.end, right.end) - max(left.begin, right.begin)
            extent = max(left.end, right.end) - min(left.begin, right.begin)
            if overlap >= .40 * width and extent >= .69 * width:
                return {'overlap': overlap / width, 'sharedSupport': float(shared.mean()),
                        'separation': float(gap / height), 'valleyFill': float(valley_fill), 'tracks': tracks}
    return None


def multiple_red_strokes(mask, neutral_ink, polygon, *, shaded=None, core=None):
    """Return geometric evidence from independent pen tracks over printed ink."""
    patch = _rectify(mask, neutral_ink, polygon)
    if patch is None:
        return None
    pen, printed, height, pad = patch
    body = printed[pad:pad + height]
    neutral_density = float(body.mean())
    if neutral_density < .075 or body.any(axis=0).mean() < .32 or pen.mean() < .012:
        return None
    tracks = _tracks(pen, height)
    if shaded is not None:
        shadows, _, _, _ = _rectify(shaded, neutral_ink, polygon)
        # A bright printed border can create two chromatic edges around one
        # dark rule. Independently darkened ink must run along both tracks.
        tracks = [track for track in tracks if _track_coverage(
            shadows, track, np.arange(track.begin, track.end), height,
        ) >= .16]
    for left, right in combinations(tracks, 2):
        if shaded is not None:
            midpoints = [track.intercept + track.slope * (track.begin + track.end) / 2 for track in (left, right)]
            if not any(pad + .17 * height <= position <= pad + .83 * height for position in midpoints):
                continue
        evidence = _separated(pen, height, left, right)
        if evidence:
            return {**evidence, 'tracks': [left, right], 'neutralInk': neutral_density}
    if shaded is not None and core is not None and neutral_density >= .16 and shadows.mean() >= .025:
        red_core, _, _, _ = _rectify(core, neutral_ink, polygon)
        evidence = _occluded_red_tracks(pen, shadows, red_core, printed, height, pad)
        if evidence:
            return {**evidence, 'neutralInk': neutral_density}
    return None


def single_red_correction(image, polygon, *, confirmed_tracks=None):
    """Identify a single thin red line whose apparent second edge is weak."""
    if confirmed_tracks and confirmed_tracks.get('outer'):
        return False
    if (confirmed_tracks and confirmed_tracks['overlap'] >= .58
            and confirmed_tracks['sharedSupport'] >= .42
            and .28 <= confirmed_tracks['separation'] <= .62
            and confirmed_tracks['valleyFill'] <= .30):
        first, second = confirmed_tracks['tracks']
        if abs(first.slope - second.slope) <= .14:
            return False
    window = _word_window(image, polygon)
    if window is None:
        return False
    crop, points = window
    red, _, _, excess = _color_evidence(crop)
    red &= red_pigment(crop).astype(np.uint8)
    core = red & (excess >= 8).astype(np.uint8)
    patch = _rectify(red, core, points)
    if patch is None:
        return False
    weak, strong, height, _ = patch
    if weak.mean() > .18 or not .015 <= strong.mean() <= .11:
        return False
    tracks = _tracks(strong, height)
    if any(_separated(strong, height, a, b) for a, b in combinations(tracks, 2)):
        return False
    sy, sx = np.nonzero(strong)
    wy, wx = np.nonzero(weak)
    distance = max(2, .095 * height)
    return any(track.support >= .58
               and (np.abs(sy - track.intercept - track.slope * sx) <= distance).mean() >= .81
               and (np.abs(wy - track.intercept - track.slope * wx) <= distance).mean() >= .56
               for track in tracks)


def adjacent_red_strokes(image, polygon, anchor_polygon):
    """Measure two red tracks shared with an adjacent, independently marked word."""
    word, anchor = np.asarray(polygon, np.float32), np.asarray(anchor_polygon, np.float32)
    if word.shape != (4, 2) or anchor.shape != (4, 2) or not np.isfinite([word, anchor]).all():
        return False
    axis = word[1] - word[0] + word[2] - word[3] + anchor[1] - anchor[0] + anchor[2] - anchor[3]
    length = np.linalg.norm(axis)
    if length < 8:
        return False
    axis /= length
    basis = np.float32([axis, [-axis[1], axis[0]]])
    word, anchor = word @ basis.T, anchor @ basis.T
    word_lo, word_hi = word.min(axis=0), word.max(axis=0)
    anchor_lo, anchor_hi = anchor.min(axis=0), anchor.max(axis=0)
    scale = max(word_hi[1] - word_lo[1], anchor_hi[1] - anchor_lo[1])
    gap = max(word_lo[0], anchor_lo[0]) - min(word_hi[0], anchor_hi[0])
    offset = abs((word_lo[1] + word_hi[1] - anchor_lo[1] - anchor_hi[1]) / 2)
    if scale < 5 or not -.13 * scale <= gap <= 1.00 * scale or offset > .40 * scale:
        return False
    x0, y0 = np.minimum(word_lo, anchor_lo)
    x1, y1 = np.maximum(word_hi, anchor_hi)
    polygon = np.float32([[x0, y0], [x1, y0], [x1, y1], [x0, y1]]) @ basis
    window = _word_window(image, polygon)
    if window is None:
        return False
    crop, points = window
    mask, ink = red_stroke_masks(crop)
    patch = _rectify(mask, ink, points)
    if patch is None:
        return False
    pen, printed, height, pad = patch
    width = pen.shape[1]

    def columns(lo, hi):
        start = int(np.clip(round((lo - x0) * width / (x1 - x0)), 0, width - 1))
        finish = int(np.clip(round((hi - x0) * width / (x1 - x0)), start + 1, width))
        return np.arange(start, finish)

    weak_x = columns(word_lo[0], word_hi[0])
    anchor_x = columns(anchor_lo[0], anchor_hi[0])
    bridge = columns(min(word_hi[0], anchor_hi[0]), max(word_lo[0], anchor_lo[0]))
    body = printed[pad:pad + height, weak_x]
    if body.mean() < .075 or body.any(axis=0).mean() < .32:
        return False

    def support(track, x):
        y = np.rint(track.intercept + track.slope * x).astype(int)
        pixels = _at_rows(pen, x, y, max(1, round(.04 * height))) & (y >= 0) & (y < pen.shape[0])
        return float(pixels.mean())

    tracks = _tracks(pen, height)
    for a, b in combinations(tracks, 2):
        if (_separated(pen, height, a, b)
                and all(support(track, weak_x) >= .22 and support(track, anchor_x) >= .30 for track in (a, b))
                and (gap <= .62 * scale or max(support(t, bridge) for t in (a, b)) >= .65)):
            return not single_red_correction(image, word @ basis) and not _continues_as_printed_rule(image, polygon)
    if (gap >= .14 * scale and len(bridge) >= 3 and tracks
            and _faint_continuation(crop, points, weak_x, anchor_x, bridge)):
        return not _continues_as_printed_rule(image, polygon)
    return False


def _faint_continuation(crop, points, weak, anchor, bridge):
    """Look for two source ridges shared by both words and by the space in between."""
    b, _, r = cv.split(crop)
    excess = _color_evidence(crop)[3]
    strength = cv.min(excess, cv.add(cv.subtract(r, b), 4))
    sample, _, height, pad = _rectify(strength, strength, points, intensities=True)
    profiles = [(sample[:, x] >= 5).mean(axis=1) for x in (weak, anchor, bridge)]
    first, second, between = profiles
    primary = np.flatnonzero((first >= .55) & (second >= .65) & (between >= .65))
    secondary = np.flatnonzero((first >= .18) & (second >= .25) & (between >= .14))
    for i in primary:
        for j in secondary:
            if not .25 * height <= abs(i - j) <= .74 * height:
                continue
            if not pad + .2 * height <= j <= pad + .80 * height:
                continue
            if max(p[(i + j) // 2] for p in profiles) < .10:
                return True
    return False
