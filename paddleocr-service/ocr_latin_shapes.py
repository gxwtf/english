"""Inspect printed diacritics that are not consistently present in the OCR alphabet."""
from collections import Counter
import unicodedata

import cv2 as cv
import numpy as np


def _crossbar(ink, body, letter='L'):
    """An L with stroke has ink on both sides of a continuous vertical stem."""
    h = body.height
    if h < 20 or not .24 * h < body.width <= .98 * h:
        return False
    glyph = ink[body.top:body.bottom, body.left:body.right]
    patch = glyph[round(.21*h):round(.69*h)]
    stem = np.flatnonzero(patch.mean(axis=0) >= .86)
    if not len(stem) or (stem[-1] - stem[0]) > .27 * h:
        return False
    # Only count the part attached to the stem. A disconnected bottom
    # serif can reach up to the same row as the diagonal.
    mid = int(stem[len(stem) // 2])
    _, labels = cv.connectedComponents(patch)
    component = labels == int(np.bincount(labels[:, mid]).argmax())
    # A plain italic stem moves sideways while keeping nearly constant
    # thickness. An actual stroke broadens it locally, even in italics.
    thickness = component.sum(axis=1)
    if np.count_nonzero(thickness >= np.percentile(thickness, 25) + max(2, .063*h)) < 2:
        return False
    left = component.argmax(axis=1)
    right = body.width - 1 - component[:, ::-1].argmax(axis=1)
    if letter == 'E' and (glyph[:round(.19*h)].sum(axis=1).max() >= .64 * body.width
                          or glyph[-round(.17*h):].sum(axis=1).max() < .62 * body.width):
        return False
    if letter in 'lt':
        # A tilted stem projects to the left at the base and to the right
        # at the top even without a diagonal. A lowercase t also has an
        # upper cross stroke and often a curved foot extending to the right.
        ends = np.vstack((glyph[round(.06*h):round(.20*h)], glyph[round(.76*h):round(.90*h)]))
        if ends[:, mid].mean() < .88:
            return False
        if letter == 't' and (body.width > .57*h or glyph[:, mid].mean() < .90
                              or glyph[-round(.16*h):].sum(axis=1).max() > .65 * body.width):
            return False
    # Serifs or an italic stem alone do not give two opposed protrusions
    # with a clear rising diagonal between them.
    before = np.flatnonzero((left <= stem[0] - max(2, .055*h)) & component.any(axis=1))
    after = np.flatnonzero((right >= stem[-1] + max(3, .084*h)) & component.any(axis=1))
    if letter in 'lt' and (not len(after) or after[0] < .055*h or not len(before) or before[-1] >= len(patch)-1):
        return False
    return (len(before) >= 2 and len(after) >= 2
            and .11 * h < before.mean() - after.mean() < .43 * h
            and np.max(right) - np.min(left) >= .25*h)


def _diagonal_stem(ink, body, height, uppercase):
    """Measure the opposed ends of a short oblique bar across a vertical stem."""
    h = min(body.height, round(1.04*height))
    if h < .75*height or body.width < .25*h:
        return False
    glyph = ink[body.top:body.top+h, body.left:body.left+min(body.width, round(.69*h))]
    middle = glyph[round(.17*h):round(.83*h)]
    vertical = np.flatnonzero(middle.mean(axis=0) >= .96)
    if not len(vertical) or vertical[0] > .32*h or vertical[-1]-vertical[0] > .22*h:
        return False
    axis = int(np.median(vertical))
    if glyph[:, axis].mean() < .88:
        return False
    # Follow only the continuous ink on each side of the stem. The end
    # of a neighboring letter may touch it on one or two rows.
    left = np.cumprod(glyph[:, :axis+1][:, ::-1], axis=1).sum(axis=1).astype(float)
    right = np.cumprod(glyph[:, axis:], axis=1).sum(axis=1).astype(float)
    rows = np.arange(h)/h
    stem = ((rows >= .18) & (rows < .28)) | ((rows > .72) & (rows <= .82))
    thickness = left + right
    center = (rows > .28) & (rows < .72)
    if np.count_nonzero(thickness[center] >= np.median(thickness[stem]) + max(2, .063*h)) < 2:
        return False
    left -= np.median(left[stem])
    right -= np.median(right[stem])
    a = np.flatnonzero((rows > .36) & (rows < .71) & (left >= max(2, .05*h)))
    b = np.flatnonzero((rows > .24) & (rows < .55) & (right >= max(2, .05*h)))
    if min(len(a),len(b)) < 2 or max(len(a),len(b)) > .27*h:
        return False
    return (max(left[a])+max(right[b]) >= .15*h and
            (.11 if uppercase else .065)*h < a.mean()-b.mean() <= .42*h
            and np.quantile(a, .25) > np.quantile(b, .75))


def _separate_ascender(ink, bodies, text, height):
    """Split a narrow stem touching a neighbor only at a thin cross stroke."""
    if len(bodies) + 1 != len(text):
        return bodies
    candidates = []
    for i, body in enumerate(bodies):
        if text[i] not in 'lt' or body.height < .78 * height or body.width < .62 * height:
            continue
        roi = ink[body.top:body.bottom, body.left:body.right]
        mass = roi.sum(axis=0)
        stem = np.flatnonzero(mass[:round(.32*height)] >= .58*height)
        if not len(stem) or stem[-1] - stem[0] > .21*height:
            continue
        lo = stem[-1] + round(.09*height)
        hi = min(round(.52*height), body.width - round(.28*height))
        if hi <= lo or mass[lo:hi].min() > .15*height:
            continue
        seam = lo + int(np.argmin(mass[lo:hi])) + 1
        pair = []
        for start, stop in ((0, seam), (seam, body.width)):
            piece = roi[:, start:stop]
            # A detached accent can be inside the bounding rectangle of
            # the original pair. Exclude it from the new body bounds.
            _, _, boxes, _ = cv.connectedComponentsWithStats(piece)
            x, y, w, h, area = map(int, max(boxes[1:], key=lambda b: b[4]))
            if h < .43 * height or area < .04 * height**2:
                break
            pair.append(type(body)(body.left+start+x, body.top+y, w, h, area))
        if len(pair) == 2 and pair[0].top + .10*height <= pair[1].top:
            candidates.append(bodies[:i] + pair + bodies[i+1:])
    return candidates[0] if len(candidates) == 1 else bodies


def upper_ring(ink, body):
    """Require a separate small counter above the ordinary triangular counter in A."""
    if body.height < 25:
        return False
    h = body.height
    top = max(0, body.top - round(.37 * h))
    patch = ink[top:body.bottom, body.left:body.right]
    contours, tree = cv.findContours(patch, cv.RETR_CCOMP, cv.CHAIN_APPROX_SIMPLE)
    if tree is None:
        return False
    holes = [cv.boundingRect(c) for c, level in zip(contours, tree[0]) if level[-1] >= 0]
    for x, y, w, dy in holes:
        center = x + .5 * w
        if not (.09 * h <= min(w, dy) <= max(w, dy) <= .29*h and .66 <= w / dy <= 1.50
                and abs(center - .5 * body.width) < .22 * body.width
                and -.35*h <= top + y + .5 * dy - body.top < .18*h):
            continue
        if any(y2 >= y + dy + .055*h and h2 > .18*h and abs(x2 + .5*w2 - center) <= .16*h
               for x2, y2, w2, h2 in holes):
            return True
    return False


def _accent_form(ink, body, mark, height):
    h, w = mark.height, mark.width
    if mark.bottom >= body.top or abs(mark.x - body.x) > min(.28 * body.width, .18 * height):
        return None
    if w >= 2.45 * h and .20 * height <= w <= .48 * height and mark.area >= .62 * h*w:
        return '\u0304'
    patch = ink[mark.top:mark.bottom, mark.left:mark.right]
    if (.23*height <= w <= .55*height and .11*height <= h <= .34*height
            and 1.1 <= w/h <= 2.3 and .29 <= mark.area/(w*h) <= .76 and not _enclosed(patch)):
        # A caron or circumflex has two opposed diagonals. Estimate their
        # direction independently so that an acute accent cannot qualify.
        bands = [np.nonzero(part)[0] for part in np.array_split(patch, 3, axis=1)]
        if all(len(rows) >= 3 for rows in bands):
            left, middle, right = (rows.mean() for rows in bands)
            if abs(left-right) < .17*h:
                if middle-max(left, right) > .17*h:
                    return '\u030c'
                if min(left, right)-middle > .17*h:
                    return '\u0302'
    if not .54 <= w/h <= 1.62 or max(w,h) > .29 * height:
        return None
    y, x = np.nonzero(patch)
    if len(x) < 9 or not (np.ptp(x) and np.ptp(y)):
        return None
    slope = float(np.corrcoef(x, y)[0, 1])
    if slope < -.46 and min(w, h) >= .107 * height:
        return '\u0301'
    if (abs(slope) < .25 and .78 <= w/h <= 1.28 and max(w,h) <= .195*height
            and .66 <= mark.area / (w*h) <= .95 and not _enclosed(patch)):
        return '\u0307'
    return None


def _enclosed(ink):
    _, tree = cv.findContours(ink, cv.RETR_CCOMP, cv.CHAIN_APPROX_SIMPLE)
    return tree is not None and np.any(tree[0, :, -1] >= 0)


def _has_macron(ink, body, height):
    """A narrow horizontal bar can be too wide for the detached-dot detector."""
    top = max(0, body.top - round(.33*height))
    region = ink[top:body.top, body.left:body.right]
    if region.shape[0] < 5 or body.width < .28*height:
        return False
    _, _, stats, _ = cv.connectedComponentsWithStats(region)
    for x, y, w, h, area in stats[1:]:
        if (2 <= h <= .12*height and .28*height <= w <= .63*height and w >= 3.3*h
                and area >= .85*w*h and 0 < x and x+w < body.width
                and y > 0 and .06*height < region.shape[0]-y-h < .26*height
                and abs(x + w/2 - body.width/2) <= .14*body.width):
            return True
    return False


def _capital_i(ink, body):
    """Require a narrow vertical stem with two horizontal, symmetric serifs."""
    if body.height < 20 or not .22 <= body.width/body.height <= .57:
        return False
    letter = ink[body.top:body.bottom, body.left:body.right]
    bars = np.count_nonzero(letter, axis=1)
    edge = round(.19 * body.height)
    return (min(bars[:edge].max(), bars[-edge:].max()) >= .82*body.width
            and bars[edge:-edge].max() <= .55*body.width
            and letter[:, body.width//2].mean() >= .90)


def _x_height(bodies, text):
    sizes = [g.height for g, c in zip(bodies, text) if c in 'acemnorsuvwxz']
    return float(np.median(sizes)) if len(sizes) >= 2 else None


def restore_visible_marks(strip, text, shapes, associate):
    """Require stable letter alignment and the same glyph at two contrast levels."""
    layers = []
    height = strip.height
    left, right = strip.bounds[:2, 0]
    for ink, bodies, marks in shapes:
        votes = Counter()
        layers.append(votes)
        interior = [g for g in bodies if left - .11 * height <= g.x <= right + .11 * height]
        if not interior:
            continue
        interior = _separate_ascender(ink, interior, text, height)
        # A capital at the left margin is unambiguous even when another
        # pair of glyphs touch, or one wide glyph has a hairline break.
        if (text.startswith('L') and abs(interior[0].left-left) < .27*height
                and (_crossbar(ink, interior[0], 'L') or _diagonal_stem(ink, interior[0], height, True))):
            votes[0, 'Ł'] += 1
        if text.count('l') == 1 and len(text) > 3:
            pos = text.index('l')
            if (0 < pos < len(interior)-1 and interior[pos].height >= .82*height
                    and _diagonal_stem(ink, interior[pos], height, False)):
                votes[pos, 'ł'] += 1
        if len(interior) != len(text):
            # Neighboring ascenders may touch. An initial capital still has
            # an unambiguous position even when later letters are joined.
            if text.startswith('A') and abs(interior[0].left - left) < .32*height and upper_ring(ink, interior[0]):
                votes[0, 'Å'] += 1
            if len(interior)+1 == len(text) and text.count('l') == 1:
                # A single later ligature need not suppress an unambiguous
                # crossed stem in the aligned prefix.
                i = text.index('l')
                crossed = [j for j, g in enumerate(interior)
                           if g.height >= .78*height and _crossbar(ink, g, 'l')]
                if crossed == [i] and i < len(interior)-1:
                    votes[i, 'ł'] += 1
            continue
        x_height = _x_height(interior, text)
        for i, (char, body) in enumerate(zip(text, interior)):
            if not char.isascii() or not char.isalpha():
                continue
            if (i == 0 and char == 't' and x_height and body.height > 1.23*x_height
                    and body.width >= .51*body.height and _crossbar(ink, body, 'E')):
                votes[i, 'Ł'] += 1
                continue
            if char in 'LlEt' and _crossbar(ink, body, char):
                if i == 0 and char == 'L':
                    continue
                votes[i, 'Ł' if char in 'LE' else 'ł'] += 1
                continue
            if char == 'A' and upper_ring(ink, body):
                votes[i, 'Å'] += 1
                continue
            if char in 'aeiouAEIOU' and _has_macron(ink, body, height):
                votes[i, unicodedata.normalize('NFC', char + '\u0304')] += 1
                continue
            attached = associate(body, marks, height)
            if len(attached) != 1:
                continue
            accent = _accent_form(ink, body, attached[0], height)
            if i == 0 and char == 'l' and accent == '\u0302' and body.width <= .22*height:
                votes[i, 'Î'] += 1
                continue
            if i == 0 and char == 'f' and accent == '\u0302' and _capital_i(ink, body):
                votes[i, 'Î'] += 1
                continue
            if (char in 'ZS' and accent == '\u030c' and x_height
                    and .92*x_height < body.height < 1.10*x_height):
                char = char.lower()
            if not accent or (char in 'ijIJ' and accent != '\u0304'):
                continue
            if accent == '\u0307' and char not in 'cCzZgGeE':
                continue
            composed = unicodedata.normalize('NFC', char + accent)
            if len(composed) == 1:
                votes[i, composed] += 1
    votes = Counter(key for layer in layers for key in layer)
    result = list(text)
    for (i, updated), count in votes.items():
        if count >= 2 and not any(j == i and other != updated for j, other in votes):
            result[i] = updated
    return ''.join(result)


def _hook_curvature(pixels, box, paper, contrast):
    x, y, w, h = box
    window = pixels[y-1:y+h+1, x-1:x+w+1].astype(float)
    density = np.maximum(paper - window - .11 * contrast, 0.)
    mass = density.sum(axis=1)
    centers = (density @ np.arange(window.shape[1])) / np.maximum(mass, 1)
    rows = np.flatnonzero(mass > .21 * mass.max())
    if len(rows) < 5:
        return 0.
    phase = (rows - rows[0]) / (rows[-1] - rows[0])
    parts = [rows[phase < .3], rows[(phase >= .3) & (phase <= .70)], rows[phase > .70]]
    if any(not len(part) for part in parts):
        return 0.
    upper, middle, lower = [np.average(centers[part], weights=mass[part] ** .25) for part in parts]
    # Linear slant cancels. The comma shape of a right single quotation mark
    # bulges right in the middle even when the entire line is oblique.
    return (middle - .5 * (upper + lower)) / h


def restore_apostrophe(strip, text):
    """Keep the default straight apostrophe unless a separate right hook is visible."""
    if text.count("'") != 1 or not text.replace("'", "").isalpha():
        return text
    index = text.index("'")
    if index == 0 or index == len(text)-1:
        return text
    left, right = strip.bounds[:2, 0]
    expected = left + (right - left) * (index + .35) / (len(text) - .3)
    height = strip.height
    pixels = strip.pixels
    paper, contrast = np.percentile(pixels, 84), float(np.ptp(pixels))
    if contrast < 50:
        return text
    limit, _ = cv.threshold(pixels, 0, 255, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    # On a two-tone scan Otsu can return the ink level itself. Keep the
    # contrast probes inside the interval between paper and foreground.
    if limit <= pixels.min() + 4:
        limit = float(pixels.min()) + .45 * contrast
    hooks = []
    for bias in (-1, -16, -32):
        _, _, stats, _ = cv.connectedComponentsWithStats(np.uint8(pixels <= limit+bias))
        choices = []
        for x, y, w, h, area in stats[1:]:
            if (x < 1 or y < 1 or y > .75*height or y+h > 1.01*height or w > .32*height
                    or not .10*height <= h <= .46*height or not .24 <= w/h <= .85 or area < 8):
                continue
            distance = abs(x + w/2 - expected)
            if distance <= .56*height:
                choices.append((distance, (x, y, w, h)))
        if choices:
            _, box = min(choices)
            if _hook_curvature(pixels, box, paper, contrast) > .026:
                hooks.append(box[0] + box[2]/2)
    if len(hooks) >= 2 and np.ptp(hooks) <= .075*height:
        return text.replace("'", '’')
    return text
