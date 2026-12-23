"""Suppress unsupported requests to confirm OCR words using source pixels."""

import cv2 as cv
import numpy as np

from ocr_curved_strokes import _overlap
from ocr_precision_geometry import crosses_colored_page_edge


def _source_patch(lab, polygon, sample_word):
    a, b, c, d = polygon
    vertical = (d - a + c - b) / 2
    extent = np.float32([a - vertical, b - vertical, c + vertical, d + vertical])
    # The word can sit near a photo edge. OpenCV pads outside the photograph
    # with zero in all channels, which is distinct from real Lab black.
    return sample_word(lab, extent, output_height=120, interpolation=cv.INTER_LINEAR)


def _artifact_reason(word, automatic, lab, sample_word):
    polygon = np.asarray(word['polygon'], np.float32)
    if polygon.shape != (4, 2):
        return None

    text = word['text'].casefold().strip("'’.,:;!?\"()[]")
    widest_overlap = 0.
    for other, position in automatic:
        iou, covered = _overlap(polygon, position)
        widest_overlap = max(widest_overlap, covered)
        known = other['text'].casefold()
        if text and covered >= .30 and text != known and text in known:
            return 'printed-word-fragment'
        if covered >= .88 and iou >= .24 and word['ocrConfidence'] < .73:
            return 'overlapping-read'
        if text == known and covered >= .55 and iou >= .23:
            return 'duplicate-read'

    patch = _source_patch(lab, polygon, sample_word)
    if patch is None:
        return None
    body = patch[40:80].astype(np.float32)
    surroundings = np.concatenate((patch[:30], patch[90:])).reshape(-1, 3).astype(np.float32)
    surroundings = surroundings[np.any(surroundings != 0, axis=1)]
    if len(surroundings) < .20 * patch.shape[1] * 60:
        return None
    paper = float(np.quantile(surroundings[:, 0], .80))
    bright_surrounding = surroundings[surroundings[:, 0] >= paper - 8]
    paper_chroma = np.median(bright_surrounding[:, 1:], axis=0)
    light = body[:, :, 0]
    chroma = np.linalg.norm(body[:, :, 1:] - 128, axis=2)
    paint = ((np.linalg.norm(body[:, :, 1:] - paper_chroma, axis=2) >= 13) & (light >= .72 * paper))
    dark = light < min(148, paper - 35)
    background = float(np.quantile(light, .60))

    # A scene is darker than the surrounding paper over most of the alleged word.
    if background <= 133 and paper - background >= 72 and dark.mean() >= .48:
        return 'dark-printed-area'
    # A colored caption has light lettering cut out of the darker background.
    if (paper - background >= 42 and np.median(chroma) >= 25 and dark.mean() >= .43
            and (dark & (chroma < 22)).mean() <= .035
            and ((light >= .89 * paper) & (chroma < 18)).mean() >= .045):
        return 'reversed-printed-type'

    width = float((np.linalg.norm(polygon[1] - polygon[0]) + np.linalg.norm(polygon[2] - polygon[3])) / 2)
    height = float((np.linalg.norm(polygon[3] - polygon[0]) + np.linalg.norm(polygon[2] - polygon[1])) / 2)
    if (paint.mean() < .06 and len(text) <= 3
            and crosses_colored_page_edge(lab, polygon, sample_word=sample_word)):
        return 'page-boundary-without-paint'
    # Large oblique detections can cross existing rows with a few short reads
    # spaced along their diagonal. Require both a geometry error and weak paint.
    letters = sum(character.isalpha() for character in text)
    if (letters >= 2 and width > 1.6 * letters * height and widest_overlap >= .55
            and (paint.mean(axis=0) >= .25).mean() < .38):
        return 'oversized-cross-row-read'
    return None


def suppress_confirm_artifacts(image, result, *, sample_word, lab=None):
    """Reject only confirmation artifacts while retaining visible automatic words."""
    candidates = [word for word in result['words'] if word['decision'] == 'confirm'
                  and word['markKind'] == 'highlight']
    if not candidates:
        return {}
    if lab is None:
        lab = cv.cvtColor(image, cv.COLOR_BGR2LAB)
    automatic = [(word, np.float32(word['polygon'])) for word in result['words']
                 if word['decision'] == 'auto' and word['ocrConfidence'] >= .88]
    rejected = {}
    for word in candidates:
        reason = _artifact_reason(word, automatic, lab, sample_word)
        if reason:
            word.update(decision='reject', marked=False)
            rejected[word['id']] = reason
    if rejected and result['status'] == 'partial' and not any(word['decision'] == 'confirm' for word in result['words']):
        result['status'] = 'ok'
    return rejected
