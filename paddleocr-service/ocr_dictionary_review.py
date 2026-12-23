"""Use the application vocabulary to trigger a second visual reading."""

from collections import Counter
import unicodedata

import cv2
import numpy as np


_PUNCTUATION_EQUIVALENTS = str.maketrans({'’': "'", '‐': '-', '‑': '-', '–': '-'})


def _key(text):
    return unicodedata.normalize('NFC', text).casefold().translate(_PUNCTUATION_EQUIVALENTS)


def _known(text, vocabulary):
    if text in vocabulary:
        return True
    parts = text.split('-')
    return len(parts) > 1 and all(part in vocabulary for part in parts)


def _one_edit(before, after):
    if len(before) == len(after):
        differences = [index for index, (a, b) in enumerate(zip(before, after)) if a != b]
        if len(differences) == 1:
            return True
        if len(differences) == 2:
            left, right = differences
            return right == left + 1 and before[left] == after[right] and before[right] == after[left]
        return False
    short, long = sorted((before, after), key=len)
    if len(long) != len(short) + 1:
        return False
    mismatch = next((index for index, (a, b) in enumerate(zip(short, long)) if a != b), len(short))
    return short[mismatch:] == long[mismatch + 1:]


def _crop_views(gray, polygon, sample_word):
    a, b, c, d = polygon
    horizontal = .025 * (b - a + c - d)
    vertical = (d - a + c - b) * .5
    extended = np.float32([a - horizontal - .23 * vertical, b + horizontal - .23 * vertical,
                           c + horizontal + .20 * vertical, d - horizontal + .20 * vertical])
    tight = sample_word(gray, polygon, output_height=48, interpolation=cv2.INTER_CUBIC)
    context = sample_word(gray, extended, output_height=52, interpolation=cv2.INTER_CUBIC)
    if tight is None or context is None or np.ptp(context) < 35:
        return []
    paper = cv2.morphologyEx(context, cv2.MORPH_CLOSE, np.ones((15, 9), np.uint8))
    contrast = cv2.divide(context, paper, scale=250)
    binary = cv2.threshold(contrast, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
    views = [tight, contrast, binary]
    return [cv2.cvtColor(cv2.copyMakeBorder(view, 5, 5, 8, 8, cv2.BORDER_CONSTANT, value=255),
                         cv2.COLOR_GRAY2BGR) for view in views]


def review_unknown_words(engine, lock, gray, inverse, occurrences, vocabulary, sample_word, punctuation):
    """Keep the printed form unless the image independently supports a known alternative."""
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    if not vocabulary:
        return
    proposals, crops = [], []
    to_working = np.linalg.inv(inverse)
    for occurrence in occurrences:
        original = occurrence['text']
        if (occurrence['decision'] != 'auto' or len(occurrence['polygon']) != 4
                or not 4 <= len(original) <= 28 or not any(char.isalpha() for char in original)
                or original.isupper() or _known(_key(original), vocabulary)):
            continue
        polygon = cv2.perspectiveTransform(np.float32([occurrence['polygon']]), to_working)[0]
        views = _crop_views(gray, polygon, sample_word)
        if views:
            proposals.append(occurrence)
            crops.extend(views)
        if len(proposals) >= 12:
            break
    if not proposals:
        return
    with lock:
        decoded = engine.text_rec(TextRecInput(img=crops, return_word_box=False))
    for index, occurrence in enumerate(proposals):
        start = 3 * index
        original = occurrence['text']
        before = _key(original)
        confidence = occurrence['ocrConfidence']
        reads = [text.strip(punctuation) for text in decoded.txts[start:start + 3]]
        scores = decoded.scores[start:start + 3]
        votes = Counter(text for text, score in zip(reads, scores) if score >= .97)
        for text, votes_for in votes.most_common():
            after = _key(text)
            if (votes_for < 2 or after not in vocabulary or not _one_edit(before, after)
                    or original[0].isupper() != text[0].isupper()):
                continue
            agreed = sorted((float(score) for read, score in zip(reads, scores) if read == text), reverse=True)
            if agreed[0] < .985 or (confidence >= .96 and votes_for < 3):
                continue
            if not votes.get(original, 0) and agreed[1] >= confidence - .005:
                occurrence['text'] = text
                occurrence['ocrConfidence'] = round(agreed[0], 4)
                break
