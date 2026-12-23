"""Cross-check missing spaces using CTC letter positions and separate reads of both halves."""

from collections import Counter

import cv2 as cv
import numpy as np

from ocr_glyph_review import _letter_centers
from ocr_marker_rows import _runs
from ocr_tight_pairs import _apply, _boundaries, _confirmed, _crops, _edge_break, _independent_strokes


def _one_repeated_letter(primary, candidate):
    if len(candidate) != len(primary) + 1:
        return False
    return any(
        candidate[j] == candidate[j - 1] and candidate[:j] + candidate[j + 1 :] == primary
        for j in range(1, len(candidate))
    )


def _short_step(paint, cut, height):
    """A short neighboring word can provide less than one full letter-height of pigment."""
    radius, guard = round(0.65 * height), round(0.30 * height)
    if min(cut, paint.shape[1] - cut) < radius:
        return False
    for edge in (paint, paint[::-1]):
        levels = []
        for part in (edge[:, cut - radius : cut - guard], edge[:, cut + guard : cut + radius]):
            trace = part.argmax(axis=0)
            if (part.mean(axis=0) > 0.12).mean() < 0.80 or np.ptp(trace) > 0.065 * height:
                break
            levels.append(float(np.median(trace)))
        if len(levels) == 2 and abs(levels[1] - levels[0]) >= 0.11 * height:
            return True
    return False


def _pigment_step(strip, cut, height):
    """Two strokes can share a straight edge but have different pigment loads.

    Compare the clean paper on both sides in near and far windows. A gradual
    lighting change has comparable drift within either side, so it cannot
    provide evidence for a missing space.
    """
    inner, middle, outer = (round(k * height) for k in (.18, .54, .90))
    if min(cut, strip.paint.shape[1] - cut) < outer:
        return False
    center = strip.paint.shape[0] // 2
    half = round(.57 * height)
    roi = np.s_[max(0, center-half):center+half, cut-outer:cut+outer]
    clean = strip.paint[roi] & (strip.pixels[roi] < 30)
    valid = cv.erode(clean.astype(np.uint8), np.ones((3, 3), np.uint8)) != 0
    saturation = strip.saturation[roi]
    levels, deviations = [], []
    for lo, hi in ((-outer, -middle), (-middle, -inner), (inner, middle), (middle, outer)):
        part = slice(outer + lo, outer + hi)
        samples = saturation[:, part][valid[:, part]]
        if len(samples) < max(18, .05 * height * height):
            return False
        median = float(np.median(samples))
        levels.append(median)
        deviations.append(float(np.median(np.abs(samples - median))))
    left, before, after, right = levels
    jump = abs(after - before)
    drift = max(abs(left - before), abs(right - after))
    return jump >= max(6., 1.65 * np.median(deviations)) and drift <= .32 * jump


def _gap(strip, centers, index):
    left, top, right, bottom = strip.crop
    h = bottom - top
    expected = (centers[index - 1] + centers[index]) / 2
    gaps = [(x, y) for x, y in _runs(strip.ink[top:bottom].sum(axis=0) <= 1, 0) if x > left and y < right]
    if len(gaps) < 3:
        return
    widths = [y - x for x, y in gaps]
    lo, hi = min(gaps, key=lambda g: abs(np.mean(g) - expected))
    cut = (lo + hi) // 2
    if (
        abs(cut - expected) > 0.22 * h
        or not centers[index - 1] < cut < centers[index]
        or hi - lo < 0.048 * h
        or min(cut - left, right - cut) < 0.72 * h
    ):
        return
    # Compare against both neighboring kerning and the rest of the word.
    # Independent brush edges may support a less pronounced ink gap.
    wide = hi - lo >= max(0.12 * h, 1.21 * np.median(widths), 0.80 * max(widths))
    step = (
        _independent_strokes(strip.paint, cut, h)
        or _edge_break(strip.paint, cut, h)
        or _edge_break(strip.paint, cut, h, inset=0.45)
        or _short_step(strip.paint, cut, h)
        or _pigment_step(strip, cut, h)
    )
    if wide or step:
        # Kerning alone cannot distinguish a missing space from a compound.
        # A single paint field must also yield a space in the whole strip.
        return cut, bool(step)


def candidate_pair(word, strip, reads, vocabulary):
    primary = word['text']
    if (
        not primary.isascii()
        or not primary.isalpha()
        or not primary.islower()
        or len(primary) < 7
        or word['ocrConfidence'] < 0.91
        or primary in vocabulary
        or word.get('highlightDensity', 1) < 0.42
    ):
        return
    agreed = Counter(r.text for r in reads if r.score >= 0.90)
    if not agreed:
        return
    text, count = agreed.most_common(1)[0]
    if count < 2 or (text != primary and not _one_repeated_letter(primary, text)):
        return
    if any(r.text not in (text, primary) and r.score >= 0.96 for r in reads):
        return
    boundaries = _boundaries(text, vocabulary)
    if len(boundaries) != 1:
        return
    index = boundaries[0]
    if min(index, len(text) - index) < 4:
        return
    centers = _letter_centers(strip, reads, text)
    gap = _gap(strip, centers, index)
    if gap is None:
        return
    cut, separate = gap
    left, top, right, bottom = strip.crop
    gray = 255 - strip.pixels[max(0, top - 7) : bottom + 7, max(0, left - 2) : right + 2]
    crops = _crops(gray, cut - max(0, left - 2))
    return text, index, (cut - left + 2) / (right - left + 4), separate, crops


def confirm_pairs(result, proposals, engine, lock):
    if not proposals:
        return
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    patches = [patch for _, _, (_, _, _, _, crops) in proposals for patch in crops]
    with lock:
        decoded = engine().text_rec(TextRecInput(img=patches, return_word_box=False))
    if decoded.txts is None or decoded.scores is None:
        return
    if len(decoded.txts) != len(patches) or len(decoded.scores) != len(patches):
        return
    readings = list(zip(decoded.txts, decoded.scores))
    replacements = {}
    for j, (i, box, (text, index, fraction, separate, _)) in enumerate(proposals):
        votes = readings[9 * j : 9 * (j + 1)]
        if not _confirmed(text, index, separate, votes):
            continue
        word = result['words'][i]
        # CTC sometimes recovers a repeated glyph. The independent word
        # reader must agree on the longer spelling before committing it.
        if (
            text != word['text']
            and sum(t.replace(' ', '') == text and score >= 0.94 for t, score in votes[6:]) < 2
        ):
            continue
        result['words'][i] = {**word, 'text': text, 'polygon': box}
        replacements[word['id']] = (index, fraction)
    _apply(result, replacements)
