"""Recheck a possibly clipped diacritic at either end of a marked word."""
from collections import Counter
import unicodedata

import cv2 as cv
import numpy as np

from ocr_latin_review import _associated_marks, _ink_shapes, _skeleton, _strip
from ocr_latin_shapes import _accent_form, restore_visible_marks


def _painted(strip, left, right):
    h = strip.height
    top = round(strip.bounds[0, 1]+.15*h)
    bottom = round(strip.bounds[3, 1]-.15*h)
    patch = strip.marked[top:bottom, max(0, round(left)):round(right)]
    return patch.size and patch.mean() >= .26 and np.mean(patch.mean(axis=0) > .13) >= .53


def _edge_ink(strip, text, layers):
    """Require a contiguous marked letter just beyond the current edge."""
    h = strip.height
    left, right = strip.bounds[:2, 0]
    options = {True: [], False: []}
    for ink, bodies, marks in layers:
        inside = [g for g in bodies if left-.11*h <= g.x <= right+.11*h]
        if not inside:
            continue
        for before in (True, False):
            if before:
                outside = [g for g in bodies if g.x < left-.18*h]
                if not outside:
                    continue
                glyph = outside[-1]
                gap = inside[0].left-glyph.right
                miss = left-glyph.left
            else:
                outside = [g for g in bodies if g.x > right+.12*h]
                if not outside:
                    continue
                glyph = outside[0]
                gap = glyph.left-inside[-1].right
                miss = glyph.right-right
            if (not -.035*h <= gap <= .23*h or not .22*h <= miss <= 1.20*h
                    or not .26*h <= glyph.width <= 1.1*h
                    or abs(glyph.bottom-np.median([b.bottom for b in inside])) > .22*h
                    or not _painted(strip, glyph.left, glyph.right)):
                continue
            marks_above = [m for m in _associated_marks(glyph, marks, h) if m.bottom < glyph.top]
            accent = _accent_form(ink, glyph, marks_above[0], h) if len(marks_above) == 1 else None
            if not accent and (before or text.isascii()):
                continue
            options[before].append((glyph.left if before else glyph.right, accent))
    accepted = {}
    for before, candidates in options.items():
        if len(candidates) >= 2 and np.ptp([x for x, _ in candidates]) <= .13*h:
            accent, votes = Counter(a for _, a in candidates).most_common(1)[0]
            if votes >= 2:
                accepted[before] = (round(np.median([x for x, _ in candidates])), accent)
    return accepted


def _reading_views(strip, left, right, *, inner=False):
    h = strip.height
    top, bottom = strip.bounds[[0, 3], 1]
    crops = []
    # Detached capitals can extend well above the nominal word box.
    # At a clipped edge instead preserve x-height detail in short words.
    margins = (((.51, .14, .12), (.60, .20, .14), (.57, .26, .08), (.72, .11, .10)) if inner
               else ((.38, .20, .10), (.24, .12, .07), (.16, .09, .16), (.14, .12, .24)))
    for above, below, side in margins:
        roi = strip.pixels[max(0, round(top-above*h)):round(bottom+below*h),
                           max(0, round(left-side*h)):round(right+side*h)]
        roi = cv.resize(roi, (max(16, round(64*roi.shape[1]/roi.shape[0])), 64), interpolation=cv.INTER_CUBIC)
        crops.append(cv.cvtColor(cv.copyMakeBorder(roi, 5, 5, 7, 7, cv.BORDER_CONSTANT, value=255), cv.COLOR_GRAY2BGR))
    return crops


def _edge_proposal(text, readings, before, accent):
    votes = Counter()
    for value, confidence, scores, _ in readings:
        if (not value.isalpha() or len(value) != len(text)+1 or confidence < .70
                or len(scores) != len(value)):
            continue
        letter = value[0] if before else value[-1]
        if (value[1:] if before else value[:-1]) != text:
            continue
        base = _skeleton(letter)
        if not base.isascii() or len(base) != 1 or scores[0 if before else -1] < .50:
            continue
        if accent:
            combined = unicodedata.normalize('NFC', base+accent)
            if len(combined) != 1 or combined == base:
                continue
            if letter != combined and confidence < .87:
                continue
            letter = combined
        elif letter == base or confidence < .95:
            continue
        votes[letter] += 1
    choices = [letter for letter, count in votes.items() if count >= 2]
    if len(choices) != 1:
        return None
    return choices[0]+text if before else text+choices[0]


def _review_inner(text, readings, hints):
    votes = Counter()
    for value, confidence, scores, _ in readings:
        if (not value.isalpha() or confidence < .88 or _skeleton(value) != _skeleton(text)
                or len(value) != len(text) or len(scores) != len(text)):
            continue
        changes = [i for i, c in enumerate(text) if value[i] != c]
        if changes and all(i in hints and text[i].isascii() and scores[i] >= .54 for i in changes):
            votes[value] += 1
    candidates = [t for t, count in votes.items() if count >= 3]
    return candidates[0] if len(candidates) == 1 else None


def _resolved_shape(text, strip, layers):
    """Keep existing marks unless an unambiguous shape contradicts the mark type."""
    plain = _skeleton(text)
    if len(plain) != len(text):
        return text
    visual = restore_visible_marks(strip, plain, layers, _associated_marks)
    result = list(text)
    for i, (old, observed) in enumerate(zip(text, visual)):
        if old == observed or observed.isascii():
            continue
        acute = unicodedata.normalize('NFD', observed)[1:] == '\u0301'
        if old.isascii() or (_skeleton(observed).lower() == _skeleton(old).lower()
                            and (old.lower() == observed.lower() or acute)):
            result[i] = observed
    return ''.join(result)


def _initial_stem(text, strip, layers, vocabulary):
    """A sans-serif capital I can sit just below the ascender in a following l."""
    if (not vocabulary or len(text) < 4 or not text.isascii() or not text.islower()
            or not text.startswith('ll') or text in vocabulary or 'i'+text[1:] not in vocabulary):
        return text
    from ocr_latin_shapes import _x_height

    votes = 0
    h = strip.height
    left, right = strip.bounds[:2, 0]
    for _, bodies, marks in layers:
        inside = [g for g in bodies if left-.11*h <= g.x <= right+.11*h]
        if len(inside) != len(text):
            continue
        first, following = inside[:2]
        x_height = _x_height(inside, text)
        fill = [g.area / (g.width*g.height) for g in (first, following)]
        if (not x_height or not 1.21*x_height <= first.height <= 1.64*x_height
                or not .035*h <= following.height-first.height <= .12*h
                or first.top <= following.top or abs(first.bottom-following.bottom) > .035*h
                or max(first.width, following.width) > .21*h
                or abs(first.width-following.width) > .06*h
                or min(fill) < .70 or sum(fill) < 1.60
                or any(_associated_marks(g, marks, h) for g in (first, following))):
            continue
        votes += 1
    return 'I'+text[1:] if votes >= 3 else text


def review_edges(gray, mask, mapping, items, indexes, read_batch, vocabulary=None):
    """One bounded batch for fragments with extra ink or multiple unresolved marks."""
    from ocr_latin_review import _shape_evidence

    requests, views = [], []
    for i in indexes:
        text = items[i]['text']
        strip = _strip(gray, mask, items[i]['polygon'], mapping, short=True, wide=True)
        if strip is None:
            continue
        layers = {b: _ink_shapes(strip, b) for b in (-3, 4, -26, -33)}
        if not text.isascii() or 'l' in text or 'L' in text:
            updated = _resolved_shape(text, strip, list(layers.values())+[_ink_shapes(strip, b) for b in (16, 26)])
            updated = _initial_stem(updated, strip, layers.values(), vocabulary)
            if updated != text:
                items[i] = {**items[i], 'text': updated}
                text = updated
        if read_batch is None or len(requests) >= 5:
            continue
        edge = _edge_ink(strip, text, layers.values())
        left, right = strip.bounds[:2, 0]
        hints = set()
        before, accent = None, None
        if len(edge) == 1:
            before, (limit, accent) = next(iter(edge.items()))
            if before:
                left = limit
            else:
                right = limit
        else:
            hints = _shape_evidence(strip, _skeleton(text), layers=layers)[0]
            if len(hints) < 2 or not any(text[j].isascii() for j in hints):
                continue
        requests.append((i, strip, left, right, hints, before, accent))
        views.extend(_reading_views(strip, left, right, inner=before is None))
    if not views:
        return 0
    readings = read_batch(views)
    if len(readings) != len(views):
        return len(views)
    for j, (i, strip, left, right, hints, before, accent) in enumerate(requests):
        text = items[i]['text']
        reads = readings[4*j:4*j+4]
        if before is None:
            proposal = _review_inner(text, reads, hints)
        else:
            proposal = _edge_proposal(text, reads, before, accent)
        if proposal is None:
            continue
        box = items[i]['polygon']
        if before is not None:
            points = strip.bounds.copy()
            points[[0, 3], 0], points[[1, 2], 0] = left, right
            polygon = cv.perspectiveTransform(points[None], np.linalg.inv(strip.transform))[0]
            box = np.round(np.clip(polygon.astype(float), (0, 0), np.subtract(strip.original_size, 1)), 2).tolist()
        items[i] = {**items[i], 'text': proposal, 'polygon': box}
    return len(views)
