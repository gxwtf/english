"""Recover missing whitespace inside a fully painted, out-of-vocabulary read."""

import cv2 as cv
import numpy as np

from ocr_word_seams import _split_polygon


def _frequency(text, vocabulary):
    value = vocabulary.get(text)
    if value is None or value >= 40:
        return value
    # Some dictionaries list inflections without a frequency. Only use
    # that information when the surface form is independently listed.
    for suffix in ('ed', 'ing', 'er', 'es', 's'):
        if len(text) >= 5 and text.endswith(suffix):
            base = text[:-len(suffix)]
            value = max(value, vocabulary.get(base, 0.), vocabulary.get(base+'e', 0.))
    return value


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
    candidates = []
    for i in range(2, len(text) - 1):
        left, right = _frequency(text[:i], vocabulary), _frequency(text[i:], vocabulary)
        if left is None or right is None:
            continue
        if (max(left, right) >= 40 or
                min(i, len(text)-i) >= 4 and min(left, right) >= 18 and left+right >= 40):
            candidates.append(i)
    strong = [i for i in candidates if min(_frequency(text[:i], vocabulary),
                                          _frequency(text[i:], vocabulary)) >= 40]
    return strong if len(strong) == 1 else candidates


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


def _edge_break(paint, cut, size, *, inset=.28):
    """Compare two local brush edges at the seam, discounting a global slant."""
    if paint is None:
        return False
    inner, outer = round(inset*size), round((inset+.88)*size)
    if min(cut, paint.shape[1]-cut) < outer:
        return False
    for edge in (paint, paint[::-1]):
        lines = []
        for xs in (np.arange(-outer, -inner), np.arange(inner, outer)):
            window = edge[:, cut+xs]
            ys = window.argmax(axis=0)
            valid = (window.mean(axis=0) > .22) & (ys > 0)
            if valid.mean() < .85:
                break
            slope, offset = np.polyfit(xs[valid], ys[valid], 1)
            residual = np.abs(ys[valid] - (slope*xs[valid] + offset))
            if np.quantile(residual, .85) > .024*size:
                # Holes in the pigment can expose a serif. Fit again only
                # if most edge pixels agree on a single straight segment.
                x, y = xs[valid], ys[valid]
                i, j = np.triu_indices(len(y), max(3, len(y)//3))
                slope = np.median((y[j].astype(float)-y[i]) / (x[j]-x[i]))
                offset = np.median(y-slope*x)
                residual = np.abs(y - (slope*x + offset))
                good = residual <= .025*size
                if good.mean() < .78:
                    break
                slope, offset = np.polyfit(x[good], y[good], 1)
                residual = np.abs(y[good] - (slope*x[good] + offset))
            if abs(slope) > .24 or np.quantile(residual, .85) > .024 * size:
                break
            lines.append((slope, offset))
        if len(lines) == 2:
            (m1, b1), (m2, b2) = lines
            jump = abs(b1-b2) / size
            if jump >= .06 or (jump >= .04 and abs(m1-m2) >= .045):
                return True
    return False


def _glyph_seam(ink, text, boundaries, paint, size):
    """A serif can overhang the next glyph, leaving no blank column."""
    _, _, stats, _ = cv.connectedComponentsWithStats(ink)
    spans = sorted((x, x+w) for x, y, w, h, area in stats[1:]
                   if h >= .24*size and area >= .015*size*size and y < .95*size < y+h)
    extra = len(spans) - len(text)
    if extra not in (0, 1):
        return None
    candidates = []
    for index in boundaries:
        if min(index, len(text)-index) < 3:
            continue
        for pos in range(index, index+extra+1):
            left, right = spans[pos-1][1], spans[pos][0]
            if not -.10*size <= right-left <= .31*size:
                continue
            cut = int((left+right)/2)
            fraction = (cut-spans[0][0]) / (spans[-1][1]-spans[0][0])
            ordinary = np.diff([v for pair in spans for v in pair])[1::2]
            gap = right-left
            prominent = (extra == 0 and min(index, len(text)-index) >= 4
                         and gap >= max(.16*size, 1.55*np.median(ordinary), ordinary.max()))
            if abs(fraction - index/len(text)) <= .115:
                separate = _edge_break(paint, cut, size)
                if prominent or separate:
                    other = np.delete(ordinary, pos-1)
                    candidates.append((index, cut, separate or gap >= 1.16 * other.max()))
    return candidates[0] if len(candidates) == 1 else None


def _painted_gap(patch, text, boundaries, paint):
    """Find a corroborating brush step even when several letters form one component."""
    if len(boundaries) != 1 or np.ptp(patch) < 65:
        return None
    index = boundaries[0]
    if min(index, len(text)-index) < 4:
        return None
    _, ink = cv.threshold(patch, 0, 1, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    size = patch.shape[0]/1.56
    active = np.flatnonzero(ink.sum(axis=0) >= 2)
    if not len(active):
        return None
    options = []
    for left, right in zip(active[:-1], active[1:]):
        gap = right-left-1
        if gap < .06*size:
            continue
        center = int((left+right+1)/2)
        distance = abs(center/ink.shape[1] - index/len(text))
        if distance > .105:
            continue
        if _edge_break(paint, center, size) or _edge_break(paint, center, size, inset=.45):
            options.append((distance, -gap, center))
    options.sort()
    if not options or len(options)>1 and options[1][0] < options[0][0]+.023:
        return None
    return index, options[0][2], True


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
    size = patch.shape[0] / 1.56
    glyph_cut = _glyph_seam(ink, text, boundaries, paint, size)
    if glyph_cut is not None:
        return glyph_cut
    if len(gaps) < 3:
        return None
    median = max(2., float(np.median(gaps)))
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
            runner_up = np.partition(gaps, -2)[-2]
            clear = (width >= max(.092 * size, 1.54 * median, gaps.max(), 1.16 * runner_up)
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
            certain_whole = len(whole) == 3 and all(c >= .995 for _, c in whole)
            if (not clear or len(scores) != 3 or scores[2] < (.97 if certain_whole else .985)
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
                or word.get('highlightWidth', 0) < .72 or word.get('highlightDensity', 0) < .48):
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
            # The text strip can be fully saturated. Inspect the brush
            # boundaries above and below it on the same horizontal grid.
            rise = .57*normal
            outer = np.float32([a-rise-dx, b-rise+dx, c+rise+dx, d+rise-dx])
            enlarged = sample_word(image, outer, output_height=110, interpolation=cv.INTER_LINEAR)
            if enlarged is not None:
                paint = cv.resize(marker_color(enlarged), (patch.shape[1], 110), interpolation=cv.INTER_NEAREST)
                seam = _painted_gap(gray, text, boundaries, paint > 0)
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
