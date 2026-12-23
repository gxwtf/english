"""Trace a highlighter band and rectify the text along its local curve."""

from dataclasses import dataclass
import re

import cv2 as cv
import numpy as np
from rapidocr.ch_ppocr_rec.typings import TextRecInput


@dataclass
class Band:
    left: int
    top: np.ndarray
    bottom: np.ndarray
    depth: float

    def polygon(self):
        x = np.arange(self.left, self.left + len(self.top))
        indices = np.unique(np.rint(np.linspace(0, len(x) - 1, 11)).astype(int))
        return np.float32([*zip(x[indices], self.top[indices]), *zip(x[indices[::-1]], self.bottom[indices[::-1]])])


def band_contours(strong, scale):
    width = max(3, 2 * round(0.29 * scale) + 1)
    close = cv.getStructuringElement(cv.MORPH_ELLIPSE, (width, 3))
    opened = cv.morphologyEx(strong, cv.MORPH_OPEN, np.ones((3, 3), np.uint8))
    joined = cv.morphologyEx(opened, cv.MORPH_CLOSE, close)
    # Close letter-sized interruptions in the direction of the brush, including
    # when a camera and paper bend have turned the stroke steeply diagonal.
    half = max(3, round(0.37 * scale))
    for slope in (-1.25, -0.6, 0.6, 1.25):
        rise = round(abs(slope) * half)
        kernel = np.zeros((2 * rise + 3, 2 * half + 1), np.uint8)
        ends = ((0, 1), (2 * half, 2 * rise + 1))
        if slope < 0:
            ends = ((0, 2 * rise + 1), (2 * half, 1))
        cv.line(kernel, *ends, 1, 3)
        joined |= cv.morphologyEx(opened, cv.MORPH_CLOSE, kernel)
    contours, _ = cv.findContours(joined, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)
    return sorted(contours, key=cv.contourArea, reverse=True)


def trace_band(contour, anchor, min_depth, max_depth):
    left, top, width, height = cv.boundingRect(contour)
    if width < 18 or height < min_depth or width > 850:
        return None
    support = np.zeros((height, width), np.uint8)
    cv.drawContours(support, [contour - np.int32([left, top])], 0, 1, cv.FILLED)
    if cv.countNonZero(support & anchor[top:top + height, left:left + width]) < 0.42 * cv.countNonZero(support):
        return None
    # Read the first and last ink in each column. Avoid scattering all
    # foreground coordinates into large intermediate arrays.
    occupied = support.any(axis=0)
    upper = np.where(occupied, support.argmax(axis=0), height)
    lower = np.where(occupied, height - 1 - support[::-1].argmax(axis=0), -1)
    thickness = lower - upper + 1
    valid = thickness > 1
    depth = float(np.median(thickness[valid])) if valid.any() else 0
    if not min_depth <= depth <= max_depth or not 1.22 * depth <= width <= 30 * depth:
        return None
    valid &= (thickness >= 0.58 * depth) & (thickness <= 1.55 * depth)
    columns = np.flatnonzero(valid)
    if len(columns) < 0.67 * width:
        return None

    def regularize(values):
        filled = np.interp(np.arange(width), columns, values[columns]).astype(np.float32)
        return cv.GaussianBlur(filled.reshape(1, -1), (7, 1), 1.5).ravel() + top

    up, down = regularize(upper), regularize(lower)
    center = (up + down) / 2
    derivative = np.diff(center)
    if np.max(np.abs(np.diff(derivative))) > 1.1:
        return None
    return Band(left, up, down, depth)


def paint_bands(local, strong, scale):
    bands = []
    for contour in band_contours(strong, scale):
        band = trace_band(contour, local, max(6, 0.30 * scale), max(27, 2.45 * scale))
        if band is not None:
            bands.append(band)
            if len(bands) >= 16:
                break
    return bands


def independent_bands(mask, local, strong, scale):
    """Read an intact stripe without bridging to another highlighted row."""
    contours, _ = cv.findContours(mask, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)
    minimum, maximum = max(6, 0.30 * scale), max(26, 1.65 * scale)
    bands = []
    for contour in sorted(contours, key=cv.contourArea, reverse=True):
        x, y, width, height = cv.boundingRect(contour)
        if not 18 <= width <= 700 or height < minimum or cv.contourArea(contour) < 0.17 * width * height:
            continue
        band = trace_band(contour, mask, minimum, maximum)
        if band is None:
            continue
        region = np.zeros((height, width), np.uint8)
        cv.drawContours(region, [contour - np.int32([x, y])], 0, 1, cv.FILLED)
        area = cv.countNonZero(region)
        local_area = cv.countNonZero(region & local[y:y + height, x:x + width])
        strong_pixels = region & strong[y:y + height, x:x + width]
        seeded_columns = np.count_nonzero(np.count_nonzero(strong_pixels, axis=0) >= 2)
        if local_area >= 0.29 * area and cv.countNonZero(strong_pixels) >= 0.19 * area and seeded_columns >= 0.42 * width:
            bands.append(band)
            if len(bands) == 14:
                break
    return bands


def has_distorted_text(bands):
    """Detect bent stripes or a change of baseline angle across the sheet."""
    angles = []
    for band in bands:
        center = (band.top + band.bottom) / 2
        position = np.linspace(-1.0, 1.0, len(center))
        bend, slope, offset = np.polyfit(position, center, 2)
        residual = center - ((bend * position + slope) * position + offset)
        if np.quantile(abs(residual), 0.90) > 0.14 * band.depth:
            continue
        if abs(bend) >= 0.22 * band.depth and len(center) >= 2.3 * band.depth:
            return True
        angles.append(np.arctan(2 * slope / (len(center) - 1)))
    return bool(angles and max(angles) - min(angles) >= np.deg2rad(6))


def crop_curved(gray, band, horizontal_pad, top_pad, bottom_pad):
    depth = band.depth
    x = np.arange(-horizontal_pad, len(band.top) + horizontal_pad, dtype=np.float32)
    base = np.arange(len(band.top), dtype=np.float32)
    top = np.interp(x, base, band.top) - top_pad * depth
    bottom = np.interp(x, base, band.bottom) + bottom_pad * depth
    h = max(18, int(round(depth * (1 + top_pad + bottom_pad))))
    y = np.linspace(0, 1, h, dtype=np.float32)[:, None]
    xx = np.broadcast_to(x + band.left, (h, len(x)))
    yy = top + y * (bottom - top)
    return cv.remap(gray, np.asarray(xx, np.float32), np.asarray(yy, np.float32), cv.INTER_CUBIC,
                    borderMode=cv.BORDER_CONSTANT, borderValue=255)


def crop_normal(gray, band):
    # Resample along the ink's centerline instead of horizontally shearing
    # every glyph. This supplies independent evidence on strongly tilted text.
    center = (band.top + band.bottom) / 2
    slope = np.gradient(center)
    x = np.arange(len(center), dtype=np.float32)
    arc = np.r_[0., np.cumsum(np.hypot(1, np.diff(center)))]
    y_scale = 1 + slope ** 2
    depth = (band.bottom - band.top + 1) / np.sqrt(y_scale)
    dimensions = max(16, round(np.median(depth) * 1.55))
    position = np.arange(-4, round(arc[-1]) + 5, dtype=np.float32)
    along = np.interp(position, arc, x)
    # Continue the edge tangent for the surrounding paper margin.
    along += np.minimum(position, 0) / np.sqrt(y_scale[0])
    along += np.maximum(position - arc[-1], 0) / np.sqrt(y_scale[-1])
    tilt = np.interp(along, x, slope)
    middle = np.interp(along, x, center) + np.minimum(along, 0) * slope[0]
    middle += np.maximum(along - x[-1], 0) * slope[-1]
    vertical = np.interp(along, x, band.bottom - band.top + 1) / (1 + tilt ** 2)
    rows = np.linspace(-0.82, 0.78, dimensions, dtype=np.float32)[:, None]
    xx = band.left + along - rows * vertical * tilt
    yy = middle + rows * vertical
    return cv.remap(gray, np.asarray(xx, np.float32), np.asarray(yy, np.float32), cv.INTER_CUBIC,
                    borderMode=cv.BORDER_CONSTANT, borderValue=255)


def crop_variants(gray, band):
    small = crop_curved(gray, band, 2, 0.21, 0.21)
    room = crop_curved(gray, band, max(3, round(0.14 * band.depth)), 0.35, 0.30)
    _, binary = cv.threshold(room, 0, 255, cv.THRESH_BINARY | cv.THRESH_OTSU)
    normal = crop_normal(gray, band)
    _, normal_binary = cv.threshold(normal, 0, 255, cv.THRESH_BINARY | cv.THRESH_OTSU)
    result = []
    for crop in (small, room, binary, normal, normal_binary):
        pad = cv.copyMakeBorder(crop, 4, 4, 4, 4, cv.BORDER_CONSTANT, value=255)
        result.append(cv.cvtColor(pad, cv.COLOR_GRAY2BGR))
    return result


def ink_outline(gray, band):
    """Extend a stroke box to encompass the glyphs it carries."""
    pad = 0.55
    sample = crop_curved(gray, band, 0, pad, pad)
    if sample.size < 24 or np.ptp(sample) < 32:
        return band
    _, dark = cv.threshold(sample, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    count, labels, stats, _ = cv.connectedComponentsWithStats(dark)
    height, width = dark.shape
    core_top = round(height * pad / (1 + 2 * pad))
    core_bottom = height - core_top
    core_counts = np.bincount(labels[core_top:core_bottom].ravel(), minlength=count)
    accepted = []
    for component in range(1, count):
        _, y, w, depth, area = stats[component]
        if (area < max(3, round(0.09 * band.depth)) or depth < 2
                or w >= 0.80 * width and depth <= 0.22 * height):
            continue
        if y < core_bottom and y + depth > core_top and core_counts[component] >= 0.27 * area:
            accepted.append(component)
    if not accepted:
        return band
    ink_rows, ink_columns = np.nonzero(np.isin(labels, accepted))
    if len(np.unique(ink_columns)) < 0.30 * width or len(ink_rows) < max(15, 0.75 * band.depth):
        return band

    upper, lower = np.quantile(ink_rows, (0.025, 0.975)) / (height - 1)
    padding = 0.075 * band.depth
    depth = band.bottom - band.top + 2 * pad * band.depth
    crop_top = band.top - pad * band.depth
    top = np.clip(crop_top + upper * depth - padding, band.top - 0.43 * band.depth, band.top)
    bottom = np.clip(crop_top + lower * depth + padding, band.bottom, band.bottom + 0.43 * band.depth)
    return Band(band.left, top, bottom, band.depth)


def read_bands(engine, gray, bands, punctuation):
    if not bands:
        return []
    outputs = engine.text_rec(TextRecInput(img=[crop for band in bands for crop in crop_variants(gray, band)],
                                         return_word_box=False))
    reads = [(text.strip(punctuation), float(confidence)) for text, confidence in zip(outputs.txts, outputs.scores)]
    length = 5
    return [reads[i:i + length] for i in range(0, len(reads), length)]


def agreement(reads):
    acceptable = [(text, score) for text, score in reads
                  if score >= .88 and re.fullmatch(r"[A-Za-z][A-Za-z'’-]{2,25}", text)]
    options = [(sum(word == text for word, _ in acceptable),
                sum(score for word, score in acceptable if word == text), text) for text, _ in acceptable]
    votes, _, text = max(options, default=(0, 0, ''))
    if votes < 2:
        return '', 0, 0
    return text, min(confidence for word, confidence in acceptable if word == text), votes


def trim_context_dash(engine, gray, band, text):
    """Keep edge hyphens unless a wider view reads a separator before another word."""
    stem = text.removesuffix('-')
    if stem == text or not stem:
        return text
    views = (crop_curved(gray, band, 0, 0.33, 0.30),
             crop_curved(gray, band, round(2.4 * band.depth), 0.33, 0.30))
    result = engine.text_rec(TextRecInput(img=[cv.cvtColor(view, cv.COLOR_GRAY2BGR) for view in views],
                                         return_word_box=False))
    tight, context = result.txts
    if tight.strip() != stem or result.scores[0] < 0.92:
        return text
    if result.scores[1] < 0.55 or not re.search(rf'(?<![A-Za-z]){re.escape(stem)}\s*(?:--+|[–—])\s*[A-Za-z]',
                                               context, re.IGNORECASE):
        return text
    return stem


def read_clipped_prefix(engine, gray, band, text, reads, punctuation):
    prefixes = {candidate.casefold() for candidate, score in reads if score >= 0.92
                and len(candidate) == len(text) + 1 and candidate.isalpha()
                and candidate[1:].casefold() == text.casefold()}
    if not prefixes:
        return None
    crops = []
    for horizontal, top, bottom in ((0, 0.50, 0.35), (2, 0.68, 0.25)):
        patch = crop_curved(gray, band, horizontal, top, bottom)
        pad = cv.copyMakeBorder(patch, 4, 4, 4, 4, cv.BORDER_CONSTANT, value=255)
        crops.append(cv.cvtColor(pad, cv.COLOR_GRAY2BGR))
    decoded = engine.text_rec(TextRecInput(img=crops, return_word_box=False))
    first, second = (word.strip(punctuation) for word in decoded.txts)
    confidence = min(decoded.scores)
    return (first, confidence) if first == second and first.casefold() in prefixes and confidence >= 0.92 else None


def _left_clipped_band(gray, band):
    """Find the nearest word boundary left of a paint edge that crosses glyphs."""
    depth = band.depth
    margin = min(band.left, round(2.6 * depth))
    if margin < 0.60 * depth:
        return None
    end = round(1.30 * depth)
    if len(band.top) <= end:
        return None

    center = (band.top + band.bottom) / 2
    interior = np.arange(round(0.30 * depth), end)
    slope, intercept = np.polyfit(interior, center[interior], 1)
    added = intercept + slope * np.arange(-margin, 0, dtype=np.float32)
    top = np.r_[added - depth / 2, band.top]
    bottom = np.r_[added + depth / 2, band.bottom]
    left = band.left - margin
    preview = Band(left, top[:margin + end], bottom[:margin + end], depth)
    sample = crop_curved(gray, preview, 0, 0.28, 0.28)
    _, ink = cv.threshold(sample, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    _, labels, stats, centers = cv.connectedComponentsWithStats(ink)
    components = [
        i for i, (_, _, _, height, area) in enumerate(stats[1:], 1)
        if 0.28 * depth <= height <= 1.30 * depth and area >= max(6, 0.035 * depth ** 2)
        and 0.22 * len(sample) <= centers[i, 1] <= 0.80 * len(sample)
    ]
    occupied = np.isin(labels, components).any(axis=0)
    anchor = margin + round(0.32 * depth)
    if not occupied[margin:anchor].any():
        return None
    gaps = np.flatnonzero(np.diff(np.r_[True, occupied, True])).reshape(-1, 2)
    starts = [right for left_gap, right in gaps if right <= anchor and right - left_gap >= max(4, round(0.19 * depth))]
    if not starts:
        return None
    start = starts[-1]
    if not 0.35 * depth <= margin - start <= 2.35 * depth:
        return None
    if occupied[start:margin].sum() < 0.32 * depth:
        return None
    return Band(left + start, top[start:], bottom[start:], depth)


def read_left_clipped_word(engine, gray, band, text, punctuation):
    """Restore obscured prefix letters only when independent extended views agree."""
    if not re.fullmatch(r'[A-Za-z]{4,24}', text):
        return None
    expanded = _left_clipped_band(gray, band)
    if expanded is None:
        return None
    roomy = crop_curved(gray, expanded, 0, 0.57, 0.34)
    normal = crop_normal(gray, expanded)
    _, contrast = cv.threshold(normal, 0, 255, cv.THRESH_BINARY | cv.THRESH_OTSU)
    crops = [cv.cvtColor(cv.copyMakeBorder(patch, 4, 4, 4, 4, cv.BORDER_CONSTANT, value=255),
                         cv.COLOR_GRAY2BGR) for patch in (roomy, normal, contrast)]
    decoded = engine.text_rec(TextRecInput(img=crops, return_word_box=False))
    reads = [(word.strip(punctuation), score) for word, score in zip(decoded.txts, decoded.scores)]
    if len(reads) != len(crops):
        return None
    candidate = reads[0][0]
    if (not re.fullmatch(r'[A-Za-z]{5,27}', candidate) or not 1 <= len(candidate) - len(text) <= 3
            or not candidate.casefold().endswith(text.casefold())):
        return None
    if any(word != candidate or score < 0.93 for word, score in reads):
        return None
    return expanded, candidate, min(score for _, score in reads)


def _overlap(left, right):
    # The curve can be concave. Its convex envelope is used only to associate
    # reads, while the response retains the actual traced curve.
    left, right = np.asarray(left, np.float32), np.asarray(right, np.float32)
    if np.any(np.minimum(left.max(axis=0), right.max(axis=0)) <= np.maximum(left.min(axis=0), right.min(axis=0))):
        return 0.0, 0.0
    left, right = cv.convexHull(left), cv.convexHull(right)
    left_area, right_area = cv.contourArea(left), cv.contourArea(right)
    if min(left_area, right_area) < 1:
        return 0.0, 0.0
    area, _ = cv.intersectConvexConvex(left, right)
    area = np.clip(area, 0, min(left_area, right_area))
    return area / (left_area + right_area - area), area / min(left_area, right_area)


def _one_edit(left, right):
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) == 1
    shorter, longer = sorted((left, right), key=len)
    return len(longer) - len(shorter) == 1 and any(
        shorter == longer[:i] + longer[i + 1:] for i in range(len(longer))
    )


def _outside_prefix(item, polygon, text, confidence, votes):
    primary, alternate = item['text'].casefold(), text.casefold()
    extra = len(primary)-len(alternate)
    if extra < 1 or not primary.endswith(alternate) or votes < 3 or confidence < 0.90:
        return False
    if extra > 1 and not (item['decision'] == 'reject' and confidence >= .985
                          and len(alternate) >= 3 and alternate.isalpha()
                          and (not primary[:extra].isalpha() or item.get('highlightWidth', 1.) < .80)
                          and extra <= len(alternate)):
        return False
    old = np.asarray(item['polygon'], np.float32)
    if old.shape != (4, 2):
        return False
    axis = old[1] - old[0] + old[2] - old[3]
    axis_length = np.linalg.norm(axis)
    if axis_length < 1:
        return False
    axis /= axis_length
    original_extent = old @ axis
    curve_extent = np.asarray(polygon) @ axis
    advance = np.ptp(original_extent) / len(primary)
    return (curve_extent.min() - original_extent.min() >= (extra-.68) * advance
            and abs(curve_extent.max() - original_extent.max()) <= 1.25 * advance)


def _separate_baselines(left, right):
    baselines = np.stack((left[[3, 2]], right[[3, 2]]))
    tangents = baselines[:, 1] - baselines[:, 0]
    lengths = np.linalg.norm(tangents, axis=1)
    if min(lengths) < 1:
        return False
    tangents /= lengths[:, None]
    if tangents[0] @ tangents[1] < 0.94:
        return False
    axis = tangents.mean(axis=0)
    normal = np.array([-axis[1], axis[0]])
    heights = [((box[2] + box[3]) - (box[0] + box[1])) @ normal / 2 for box in (left, right)]
    height = max(heights)
    if min(heights) < 1:
        return False
    along = baselines @ axis
    start, end = along[:, 0].max(), along[:, 1].min()
    if start - end > 2.5 * height:
        return False
    # Compare both lower edges at the same horizontal position. This discounts
    # the vertical offset of adjacent words on one sloping baseline.
    position = (start + end) / 2
    across = baselines @ normal
    fractions = (position - along[:, 0]) / (along[:, 1] - along[:, 0])
    rows = across[:, 0] + fractions * (across[:, 1] - across[:, 0])
    return abs(rows[0] - rows[1]) >= 0.78 * height


def _crosses_printed_rows(occurrences, polygon):
    contour = np.asarray(polygon, np.float32)
    lo, hi = contour.min(axis=0), contour.max(axis=0)
    supported = []
    for item in occurrences:
        if item['decision'] != 'auto' or item['ocrConfidence'] < 0.90 or item['lineId'] < 0:
            continue
        word = np.asarray(item['polygon'], np.float32)
        if word.shape != (4, 2):
            continue
        left, right = (word[[0, 1]] + word[[3, 2]]) / 2
        middle = (left + right) / 2
        if np.any(middle < lo) or np.any(middle > hi):
            continue
        # Use the traced contour itself. A convex hull can include a nearby
        # word whose ink was outside the curved crop.
        centers = left + np.linspace(0.15, 0.85, 5)[:, None] * (right - left)
        if sum(cv.pointPolygonTest(contour, tuple(center), False) >= 0 for center in centers) < 3:
            continue
        line_id = item['lineId']
        if any(line_id != other_line and _separate_baselines(word, other) for other_line, other in supported):
            return True
        supported.append((line_id, word))
    return False


def merge_curved_read(occurrences, polygon, text, confidence, votes, index):
    if _crosses_printed_rows(occurrences, polygon):
        return occurrences
    matches = []
    for item in occurrences:
        iou, containment = _overlap(polygon, item['polygon'])
        # A single-letter fragment can sit entirely inside the left or right
        # edge of a consistently read whole word and have negligible IoU.
        if (item['decision'] == 'auto' and len(item['text']) == 1 and len(text) >= 4
                and votes >= 3 and confidence >= .985 and containment >= .86 and .03 <= iou < .22
                and cv.contourArea(np.float32(item['polygon'])) < .24 * cv.contourArea(np.float32(polygon))):
            matches.append((item, iou, containment))
            continue
        if iou < (0.075 if item['decision'] == 'confirm' else 0.12) or containment < 0.43:
            continue
        if item['decision'] != 'reject':
            matches.append((item, iou, containment))
        primary, alternate = item['text'].casefold(), text.casefold()
        if item['ocrConfidence'] >= 0.82 and len(primary) > len(alternate) and alternate in primary:
            # A crop at the edge of a stroke can read the end of a word twice.
            split = (item['decision'] == 'reject' and primary.startswith(alternate)
                     and len(primary)-len(alternate) >= 2 and votes >= 3 and confidence >= .99
                     and containment >= .73 and item.get('highlightWidth', 1.) < .83)
            if not split and not _outside_prefix(item, polygon, text, confidence, votes):
                return occurrences

    automatic = [match for match in matches if match[0]['decision'] == 'auto']
    if len(automatic) > 1:
        return occurrences
    if automatic:
        item, iou, containment = automatic[0]
        primary, alternate = item['text'].casefold(), text.casefold()
        if item['text'] == text:
            if iou >= 0.64 or containment < 0.56:
                return occurrences
        else:
            if primary == alternate or primary == alternate.rstrip('-'):
                return occurrences
            cropped = ((len(primary) == 1 and len(alternate) >= 4 and containment >= .86
                        and .03 <= iou < .22 and votes >= 3 and confidence >= .985)
                       or (len(alternate) > len(primary) and primary in alternate)
                       or _outside_prefix(item, polygon, text, confidence, votes))
            uncertain = iou < 0.56 or item['ocrConfidence'] < 0.94
            clipped_caps = (item['text'].isupper() and len(item['polygon']) > 4
                            and item['ocrConfidence'] < .97 and text.islower() and len(text) >= 4
                            and confidence >= .995 and containment >= .84 and .23 <= iou <= .57)
            if votes < 3 or not (cropped or clipped_caps or uncertain and _one_edit(primary, alternate)):
                return occurrences
    preserved = automatic[0][0] if automatic else None
    matched_ids = {item['id'] for item, *_ in matches}
    result = {
        'id': f'curve-{index}',
        'lineId': -1 - index,
        'text': text,
        'polygon': polygon,
        'decision': 'auto',
        'marked': True,
        'markKind': 'highlight',
        'ocrConfidence': round(confidence, 4),
    }
    if preserved:
        result = {**preserved, 'text': text, 'polygon': polygon,
                  'ocrConfidence': preserved['ocrConfidence'] if preserved['text'] == text else round(confidence, 4)}
        return [result if item['id'] == preserved['id'] else item for item in occurrences
                if item['id'] not in matched_ids or item['id'] == preserved['id']]
    return [item for item in occurrences if item['id'] not in matched_ids] + [result]


def replace_clipped_fragments(occurrences, polygon, text, confidence, votes, index):
    """Accept a unanimously read whole band over weak, visibly incomplete reads."""
    if votes < 5 or confidence < 0.90 or not text.isalpha():
        return occurrences
    if _crosses_printed_rows(occurrences, polygon):
        return occurrences
    width = np.ptp(np.asarray(polygon)[:, 0])
    automatic = []
    for item in occurrences:
        if item['decision'] == 'auto':
            iou, containment = _overlap(polygon, item['polygon'])
            if iou >= 0.12 and containment >= 0.43:
                automatic.append((item, iou, containment))
    if len(automatic) == 1:
        item, iou, _ = automatic[0]
        word_width, word_height = np.ptp(np.asarray(item['polygon']), axis=0)
        if len(text) < 6 or len(item['text']) > 3 or iou >= 0.42 or word_width >= 0.90 * word_height or width < 1.65 * word_width:
            return occurrences
    elif len(automatic) == 2:
        automatic.sort(key=lambda hit: min(vertex[0] for vertex in hit[0]['polygon']))
        left, right = (hit[0] for hit in automatic)
        prefix, suffix = left['text'].casefold(), right['text'].casefold()
        word = text.casefold()
        covered_span = np.ptp(np.concatenate([left['polygon'], right['polygon']])[:, 0])
        if (confidence < 0.94 or left['lineId'] != right['lineId'] or min(len(prefix), len(suffix)) < 3
                or max(left['ocrConfidence'], right['ocrConfidence']) >= 0.83 or not 1 <= len(word) - len(prefix) - len(suffix) <= 4
                or not word.startswith(prefix) or not word.endswith(suffix)
                or min(hit[2] for hit in automatic) < 0.50 or covered_span < 0.72 * width):
            return occurrences
    else:
        return occurrences
    drop = {item['id'] for item, _, _ in automatic}
    remaining = [item for item in occurrences if item['id'] not in drop]
    repaired = merge_curved_read(remaining, polygon, text, confidence, votes, index)
    return occurrences if repaired is remaining else repaired
