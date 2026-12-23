"""Recover missing whitespace inside a fully painted, out-of-vocabulary read."""

import cv2 as cv
import numpy as np

from ocr_word_seams import _split_polygon


def _boundaries(text, vocabulary):
    if (not 6 <= len(text) <= 24 or not text.isascii() or not text.isalpha()
            or not text.islower() or text in vocabulary):
        return []
    for suffix in ('s', 'es', 'ed', 'ing', 'er', 'ers', 'ly', 'ness', 'ies'):
        if text.endswith(suffix):
            stem = text[:-len(suffix)]
            if (stem in vocabulary or stem + 'e' in vocabulary
                    or (suffix == 'ies' and stem + 'y' in vocabulary)):
                return []
    return [i for i in range(2, len(text) - 1)
            if text[:i] in vocabulary and text[i:] in vocabulary
            and max(vocabulary[text[:i]], vocabulary[text[i:]]) >= 40]


def _independent_strokes(paint, cut, size):
    """A height step at an ink gap can reveal two overlapping highlighter strokes."""
    if paint is None:
        return False
    span, inset = round(.63 * size), round(.19 * size)
    if min(cut, paint.shape[1]-cut) <= span:
        return False
    windows = (paint[:, cut-span:cut-inset], paint[:, cut+inset:cut+span])
    if any(np.mean(window.mean(axis=0) > .22) < .80 for window in windows):
        return False
    for flip in (False, True):
        sides = [np.argmax(window[::-1] if flip else window, axis=0) for window in windows]
        levels = [np.median(side) for side in sides]
        if (abs(levels[0] - levels[1]) >= .11 * size
                and all(np.median(abs(side - level)) <= .05 * size for side, level in zip(sides, levels))):
            return True
    return False


def _visible_seam(patch, text, boundaries, paint=None):
    """A boundary must match a conspicuous gap at the proposed character position."""
    if np.ptp(patch) < 65:
        return None
    _, ink = cv.threshold(patch, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    active = np.flatnonzero(ink.sum(axis=0) >= 2)
    if not active.size or active[-1] - active[0] < 3 * patch.shape[0] / 2:
        return None
    starts = np.flatnonzero(np.diff(active) >= 2)
    gaps = np.diff(active)[starts] - 1
    if len(gaps) < 3:
        return None
    median = max(2., float(np.median(gaps)))
    size = patch.shape[0] / 1.56
    candidates = []
    for left, width in zip(active[starts], gaps):
        if width < max(.05 * size, median, .66 * gaps.max()):
            continue
        center = left + 1 + width / 2
        fraction = (center - active[0]) / (active[-1] + 1 - active[0])
        separate = _independent_strokes(paint, int(center), size)
        for index in boundaries:
            if abs(fraction - index / len(text)) > (.13 if separate else .088):
                continue
            if width < max(.077 * size, 1.30 * median, .80 * gaps.max()) and (
                    not separate or abs(fraction - index / len(text)) > .055):
                continue
            clear = (width >= max(.092 * size, 1.54 * median, gaps.max())
                     and min(index, len(text) - index) >= 4)
            candidates.append((index, int(center), clear or separate))
    return candidates[0] if len(candidates) == 1 else None


def _crops(patch, cut):
    views = []
    for part in (patch[:, :cut], patch[:, cut:]):
        binary = cv.threshold(part, 0, 255, cv.THRESH_BINARY | cv.THRESH_OTSU)[1]
        for view in (part, part[7:-7], binary):
            views.append(cv.copyMakeBorder(view, 3, 3, 7, 7, cv.BORDER_CONSTANT, value=255))
    views.extend((patch, cv.threshold(patch, 0, 255, cv.THRESH_BINARY | cv.THRESH_OTSU)[1],
                  cv.resize(patch, None, fx=1.4, fy=1, interpolation=cv.INTER_CUBIC)))
    return [cv.cvtColor(view, cv.COLOR_GRAY2BGR) for view in views]


def _confirmed(text, index, clear, readings):
    if len(readings) != 9:
        return False
    halves = (text[:index], text[index:])
    spaced = ' '.join(halves)
    whole = [(t, c) for t, c in readings[6:] if c >= .94]
    if any(t not in (text, spaced) for t, _ in whole):
        return False
    spaced_votes = sum(t == spaced for t, _ in whole)
    for i, half in enumerate(halves):
        checks = readings[3 * i:3 * i + 3]
        if sum(t == half and c >= .97 for t, c in checks) < 2:
            # Three identical reads may share a soft edge. Keep the high
            # confidence requirement on the best view and on the full word.
            scores = sorted(c for t, c in checks if t == half)
            if (not clear or len(scores) != 3 or scores[2] < .985
                    or scores[0] < (.85 if spaced_votes >= 2 else .91)):
                return False
        if any(t != half and c >= .94 for t, c in checks):
            return False
    return spaced_votes >= 2 or clear and len(whole) >= 2


def _apply(result, replacements):
    if not replacements:
        return
    words = []
    expanded_ids = {}
    for word in result['words']:
        if word['id'] not in replacements:
            words.append(word)
            continue
        index, fraction = replacements[word['id']]
        halves = word['text'][:index], word['text'][index:]
        polygons = _split_polygon(np.float32(word['polygon']), fraction)
        ids = [word['id'] + '-left', word['id'] + '-right']
        for key, text, polygon in zip(ids, halves, polygons):
            words.append({**word, 'id': key, 'text': text, 'polygon': np.round(polygon.astype(float), 2).tolist()})
        expanded_ids[word['id']] = ids
    grouped = set()
    phrases = []
    for group in result.get('phrases', []):
        grouped.update(group['wordIds'])
        ids = [new for key in group['wordIds'] for new in expanded_ids.get(key, [key])]
        phrases.append({**group, 'wordIds': ids})
    phrases.extend({'wordIds': ids} for key, ids in expanded_ids.items() if key not in grouped)
    result.update(words=words, phrases=phrases)


def review_tight_pairs(image, result, vocabulary, *, sample_word, engine, lock):
    """Run one bounded batch; only spaces may change, never the printed letters."""
    from ocr_marker_geometry import marker_color

    proposals, crops = [], []
    for word in result['words']:
        if (word['decision'] != 'auto' or len(word['polygon']) != 4 or word['ocrConfidence'] < .94
                or word.get('highlightWidth', 0) < .78 or word.get('highlightDensity', 0) < .48):
            continue
        text = word['text']
        boundaries = _boundaries(text, vocabulary)
        if not boundaries:
            continue
        a, b, c, d = np.float32(word['polygon'])
        axis, normal = (b - a + c - d) / 2, (d - a + c - b) / 2
        h, w = np.linalg.norm(normal), np.linalg.norm(axis)
        if h < 6 or w < 2 * h:
            continue
        dx, dy = .15 * h * axis / w, .28 * normal
        region = np.float32([a - dy - dx, b - dy + dx, c + dy + dx, d + dy - dx])
        patch = sample_word(image, region, output_height=80, interpolation=cv.INTER_CUBIC)
        if patch is None:
            continue
        gray = patch.max(axis=2)
        seam = _visible_seam(gray, text, boundaries, marker_color(patch) > 0)
        if seam is None:
            continue
        index, cut, clear = seam
        fraction = (cut / gray.shape[1] * (w + .30 * h) - .15 * h) / w
        if not .10 < fraction < .90:
            continue
        proposals.append((word, index, clear, fraction))
        crops.extend(_crops(gray, cut))
        if len(proposals) == 6:
            break
    if not proposals:
        return
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    with lock:
        decoded = engine().text_rec(TextRecInput(img=crops, return_word_box=False))
    if decoded.txts is None or decoded.scores is None:
        return
    reads = list(zip(decoded.txts, decoded.scores))
    if len(reads) != len(crops):
        return
    replacements = {word['id']: (index, fraction) for i, (word, index, clear, fraction) in enumerate(proposals)
                    if _confirmed(word['text'], index, clear, reads[9 * i:9 * (i + 1)])}
    _apply(result, replacements)
