"""Recover ink rows inside compact strokes from the unwarped source photograph."""
from dataclasses import dataclass

import cv2 as cv
import numpy as np

from ocr_curved_strokes import _overlap
from ocr_marker_geometry import marker_color
from ocr_painted_word_rows import read_painted_word_boxes


@dataclass(frozen=True)
class Field:
    color: int
    height: float
    slope: float
    anchors: tuple


def _reliable_anchor(word):
    """A confident transcription can still span the wrong printed row."""
    if (word['decision'] != 'auto' or word['ocrConfidence'] < .92
            or len(word['text']) < 2 or word.get('highlightDensity', 1.) < .34):
        return False
    polygon = np.asarray(word['polygon'], np.float32)
    if len(polygon) != 4:
        # The curve reader can agree across several crops that all
        # truncate the same letter bodies. Recheck uncertain curve reads.
        return word['ocrConfidence'] >= .97
    a, b, c, d = polygon
    width = np.linalg.norm(b - a + c - d)
    height = np.linalg.norm(d - a + c - b)
    return width >= .37 * height * len(word['text'])


def _fields(image, words, sample_word):
    seeds = {}
    for word in words:
        if not _reliable_anchor(word):
            continue
        polygon = np.float32(word['polygon'])
        if len(polygon) > 4 and len(polygon) % 2 == 0:
            polygon = polygon[[0, len(polygon)//2-1, len(polygon)//2, -1]]
        if polygon.shape != (4, 2):
            continue
        a, b, c, d = polygon
        along, down = (b - a + c - d) / 2, (d - a + c - b) / 2
        height = np.linalg.norm(down)
        if height < 8 or along[0] < .75 * height:
            continue
        patch = sample_word(image, polygon, interpolation=cv.INTER_LINEAR)
        if patch is None:
            continue
        colors = marker_color(patch[4:20])
        label = int(np.bincount(colors.ravel(), minlength=4)[1:].argmax() + 1)
        painted = colors == label
        if painted.mean() < .41 or (painted.mean(axis=0) > .23).mean() < .67:
            continue
        seeds.setdefault(label, []).append((float(height), float(along[1] / along[0]), polygon))
    for label, group in seeds.items():
        if len(group) < 2 and label != 3:
            continue
        heights, slopes, anchors = zip(*group)
        yield Field(label, float(np.median(heights)), float(np.clip(np.median(slopes), -.22, .22)), anchors)


def _components(colors, field):
    marker = np.uint8(colors == field.color)
    size = field.height
    clean = cv.morphologyEx(marker, cv.MORPH_OPEN, np.ones((3, 3), np.uint8))
    kernel = cv.getStructuringElement(cv.MORPH_ELLIPSE, (max(7, round(.40 * size) | 1),
                                                        max(5, round(.31 * size) | 1)))
    joined = cv.morphologyEx(clean, cv.MORPH_CLOSE, kernel)
    _, labels, stats, _ = cv.connectedComponentsWithStats(joined)
    possible = []
    for label, (x, y, width, height, area) in enumerate(stats[1:], 1):
        if (not 1.45 * size <= width <= 12 * size or not .65 * size <= height <= 7.4 * size
                or area < .57 * size * width):
            continue
        rect = np.float32([[x, y], [x + width, y], [x + width, y + height], [x, y + height]])
        if any(_overlap(rect, polygon)[1] >= .37 for polygon in field.anchors):
            continue
        if area < .44 * width * height:
            # A diagonal swatch occupies only a small fraction of its
            # axis-aligned box. Measure compactness along the stroke itself.
            pixels = np.uint8(labels[y:y + height, x:x + width] == label)
            (_, _), (along, across), _ = cv.minAreaRect(cv.findNonZero(pixels))
            if area < .61 * (along + 1) * (across + 1):
                continue
        possible.append((int(area), label))
    for _, label in sorted(possible, reverse=True)[:5]:
        x, y, width, height, area = stats[label]
        component = labels[y:y + height, x:x + width] == label
        yield x, y, component, marker[y:y + height, x:x + width]


def _isolated_field(image):
    """Find several separate highlighter swatches on a shaded page with no initial reads."""
    sample = marker_color(image[::4, ::4])
    for color in (1, 2, 3):
        paint = np.uint8(sample == color)
        if not .001 <= paint.mean() <= .045:
            continue
        paint = cv.morphologyEx(paint, cv.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        _, _, stats, _ = cv.connectedComponentsWithStats(paint)
        sizes, rows, tall = [], [], []
        for x, y, width, height, area in stats[1:]:
            aspect = 1.10 if color == 3 else 1.22
            if (height < 4 or not .64*height <= width <= 8*height or area < .48*width*height
                    or width > .24*paint.shape[1] or height > .09*paint.shape[0]):
                continue
            if width < aspect*height:
                # A merged swatch can be taller than it is wide. It must
                # not set the font size of the ordinary, single-line marks.
                if area >= .56*width*height:
                    tall.append(4*area/width)
                continue
            sizes.append(4*area/width)
            rows.append(y + height/2)
        if not 2 <= len(sizes) <= 12 or np.ptp(rows) < .15*len(sample):
            continue
        ordered = np.sort(sizes)
        if len(sizes) == 2:
            size = np.mean(ordered)
            if (len(tall) == 1 and 1.95*size <= tall[0] <= 4.4*size
                    and ordered[0] >= .68*ordered[1]):
                yield Field(color, float(.79*size), 0., ())
            continue
        size = np.median(ordered)
        joined_pair = (len(sizes) == 3 and 1.95*size <= ordered[-1] <= 4.4*size
                       and ordered[0] >= .68*size)
        if joined_pair:
            yield Field(color, float(.79*np.mean(ordered[:2])), 0., ())
        elif np.sum(np.abs(sizes - size) < .42*size) >= 3:
            yield Field(color, float(.88*size), 0., ())


def _row_slope(component, field):
    """Use the stroke axis for a curved line and nearby text for a merged two-line patch."""
    h, w = component.shape
    count = component.sum(axis=0)
    # Two offset lines may overlap for less than half the stroke width.
    # Detect these before trimming the shorter columns as a tapered end.
    if count.mean() >= 2.52 * field.height and h >= 2.7 * field.height and w >= .64 * h:
        return field.slope, True
    usable = count >= .55 * np.percentile(count, 85)
    if usable.sum() < max(.50 * w, 8):
        return None
    depth = np.median(count[usable])
    if depth >= 2.52 * field.height:
        if not 2.7 * field.height <= h or w < .64 * h:
            return None
        return field.slope, True
    x = np.arange(w)[usable]
    y = (np.arange(h) @ component[:, usable]) / count[usable]
    slope, zero = np.polyfit(x, y, 1)
    if abs(slope) > .68 or np.median(np.abs(y - (zero + slope * x))) > .20 * depth:
        return None
    return float(slope), False


def _runs(active, gap):
    columns = np.flatnonzero(active)
    if not columns.size:
        return []
    groups = np.split(columns, np.flatnonzero(np.diff(columns) > gap + 1) + 1)
    return [(int(g[0]), int(g[-1]) + 1) for g in groups]


def _baseline_rail(patch, slope, size):
    """Find a continuous dark red baseline inside a swatch of any hue."""
    h, w = patch.shape[:2]
    if h < 1.35*size:
        return None
    hue, saturation, value = cv.split(cv.cvtColor(patch, cv.COLOR_BGR2HSV))
    rail = ((hue <= 16) | (hue >= 172)) & (saturation >= 125) & (value >= 62)
    if rail.any(axis=0).mean() < .76:
        return None
    y, x = np.nonzero(rail)
    rows = np.rint(y - slope * (x - .5*w)).astype(int)
    middle = float(np.median(rows))
    nearby = np.abs(rows-middle) <= .13*size
    if (not .59*size <= middle <= min(h-.18*size, 1.93*size)
            or np.unique(x[nearby]).size < .74*w or nearby.sum() > .27*size*w):
        return None
    return middle, rail


def _ink_rows(image, field, x, y, component, source):
    geometry = _row_slope(component, field)
    if geometry is None:
        return [], False
    slope, multiple = geometry
    size = field.height
    h, w = component.shape
    patch = image[y:y + h, x:x + w]
    pixels = patch.max(axis=2)
    paper = np.quantile(pixels[source != 0], .75)
    if paper < 125:
        return [], multiple
    # Keep only dark ink surrounded by the selected highlighter pigment.
    mask = cv.morphologyEx(np.uint8(component), cv.MORPH_CLOSE,
                           cv.getStructuringElement(cv.MORPH_ELLIPSE, (max(5, round(.40 * size) | 1),) * 2))
    ink = (pixels <= .59 * paper) & (mask > 0)
    baseline = _baseline_rail(patch, slope, size)
    if baseline is not None:
        # Preserve descending stems through the line, but exclude the
        # fragment of the next text row reached by a deep brush stroke.
        level, rail = baseline
        col = np.arange(w)-.5*w
        ink &= ~rail & (np.arange(h)[:, None] - slope*col < level+.13*size)
        multiple = False
    yy, xx = np.nonzero(ink)
    if len(yy) < .24 * size ** 2:
        return [], multiple
    # Flatten row coordinates without rotating the whole photograph. Word
    # polygons are reconstructed in the original coordinate system below.
    normal = np.rint(yy - slope * (xx - .5 * w)).astype(int)
    bottom = int(normal.min())
    profile = np.bincount(normal - bottom)
    rows = _runs(profile >= max(2, .029 * w), max(2, round(.15 * size)))
    rows = [(top + bottom, stop + bottom) for top, stop in rows if .40 * size <= stop - top <= 1.82 * size]
    if len(rows) != (2 if multiple else 1):
        return [], multiple
    boxes = []
    for top, stop in rows:
        keep = (normal >= top) & (normal < stop)
        x_count = np.bincount(xx[keep], minlength=w)
        spans = _runs(x_count >= 2, max(3, round(.30 * size)))
        if not field.anchors and spans:
            # With no neighboring OCR boxes the scale is estimated. Include
            # outlying letters inside the same compact, fully painted stroke.
            left, right = spans[0][0], spans[-1][1]
            if any(b[0] - a[1] > .52 * size for a, b in zip(spans, spans[1:])):
                continue
            spans = [(left, right)]
        for l, r in spans:
            if not 1.06 * size <= r - l <= 10.8 * size:
                continue
            members = keep & (xx >= l) & (xx < r)
            if members.sum() < .075 * (r - l) * (stop - top):
                continue
            left, right = l - .09 * size, r + .09 * size
            points = np.float32([[left, top - .09 * size], [right, top - .09 * size],
                                 [right, stop + .09 * size], [left, stop + .09 * size]])
            points[:, 1] += slope * (points[:, 0] - .5 * w)
            boxes.append(points + np.float32([x, y]))
    return boxes, multiple


def _pair_boxes(gray, box, halves, sample_word):
    """A space seen in multiple views must coincide with a gap in the printed ink."""
    from ocr_word_seams import _split_polygon

    sample = sample_word(gray, box, 64, cv.INTER_CUBIC)
    if sample is None or np.ptp(sample) < 55:
        return None
    _, ink = cv.threshold(sample, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    width = sample.shape[1]
    expected = len(halves[0]) / sum(map(len, halves))
    gaps = _runs(ink.sum(axis=0) <= 1, 0)
    choices = []
    for left, right in gaps:
        x = (left+right)/(2*width)
        if min(left, width-right) < 32 or right-left < 3 or abs(x-expected) > .135:
            continue
        choices.append((abs(x-expected) - .012*min(10, right-left), x))
    if not choices:
        return None
    return _split_polygon(box, min(choices)[1])


def recover_marker_rows(image, words, *, grayscale, engine, lock, sample_word, punctuation, accent_review=None, **_):
    """Require at least three agreeing reads of an unexplained patch of printed text."""
    fields = list(_fields(image, words, sample_word))
    automatic = [w for w in words if w['decision'] == 'auto']
    if not fields:
        fields = list(_isolated_field(image))
    if not fields:
        return []
    # This recovery head has a narrower alphabet than the Latin reviewer.
    # Never let an ASCII-only retry erase a previously resolved accent.
    anchors = [w for w in automatic if _reliable_anchor(w) or not w['text'].isascii()]
    colors = marker_color(image)
    groups, outlines = [], []
    for field in fields:
        for x, y, component, marker in _components(colors, field):
            boxes, multiple = _ink_rows(image, field, x, y, component, marker)
            accepted = []
            for box in boxes:
                sample = sample_word(colors, box)
                if sample is None:
                    continue
                support = (sample[4:20] == field.color).mean(axis=0)
                covered, density = float((support >= .23).mean()), float(support.mean())
                if covered < .76 or density < .43:
                    continue
                if any(iou >= .66 or (overlap >= .36 and
                       (not w['text'].isascii() or w['ocrConfidence'] >= .95 and w.get('highlightDensity', 0.) >= .43))
                       for w in anchors
                       for iou, overlap in [_overlap(box, w['polygon'])]):
                    continue
                accepted.append((box, covered, density))
            if not accepted or (multiple and len(accepted) < 2) or (not multiple and len(accepted) != 1):
                continue
            groups.append((multiple, accepted))
            outlines.extend(b[0] for b in accepted)
            if len(outlines) >= 8:
                break
    if not outlines:
        return []
    gray = grayscale(image)
    spaced = []
    reads = read_painted_word_boxes(engine(), lock, gray, outlines, punctuation, min_votes=3, spaced=spaced)
    texts = {id(box): (text, confidence) for text, confidence, box in reads}
    proposals = []
    for box, halves in spaced[:3]:
        pair = _pair_boxes(gray, box, halves, sample_word)
        if pair is None:
            continue
        separate = read_painted_word_boxes(engine(), lock, gray, pair, punctuation, min_votes=3)
        if [t for t, _, _ in separate] != halves:
            continue
        accepted = []
        for value, confidence, outline in separate:
            paint = sample_word(colors, outline)
            if paint is None:
                break
            local = paint[4:20] != 0
            width, density = float((local.mean(axis=0) >= .23).mean()), float(local.mean())
            if width >= .76 and density >= .43:
                accepted.append((len(groups), value, confidence, outline, width, density))
        if len(accepted) == 2:
            proposals.extend(accepted)
    for index, (multiple, accepted) in enumerate(groups):
        confirmed = [(box, width, density) for box, width, density in accepted if id(box) in texts]
        if multiple:
            if len(confirmed) < 2:
                continue
            centers = [np.mean(b, axis=0)[1] for b, _, _ in confirmed]
            if max(centers) - min(centers) < min(np.linalg.norm(b[3] - b[0]) for b, _, _ in confirmed):
                continue
        for box, width, density in confirmed:
            text, confidence = texts[id(box)]
            proposals.append((index, text, confidence, box, width, density))
    # Without a recognized seed, require confirmation from multiple independent patches.
    if not automatic and len({index for index, *_ in proposals}) < 2:
        return []
    if proposals and accent_review is not None:
        # These boxes did not exist at the time of the page's Latin review.
        items = [dict(text=text, polygon=box, decision='auto') for _, text, _, box, _, _ in proposals]
        reviewed, _ = accent_review().review(gray, colors, items)
        proposals = [(idx, item['text'], conf, item['polygon'], width, density)
                     for (idx, _, conf, _, width, density), item in zip(proposals, reviewed)]
    return proposals
