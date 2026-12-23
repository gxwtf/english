"""Suppress unsupported requests to confirm OCR words using source pixels."""

import cv2 as cv
import numpy as np

from ocr_curved_strokes import _overlap
from ocr_marker_geometry import marker_color
from ocr_precision_geometry import crosses_colored_page_edge


def _source_patch(lab, polygon, sample_word):
    a, b, c, d = polygon
    vertical = (d - a + c - b) / 2
    extent = np.float32([a - vertical, b - vertical, c + vertical, d + vertical])
    # The word can sit near a photo edge. OpenCV pads outside the photograph
    # with zero in all channels, which is distinct from real Lab black.
    return sample_word(lab, extent, output_height=120, interpolation=cv.INTER_LINEAR)


def _shared_pigment(image, polygon, automatic, word, sample_word):
    """A short cross-row read can borrow all of its color from a real marked word."""
    weak_read = word['ocrConfidence'] < .69
    if len(word['text']) > (5 if weak_read else 3):
        return None
    a, b, c, d = polygon
    height, width = np.linalg.norm(d - a), np.linalg.norm(b - a)
    if min(height, width) < 3:
        return None
    patch = sample_word(image, polygon, output_height=48, interpolation=cv.INTER_LINEAR)
    if patch is None:
        return None
    marker = marker_color(patch) > 0
    if not marker.any():
        # A solid illustration can be read as one large capital. Require both
        # almost featureless dark fill and an absence of bright marker color.
        if len(word['text']) == 1 and word['ocrConfidence'] < .72 and height >= .055 * min(image.shape[:2]):
            gray = patch.max(axis=2)
            solid = (gray < 120) & (cv.dilate(gray, np.ones((3, 3), np.uint8))
                                     - cv.erode(gray, np.ones((3, 3), np.uint8)) <= 12)
            if solid.mean() > .14 and (solid.mean(axis=0) > .25).mean() > .20:
                return 'solid-illustration'
        return None
    if marker.mean() > (.41 if weak_read else .27):
        return None
    rows, columns = patch.shape[:2]
    matrix = cv.getPerspectiveTransform(polygon, np.float32(
        [(0, 0), (columns - 1, 0), (columns - 1, rows - 1), (0, rows - 1)]))
    for anchor, position in automatic:
        if len(anchor['text']) < 3 or anchor['ocrConfidence'] < .92 or _overlap(polygon, position)[1] < .025:
            continue
        box = cv.minAreaRect(position)
        body = min(box[1])
        if body < 5:
            continue
        # Require a tilted, implausibly tall or side-on read. Do not absorb
        # an ordinary adjacent marked short word on the same text baseline.
        if height < 1.45 * body and width < 1.6 * body:
            continue
        tall = weak_read and height >= 1.85*body and anchor['ocrConfidence'] >= .95
        if not tall and (len(word['text']) > 3 or marker.mean() > .27):
            continue
        margin = (.38 if tall else .20) * body
        expanded = cv.boxPoints((box[0], tuple(edge + 2 * margin for edge in box[1]), box[2]))
        covered = np.zeros_like(marker, np.uint8)
        mapped = cv.perspectiveTransform(expanded[None], matrix)[0]
        if not np.isfinite(mapped).all() or np.abs(mapped).max() > 10000:
            continue
        cv.fillConvexPoly(covered, np.int32(np.rint(mapped)), 1)
        if (marker & (covered == 0)).sum() <= (.11 if tall else .08) * marker.sum():
            return 'pigment-on-neighbor'
    return None


def _artifact_reason(word, automatic, lab, sample_word, image=None):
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
    if image is not None:
        return _shared_pigment(image, polygon, automatic, word, sample_word)
    return None


def suppress_contained_fragments(result):
    """Drop a weaker reread of the same printed prefix or suffix on a second OCR line."""
    words = [w for w in result['words'] if w['decision'] == 'auto' and w['markKind'] == 'highlight']
    replaced = {}
    for word in words:
        part = word['text']
        if not part.isalpha() or len(part) < 2:
            continue
        for other in words:
            whole = other['text']
            if (whole.casefold() == part.casefold()
                    and (other['ocrConfidence'] > word['ocrConfidence']
                         or part == whole and other['ocrConfidence'] == word['ocrConfidence']
                         and other['id'] < word['id'])
                    and (part == whole or other['ocrConfidence'] >= max(.95, word['ocrConfidence'] + .04))):
                iou, coverage = _overlap(word['polygon'], other['polygon'])
                if iou >= .53 and coverage >= .74:
                    word.update(decision='reject', marked=False)
                    replaced[word['id']] = other['id']
                    break
            if (word['ocrConfidence'] >= .94 or len(part) > 5 or not whole.isalpha()
                    or not len(part) < len(whole) <= 2*len(part)+1
                    or not (whole.startswith(part) or whole.endswith(part))
                    or other['ocrConfidence'] < max(.96, word['ocrConfidence']+.05)):
                continue
            iou, coverage = _overlap(word['polygon'], other['polygon'])
            if coverage < .75 or iou < .32:
                continue
            # The shorter read must lie along the same baseline and on
            # the specific side of the longer word its letters belong to.
            outline = np.float32(other['polygon'])
            if outline.shape != (4, 2):
                continue
            axis = (outline[1]-outline[0] + outline[2]-outline[3])/2
            if np.linalg.norm(axis) < 5:
                continue
            fraction = (np.float32(word['polygon']) - outline[[0, 3]].mean(axis=0)) @ axis / (axis @ axis)
            left = 0. if whole.startswith(part) else 1.-len(part)/len(whole)
            right = left + len(part)/len(whole)
            if max(abs(fraction.min()-left), abs(fraction.max()-right)) > .19:
                continue
            word.update(decision='reject', marked=False)
            replaced[word['id']] = other['id']
            break
    if replaced:
        revised = []
        for group in result['phrases']:
            # Ties between identical reads prefer the smaller id.
            ids = []
            for key in group['wordIds']:
                while key in replaced:
                    key = replaced[key]
                if key not in ids:
                    ids.append(key)
            if len(ids) >= 2:
                revised.append({**group, 'wordIds': ids})
        result['phrases'] = revised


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
        reason = _artifact_reason(word, automatic, lab, sample_word, image)
        if reason:
            word.update(decision='reject', marked=False)
            rejected[word['id']] = reason
    if rejected and result['status'] == 'partial' and not any(word['decision'] == 'confirm' for word in result['words']):
        result['status'] = 'ok'
    return rejected
