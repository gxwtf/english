"""Check visible accent marks on already selected word boxes."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
import logging
from pathlib import Path
from threading import Lock
import unicodedata

import cv2 as cv
import numpy as np


_SPECIAL_FOLDS = str.maketrans('ŁłØø', 'LlOo')
_DIAERESIS = '\u0308'
_MAX_REVIEW = 8


def _skeleton(text):
    return ''.join(char for char in unicodedata.normalize('NFD', text.translate(_SPECIAL_FOLDS))
                   if not unicodedata.combining(char))


@dataclass(frozen=True)
class Glyph:
    left: int
    top: int
    width: int
    height: int
    area: int

    @property
    def right(self):
        return self.left + self.width

    @property
    def bottom(self):
        return self.top + self.height

    @property
    def x(self):
        return self.left + self.width / 2


@dataclass(frozen=True)
class Strip:
    pixels: np.ndarray
    marked: np.ndarray
    transform: np.ndarray
    bounds: np.ndarray
    original_size: tuple[int, int]

    @property
    def height(self):
        return float(self.bounds[3, 1] - self.bounds[0, 1])


def _strip(gray, mask, polygon, mask_to_gray=None):
    points = np.float32(polygon)
    if points.shape != (4, 2) or not np.isfinite(points).all():
        return None
    a, b, c, d = points
    along = (b - a + c - d) / 2
    down = (d - a + c - b) / 2
    width, height = np.linalg.norm(along), np.linalg.norm(down)
    if height < 7 or height > 70 or not 1.35 <= width / height <= 12:
        return None
    edge = along / width * height
    region = np.float32([a - .96 * edge - .38 * down, b + .24 * edge - .38 * down,
                         c + .24 * edge + .20 * down, d - .96 * edge + .20 * down])
    rows = 64
    columns = int(round((width / height + 1.20) / 1.58 * rows))
    target = np.float32([(0, 0), (columns - 1, 0), (columns - 1, rows - 1), (0, rows - 1)])
    transform = cv.getPerspectiveTransform(region, target)
    pixels = cv.warpPerspective(gray, transform, (columns, rows), flags=cv.INTER_CUBIC, borderValue=255)
    mask_transform = transform if mask_to_gray is None else transform @ mask_to_gray
    marked = cv.warpPerspective(mask, mask_transform, (columns, rows), flags=cv.INTER_NEAREST) != 0
    return Strip(pixels, marked, transform, cv.perspectiveTransform(points[None], transform)[0], gray.shape[::-1])


def _ink_shapes(strip, bias):
    level, _ = cv.threshold(strip.pixels, 0, 255, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    ink = (strip.pixels <= level + bias).astype(np.uint8)
    _, _, stats, _ = cv.connectedComponentsWithStats(ink)
    height = strip.height
    small, body = [], []
    for box in stats[1:]:
        glyph = Glyph(*map(int, box))
        if glyph.area < 4 or glyph.left < 2 or glyph.right >= ink.shape[1] - 1:
            continue
        if glyph.height >= .35 * height and glyph.area >= .030 * height ** 2:
            body.append(glyph)
        elif (.048 * height <= glyph.height <= .29 * height and .035 * height <= glyph.width <= .46 * height
              and glyph.area >= .008 * height ** 2):
            small.append(glyph)
    return ink, sorted(body, key=lambda glyph: glyph.x), small


def _associated_marks(glyph, shapes, height):
    matches = []
    for mark in shapes:
        overlap = min(mark.right, glyph.right) - max(mark.left, glyph.left)
        if overlap < .27 * min(mark.width, glyph.width):
            continue
        gap = max(glyph.top - mark.bottom, mark.top - glyph.bottom)
        if .018 * height <= gap <= .31 * height:
            matches.append(mark)
    return sorted(matches, key=lambda mark: mark.x)


def _double_dot(glyph, marks, height):
    if len(marks) != 2 or glyph.width < .26 * height:
        return False
    first, second = marks
    return (max(first.bottom, second.bottom) < glyph.top and abs(first.top - second.top) <= .07 * height
            and max(first.width, second.width) <= .24 * height and max(first.height, second.height) <= .24 * height
            and .66 <= first.area / second.area <= 1.52 and .22 * glyph.width <= second.x - first.x <= .90 * glyph.width
            and abs((first.x + second.x) / 2 - glyph.x) <= .24 * glyph.width)


def _nearby_word_ink(strip, text, bias):
    ink, bodies, marks = _ink_shapes(strip, bias)
    height = strip.height
    left, right = strip.bounds[0, 0], strip.bounds[1, 0]
    inside = [glyph for glyph in bodies if left - .11 * height <= glyph.x <= right + .11 * height]
    if len(inside) != len(text):
        return set(), set(), None
    hinted, diaeresis = set(), set()
    for index, glyph in enumerate(inside):
        char = text[index]
        if not char.isascii():
            continue
        associated = _associated_marks(glyph, marks, height)
        if _double_dot(glyph, associated, height):
            if char in 'aeiouyAEIOUY':
                diaeresis.add(index)
        elif associated and char not in 'ijIJ':
            hinted.add(index)

    leading = max((glyph for glyph in bodies if glyph.x < left - .20 * height), key=lambda glyph: glyph.x, default=None)
    if leading is None or not .0 <= inside[0].left - leading.right <= .27 * height:
        return hinted, diaeresis, None
    if (leading.right > left + .09 * height or abs(inside[0].bottom - leading.bottom) > .16 * height
            or not _associated_marks(leading, marks, height)):
        return hinted, diaeresis, None
    moat = max(2, round(.10 * height))
    if leading.left < moat or ink[leading.top:leading.bottom, leading.left - moat:leading.left].mean() > .07:
        return hinted, diaeresis, None
    top, bottom = int(round(strip.bounds[0, 1])), int(round(strip.bounds[3, 1]))
    paint = strip.marked[top:bottom, leading.left:inside[0].left]
    if not paint.size or paint.mean() < .20 or (paint.mean(axis=0) >= .17).mean() < .48:
        return hinted, diaeresis, None
    return hinted, diaeresis, leading.left


def _shape_evidence(strip, text):
    if np.ptp(strip.pixels) < 44:
        return set(), set(), None
    hints, dots, prefix = _nearby_word_ink(strip, text, -3)
    other_hints, other_dots, other_prefix = _nearby_word_ink(strip, text, 4)
    if prefix is None or other_prefix is None or abs(prefix - other_prefix) > .12 * strip.height:
        prefix = None
    else:
        prefix = min(prefix, other_prefix)
    return hints & other_hints, dots & other_dots, prefix


def _views(strip, prefix):
    height = strip.height
    left = int(strip.bounds[0, 0]) if prefix is None else prefix
    right = int(np.ceil(strip.bounds[1, 0] + .14 * height))
    first = strip.pixels[:, max(0, left - max(2, round(.10 * height))):right]
    second = strip.pixels[2:-2, max(0, left - max(3, round(.16 * height))):right + 2]
    binary = cv.threshold(second, 0, 255, cv.THRESH_BINARY | cv.THRESH_OTSU)[1]
    return [cv.cvtColor(cv.copyMakeBorder(view, 5, 5, 6, 6, cv.BORDER_CONSTANT, value=255), cv.COLOR_GRAY2BGR)
            for view in (first, binary)]


def _accent_anchors(strip):
    """Locate detached upper ink attached to a body, including joined letters."""
    if np.ptp(strip.pixels) < 44:
        return ()
    _, bodies, marks = _ink_shapes(strip, -3)
    height = strip.height
    left, right = strip.bounds[:2, 0]
    return tuple(sorted({mark.x for body in bodies for mark in _associated_marks(body, marks, height)
                         if left - .05 * height <= mark.x <= right + .05 * height and mark.bottom < body.top}))


def _anchored_views(strip):
    height = strip.height
    left, right = strip.bounds[:2, 0]
    views, starts = [], []
    for inset, margin, padding, binary in ((0, .045, 5, False), (5, .025, 5, False),
                                           (0, .015, 11, False), (2, .065, 5, True)):
        start = max(0, round(left - margin * height))
        stop = round(right + .07 * height)
        patch = strip.pixels[inset:len(strip.pixels) - inset, start:stop]
        if binary:
            patch = cv.threshold(patch, 0, 255, cv.THRESH_BINARY | cv.THRESH_OTSU)[1]
        views.append(cv.cvtColor(cv.copyMakeBorder(patch, padding, padding, 6, 6, cv.BORDER_CONSTANT, value=255),
                                 cv.COLOR_GRAY2BGR))
        starts.append(start - 6)
    return views, starts


def _anchored_proposal(primary, reads, starts, anchors, height):
    votes = Counter()
    for (text, confidence, scores, columns), start in zip(reads, starts):
        if not text.isalpha() or confidence < .94 or len(scores) != len(text) or len(columns) != len(text):
            continue
        if len(text) == len(primary) and _skeleton(text) == _skeleton(primary):
            changed = [i for i, (old, new) in enumerate(zip(primary, text)) if old != new]
            if not changed or any(not primary[i].isascii() for i in changed):
                continue
        elif len(text) == len(primary) + 1:
            changed = [i for i in range(1, len(text) - 1) if text[:i] + text[i + 1:] == primary]
            if len(changed) != 1:
                continue
        else:
            continue
        if all(text[i] != _skeleton(text[i]) and scores[i] >= .78
               and min(abs(start + columns[i] - x) for x in anchors) <= .25 * height for i in changed):
            votes[text] += 1
    confirmed = [text for text, count in votes.items() if count >= 2]
    return confirmed[0] if len(confirmed) == 1 else None


def _apply_dots(text, indexes):
    return unicodedata.normalize('NFC', ''.join(char + _DIAERESIS if index in indexes else char
                                                for index, char in enumerate(text)))


def _text_proposal(primary, reads, hints, prefix, supported):
    (text, total, scores), (second, second_total, second_scores) = reads
    if (text != second or min(total, second_total) < .92 or not text.isalpha()
            or len(scores) != len(text) or len(second_scores) != len(text)):
        return None
    if prefix is not None:
        if (len(text) == len(primary) + 1 and text[1:] == primary and text[0] not in supported
                and text[0] != _skeleton(text[0]) and min(scores[0], second_scores[0]) >= .86):
            return text
        return None
    if (len(text) != len(primary) or _skeleton(text) != _skeleton(primary) or text == primary):
        return None
    changed = [i for i, (left, right) in enumerate(zip(primary, text)) if left != right]
    if all(i in hints and primary[i].isascii() and text[i] not in supported
           and min(scores[i], second_scores[i]) >= .78 for i in changed):
        return text
    return None


def _extended_box(strip, prefix):
    points = strip.bounds.copy()
    points[[0, 3], 0] = max(0, prefix - .035 * strip.height)
    original = cv.perspectiveTransform(points[None], np.linalg.inv(strip.transform))[0].astype(float)
    return np.round(np.clip(original, (0, 0), strip.original_size), 2).tolist()


class LatinAccentReview:
    """Use one optional local Latin recognition head only when pixel evidence allows it."""

    def __init__(self, primary, model_path=None, *, session_factory=None):
        self._primary = primary
        self._path = Path(model_path) if model_path else None
        self._session_factory = session_factory
        self._head = None
        self._lock = Lock()

    def _read(self, crops):
        from rapidocr import LangRec
        from rapidocr.ch_ppocr_rec.main import TextRecognizer
        from rapidocr.ch_ppocr_rec.typings import TextRecInput

        with self._lock:
            if self._head is None:
                config = deepcopy(self._primary.cfg)
                config.lang_type = LangRec.LATIN
                config.model_path = str(self._path)
                self._head = TextRecognizer(config)
                if self._session_factory is not None:
                    try:
                        self._head.session.session = self._session_factory(self._path)
                    except Exception:
                        logging.getLogger(__name__).exception('Latin OCR acceleration unavailable, using CPU')
            decoded = self._head(TextRecInput(img=crops, return_word_box=True))
        results = []
        if (decoded.word_results is None or decoded.txts is None or decoded.scores is None
                or not len(decoded.word_results) == len(decoded.txts) == len(decoded.scores) == len(crops)):
            return []
        for crop, text, score, info in zip(crops, decoded.txts, decoded.scores, decoded.word_results):
            if info is None:
                results.append(('', 0., (), ()))
                continue
            columns = ()
            if info.line_txt_len > 0 and len(info.word_cols) == 1:
                cell_width = crop.shape[1] / info.line_txt_len
                columns = tuple((column + .5) * cell_width for column in info.word_cols[0])
            results.append((unicodedata.normalize('NFC', text.strip()), float(score), info.confs, columns))
        return results

    def review(self, gray, mask, occurrences, *, geometry_only=False, mask_to_gray=None):
        words = list(occurrences)
        proposals, crops = [], []
        stats = {'considered': 0, 'geometryOnlyChanges': 0, 'eligibleLatin': 0, 'latinChanges': 0, 'latinCrops': 0}
        for index, item in enumerate(words):
            text = item['text']
            if item['decision'] != 'auto' or not text.isalpha() or not 3 <= len(text) <= 14:
                continue
            strip = _strip(gray, mask, item['polygon'], mask_to_gray)
            if strip is None:
                continue
            stats['considered'] += 1
            hints, dots, prefix = _shape_evidence(strip, text)
            if dots:
                words[index] = {**item, 'text': _apply_dots(text, dots)}
                stats['geometryOnlyChanges'] += 1
                continue
            anchors = _accent_anchors(strip) if not geometry_only and self._path is not None else ()
            if not (hints or prefix is not None or anchors):
                continue
            stats['eligibleLatin'] += 1
            if geometry_only or self._path is None or len(proposals) >= _MAX_REVIEW:
                continue
            first = len(crops)
            if hints or prefix is not None:
                crops.extend(_views(strip, prefix))
            legacy_end = len(crops)
            starts = ()
            if anchors:
                patches, starts = _anchored_views(strip)
                crops.extend(patches)
            proposals.append((index, strip, hints, prefix, anchors, starts, first, legacy_end, len(crops)))
        if not crops or not self._path.is_file():
            return words, stats
        stats['latinCrops'] = len(crops)
        try:
            reads = self._read(crops)
        except Exception:
            # A broken optional model must not discard the primary English results.
            logging.getLogger(__name__).exception('Latin OCR reread failed')
            stats['latinFailed'] = 1
            return words, stats
        if len(reads) != len(crops):
            return words, stats
        supported = set(self._primary.postprocess_op.character)
        for i, strip, hints, prefix, anchors, starts, first, legacy_end, last in proposals:
            previous = words[i]
            legacy = [read[:3] for read in reads[first:legacy_end]]
            proposal = _text_proposal(previous['text'], legacy, hints, prefix, supported) if len(legacy) == 2 else None
            if proposal is None and anchors:
                proposal = _anchored_proposal(previous['text'], reads[legacy_end:last], starts, anchors, strip.height)
                prefix = None
            if proposal:
                box = previous['polygon'] if prefix is None else _extended_box(strip, prefix)
                words[i] = {**previous, 'text': proposal, 'polygon': box}
                stats['latinChanges'] += 1
        return words, stats
