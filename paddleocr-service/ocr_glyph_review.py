"""Re-read the original printed glyphs inside the highlighter edges.

The small CTC reader has no word list or language model. It only proposes
a repair. The selected occurrence, ink bounds and vocabulary determine
whether that repair has independent support.
"""

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path

import cv2 as cv
import numpy as np

from ocr_curved_strokes import _overlap
from ocr_latin_review import _skeleton
from ocr_source_strip import sample_strip

MODEL_SHA256 = '720a3c0226f87c50f78ac42b89f3b9049d7fe7b7c31003bd03cd25fbd8ed5f19'
_SCALES = (0.665, 0.76, 0.56)
_MAX_WORDS = 12


@dataclass
class Read:
    text: str
    score: float
    confidence: np.ndarray
    columns: np.ndarray


class GlyphReader:
    """An independent classifier for base glyphs and combining marks."""

    def __init__(self):
        path = Path(__file__).with_name('ocr_glyphs.onnx')
        # zipimport reads the exact same bytes as a source checkout.
        blob = __loader__.get_data(str(path)) if hasattr(__loader__, 'get_data') else path.read_bytes()
        self.model_sha256 = sha256(blob).hexdigest()
        if self.model_sha256 != MODEL_SHA256:
            raise RuntimeError('Unexpected glyph model digest')
        backend = os.environ.get('OCR_V2_BACKEND', 'cpu')
        if backend == 'cuda':
            from ocr_v2 import _accelerated_session

            self.session = _accelerated_session(blob, backend, int(os.getenv('OCR_V2_CPU_THREADS', '2')))
        else:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            opts.inter_op_num_threads = 1
            self.session = ort.InferenceSession(blob, sess_options=opts, providers=['CPUExecutionProvider'])
        meta = self.session.get_modelmeta().custom_metadata_map
        labels = json.loads(meta['labels'])
        self.alphabet = meta['alphabet']
        self.letters = np.array([s[1] for s in labels])
        self.marks = np.array([s[2] + int(meta['base_width']) for s in labels])

    def read(self, crops):
        if not crops:
            return []
        batch = np.stack(crops).astype(np.float32)[:, None] / 255.0
        y = self.session.run(None, {'input': batch})[0][:, :, 0].transpose(0, 2, 1)
        logits = y[:, :, self.letters] + y[:, :, self.marks]
        ids = logits.argmax(axis=2)
        keep = (ids != 0) & (ids != np.pad(ids[:, :-1], ((0, 0), (1, 0))))
        out = []
        for i, (row, mask) in enumerate(zip(ids, keep)):
            columns = np.flatnonzero(mask)
            local = logits[i, columns]
            confidence = 1 / np.exp(local - local.max(axis=1, keepdims=True)).sum(axis=1)
            text = ''.join(self.alphabet[j] for j in row[columns])
            out.append(Read(text, float(confidence.mean()) if len(confidence) else 0.0, confidence, columns))
        return out


@lru_cache(maxsize=1)
def reader():
    return GlyphReader()


def _letter_centers(strip, reads, text):
    left, top, right, bottom = strip.crop
    centers = []
    for reading, size in zip(reads, _SCALES):
        if reading.text != text:
            continue
        width = round((right - left) * min(48 * size / (bottom - top), 228 / (right - left)))
        centers.append(left + (4 * reading.columns + 2 - 7) * (right - left) / width)
    return np.median(centers, axis=0)


def _evidence(strip, centers, index, *, double_dot=False):
    """Look for detached ink above a letter, with a clean intervening gap."""
    left, top, right, bottom = strip.crop
    x = centers[index]
    lo = left if index == 0 else max(left, int(0.5 * (centers[index - 1] + x)))
    hi = right if index + 1 == len(centers) else min(right, round(0.5 * (centers[index + 1] + x)))
    if hi - lo < 3:
        return False
    ink = strip.ink[top:bottom, lo:hi]
    _, _, stats, _ = cv.connectedComponentsWithStats(ink)
    h = bottom - top
    dots = []
    for col, row, width, depth, area in stats[1:]:
        if not (area >= 6 and row + depth <= 0.52 * h and depth <= 0.36 * h and width <= 0.68 * h):
            continue
        if abs(lo + col + 0.5 * width - x) > 0.33 * h:
            continue
        if double_dot:
            # A lowercase i already has one dot. Blurring or antialiasing
            # can make it look like two in all three resampled views.
            dots.append((col + .5*width, row + .5*depth))
            continue
        support = ink[row + depth :, col : col + width]
        if len(support) and not support[0].any() and support.any(axis=1).sum() >= 0.25 * h:
            return True
    if double_dot:
        return any(.09*h <= x2-x1 <= .52*h and abs(y2-y1) <= .09*h
                   for x1, y1 in dots for x2, y2 in dots)
    return False


def _capital_stem(strip):
    """In sans serif print a capital I can be shorter than nearby lowercase ascenders."""
    x, y, u, v = strip.crop
    _, _, stats, _ = cv.connectedComponentsWithStats(strip.ink[y:v, x:u])
    glyphs = sorted(
        (int(a), int(b), int(w), int(h), int(area)) for a, b, w, h, area in stats[1:] if h >= 0.41 * (v - y)
    )
    if len(glyphs) < 4:
        return False
    _, top, width, height, area = glyphs[0]
    side = [h for _, _, _, h, _ in glyphs[1:]]
    xheight = np.median(side)
    return (
        width < 0.24 * height
        and area >= 0.62 * width * height
        and 1.21 * xheight < height < 1.65 * xheight
        and any(
            1.045 * height < h < 1.17 * height and abs(b + h - top - height) < 0.12 * height
            for _, b, _, h, _ in glyphs[1:]
        )
    )


def _accent_repair(old, new, strip, reads, vocabulary):
    if old == new or old.isascii() and new.isascii():
        return False
    a, b = _skeleton(old), _skeleton(new)
    # Combining sequences need a separate character-to-glyph alignment.
    if len(a) != len(old) or len(b) != len(new):
        return False
    if a.lower() != b.lower():
        # An OCR alphabet missing a decorated character may drop its base
        # as well. Insertion requires multiple marks and a unique position.
        positions = [i for i, ch in enumerate(new) if not ch.isascii() and b[:i] + b[i + 1 :] == a]
        return (
            old.isascii()
            and old.lower() not in vocabulary
            and len(b) == len(a) + 1
            and len(positions) == 1
            and sum(not c.isascii() for c in new) >= 2
            and all(r.score >= 0.87 and r.confidence[positions[0]] >= 0.70 for r in reads)
        )
    if len(old) != len(new):
        return False
    changed = [i for i, c in enumerate(old) if c != new[i]]
    if not changed or len(changed) > 3:
        return False
    centers = _letter_centers(strip, reads, new)
    for i in changed:
        before, after = old[i], new[i]
        if sum(r.confidence[i] >= 0.85 for r in reads) < 2:
            return False
        if after.isascii():
            # A lowercase dot must not be decoded as a horizontal bar.
            if not (before == 'ī' and after == 'i' and b.lower() in vocabulary and _evidence(strip, centers, i)):
                return False
        elif a[i] != b[i]:
            if i != 0 or before.isascii() or before.lower() != after.lower():
                return False
        elif before.isascii():
            # Ordinary English print and an unsupported new mark must not
            # be changed together by a high-confidence character guess.
            double_dot = before == 'i' and after == 'ï'
            if (double_dot or vocabulary.get(old.lower(), 0) > 35 or old.islower()) and not _evidence(
                strip, centers, i, double_dot=double_dot
            ):
                return False
    return True


def _repaired_text(word, strip, reads, vocabulary):
    old = word['text']
    if len(reads) != 3 or len({r.text for r in reads}) != 1:
        return None
    new = reads[0].text
    if not new or new == old or not new.isalpha() or len(new) > 20:
        return None
    votes = sorted(r.score for r in reads)
    if votes[1] < 0.90 or votes[2] < 0.94 or votes[0] < 0.73:
        return None
    if _accent_repair(old, new, strip, reads, vocabulary):
        return new
    left, right, _, _ = strip.changes()
    a, b = _skeleton(old), _skeleton(new)
    known = vocabulary.get(b.lower(), 0)
    if (
        old.isascii()
        and old.startswith('l')
        and new == 'I' + old[1:]
        and old.lower() not in vocabulary
        and _capital_stem(strip)
    ):
        return new
    if votes[-1] < 0.98 or votes[1] < 0.92:
        return None
    if (
        len(b) == len(a) + 1
        and len(old) >= 3
        and (b.endswith(a) and left >= 16 or b.startswith(a) and right >= 16)
    ):
        if (
            known >= 20
            and (vocabulary.get(a.lower(), 0) == 0 or new.istitle() or word['ocrConfidence'] < 0.92)
            or not new.isascii()
            and old.lower() not in vocabulary
            and new.istitle()
        ):
            return new
    if (
        old.startswith(new)
        and right <= -20
        and known > 0
        and (not old[len(new) :].isalpha() or old.lower() not in vocabulary and word['ocrConfidence'] < 0.955)
    ):
        return new
    if (
        old.isascii()
        and new.isascii()
        and word['ocrConfidence'] < 0.97
        and known >= 60
        and vocabulary.get(old.lower(), 0) < 10
        and len(old) == len(new) >= 4
        and sum(x != y for x, y in zip(old, new)) == 1
        and votes[0] >= 0.96
    ):
        return new
    if (
        word['ocrConfidence'] < 0.84
        and 2 <= len(old) < len(new)
        and len(new) <= 10
        and known >= 60
        and max(left, right) > 18
        and old[0] == new[0]
        and old[-1] == new[-1]
        and votes[0] >= 0.95
    ):
        return new
    return None


def _eligible(word, vocab):
    if word['decision'] != 'auto' or word.get('markKind') != 'highlight':
        return False
    text = word['text']
    if not (2 <= len(text) <= 18 and any(c.isalpha() for c in text)):
        return False
    if word.get('highlightWidth', 1) < 0.45 or word.get('highlightDensity', 1) < 0.28:
        return False
    if (
        not text.isascii()
        or not text.isalpha()
        or len(text) <= 4
        or vocab.get(text.lower(), 0) < 15
        or text.istitle()
        and vocab.get(text.lower(), 0) < 36
        or word['ocrConfidence'] < 0.975
    ):
        return True
    p = np.float32(word['polygon'])
    if len(p) != 4:
        return False
    width = np.linalg.norm(p[1] - p[0])
    height = np.linalg.norm(p[3] - p[0])
    return height >= 7 and not 0.55 <= width / (len(text) * height) <= 1.05


def _fit_geometry(word, strip, reads):
    if len(word['polygon']) != 4 or len(word['text']) < 3:
        return False
    left, right, top, bottom = strip.changes()
    if max(abs(left), abs(right)) > 16:
        return False
    width = strip.crop[2] - strip.crop[0]
    tilt = abs(strip.slope) * width
    if tilt >= 10 and abs(strip.slope) >= 0.10 and top + bottom <= -8:
        return True
    if sum(r.text == word['text'] for r in reads) < 2:
        return False
    return max(abs(top), abs(bottom)) >= 13 or (top + bottom <= -15 and min(-top, -bottom) >= 5)


def review_glyphs(image, result, vocabulary, lock, engine):
    """Bound inference per page and commit only changes with independent source support."""
    from ocr_glyph_pairs import candidate_pair, confirm_pairs

    words = result['words']
    candidates = []
    for i, word in enumerate(words):
        if not _eligible(word, vocabulary):
            continue
        strip = sample_strip(image, word['polygon'])
        if strip is None:
            continue
        candidates.append((i, strip))
        if len(candidates) >= _MAX_WORDS:
            break
    if not candidates:
        return
    crops = [strip.image(size) for _, strip in candidates for size in _SCALES]
    with lock:
        batch = reader().read(crops)
    if len(batch) != len(crops):
        return
    updated = list(words)
    pairs = []
    for j, (i, strip) in enumerate(candidates):
        word = words[i]
        reads = batch[3 * j : 3 * j + 3]
        text = _repaired_text(word, strip, reads, vocabulary)
        pair = None if text or len(pairs) >= 4 else candidate_pair(word, strip, reads, vocabulary)
        if not pair and not text and not _fit_geometry(word, strip, reads):
            continue
        box = strip.polygon()
        if not np.isfinite(box).all() or _overlap(box, word['polygon'])[0] < 0.26:
            continue
        # A tail on a neighboring selected word cannot donate letters.
        if any(
            other['decision'] == 'auto'
            and _overlap(box, other['polygon'])[1] > 0.26
            and _overlap(word['polygon'], other['polygon'])[1] < 0.20
            for other in words
            if other is not word
        ):
            continue
        box = np.clip(box.astype(float), (0, 0), (image.shape[1] - 1, image.shape[0] - 1)).round(2).tolist()
        if pair:
            pairs.append((i, box, pair))
        else:
            updated[i] = {**word, 'text': text or word['text'], 'polygon': box}
    result['words'] = updated
    confirm_pairs(result, pairs, engine, lock)
